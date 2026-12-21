"""Replay bench: run recorded prompts against scripted provider responses.

A replay compares a recorded session with a fresh harness run using a JSON
script of provider responses. It reports answer text, tool-call counts, and
token use per turn so prompt, tool, and loop changes can be measured without
calling a real model.

Script format::

    {"responses": [
      {"content": "reading", "tool_calls": [{"name": "read", "arguments": {"path": "a.txt"}}],
       "usage": {"input": 20, "output": 5}},
      {"content": "done", "usage": {"input": 12, "output": 3}}
    ]}

Replay runs in read-only mode by default. Pass ``--mode`` to allow writes.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Sequence

from .agent import Agent, MemorySession
from .config import VALID_MODES, Config, ConfigError
from .permissions import PermissionPolicy
from .providers.base import LLMResponse, Provider, ProviderError, ToolCall, Usage
from .session import Session, SessionError
from .tools import default_registry
from .ui.base import NullUI

MAX_SCRIPT_RESPONSES = 10_000


class ReplayError(Exception):
    pass


class ScriptedReplayProvider(Provider):
    """Provider that serves fixed JSON responses in order."""

    def __init__(self, settings, responses: list[dict[str, Any]]):
        super().__init__(settings, None)
        self.responses = list(responses)
        self.used = 0
        self.calls: list[list[dict[str, Any]]] = []

    def complete(self, messages, tools, system, on_text=None) -> LLMResponse:
        self.calls.append([dict(message) for message in messages])
        if not self.responses:
            raise ProviderError("replay script ran out of responses")
        item = self.responses.pop(0)
        if not isinstance(item, dict):
            raise ProviderError("replay response must be an object")
        self.used += 1
        calls: list[ToolCall] = []
        for index, raw in enumerate(item.get("tool_calls") or []):
            if isinstance(raw, ToolCall):
                calls.append(raw)
                continue
            if not isinstance(raw, dict) or not raw.get("name"):
                raise ProviderError(f"replay response tool_calls[{index}] needs a name")
            arguments = raw.get("arguments")
            if arguments is None:
                arguments = {}
            if not isinstance(arguments, dict):
                raise ProviderError(f"replay response tool_calls[{index}].arguments must be an object")
            calls.append(
                ToolCall(
                    id=str(raw.get("id") or f"replay_{self.used}_{index}"),
                    name=str(raw["name"]),
                    arguments=arguments,
                    raw_arguments=json.dumps(arguments, ensure_ascii=False),
                )
            )
        usage_data = item.get("usage") or {}
        try:
            input_tokens = max(0, int(usage_data.get("input", 0)))
            output_tokens = max(0, int(usage_data.get("output", 0)))
        except (TypeError, ValueError):
            raise ProviderError("replay response usage must contain integer input/output values") from None
        response = LLMResponse(
            content=str(item.get("content") or ""),
            tool_calls=calls,
            usage=Usage(input_tokens, output_tokens),
            stop_reason=str(item.get("stop_reason") or ("tool_calls" if calls else "stop")),
        )
        if on_text and response.content:
            midpoint = max(1, len(response.content) // 2)
            on_text(response.content[:midpoint])
            on_text(response.content[midpoint:])
        return response


def load_script(path: str | Path) -> list[dict[str, Any]]:
    file_path = Path(path).expanduser()
    try:
        raw_text = file_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ReplayError(f"cannot read script: {exc}") from None
    if len(raw_text) > 5_000_000:
        raise ReplayError("script is too large (limit 5 MB)")
    try:
        data = json.loads(raw_text)
    except ValueError as exc:
        raise ReplayError(f"script is not valid JSON: {exc}") from None
    if isinstance(data, dict):
        responses = data.get("responses")
    elif isinstance(data, list):
        responses = data
    else:
        raise ReplayError("script must be a JSON array or an object with a responses array")
    if not isinstance(responses, list) or not responses:
        raise ReplayError("script needs a non-empty responses array")
    if len(responses) > MAX_SCRIPT_RESPONSES:
        raise ReplayError(f"script has too many responses (limit {MAX_SCRIPT_RESPONSES})")
    for index, item in enumerate(responses):
        if not isinstance(item, dict):
            raise ReplayError(f"responses[{index}] must be an object")
        if not isinstance(item.get("content", ""), str):
            raise ReplayError(f"responses[{index}].content must be a string")
        if "tool_calls" in item and not isinstance(item["tool_calls"], list):
            raise ReplayError(f"responses[{index}].tool_calls must be an array")
        if "usage" in item and not isinstance(item["usage"], dict):
            raise ReplayError(f"responses[{index}].usage must be an object")
    return responses


def recorded_turns(session: Session) -> list[dict[str, Any]]:
    """Extract user prompts and baseline results from a recorded session."""
    turns: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    for message in session.messages:
        role = message.get("role")
        if role == "user":
            content = message.get("content")
            if not isinstance(content, str):
                continue
            if content.startswith("[Image from "):
                continue
            current = {"prompt": content, "assistant_texts": [], "tool_calls": 0}
            turns.append(current)
        elif role == "assistant" and current is not None:
            text = message.get("content")
            if isinstance(text, str) and text.strip():
                current["assistant_texts"].append(text)
            current["tool_calls"] += len(message.get("tool_calls") or [])
    for turn in turns:
        texts = turn.pop("assistant_texts")
        turn["final_text"] = texts[-1] if texts else ""
    return turns


def replay_session(
    session: Session,
    config: Config,
    responses: list[dict[str, Any]],
    mode: str = "readonly",
) -> dict[str, Any]:
    """Run the recorded prompts with scripted responses and compare results."""
    prompts = recorded_turns(session)
    if not prompts:
        raise ReplayError("session has no text user prompts to replay")
    if mode not in VALID_MODES:
        raise ReplayError(f"unknown mode: {mode}")
    provider_name = str(session.data.get("provider") or config.raw.get("provider") or "openai")
    try:
        settings = config.provider(name=provider_name, model=session.data.get("model"), inherit_key=False)
    except ConfigError as exc:
        raise ReplayError(f"cannot build replay provider: {exc}") from None
    provider = ScriptedReplayProvider(settings, responses)
    replay_memory = MemorySession(config.cwd)
    permissions = config.permissions
    policy = PermissionPolicy(
        cwd=config.cwd,
        mode=mode,
        allow=permissions.get("allow") or [],
        deny=permissions.get("deny") or [],
        extra_paths=permissions.get("extra_paths") or [],
        protected=permissions.get("protected"),
        grants=[],
        rules=permissions.get("rules") or {},
    )
    registry = default_registry(config, include_task=False, include_mcp=False)
    agent = Agent(provider, registry, policy, replay_memory, config, NullUI())
    turn_reports: list[dict[str, Any]] = []
    replay_input = 0
    replay_output = 0
    replay_tool_calls = 0
    for index, baseline in enumerate(prompts, start=1):
        result = agent.ask(baseline["prompt"])
        replay_input += result.usage.input_tokens
        replay_output += result.usage.output_tokens
        replay_tool_calls += result.tool_calls
        baseline_text = str(baseline.get("final_text") or "").strip()
        replay_text = str(result.text or "").strip()
        turn_reports.append(
            {
                "turn": index,
                "prompt": baseline["prompt"],
                "baseline_text": baseline_text,
                "replay_text": replay_text,
                "text_match": baseline_text == replay_text,
                "baseline_tool_calls": int(baseline.get("tool_calls") or 0),
                "replay_tool_calls": result.tool_calls,
                "tool_calls_match": int(baseline.get("tool_calls") or 0) == result.tool_calls,
                "requests": result.requests,
                "input_tokens": result.usage.input_tokens,
                "output_tokens": result.usage.output_tokens,
                "error": result.error,
            }
        )
    baseline_input = int(session.usage.get("input_tokens", 0))
    baseline_output = int(session.usage.get("output_tokens", 0))
    baseline_tool_calls = sum(int(turn.get("tool_calls") or 0) for turn in prompts)
    text_ok = all(turn["text_match"] for turn in turn_reports)
    tools_ok = all(turn["tool_calls_match"] for turn in turn_reports)
    tokens_ok = baseline_input == replay_input and baseline_output == replay_output
    return {
        "session_id": session.id,
        "mode": mode,
        "provider": settings.name,
        "model": settings.model,
        "ok": text_ok and tools_ok and tokens_ok,
        "text_match": text_ok,
        "tool_calls_match": tools_ok,
        "tokens_match": tokens_ok,
        "turns": turn_reports,
        "baseline": {
            "input_tokens": baseline_input,
            "output_tokens": baseline_output,
            "requests": int(session.usage.get("requests", 0)),
            "tool_calls": baseline_tool_calls,
        },
        "replay": {
            "input_tokens": replay_input,
            "output_tokens": replay_output,
            "requests": len(provider.calls),
            "tool_calls": replay_tool_calls,
        },
        "responses_used": provider.used,
    }


def format_report(report: dict[str, Any]) -> list[str]:
    lines = [
        f"replay session: {report['session_id']}  mode: {report['mode']}  model: {report['provider']}/{report['model']}",
        f"baseline: {report['baseline']['input_tokens']} in / {report['baseline']['output_tokens']} out tokens, "
        f"{report['baseline']['requests']} request(s), {report['baseline']['tool_calls']} tool call(s)",
        f"replay:   {report['replay']['input_tokens']} in / {report['replay']['output_tokens']} out tokens, "
        f"{report['replay']['requests']} request(s), {report['replay']['tool_calls']} tool call(s)",
    ]
    for turn in report["turns"]:
        flags = []
        flags.append("text=ok" if turn["text_match"] else "text=DIFF")
        flags.append("tools=ok" if turn["tool_calls_match"] else f"tools=DIFF({turn['baseline_tool_calls']}->{turn['replay_tool_calls']})")
        lines.append(f"turn {turn['turn']}: {', '.join(flags)}  prompt: {turn['prompt'][:80]!r}")
        if not turn["text_match"]:
            lines.append(f"  baseline: {turn['baseline_text'][:160]!r}")
            lines.append(f"  replay:   {turn['replay_text'][:160]!r}")
        if turn.get("error"):
            lines.append(f"  error: {turn['error']}")
    lines.append(
        "result: "
        + ("matches baseline" if report["ok"] else "differs from baseline")
        + f" (text={'ok' if report['text_match'] else 'diff'}, "
        f"tools={'ok' if report['tool_calls_match'] else 'diff'}, "
        f"tokens={'ok' if report['tokens_match'] else 'diff'})"
    )
    return lines


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="heads replay",
        description="Replay recorded session prompts with a scripted provider and compare results.",
    )
    parser.add_argument("session_id", help="saved session id in the workspace")
    parser.add_argument("--script", required=True, help="JSON file with scripted provider responses")
    parser.add_argument("--mode", choices=list(VALID_MODES), default="readonly", help="replay permission mode (default readonly)")
    parser.add_argument("--cwd", default=".", help="workspace directory")
    parser.add_argument("--json", action="store_true", help="print the report as JSON")
    return parser


def run_replay_command(argv: Sequence[str]) -> int:
    parser = _parser()
    try:
        args = parser.parse_args(list(argv))
    except SystemExit as exc:
        code = exc.code
        return int(code) if isinstance(code, int) else (0 if code is None else 2)
    cwd = Path(args.cwd).expanduser().resolve()
    if not cwd.is_dir():
        print(f"heads: workspace is not a directory: {cwd}", file=sys.stderr)
        return 2
    try:
        config = Config.load(cwd=cwd)
    except ConfigError as exc:
        print(f"heads: {exc}", file=sys.stderr)
        return 2
    try:
        session = Session.load(cwd, args.session_id)
        responses = load_script(args.script)
        report = replay_session(session, config, responses, mode=args.mode)
    except (SessionError, ReplayError, ProviderError) as exc:
        print(f"heads: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        for line in format_report(report):
            print(line)
    return 0 if report["ok"] else 1
