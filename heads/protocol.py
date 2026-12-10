"""Prompted tool protocol for local/foundation models without native tool calls.

Format:
    <tool_call>{"name": "read", "arguments": {"path": "src/app.py"}}</tool_call>

The parser is deliberately permissive about the wrapper and strict about JSON.
It never executes anything; it only produces ToolCall records.
"""

from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass
from typing import Any

from .providers.base import ToolCall
from .util import truncate_middle

OPEN_RE = re.compile(r"<tool_call(?:\s+name\s*=\s*\"([^\"]+)\")?\s*>\s*", re.IGNORECASE)
FENCE_OPEN_RE = re.compile(r"```tool_call\s*\n", re.IGNORECASE)
TAG_OPEN = "<tool_call"
FENCE_OPEN = "```tool_call"


class PromptedStreamFilter:
    """Emit visible prompted-protocol text as it arrives.

    Tool-call markup must not flash on screen, and an opener can be split
    across arbitrary chunks. Hold back the longest suffix that could still
    become an opener, and suppress everything until the matching close.
    """

    def __init__(self, emit):
        self.emit = emit
        self.pending = ""
        self.in_tool: str | None = None

    def feed(self, text: str) -> None:
        if not text:
            return
        self.pending += text
        self._drain()

    def finish(self) -> None:
        if self.in_tool is None and self.pending:
            self.emit(self.pending)
        self.pending = ""
        self.in_tool = None

    def _drain(self) -> None:
        while True:
            if self.in_tool:
                lower = self.pending.lower()
                if self.in_tool == "tag":
                    close = lower.find("</tool_call>")
                    if close < 0:
                        return
                    self.pending = self.pending[close + len("</tool_call>") :]
                else:
                    close = self.pending.find("```")
                    if close < 0:
                        return
                    self.pending = self.pending[close + 3 :]
                self.in_tool = None
                continue

            tag = OPEN_RE.search(self.pending)
            fence = FENCE_OPEN_RE.search(self.pending)
            candidates = [match for match in (tag, fence) if match]
            if candidates:
                match = min(candidates, key=lambda item: item.start())
                if match.start():
                    self.emit(self.pending[: match.start()])
                self.pending = self.pending[match.end() :]
                self.in_tool = "tag" if match.re is OPEN_RE else "fence"
                continue

            hold = self._opener_hold()
            if hold:
                if len(self.pending) > hold:
                    self.emit(self.pending[:-hold])
                self.pending = self.pending[-hold:]
            elif self.pending:
                self.emit(self.pending)
                self.pending = ""
            return

    def _opener_hold(self) -> int:
        lowered = self.pending.lower()
        longest = 0
        for opener in (TAG_OPEN, FENCE_OPEN):
            limit = min(len(opener), len(lowered))
            for size in range(1, limit + 1):
                if lowered.endswith(opener[:size]):
                    longest = max(longest, size)
        return longest


@dataclass
class PromptedParse:
    text: str
    calls: list[ToolCall]
    errors: list[str]


def render_tool_catalog(tools: list[dict[str, Any]]) -> str:
    lines = []
    for tool in tools:
        function = tool.get("function") or {}
        name = function.get("name", "")
        description = function.get("description", "").strip().replace("\n", " ")
        params = function.get("parameters") or {}
        properties = params.get("properties") or {}
        required = set(params.get("required") or [])
        args = []
        for key, spec in properties.items():
            kind = spec.get("type", "any")
            suffix = "" if key in required else "?"
            args.append(f"{key}{suffix}: {kind}")
        lines.append(f"- {name}({', '.join(args)}): {description}")
    return "\n".join(lines)


def prompted_protocol(tools: list[dict[str, Any]]) -> str:
    catalog = render_tool_catalog(tools)
    return f"""# Tool protocol (prompted mode)

This endpoint does not provide native function calling. You MUST use this text protocol for tool calls.

To call one or more tools, emit blocks exactly like this:

<tool_call>{{"name": "read", "arguments": {{"path": "src/app.py"}}}}</tool_call>

Rules:
- `name` must be one of the available tools. `arguments` must be a JSON object with the documented keys.
- One complete JSON object per block. No comments, no trailing commas, no markdown inside the block.
- Emit tool blocks only when you need a tool. Never invent a tool result.
- You may write a short sentence before the blocks. Do not repeat the tool call JSON in prose.
- The harness strips these blocks from what the user sees, executes them, and returns results.
- After the results, continue the task. When the work is done, answer normally without a tool block.

Available tools:
{catalog}"""


