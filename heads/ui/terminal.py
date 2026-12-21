"""Interactive terminal UI."""

from __future__ import annotations

import sys
from typing import Any

from ..config import Config
from ..providers.base import Usage
from ..tools.base import ToolOutput
from .base import UI
from .lineedit import read_key
from .render import (
    Spinner,
    StreamRenderer,
    Theme,
    color_enabled,
    enable_windows_ansi,
    print_diff,
    redraw_supported,
    sanitize,
    terminal_width,
)
from .summary import describe_call, tool_line


def _interactive() -> bool:
    try:
        return sys.stdin.isatty() and sys.stdout.isatty()
    except Exception:
        return False


def _fit(text: str, width: int) -> str:
    if width <= 1 or len(text) <= width:
        return text
    return text[: width - 1] + "..."


def choose_option(
    options: list[str],
    theme: Theme,
    default: int = 0,
    reader=None,
    stream=None,
    shortcuts: dict[str, int] | None = None,
) -> int:
    """Render a redrawable option list and return the chosen index.

    Arrow keys, j/k, and Tab move; Enter/Space confirm; y/a/n shortcuts map to
    the indices in *shortcuts*. Esc and Ctrl-C choose the last entry, which is
    always the negative action for the approval menu.
    """
    out = stream if stream is not None else sys.stdout
    reader = reader or read_key
    count = max(1, len(options))
    index = max(0, min(default, count - 1))
    shortcuts = shortcuts or {}
    width = max(20, terminal_width() - 10)
    marker = ">"
    labels = [_fit(label, width) for label in options]

    def render(redraw: bool) -> None:
        if redraw:
            out.write(f"\x1b[{count}A")
        for position, label in enumerate(labels):
            if position == index:
                line = "    " + theme.cyan(marker) + " " + theme.bold(label)
            else:
                line = "      " + theme.dim(label)
            out.write("\x1b[2K" + line + "\n")
        out.flush()

    def clear() -> None:
        # The menu is the last thing on screen, so erase from its first row
        # down instead of leaving blank lines behind.
        out.write(f"\x1b[{count}A\x1b[J")
        out.flush()

    render(redraw=False)
    while True:
        key = reader()
        if key in ("up", "ctrl-p", "k", "backtab"):
            index = (index - 1) % count
            render(redraw=True)
            continue
        if key in ("down", "ctrl-n", "j", "tab"):
            index = (index + 1) % count
            render(redraw=True)
            continue
        if key in ("enter", "ctrl-j", " "):
            clear()
            return index
        if key in ("escape", "ctrl-c", "eof"):
            clear()
            return count - 1
        lowered = key.lower() if len(key) == 1 else key
        if lowered in shortcuts:
            clear()
            return max(0, min(shortcuts[lowered], count - 1))
        out.write("\a")
        out.flush()


