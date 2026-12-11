"""ANSI styling, Markdown-ish streaming output, diffs, and spinners."""

from __future__ import annotations

import os
import re
import shutil
import sys
import textwrap
import threading
import time
from typing import TextIO

RESET = "\x1b[0m"
BOLD = "\x1b[1m"
DIM = "\x1b[2m"
ITALIC = "\x1b[3m"
UNDERLINE = "\x1b[4m"
RED = "\x1b[31m"
GREEN = "\x1b[32m"
YELLOW = "\x1b[33m"
BLUE = "\x1b[34m"
MAGENTA = "\x1b[35m"
CYAN = "\x1b[36m"
GREY = "\x1b[90m"

# Keep tab and newline for layout. Drop carriage returns (line overwrite),
# C0/C1 controls, and bidi overrides (visual spoofing) from untrusted text.
CONTROL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")
BIDI_RE = re.compile(r"[\u202a-\u202e\u2066-\u2069]")
KEYWORDS = {
    "python": set("def class return if elif else for while try except finally with import from as pass raise yield async await lambda not and or in is None True False self match case".split()),
    "javascript": set("function const let var return if else for while try catch finally throw new class extends import export from default async await yield typeof instanceof null undefined true false this".split()),
    "typescript": set("function const let var return if else for while try catch finally throw new class extends implements interface type import export from default async await yield typeof instanceof null undefined true false this public private readonly".split()),
    "shell": set("if then else fi for do done while case esac function return export local set echo cd rm cp mv mkdir cat grep sed awk".split()),
    "json": set("null true false".split()),
    "sql": set("select from where join left right inner outer group by order having insert update delete into values create table alter drop and or not null".split()),
}


def enable_windows_ansi() -> None:
    if os.name != "nt":
        return
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.GetStdHandle(-11)
        mode = ctypes.c_uint32()
        if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            kernel32.SetConsoleMode(handle, mode.value | 0x0004)
    except Exception:
        pass


class Theme:
    def __init__(self, enabled: bool):
        self.enabled = enabled

    def style(self, text: str, *codes: str) -> str:
        if not self.enabled or not text:
            return text
        return "".join(codes) + text + RESET

    def bold(self, text: str) -> str:
        return self.style(text, BOLD)

    def dim(self, text: str) -> str:
        return self.style(text, DIM)

    def cyan(self, text: str) -> str:
        return self.style(text, CYAN)

    def green(self, text: str) -> str:
        return self.style(text, GREEN)

    def red(self, text: str) -> str:
        return self.style(text, RED)

    def yellow(self, text: str) -> str:
        return self.style(text, YELLOW)

    def magenta(self, text: str) -> str:
        return self.style(text, MAGENTA)

    def grey(self, text: str) -> str:
        return self.style(text, GREY)


def color_enabled(config_ui: dict, stream: TextIO | None = None) -> bool:
    if os.environ.get("NO_COLOR") is not None:
        return False
    if str(os.environ.get("TERM", "")).lower() == "dumb":
        return False
    if config_ui.get("color") is False:
        return False
    target = stream if stream is not None else sys.stdout
    try:
        return bool(target.isatty())
    except Exception:
        return False


def sanitize(text: str) -> str:
    """Make untrusted text safe for a terminal that also receives ANSI styles.

    Model output, file contents, diffs, and command output all pass through
    here before rendering. ESC is removed first; the regex handles stray
    control bytes, and the second pass removes bidi override characters.
    """
    text = str(text).replace("\x1b", "")
    return BIDI_RE.sub("", CONTROL_RE.sub("", text))


def inline_markdown(line: str, theme: Theme) -> str:
    """Tiny inline renderer. Code spans are protected from bold/italic passes."""
    if not line:
        return line
    line = sanitize(line)
    protected: list[str] = []

    def keep(match: re.Match) -> str:
        protected.append(theme.cyan(match.group(1)))
        return f"\x00{len(protected) - 1}\x00"

    line = re.sub(r"`([^`\n]+)`", keep, line)
    line = re.sub(r"\*\*([^*\n]+)\*\*", lambda match: theme.bold(match.group(1)), line)
    line = re.sub(r"(?<![*\w])\*([^*\n]+)\*(?!\w)", lambda match: theme.style(match.group(1), ITALIC), line)
    for index, value in enumerate(protected):
        line = line.replace(f"\x00{index}\x00", value)
    if line.startswith("#"):
        line = theme.bold(line)
    elif re.match(r"^\s*[-*]\s+", line):
        line = re.sub(r"^(\s*)[-*]\s+", lambda match: match.group(1) + theme.cyan("• "), line, count=1)
    return line


