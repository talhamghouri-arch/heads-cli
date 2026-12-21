"""The agent loop: stream model output, execute tools, compact, repeat."""

from __future__ import annotations

import copy
import json
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .budget import budget_status
from .config import Config
from .context import compact, estimate_history_tokens, should_compact
from .hooks import run_hooks
from .permissions import PermissionPolicy
from .prompt import build_system_prompt
from .protocol import PromptedStreamFilter, parse_prompted
from .providers.base import LLMResponse, Provider, ProviderError, ToolCall, Usage
from .session import Session
from .tools import (
    ToolContext,
    ToolOutput,
    ToolRegistry,
    default_registry,
    edit_registry,
    read_only_registry,
)
from .ui.base import UI, NullUI
from .util import estimate_tokens

# Only pure read/search/network tools run concurrently. Interactive, mutating,
# MCP, task, and todo tools stay sequential so their order and approvals hold.
PARALLEL_SAFE_TOOLS = {
    "read",
    "glob",
    "grep",
    "list_dir",
    "view_image",
    "web_fetch",
    "web_search",
    "repo_map",
    "skill",
}


@dataclass
class TurnResult:
    text: str = ""
    usage: Usage = field(default_factory=Usage)
    requests: int = 0
    tool_calls: int = 0
    duration: float = 0.0
    # Time spent inside provider streams, excluding tool execution. Used to
    # report an honest tokens-per-second rate.
    gen_seconds: float = 0.0
    # Prompt + completion tokens for the most recent request, i.e. how full the
    # context window is right now.
    context_tokens: int = 0
    interrupted: bool = False
    error: str = ""


class MemorySession:
    """Non-persistent session used by subagents."""

    def __init__(self, cwd: Path):
        self.cwd = cwd
        self.data: dict[str, Any] = {
            "messages": [],
            "todos": [],
            "usage": {"input_tokens": 0, "output_tokens": 0, "requests": 0},
            "grants": [],
        }

    @property
    def messages(self):
        return self.data["messages"]

    @property
    def usage(self):
        return self.data["usage"]

    def append(self, message: dict[str, Any]) -> dict[str, Any]:
        self.messages.append(message)
        return message

    def save(self) -> None:
        pass

    def add_usage(self, input_tokens: int = 0, output_tokens: int = 0, requests: int = 1) -> None:
        self.usage["input_tokens"] += input_tokens
        self.usage["output_tokens"] += output_tokens
        self.usage["requests"] += requests

    def add_grant(self, tool: str, key: str) -> None:
        pass

    def begin_checkpoint(self, path: Path, tool: str, group: str | None = None) -> dict[str, Any]:
        # Subagents do not write session checkpoints; /undo cannot reach them.
        return {"path": str(path), "tool": tool, "group": group}

    def finish_checkpoint(self, checkpoint: dict[str, Any], path: Path) -> None:
        pass


def _assistant_message(content: str, calls: list[ToolCall]) -> dict[str, Any]:
    message: dict[str, Any] = {"role": "assistant", "content": content or ""}
    if calls:
        message["tool_calls"] = [call.message_block() for call in calls]
    return message


def _result_message(call: ToolCall, text: str) -> dict[str, Any]:
    return {"role": "tool", "tool_call_id": call.id, "name": call.name, "content": text}


