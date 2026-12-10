"""Non-interactive UI for -p/--print and JSON modes."""

from __future__ import annotations

import sys
from typing import Any, TextIO

from ..providers.base import Usage
from ..tools.base import ToolOutput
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
        prefix = "!" if level in ("warning", "error") else "·"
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