def _highlight_code(line: str, language: str, theme: Theme) -> str:
    lang = language.lower()
    if lang in ("js", "jsx"):
        lang = "javascript"
    elif lang in ("ts", "tsx"):
        lang = "typescript"
    elif lang in ("py",):
        lang = "python"
    elif lang in ("sh", "bash", "powershell", "ps1", "zsh"):
        lang = "shell"
    keywords = KEYWORDS.get(lang, set())
    token_re = re.compile(
        r"(\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*')"
        r"|(//.*$|#.*$|--.*$)"
        r"|(\b\d+(?:\.\d+)?\b)"
        r"|(\b[A-Za-z_][A-Za-z0-9_]*\b)"
    )

    def paint(match: re.Match) -> str:
        string, comment, number, word = match.groups()
        if string:
            return theme.green(string)
        if comment:
            return theme.grey(comment)
        if number:
            return theme.yellow(number)
        if word and word in keywords:
            return theme.magenta(word)
        return word or ""

    # Comments only apply outside strings; the alternation already consumes
    # strings first, so replacing in a single pass is safe for practical code.
    return token_re.sub(paint, sanitize(line))


class StreamRenderer:
    """Renders model output incrementally as tokens arrive.

    When the target stream is a terminal, the trailing partial line is
    redrawn on every chunk so text appears at the same pace the server emits
    it instead of jumping in a whole line at a time. Prose is wrapped to the
    terminal and aligned under the ``●`` marker; code blocks get a gutter so
    they stay visually separate from commentary.
    """

    LIVE_INTERVAL = 0.033

    def __init__(
        self,
        theme: Theme,
        stream: TextIO | None = None,
        marker: str = "",
        animate: bool | None = None,
    ):
        self.theme = theme
        self.stream = stream if stream is not None else sys.stdout
        self.marker = marker
        self.animate = self._is_tty(self.stream) if animate is None else bool(animate)
        self.buffer = ""
        self.in_code = False
        self.language = ""
        self.started = False
        self.wrote_text = False
        self._emitted = False
        self._live_rows = 0
        self._last_live = 0.0

    @staticmethod
    def _is_tty(stream: TextIO) -> bool:
        try:
            return bool(stream.isatty())
        except Exception:
            return False

    def feed(self, text: str) -> None:
        if not text:
            return
        self.buffer += text
        while "\n" in self.buffer:
            line, self.buffer = self.buffer.split("\n", 1)
            self._commit(line)
        if self.animate and self.buffer:
            now = time.monotonic()
            if now - self._last_live >= self.LIVE_INTERVAL:
                self._render_live()

    def finish(self) -> None:
        if self.buffer:
            self._commit(self.buffer.rstrip("\r"))
            self.buffer = ""
        self._clear_live()

    # ---- live partial line ----------------------------------------------------

    def _render_live(self) -> None:
        rows = self._rows_for(self.buffer)
        if not rows:
            return
        chunks: list[str] = []
        if self._live_rows:
            if self._live_rows > 1:
                chunks.append(f"\x1b[{self._live_rows - 1}A")
            chunks.append("\r")
        for index, row in enumerate(rows):
            chunks.append("\x1b[2K")
            chunks.append(row)
            if index < len(rows) - 1:
                chunks.append("\n")
        chunks.append("\x1b[J")
        self._write("".join(chunks))
        self._live_rows = len(rows)
        self._last_live = time.monotonic()
        self.started = True

    def _clear_live(self) -> None:
        if not self._live_rows:
            return
        chunks: list[str] = []
        if self._live_rows > 1:
            chunks.append(f"\x1b[{self._live_rows - 1}A")
        chunks.append("\r\x1b[J")
        self._write("".join(chunks))
        self._live_rows = 0

    def _commit(self, line: str) -> None:
        self._clear_live()
        self._line(line)

    def _rows_for(self, line: str) -> list[str]:
        """Rows for a line that may still be growing (no newline yet)."""
        line = line.rstrip("\r")
        if self.in_code:
            return self._code_rows(line)
        if re.match(r"^\s*```", line):
            # Do not toggle the fence until the whole line has arrived.
            return [self._prefix() + self.theme.dim(line)]
        if not line.strip():
            return [""]
        heading = re.match(r"^\s{0,3}#{1,6}\s+(.*)$", line)
        if heading:
            text = inline_markdown(heading.group(1), self.theme)
            return [self._prefix() + self.theme.bold(self.theme.cyan(text))]
        if re.match(r"^\s*([-*_])(?:\s*\1){2,}\s*$", line):
            width = min(40, max(10, terminal_width() - 4))
            return [self._prefix() + self.theme.dim("─" * width)]
        quote = re.match(r"^\s*>\s?(.*)$", line)
        if quote:
            return [self._prefix() + self.theme.dim("│ ") + self.theme.dim(inline_markdown(quote.group(1), self.theme))]
        return self._prose_rows(line)

    def _prose_rows(self, line: str) -> list[str]:
        available = max(20, terminal_width() - 4)
        pieces = textwrap.wrap(
            line,
            width=available,
            replace_whitespace=False,
            drop_whitespace=False,
        ) or [""]
        rows: list[str] = []
        for index, piece in enumerate(pieces):
            prefix = self._prefix() if index == 0 else "  "
            rows.append(prefix + inline_markdown(piece, self.theme))
        return rows

    def _code_rows(self, line: str) -> list[str]:
        available = max(20, terminal_width() - 4)
        pieces = textwrap.wrap(
            line,
            width=available,
            replace_whitespace=False,
            drop_whitespace=False,
        ) or [""]
        rows: list[str] = []
        for index, piece in enumerate(pieces):
            prefix = self._prefix() if index == 0 else "  "
            rows.append(prefix + self.theme.dim("│ ") + _highlight_code(piece, self.language, self.theme))
        return rows

    # ---- completed lines ------------------------------------------------------

    def _line(self, line: str) -> None:
        line = line.rstrip("\r")
        fence = re.match(r"^\s*```\s*([A-Za-z0-9_+-]*)", line)
        if fence:
            if not self.in_code:
                self.in_code = True
                self.language = fence.group(1)
                self._write(self._prefix() + self.theme.dim("┌─ " + (self.language or "code")) + "\n")
            else:
                self.in_code = False
                self.language = ""
                self._write(self._prefix() + self.theme.dim("└─") + "\n")
            self.started = True
            self._emitted = True
            return
        if self.in_code:
            for row in self._code_rows(line):
                self._write(row + "\n")
            self.started = True
            self._emitted = True
            if line.strip():
                self.wrote_text = True
            return
        if not line.strip():
            self._write("\n")
            self.started = True
            return
        for row in self._rows_for(line):
            self._write(row + "\n")
        self.started = True
        self.wrote_text = True
        self._emitted = True

    def _prefix(self) -> str:
        # The first row carries the UI marker; later rows align under its text.
        if not self._emitted:
            return self.marker
        return "  " if self.marker else ""

    def _write(self, text: str) -> None:
        try:
            self.stream.write(text)
            self.stream.flush()
        except (BrokenPipeError, OSError):
            pass