class Agent:
    def __init__(
        self,
        provider: Provider,
        registry: ToolRegistry,
        policy: PermissionPolicy,
        session: Session | MemorySession,
        config: Config,
        ui: UI,
        subagent: bool = False,
        cancel_event: Any = None,
    ):
        self.provider = provider
        self.registry = registry
        self.policy = policy
        self.session = session
        self.config = config
        self.ui = ui
        self.subagent = subagent
        self.cancel_event = cancel_event
        self._last_compact_size = -1
        self._budget_warned = False
        self._mcp_loaded = False

        ctx = ToolContext(
            cwd=config.cwd,
            config=config,
            session=session,
            policy=policy,
            subagent_runner=self.run_subagent,
            ask_user=self.ui.request_question,
            cancel_event=cancel_event,
        )
        self.tool_context = ctx

        if not subagent:
            self.session.data["provider"] = provider.settings.name
            self.session.data["model"] = provider.settings.model
            self.session.save()

    # ---- public API -----------------------------------------------------------

    def cancel_requested(self) -> bool:
        return self.cancel_event is not None and self.cancel_event.is_set()

    def _stream_text(self, text: str) -> None:
        # Check here as well as at turn boundaries so a cancel also stops a
        # subagent stream, whose UI is a no-op.
        if self.cancel_requested():
            raise KeyboardInterrupt
        self.ui.assistant_delta(text)

    def ask(
        self,
        user_text: str,
        max_turns: int | None = None,
        images: list[dict[str, Any]] | None = None,
    ) -> TurnResult:
        if not self.subagent and hasattr(self.session, "begin_turn"):
            self.session.begin_turn()
        try:
            return self._ask(user_text, max_turns=max_turns, images=images)
        finally:
            if not self.subagent and hasattr(self.session, "finish_turn"):
                self.session.finish_turn()

    def _ask(
        self,
        user_text: str,
        max_turns: int | None = None,
        images: list[dict[str, Any]] | None = None,
    ) -> TurnResult:
        started = time.monotonic()
        result = TurnResult()
        max_turns = int(max_turns or self.config.agent.get("max_turns", 80))
        self._repeat_signature = None
        self._repeat_count = 0
        self.repair_history()
        if user_text.strip() or images:
            message: dict[str, Any] = {"role": "user", "content": user_text}
            if images:
                message["images"] = images
            self.session.append(message)
        stop = self._budget_check()
        if stop:
            self.ui.notice(stop, "error")
            result.error = stop
            result.duration = time.monotonic() - started
            return result

        self._load_mcp_tools()
        todos = self.session.data.get("todos") or []
        self._system_stamp: tuple[str, str, str, str] | None = None
        system = ""
        last_text = ""
        try:
            for _turn in range(max(1, max_turns)):
                if self.cancel_requested():
                    result.interrupted = True
                    result.duration = time.monotonic() - started
                    return result
                # Failover can change the model, protocol, or endpoint between
                # turns. Rebuild the system prompt when that happens so tools
                # and environment details match the provider actually in use.
                stamp = (
                    self.provider.settings.name,
                    self.provider.settings.model,
                    self.provider.settings.tool_protocol,
                    self.policy.mode,
                )
                if stamp != self._system_stamp:
                    system = build_system_prompt(
                        self.config,
                        self.provider.settings,
                        self.policy,
                        todos=todos,
                        prompted_tools=(
                            self.registry.schemas()
                            if self.provider.settings.tool_protocol == "prompted"
                            else None
                        ),
                        subagent=self.subagent,
                    )
                    self._system_stamp = stamp
                if self._should_compact(system):
                    self._auto_compact(system)

                wanted_tools = self.registry.schemas() if self.provider.settings.tool_protocol == "native" else []
                native_stream = self.provider.settings.tool_protocol == "native"
                prompted_stream = None if native_stream else PromptedStreamFilter(self._stream_text)
                self.ui.request_start()
                try:
                    gen_started = time.monotonic()
                    response = self.provider.complete(
                        self.session.messages,
                        wanted_tools,
                        system,
                        on_text=self._stream_text if native_stream else prompted_stream.feed,
                    )
                    result.gen_seconds += time.monotonic() - gen_started
                    if prompted_stream is not None:
                        prompted_stream.finish()
                    self._sync_session_provider()
                except KeyboardInterrupt:
                    self.ui.request_end("")
                    self.ui.interrupted()
                    result.interrupted = True
                    result.duration = time.monotonic() - started
                    return result
                except ProviderError as exc:
                    self.ui.request_end("")
                    self.ui.notice(str(exc), "error")
                    result.error = str(exc)
                    result.duration = time.monotonic() - started
                    return result
                except Exception as exc:
                    self.ui.request_end("")
                    self.ui.notice(f"provider failure: {exc}", "error")
                    result.error = f"provider failure: {exc}"
                    result.duration = time.monotonic() - started
                    return result

                response = self._normalize_response(response, streamed=prompted_stream is not None)
                result.requests += 1
                result.usage = result.usage + response.usage
                self.session.add_usage(response.usage.input_tokens, response.usage.output_tokens, 1)
                self.ui.usage(response.usage, self.session.usage)
                prompt_tokens = response.usage.input_tokens or (
                    estimate_history_tokens(self.session.messages) + estimate_tokens(system)
                )
                result.context_tokens = prompt_tokens + (response.usage.output_tokens or 0)
                content = response.content or ""
                calls = response.tool_calls
                self.ui.request_end(content)
                if not content.strip() and not calls:
                    message = "Model returned an empty response. Check the endpoint and model settings."
                    self.ui.notice(message, "error")
                    result.error = message
                    result.duration = time.monotonic() - started
                    return result
                if content.strip():
                    last_text = content
                self.session.append(_assistant_message(content, calls))
                stop = self._budget_check()
                if stop:
                    self.ui.notice(stop, "error")
                    result.text = last_text or content
                    result.error = stop
                    result.duration = time.monotonic() - started
                    return result
                if response.stop_reason in ("length", "max_tokens") and not calls:
                    self.ui.notice("Response hit max_tokens; output may be incomplete.", "warning")
                    result.error = "response truncated by max_tokens"
                if not calls:
                    result.text = content
                    result.duration = time.monotonic() - started
                    return result

                completed: set[str] = set()
                try:
                    index = 0
                    repeat_override: dict[int, str] = {}
                    while index < len(calls):
                        if self.cancel_requested():
                            for pending in calls[index:]:
                                if pending.id not in completed:
                                    self._append_tool(pending, "Error: interrupted by user")
                                    completed.add(pending.id)
                            self.ui.interrupted()
                            result.interrupted = True
                            result.duration = time.monotonic() - started
                            return result
                        call = calls[index]
                        repeat = repeat_override.pop(index, None)
                        if repeat is None:
                            repeat = self._repeat_check(call)
                        if repeat:
                            for pending in calls[index:]:
                                if pending.id not in completed:
                                    self._append_tool(pending, f"Error: {repeat}")
                                    completed.add(pending.id)
                            message = f"Stopped: {repeat}"
                            self.ui.notice(message, "error")
                            result.error = message
                            result.duration = time.monotonic() - started
                            return result
                        batch: list[ToolCall] = []
                        if self._parallel_enabled():
                            cursor = index
                            while cursor < len(calls):
                                candidate = calls[cursor]
                                if self.cancel_requested() or not self._can_parallel(candidate):
                                    break
                                if cursor == index:
                                    candidate_repeat = ""
                                else:
                                    candidate_repeat = repeat_override.get(cursor)
                                    if candidate_repeat is None:
                                        candidate_repeat = self._repeat_check(candidate)
                                if candidate_repeat:
                                    repeat_override[cursor] = candidate_repeat
                                    break
                                batch.append(candidate)
                                cursor += 1
                        if not batch:
                            batch = [call]
                        if len(batch) == 1:
                            outputs = [self._execute_tool(batch[0])]
                        else:
                            outputs = self._execute_tool_batch(batch)
                        interrupted_at = None
                        for offset, (current_call, output) in enumerate(zip(batch, outputs, strict=False)):
                            if output is None:
                                interrupted_at = offset
                                break
                            self._append_tool(current_call, output.text)
                            image = output.data.get("image") if isinstance(output.data, dict) else None
                            if isinstance(image, dict) and image.get("data"):
                                # Put the pixels in a user message so the next
                                # request carries a real image block.
                                self.session.append(
                                    {
                                        "role": "user",
                                        "content": f"[Image from {current_call.name}: {image.get('name', 'image')}]",
                                        "images": [image],
                                    }
                                )
                            completed.add(current_call.id)
                            result.tool_calls += 1
                        if interrupted_at is not None:
                            for pending in calls[index + interrupted_at :]:
                                if pending.id not in completed:
                                    self._append_tool(pending, "Error: interrupted by user")
                                    completed.add(pending.id)
                            self.ui.interrupted()
                            result.interrupted = True
                            result.duration = time.monotonic() - started
                            return result
                        index += len(batch)
                except KeyboardInterrupt:
                    for pending in calls:
                        if pending.id not in completed:
                            self._append_tool(pending, "Error: interrupted by user")
                            completed.add(pending.id)
                    self.ui.interrupted()
                    result.interrupted = True
                    result.duration = time.monotonic() - started
                    return result
        except KeyboardInterrupt:
            self.ui.interrupted()
            result.interrupted = True

        message = f"Stopped after {max_turns} model turns. Set agent.max_turns higher if this task needs more."
        self.ui.notice(message, "warning")
        result.text = last_text
        result.error = message
        result.duration = time.monotonic() - started
        return result

    def _budget_check(self) -> str:
        """Return a stop message when the session budget is exceeded."""
        if self.subagent:
            return ""
        status = budget_status(self.config, self.provider.settings.model, self.session.usage)
        if status.get("level") == "stop":
            return str(status.get("message") or "session budget exceeded")
        if status.get("level") == "warn" and not self._budget_warned:
            self._budget_warned = True
            self.ui.notice(str(status.get("warning") or "session budget near limit"), "warning")
        return ""

    def compact_now(self, instructions: str = "") -> dict[str, Any] | None:
        try:
            self.ui.request_start()
            packed = compact(
                self.provider,
                self.session.messages,
                int(self.config.agent.get("keep_recent_turns", 2)),
                instructions,
            )
            self.ui.request_end("")
        except ProviderError as exc:
            self.ui.request_end("")
            self.ui.notice(f"compaction failed: {exc}", "error")
            return None
        except KeyboardInterrupt:
            self.ui.request_end("")
            self.ui.interrupted()
            return None
        if not packed:
            self.ui.notice("Nothing old enough to compact.", "info")
            return None
        self.session.messages[:] = packed["messages"]
        if hasattr(self.session, "turns"):
            # Message indexes changed, so older turn markers no longer apply.
            self.session.data["turns"] = []
        usage = packed.get("usage")
        if isinstance(usage, Usage):
            self.session.add_usage(usage.input_tokens, usage.output_tokens, 1)
            self.ui.usage(usage, self.session.usage)
        self.session.save()
        self.ui.notice(
            f"Compacted {packed['dropped']} messages (~{packed['tokens_before']} -> ~{packed['tokens_after']} tokens).",
            "info",
        )
        return packed

    def _sync_session_provider(self) -> None:
        """Persist the provider that actually served the last request."""
        name = self.provider.settings.name
        model = self.provider.settings.model
        if self.session.data.get("provider") == name and self.session.data.get("model") == model:
            return
        self.session.data["provider"] = name
        self.session.data["model"] = model
        self.session.save()

    def repair_history(self) -> None:
        """Ensure an interrupted tool batch does not leave dangling tool calls."""
        messages = self.session.messages
        for index in range(len(messages) - 1, -1, -1):
            message = messages[index]
            if message.get("role") != "assistant":
                continue
            calls = message.get("tool_calls") or []
            if not calls:
                return
            answered = {
                item.get("tool_call_id")
                for item in messages[index + 1 :]
                if item.get("role") == "tool"
            }
            for call in calls:
                call_id = call.get("id")
                if call_id not in answered:
                    name = (call.get("function") or {}).get("name", "tool")
                    self.session.append(
                        {"role": "tool", "tool_call_id": call_id, "name": name, "content": "Error: execution was interrupted"}
                    )
            return

    def _normalize_response(self, response: LLMResponse, streamed: bool = False) -> LLMResponse:
        if self.provider.settings.tool_protocol != "prompted":
            return response
        parsed = parse_prompted(response.content or "")
        calls = list(parsed.calls)
        for error in parsed.errors:
            if not any(call.parse_error == error for call in calls):
                calls.append(
                    ToolCall(
                        id=f"call_parse_{len(calls)}",
                        name="invalid_tool_call",
                        arguments={},
                        raw_arguments="",
                        parse_error=error,
                    )
                )
        # The streaming filter already displayed the visible prose. Only emit
        # it here for callers that processed a non-streaming response.
        if parsed.text and not streamed:
            self.ui.assistant_delta(parsed.text)
        response.content = parsed.text
        response.tool_calls = calls
        return response

    def _should_compact(self, system: str) -> bool:
        tokens = estimate_history_tokens(self.session.messages)
        if not should_compact(
            tokens,
            system,
            self.provider.context_window,
            float(self.config.agent.get("compact_at", 0.82)),
        ):
            return False
        return len(self.session.messages) != self._last_compact_size

    def _auto_compact(self, system: str) -> None:
        if self.subagent:
            return
        self._last_compact_size = len(self.session.messages)
        self.ui.notice("Context is large; compacting older turns.", "info")
        self.compact_now()

    def _repeat_check(self, call: ToolCall) -> str:
        signature = call.name + ":" + json.dumps(call.arguments, sort_keys=True, ensure_ascii=False)
        if signature == getattr(self, "_repeat_signature", None):
            self._repeat_count = getattr(self, "_repeat_count", 1) + 1
        else:
            self._repeat_signature = signature
            self._repeat_count = 1
        limit = int(self.config.agent.get("repeat_limit", 4))
        if self._repeat_count >= limit:
            return f"the same tool call was repeated {self._repeat_count} times"
        return ""

    def _load_mcp_tools(self) -> None:
        """Start configured MCP servers on the first turn, not at construction."""
        if self._mcp_loaded:
            return
        self._mcp_loaded = True
        if self.subagent:
            return
        for tool in self.config.mcp_tools():
            if self.registry.get(tool.name) is None:
                self.registry.register(tool)

    def _parallel_enabled(self) -> bool:
        value = self.config.agent.get("parallel_tools", True)
        if isinstance(value, str):
            return value.strip().lower() not in ("0", "false", "no", "off")
        return bool(value)

    def _tool_concurrency(self) -> int:
        try:
            workers = int(self.config.agent.get("tool_concurrency", 4))
        except (TypeError, ValueError):
            workers = 4
        return max(1, min(workers, 16))

    def _can_parallel(self, call: ToolCall) -> bool:
        if call.parse_error or call.name not in PARALLEL_SAFE_TOOLS:
            return False
        if self.registry.get(call.name) is None:
            return False
        args = call.arguments if isinstance(call.arguments, dict) else {}
        return self.policy.decide(call.name, args).action == "allow"

    def _execute_tool_batch(self, calls: list[ToolCall]) -> list[ToolOutput | None]:
        """Run a batch of allowed read-only tool calls concurrently.

        Hooks and UI events run on the calling thread. Each worker gets its own
        shallow tool context so output callbacks cannot race.
        """
        outputs: list[ToolOutput | None] = [None] * len(calls)
        blocked: list[bool] = [False] * len(calls)
        runnable: list[int] = []
        for position, call in enumerate(calls):
            args = call.arguments if isinstance(call.arguments, dict) else {}
            blocked_output: ToolOutput | None = None
            for outcome in run_hooks(self.config, "pre_tool", call.name, args):
                if outcome.output:
                    self.ui.notice(
                        f"hook: {outcome.output}", "info" if outcome.ok else "warning"
                    )
                if not outcome.ok:
                    blocked_output = ToolOutput(
                        text=(
                            "Error: blocked by a pre-tool hook: "
                            + (outcome.output or outcome.command)
                        ),
                        display=f"{call.name} blocked by hook",
                        detail=outcome.output,
                        is_error=True,
                    )
                    break
            if blocked_output is not None:
                outputs[position] = blocked_output
                blocked[position] = True
            else:
                runnable.append(position)

        for call in calls:
            args = call.arguments if isinstance(call.arguments, dict) else {}
            self.ui.tool_begin(call.name, args)

        if runnable:
            def run_one(position: int) -> ToolOutput | None:
                call = calls[position]
                args = call.arguments if isinstance(call.arguments, dict) else {}
                ctx = copy.copy(self.tool_context)
                ctx.output_callback = None
                try:
                    return self.registry.run(call.name, args, ctx)
                except KeyboardInterrupt:
                    return None
                except Exception as exc:
                    return ToolOutput(
                        text=f"Error: {type(exc).__name__}: {exc}",
                        display=f"{call.name} failed",
                        detail=str(exc),
                        is_error=True,
                    )

            workers = min(self._tool_concurrency(), len(runnable))
            with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="heads-tool") as pool:
                futures = {position: pool.submit(run_one, position) for position in runnable}
                for position, future in futures.items():
                    outputs[position] = future.result()

        for position, call in enumerate(calls):
            output = outputs[position]
            if output is None:
                continue
            args = call.arguments if isinstance(call.arguments, dict) else {}
            if not blocked[position]:
                extra: list[str] = []
                for outcome in run_hooks(self.config, "post_tool", call.name, args):
                    if outcome.output:
                        extra.append(outcome.output)
                        self.ui.notice(
                            f"hook: {outcome.output}", "info" if outcome.ok else "warning"
                        )
                if extra and not output.is_error:
                    output.text = output.text + "\n\n[hook output]\n" + "\n".join(extra)
            self.ui.tool_result(call.name, output)
        return outputs

    def _execute_tool(self, call: ToolCall) -> ToolOutput | None:
        """Return None only when the user interrupts approval or execution."""
        if call.parse_error:
            output = ToolOutput(
                text=f"Error: {call.parse_error}",
                display=f"{call.name or 'tool'} (invalid call)",
                is_error=True,
            )
            self.ui.tool_begin(call.name or "invalid_tool_call", call.arguments)
            self.ui.tool_result(call.name or "invalid_tool_call", output)
            return output
        args = call.arguments if isinstance(call.arguments, dict) else {}
        decision = self.policy.decide(call.name, args)
        tool = self.registry.get(call.name)
        preview_title = call.name
        preview_detail = ""
        if decision.action == "deny":
            output = ToolOutput(
                text=f"Error: permission denied: {decision.reason}",
                display=f"{call.name} denied",
                detail=decision.reason,
                is_error=True,
            )
            self.ui.tool_begin(call.name, args)
            self.ui.tool_result(call.name, output)
            return output
        if decision.action == "ask":
            if tool:
                preview_title, preview_detail = tool.preview(self.tool_context, args)
            try:
                answer = self.ui.request_approval(call.name, args, preview_title, preview_detail, decision.reason)
            except KeyboardInterrupt:
                return None
            answer = (answer or "no").strip().lower()
            if answer not in ("y", "yes", "a", "always"):
                output = ToolOutput(
                    text="Error: the user denied this tool call.",
                    display=f"{call.name} denied",
                    is_error=True,
                )
                self.ui.tool_result(call.name, output)
                return output
            if answer in ("a", "always"):
                self.policy.grant(call.name, decision.grant_key)
            # Outside-workspace locations only become usable after this
            # explicit approval. "Always" keeps it for the session; "yes"
            # covers just this call.
            self.policy.approve_call(call.name, args, persistent=answer in ("a", "always"))
            if tool and preview_detail.startswith("preview unavailable"):
                # The location is readable now, so show the real diff before
                # the tool runs instead of the earlier confinement error.
                try:
                    preview_title, preview_detail = tool.preview(self.tool_context, args)
                except Exception:
                    pass
        elif call.name in ("write", "edit", "multi_edit", "delete", "move") and tool:
            # In auto/edits mode there is no approval dialog, so compute the
            # same real diff here and show it before the file changes.
            try:
                preview_title, preview_detail = tool.preview(self.tool_context, args)
            except Exception:
                preview_detail = ""
        for outcome in run_hooks(self.config, "pre_tool", call.name, args):
            if outcome.output:
                self.ui.notice(
                    f"hook: {outcome.output}", "info" if outcome.ok else "warning"
                )
            if not outcome.ok:
                output = ToolOutput(
                    text=(
                        "Error: blocked by a pre-tool hook: "
                        + (outcome.output or outcome.command)
                    ),
                    display=f"{call.name} blocked by hook",
                    detail=outcome.output,
                    is_error=True,
                )
                self.ui.tool_begin(call.name, args)
                self.ui.tool_result(call.name, output)
                return output
        self.ui.tool_begin(call.name, args, detail=preview_detail)
        self.tool_context.output_callback = lambda chunk: self.ui.tool_stream(call.name, chunk)
        try:
            output = self.registry.run(call.name, args, self.tool_context)
        except KeyboardInterrupt:
            return None
        finally:
            self.tool_context.output_callback = None
            self.policy.clear_temp_paths()
        extra: list[str] = []
        for outcome in run_hooks(self.config, "post_tool", call.name, args):
            if outcome.output:
                extra.append(outcome.output)
                self.ui.notice(
                    f"hook: {outcome.output}", "info" if outcome.ok else "warning"
                )
        if extra and not output.is_error:
            output.text = output.text + "\n\n[hook output]\n" + "\n".join(extra)
        self.ui.tool_result(call.name, output)
        return output

    def _append_tool(self, call: ToolCall, text: str) -> None:
        self.session.append(_result_message(call, text))

    # ---- subagents ------------------------------------------------------------

    def run_subagent(self, description: str, prompt: str, edits: bool = False) -> str:
        parent_mode = self.policy.mode
        if edits and parent_mode in ("readonly", "plan"):
            raise PermissionError(f"subagents cannot edit in {parent_mode} mode")
        policy = PermissionPolicy(
            cwd=self.config.cwd,
            mode="edits" if edits else "readonly",
            allow=self.config.permissions.get("allow") or [],
            deny=self.config.permissions.get("deny") or [],
            extra_paths=self.config.permissions.get("extra_paths") or [],
            protected=self.config.permissions.get("protected"),
            grants=[],
            rules=self.config.permissions.get("rules") or {},
        )
        session = MemorySession(self.config.cwd)
        child = Agent(
            provider=self.provider,
            registry=edit_registry(self.config) if edits else read_only_registry(self.config),
            policy=policy,
            session=session,
            config=self.config,
            ui=NullUI(),
            subagent=True,
            cancel_event=self.cancel_event,
        )
        turns = int(self.config.agent.get("subagent_turns", 12))
        result = child.ask(
            f"Investigation requested by the main agent: {description}\n\n{prompt}",
            max_turns=turns,
        )
        usage = result.usage
        if usage.input_tokens or usage.output_tokens:
            self.session.add_usage(usage.input_tokens, usage.output_tokens, 1)
        if result.interrupted:
            raise KeyboardInterrupt
        if result.error and not result.text:
            raise RuntimeError(f"subagent failed: {result.error}")
        report = result.text.strip() or "Subagent returned no report."
        return report


def create_agent(
    provider: Provider,
    config: Config,
    session: Session,
    ui: UI,
    mode: str | None = None,
    cancel_event: Any = None,
) -> Agent:
    permissions = config.permissions
    policy = PermissionPolicy(
        cwd=config.cwd,
        mode=mode or config.mode,
        allow=permissions.get("allow") or [],
        deny=permissions.get("deny") or [],
        extra_paths=permissions.get("extra_paths") or [],
        protected=permissions.get("protected"),
        grants=session.data.get("grants") or [],
        on_grant=session.add_grant,
        rules=permissions.get("rules") or {},
    )
    registry = default_registry(config, include_task=True, include_mcp=False)
    return Agent(provider, registry, policy, session, config, ui, cancel_event=cancel_event)