def _extract_json_object(text: str, start: int) -> tuple[dict[str, Any] | None, int, str | None]:
    """Parse a balanced JSON object starting at *start*, respecting strings."""
    if start >= len(text) or text[start] != "{":
        return None, start, "expected a JSON object"
    depth = 0
    in_string = False
    escaped = False
    for index in range(start, len(text)):
        char = text[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                raw = text[start : index + 1]
                try:
                    parsed = json.loads(raw)
                except json.JSONDecodeError as exc:
                    return None, index + 1, f"invalid JSON: {exc}"
                if not isinstance(parsed, dict):
                    return None, index + 1, "tool call must be a JSON object"
                return parsed, index + 1, None
    return None, len(text), "unterminated JSON object"


def _call_from_payload(payload: dict[str, Any], raw: str, forced_name: str | None = None) -> ToolCall:
    name = forced_name or payload.get("name") or payload.get("tool") or payload.get("function")
    arguments = payload.get("arguments", payload.get("args", payload.get("parameters", {})))
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments)
        except json.JSONDecodeError as exc:
            return ToolCall(
                id=f"call_{uuid.uuid4().hex[:8]}",
                name=str(name or "invalid_tool_call"),
                arguments={},
                raw_arguments=raw,
                parse_error=f"tool arguments were a string but not valid JSON: {exc}",
            )
    if isinstance(name, dict):
        name = name.get("name")
    if not name:
        return ToolCall(
            id=f"call_{uuid.uuid4().hex[:8]}",
            name="invalid_tool_call",
            arguments={},
            raw_arguments=raw,
            parse_error="tool call is missing a name",
        )
    if not isinstance(arguments, dict):
        return ToolCall(
            id=f"call_{uuid.uuid4().hex[:8]}",
            name=str(name),
            arguments={},
            raw_arguments=raw,
            parse_error="tool arguments must be a JSON object",
        )
    return ToolCall(
        id=f"call_{uuid.uuid4().hex[:8]}",
        name=str(name),
        arguments=arguments,
        raw_arguments=json.dumps(arguments, ensure_ascii=False),
    )


def parse_prompted(text: str) -> PromptedParse:
    """Remove tool blocks from visible text and return parsed calls in order."""
    calls: list[ToolCall] = []
    errors: list[str] = []
    visible_parts: list[str] = []
    cursor = 0

    def consume_span(start: int, end: int, raw: str, explicit_name: str | None = None) -> None:
        nonlocal cursor
        visible_parts.append(text[cursor:start])
        raw_stripped = raw.strip()
        if explicit_name and raw_stripped:
            # Two common forms:
            #   <tool_call name="read">{"path": "x"}</tool_call>
            #   <tool_call name="read">{"name": "read", "arguments": {...}}</tool_call>
            try:
                payload = json.loads(raw_stripped)
            except json.JSONDecodeError:
                payload = None
            if isinstance(payload, dict):
                nested = any(key in payload for key in ("arguments", "args", "parameters")) and any(
                    key in payload for key in ("name", "tool", "function")
                )
                if not nested:
                    # A bare object is the argument map for the named tool.
                    payload = {"name": explicit_name, "arguments": payload}
                calls.append(_call_from_payload(payload, raw, explicit_name))
            else:
                calls.append(
                    ToolCall(
                        id=f"call_{uuid.uuid4().hex[:8]}",
                        name=explicit_name,
                        arguments={},
                        raw_arguments=truncate_middle(raw_stripped, 2000),
                        parse_error="tool arguments must be a JSON object",
                    )
                )
            cursor = end
            return
        if not raw_stripped:
            errors.append("empty tool call block")
            cursor = end
            return
        payload, _, error = _extract_json_object(raw_stripped, 0)
        if error:
            errors.append(error)
            calls.append(
                ToolCall(
                    id=f"call_{uuid.uuid4().hex[:8]}",
                    name=explicit_name or "invalid_tool_call",
                    arguments={},
                    raw_arguments=truncate_middle(raw_stripped, 2000),
                    parse_error=error,
                )
            )
        elif payload is not None:
            calls.append(_call_from_payload(payload, raw, explicit_name))
        cursor = end

    index = 0
    while index < len(text):
        tag_match = OPEN_RE.search(text, index)
        fence_match = FENCE_OPEN_RE.search(text, index)
        candidates = [match for match in (tag_match, fence_match) if match]
        if not candidates:
            break
        match = min(candidates, key=lambda item: item.start())
        explicit_name = None
        if match.re is OPEN_RE:
            explicit_name = match.group(1)
            body_start = match.end()
            close = text.find("</tool_call>", body_start)
            if close < 0:
                raw = text[body_start:]
                visible_parts.append(text[cursor : match.start()])
                errors.append("unterminated <tool_call> block")
                calls.append(
                    ToolCall(
                        id=f"call_{uuid.uuid4().hex[:8]}",
                        name=explicit_name or "invalid_tool_call",
                        arguments={},
                        raw_arguments=truncate_middle(raw.strip(), 2000),
                        parse_error="unterminated <tool_call> block",
                    )
                )
                cursor = len(text)
                break
            consume_span(match.start(), close + len("</tool_call>"), text[body_start:close], explicit_name)
            index = close + len("</tool_call>")
        else:
            body_start = match.end()
            close = text.find("```", body_start)
            if close < 0:
                visible_parts.append(text[cursor : match.start()])
                errors.append("unterminated ```tool_call fence")
                cursor = len(text)
                break
            consume_span(match.start(), close + 3, text[body_start:close], None)
            index = close + 3

    if cursor < len(text):
        visible_parts.append(text[cursor:])
    visible = "".join(visible_parts).strip()
    # Remove fences that contained no calls but were marked tool_call.
    visible = re.sub(r"```tool_call\s*```", "", visible, flags=re.IGNORECASE).strip()
    return PromptedParse(text=visible, calls=calls, errors=errors)


def tool_error_message(call: ToolCall) -> str | None:
    if call.parse_error:
        return f"Tool call could not be parsed: {call.parse_error}"
    return None