def print_diff(diff: str, theme: Theme, stream: TextIO | None = None, max_lines: int = 120) -> None:
    if not diff.strip():
        return
    target = stream if stream is not None else sys.stdout
    lines = diff.splitlines()
    for line in lines[:max_lines]:
        line = sanitize(line)
        if line.startswith(("+++", "---")):
            rendered = theme.dim(line)
        elif line.startswith("@@"):
            rendered = theme.cyan(line)
        elif line.startswith("+"):
            rendered = theme.green(line)
        elif line.startswith("-"):
            rendered = theme.red(line)
        else:
            rendered = line
        target.write("    " + rendered + "\n")
    if len(lines) > max_lines:
        target.write(theme.dim(f"    ... diff truncated ({len(lines) - max_lines} more lines)") + "\n")
    target.flush()


class Spinner:
    FRAMES = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"

    def __init__(self, enabled: bool, label: str = "thinking", stream: TextIO | None = None):
        self.stream = stream if stream is not None else sys.stdout
        self.enabled = enabled and self._is_tty(self.stream)
        self.label = label
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._lock = threading.Lock()

    @staticmethod
    def _is_tty(stream: TextIO) -> bool:
        try:
            return stream.isatty()
        except Exception:
            return False

    def start(self, label: str | None = None) -> None:
        if not self.enabled or self._thread:
            return
        if label:
            self.label = label
        self._stop.clear()

        def spin() -> None:
            index = 0
            while not self._stop.is_set():
                frame = self.FRAMES[index % len(self.FRAMES)]
                with self._lock:
                    try:
                        self.stream.write(f"\r\x1b[2m{frame} {self.label}…\x1b[0m")
                        self.stream.flush()
                    except (OSError, ValueError):
                        return
                index += 1
                self._stop.wait(0.09)

        self._thread = threading.Thread(target=spin, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        if not self._thread:
            return
        self._stop.set()
        self._thread.join(timeout=0.5)
        self._thread = None
        with self._lock:
            try:
                self.stream.write("\r\x1b[2K")
                self.stream.flush()
            except (OSError, ValueError):
                pass


def redraw_supported(config_ui: dict, stream: TextIO | None = None) -> bool:
    """Whether the terminal can erase and redraw the current line.

    ``ui.redraw`` is ``"auto"`` (default), ``True``, or ``False``. Auto mode
    keeps the live display for real terminals and falls back to plain output
    when the host renders every write on a new line: the Freebuff Desktop
    terminal panel does this, so its environment variable is the signal.
    ``HEADS_NO_ANIMATION`` always forces plain output.
    """
    if os.environ.get("HEADS_NO_ANIMATION"):
        return False
    setting = config_ui.get("redraw", "auto")
    if isinstance(setting, str):
        setting = setting.strip().lower()
        if setting in ("0", "false", "no", "off", "plain"):
            setting = False
        elif setting in ("1", "true", "yes", "on", "rich"):
            setting = True
        else:
            setting = "auto"
    if setting is False:
        return False
    if setting == "auto":
        if os.environ.get("FREEBUFF_APP_VERSION"):
            return False
        if str(os.environ.get("TERM", "")).strip().lower() in ("dumb", "unknown"):
            return False
    target = stream if stream is not None else sys.stdout
    try:
        return bool(target.isatty())
    except Exception:
        return False


def terminal_width(default: int = 100) -> int:
    try:
        return max(20, shutil.get_terminal_size().columns)
    except OSError:
        return default
