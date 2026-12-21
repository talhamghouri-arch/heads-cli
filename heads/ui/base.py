"""UI event interface. The agent never prints directly."""

from __future__ import annotations

from typing import Any

from ..providers.base import Usage
from ..tools.base import ToolOutput


class UI:
    def request_start(self) -> None:
        """A model call is starting; show a spinner if available."""

    def assistant_delta(self, text: str) -> None:
        pass

    def request_end(self, text: str) -> None:
        pass

    def tool_begin(self, name: str, args: dict[str, Any], detail: str = "") -> None:
        """A tool is about to run. detail may contain a real diff to display."""
        pass

    def tool_stream(self, name: str, chunk: str) -> None:
        """Incremental tool output, such as live shell stdout/stderr."""
        pass

    def request_approval(self, name: str, args: dict[str, Any], title: str, detail: str, reason: str) -> str:
        """Return 'yes', 'no', or 'always'. Non-interactive UIs return 'no'."""
        return "no"

    def request_question(self, question: str, options: list[str]) -> str:
        """Return the user's answer to a question. Non-interactive UIs return ''."""
        return ""

    def request_choice(self, prompt: str, options: list[str], default: int = 0) -> int | None:
        """Return the chosen option index, or None when no choice is made."""
        return None

    def tool_result(self, name: str, output: ToolOutput) -> None:
        pass

    def notice(self, text: str, level: str = "info") -> None:
        pass

    def usage(self, usage: Usage, cumulative: dict[str, int]) -> None:
        pass

    def interrupted(self) -> None:
        pass


class NullUI(UI):
    pass


class CollectingUI(UI):
    """Used by subagents and tests to capture model-visible output."""

    def __init__(self, auto_approve: str = "no"):
        self.chunks: list[str] = []
        self.current: list[str] = []
        self.tools: list[tuple[str, ToolOutput]] = []
        self.auto_approve = auto_approve

    def request_start(self) -> None:
        self.current = []

    def assistant_delta(self, text: str) -> None:
        self.current.append(text)

    def request_end(self, text: str) -> None:
        if text:
            self.chunks.append(text)

    def request_approval(self, name: str, args: dict[str, Any], title: str, detail: str, reason: str) -> str:
        return self.auto_approve

    def tool_result(self, name: str, output: ToolOutput) -> None:
        self.tools.append((name, output))

    @property
    def text(self) -> str:
        return "\n".join(chunk for chunk in self.chunks if chunk).strip()
