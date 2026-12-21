"""Non-interactive UI for -p/--print and JSON modes."""

from __future__ import annotations

import json
import sys
from typing import Any, TextIO

from ..providers.base import Usage
from ..stream_protocol import SCHEMA_VERSION
from ..tools.base import ToolOutput
from ..util import redact_secrets
from .base import UI
from .render import sanitize
from .summary import tool_line


class PlainUI(UI):
    def __init__(
        self,
        quiet: bool = False,
        show_tools: bool = True,
        stream: TextIO | None = None,
        err: TextIO | None = None,
    ):
        self.quiet = quiet
        self.show_tools = show_tools
        self.stream = stream if stream is not None else sys.stdout
        self.err = err if err is not None else sys.stderr
        self._wrote = False
        self.last_usage = Usage()

    def request_start(self) -> None:
        self._wrote = False

    def assistant_delta(self, text: str) -> None:
        if self.quiet or not text:
            return
        try:
            self.stream.write(sanitize(text))
            self.stream.flush()
            self._wrote = True
        except (BrokenPipeError, OSError):
            pass

    def request_end(self, text: str) -> None:
        if self.quiet or not self._wrote:
            return
        try:
            stream_text = text if text else ""
            if stream_text and not stream_text.endswith("\n"):
                self.stream.write("\n")
                self.stream.flush()
            elif not stream_text:
                self.stream.write("\n")
                self.stream.flush()
        except (BrokenPipeError, OSError):
            pass
        self._wrote = False

    def tool_begin(self, name: str, args: dict[str, Any], detail: str = "") -> None:
        if self.quiet or not self.show_tools:
            return
        self._err(f"[{tool_line(name, args)}]")

    def tool_stream(self, name: str, chunk: str) -> None:
        # Headless mode keeps stdout clean for the final answer and stderr for
        # concise progress, so live shell output is not echoed here.
        return

    def request_approval(self, name: str, args: dict[str, Any], title: str, detail: str, reason: str) -> str:
        self._err(f"approval required: {tool_line(name, args)} ({reason}); denying in non-interactive mode")
        return "no"

    def tool_result(self, name: str, output: ToolOutput) -> None:
        if self.quiet or not self.show_tools:
            return
        marker = "error" if output.is_error else "ok"
        self._err(f"  [{marker}] {output.display or name}")

    def notice(self, text: str, level: str = "info") -> None:
        if self.quiet:
            return
        prefix = "!" if level in ("warning", "error") else "-"
        self._err(f"{prefix} {text}")

    def usage(self, usage: Usage, cumulative: dict[str, int]) -> None:
        self.last_usage = usage

    def interrupted(self) -> None:
        self._err("! interrupted")

    def _err(self, text: str) -> None:
        try:
            self.err.write(sanitize(text) + "\n")
            self.err.flush()
        except (BrokenPipeError, OSError):
            pass


def _redact_value(value: Any) -> Any:
    """Redact strings inside an event field, including nested arguments."""
    if isinstance(value, str):
        return redact_secrets(value)
    if isinstance(value, dict):
        return {key: _redact_value(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_redact_value(item) for item in value]
    return value


class JsonStreamUI(PlainUI):
    """Headless UI that writes newline-delimited JSON events to stdout."""

    def __init__(self, stream: TextIO | None = None, err: TextIO | None = None):
        super().__init__(quiet=True, show_tools=False, stream=stream, err=err)

    def _emit(self, event: str, **fields: Any) -> None:
        payload = {
            "schema_version": SCHEMA_VERSION,
            "type": event,
            **{name: _redact_value(value) for name, value in fields.items()},
        }
        try:
            self.stream.write(json.dumps(payload, ensure_ascii=False, default=str) + "\n")
            self.stream.flush()
        except (BrokenPipeError, OSError):
            pass

    def request_start(self) -> None:
        super().request_start()
        self._emit("request_start")

    def assistant_delta(self, text: str) -> None:
        if text:
            self._emit("text_delta", text=sanitize(text))

    def request_end(self, text: str) -> None:
        self._emit("request_end", text=sanitize(text or ""))

    def tool_begin(self, name: str, args: dict[str, Any], detail: str = "") -> None:
        self._emit("tool_begin", name=sanitize(name), args=args, detail=sanitize(detail))

    def tool_stream(self, name: str, chunk: str) -> None:
        if chunk:
            self._emit("tool_delta", name=sanitize(name), text=sanitize(chunk))

    def tool_result(self, name: str, output: ToolOutput) -> None:
        self._emit(
            "tool_result",
            name=sanitize(name),
            is_error=bool(output.is_error),
            display=sanitize(output.display or name),
            text=sanitize(output.text),
        )

    def notice(self, text: str, level: str = "info") -> None:
        self._emit("notice", level=sanitize(level), text=sanitize(text))

    def request_approval(self, name: str, args: dict[str, Any], title: str, detail: str, reason: str) -> str:
        self._emit("approval_denied", name=sanitize(name), reason=sanitize(reason))
        return "no"

    def interrupted(self) -> None:
        self._emit("interrupted")

    def usage(self, usage: Usage, cumulative: dict[str, int]) -> None:
        super().usage(usage, cumulative)
        self._emit("usage", input_tokens=usage.input_tokens, output_tokens=usage.output_tokens)