class TerminalUI(UI):
    def __init__(self, config: Config):
        enable_windows_ansi()
        self.config = config
        self.theme = Theme(color_enabled(config.ui))
        # Plain mode (no cursor redraw) keeps every line on screen exactly once.
        self.redraw = redraw_supported(config.ui)
        self.spinner = Spinner(bool(config.ui.get("spinner", True)) and self.redraw)
        self.renderer: StreamRenderer | None = None
        self._text_started = False
        self._at_blank = True
        self._preview_printed = False
        self._diff_printed = False
        self._stream_line_open = False
        self.last_usage = Usage()
        self.session_usage: dict[str, int] = {}

    # ---- assistant streaming --------------------------------------------------

    def request_start(self) -> None:
        self.spinner.stop()
        self.renderer = StreamRenderer(self.theme, marker=self.theme.cyan("* "), animate=self.redraw)
        self._text_started = False
        self.spinner.start("thinking")

    def assistant_delta(self, text: str) -> None:
        if not text:
            return
        self.spinner.stop()
        if not self._text_started:
            self._blank()
            self._text_started = True
            self._at_blank = False
        assert self.renderer is not None
        self.renderer.feed(text)
        if self.renderer.started:
            self._at_blank = False

    def request_end(self, text: str) -> None:
        self.spinner.stop()
        if self.renderer is not None:
            self.renderer.finish()
            if self._text_started and self.renderer.started:
                self._at_blank = False
        self.renderer = None
        self._text_started = False

    # ---- tools ----------------------------------------------------------------

    def tool_begin(self, name: str, args: dict[str, Any], detail: str = "") -> None:
        self.spinner.stop()
        self._blank()
        summary = sanitize(describe_call(name, args))
        suffix = self.theme.dim(f"({summary})") if summary else ""
        sys.stdout.write(self.theme.cyan("  * ") + self.theme.bold(sanitize(name)) + suffix + "\n")
        approval_already_showed = self._preview_printed
        self._preview_printed = False
        self._diff_printed = approval_already_showed
        if detail and not approval_already_showed and self._is_diff(detail):
            print_diff(detail, self.theme, max_lines=120)
            self._diff_printed = True
        sys.stdout.flush()
        self._at_blank = False

    @staticmethod
    def _is_diff(text: str) -> bool:
        return any(line.startswith(("@@", "+++", "---")) for line in text.splitlines())

    def tool_stream(self, name: str, chunk: str) -> None:
        """Write real command output as it arrives, prefixed like a log line."""
        if not chunk:
            return
        self.spinner.stop()
        text = sanitize(chunk)
        for part in text.splitlines(keepends=True):
            if not self._stream_line_open:
                sys.stdout.write(self.theme.dim("    │ "))
                self._stream_line_open = True
            sys.stdout.write(part)
            if part.endswith("\n"):
                self._stream_line_open = False
        sys.stdout.flush()
        self._at_blank = False

    def _flush_stream(self) -> None:
        if self._stream_line_open:
            sys.stdout.write("\n")
            self._stream_line_open = False

    def request_approval(self, name: str, args: dict[str, Any], title: str, detail: str, reason: str) -> str:
        self.spinner.stop()
        self._blank()
        self._preview_printed = False
        if not _interactive():
            self.notice("approval required but input is not interactive; denying", "warning")
            return "no"

        heading = sanitize(title or tool_line(name, args))
        sys.stdout.write(
            self.theme.yellow("  * ")
            + self.theme.bold(heading)
            + " "
            + self.theme.dim(f"({sanitize(name)})")
            + "\n"
        )
        if detail:
            clean = sanitize(detail)
            if self._is_diff(clean):
                print_diff(clean, self.theme, max_lines=120)
                self._preview_printed = True
            else:
                lines = clean.splitlines()
                for line in lines[:30]:
                    sys.stdout.write(self.theme.dim("    " + line) + "\n")
                if len(lines) > 30:
                    sys.stdout.write(self.theme.dim(f"    ... {len(lines) - 30} more lines") + "\n")
        if reason:
            sys.stdout.write(self.theme.dim("    " + sanitize(reason)) + "\n")
        arrows = "up/down"
        sys.stdout.write(
            self.theme.dim(
                f"    {arrows} choose - Enter confirm - y allow - a always - n/Esc deny"
            )
            + "\n"
        )
        sys.stdout.flush()

        options = ["Allow once", f"Allow {sanitize(name)} for this session", "Deny"]
        choice = choose_option(
            options,
            self.theme,
            default=0,
            shortcuts={"y": 0, "a": 1, "n": 2},
        )
        if choice == 0:
            summary = self.theme.green("allowed once")
            answer = "yes"
        elif choice == 1:
            summary = self.theme.green(f"allowed {sanitize(name)} for this session")
            answer = "always"
        else:
            summary = self.theme.red("denied")
            answer = "no"
        sys.stdout.write("  " + summary + "\n")
        sys.stdout.flush()
        self._at_blank = False
        return answer

    def request_question(self, question: str, options: list[str]) -> str:
        self.spinner.stop()
        self._blank()
        if not _interactive():
            return ""
        sys.stdout.write(self.theme.bold("  ? ") + sanitize(question) + "\n")
        try:
            if options:
                for index, option in enumerate(options, start=1):
                    sys.stdout.write(self.theme.dim(f"    {index}. {sanitize(option)}") + "\n")
                choice = choose_option(
                    [sanitize(option) for option in options] + ["Type another answer"],
                    self.theme,
                    default=0,
                )
                if choice < len(options):
                    sys.stdout.flush()
                    self._at_blank = False
                    return options[choice]
            sys.stdout.write(self.theme.dim("    answer: "))
            sys.stdout.flush()
            answer = sys.stdin.readline().strip()
        except (EOFError, KeyboardInterrupt, OSError):
            answer = ""
        self._at_blank = False
        return answer

    def request_choice(self, prompt: str, options: list[str], default: int = 0) -> int | None:
        self.spinner.stop()
        self._blank()
        if not _interactive() or not options:
            return None
        sys.stdout.write(self.theme.bold("  ? ") + sanitize(prompt) + "\n")
        sys.stdout.write(self.theme.dim("    up/down choose - Enter confirm - Esc cancel") + "\n")
        sys.stdout.flush()
        choice = choose_option(
            [sanitize(option) for option in options],
            self.theme,
            default=default,
        )
        self._at_blank = False
        return choice

    def tool_result(self, name: str, output: ToolOutput) -> None:
        self.spinner.stop()
        self._flush_stream()
        display = sanitize(output.display or name)
        sys.stdout.write(self.theme.dim("    -  ") + (self.theme.red(display) if output.is_error else self.theme.dim(display)) + "\n")
        if name == "todo_write" and output.data.get("todos") is not None:
            for item in output.data.get("todos") or []:
                mark = {"pending": "[ ]", "in_progress": "[~]", "completed": "[x]"}.get(item.get("status"), "[ ]")
                line = f"{mark} {sanitize(item.get('content', ''))}"
                sys.stdout.write("       " + (self.theme.green(line) if item.get("status") == "completed" else line) + "\n")
        elif output.diff and not self._diff_printed:
            print_diff(output.diff, self.theme, max_lines=100)
        elif output.detail and name not in ("read", "write", "edit", "shell"):
            lines = sanitize(output.detail).splitlines()
            for line in lines[:30]:
                sys.stdout.write(self.theme.dim("       " + line) + "\n")
            if len(lines) > 30:
                sys.stdout.write(self.theme.dim(f"       ... {len(lines) - 30} more lines") + "\n")
        self._diff_printed = False
        self._preview_printed = False
        sys.stdout.flush()
        self._at_blank = False

    # ---- messages -------------------------------------------------------------

    def notice(self, text: str, level: str = "info") -> None:
        self.spinner.stop()
        text = sanitize(text)
        if level in ("warning", "error"):
            self._blank()
            color = self.theme.yellow if level == "warning" else self.theme.red
            sys.stdout.write(color("  ! ") + text + "\n")
        else:
            sys.stdout.write(self.theme.dim("  - " + text) + "\n")
        sys.stdout.flush()
        self._at_blank = False

    def usage(self, usage: Usage, cumulative: dict[str, int]) -> None:
        self.last_usage = usage
        self.session_usage = cumulative

    def interrupted(self) -> None:
        self.spinner.stop()
        self._blank()
        sys.stdout.write(self.theme.yellow("  ! interrupted") + "\n")
        sys.stdout.flush()
        self._at_blank = False

    # ---- helpers --------------------------------------------------------------

    def _blank(self) -> None:
        if not self._at_blank:
            sys.stdout.write("\n")
            self._at_blank = True

    def write_line(self, text: str = "") -> None:
        sys.stdout.write(text + "\n")
        sys.stdout.flush()
        self._at_blank = not text.strip()

    def show_markdown(self, text: str) -> None:
        renderer = StreamRenderer(self.theme, animate=False)
        renderer.feed(text)
        renderer.finish()
        sys.stdout.flush()
        self._at_blank = True

    def print_dim(self, text: str) -> None:
        sys.stdout.write(self.theme.dim(sanitize(text)) + "\n")
        sys.stdout.flush()
        self._at_blank = False
