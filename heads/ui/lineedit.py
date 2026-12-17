"""Small raw-terminal line editor: history, multiline, bracketed paste."""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from ..util import char_width, display_width
from .render import terminal_width

IS_WINDOWS = os.name == "nt"
PASTE_MAX = 200_000


@dataclass
class LineBuffer:
    text: str = ""
    cursor: int = 0

    def insert(self, value: str) -> None:
        value = value.replace("\t", "    ")
        self.text = self.text[: self.cursor] + value + self.text[self.cursor :]
        self.cursor += len(value)

    def backspace(self) -> bool:
        if self.cursor <= 0:
            return False
        self.text = self.text[: self.cursor - 1] + self.text[self.cursor :]
        self.cursor -= 1
        return True

    def delete(self) -> bool:
        if self.cursor >= len(self.text):
            return False
        self.text = self.text[: self.cursor] + self.text[self.cursor + 1 :]
        return True

    def left(self) -> None:
        self.cursor = max(0, self.cursor - 1)

    def right(self) -> None:
        self.cursor = min(len(self.text), self.cursor + 1)

    def home(self) -> None:
        self.cursor = 0

    def end(self) -> None:
        self.cursor = len(self.text)

    def kill_before(self) -> None:
        self.text = self.text[self.cursor :]
        self.cursor = 0

    def kill_after(self) -> None:
        self.text = self.text[: self.cursor]

    def kill_word(self) -> None:
        end = self.cursor
        start = end
        while start > 0 and self.text[start - 1].isspace():
            start -= 1
        while start > 0 and not self.text[start - 1].isspace():
            start -= 1
        self.text = self.text[:start] + self.text[end:]
        self.cursor = start

    def word_left(self) -> None:
        while self.cursor > 0 and self.text[self.cursor - 1].isspace():
            self.cursor -= 1
        while self.cursor > 0 and not self.text[self.cursor - 1].isspace():
            self.cursor -= 1

    def word_right(self) -> None:
        while self.cursor < len(self.text) and not self.text[self.cursor].isspace():
            self.cursor += 1
        while self.cursor < len(self.text) and self.text[self.cursor].isspace():
            self.cursor += 1


def layout(prompt: str, text: str, cursor: int, width: int) -> tuple[list[str], int, int]:
    """Wrap a buffer into display rows and map the cursor to (row, column)."""
    width = max(4, width)
    continuation = "  "
    cont_width = 2
    rows: list[str] = []
    current = prompt
    col = display_width(prompt)
    target = (0, col)
    for index, char in enumerate(text):
        if index == cursor:
            target = (len(rows), col)
        if char == "\n":
            rows.append(current)
            current = continuation
            col = cont_width
            continue
        char_w = char_width(char)
        if col + char_w > width and col > cont_width:
            rows.append(current)
            current = continuation
            col = cont_width
        current += char
        col += char_w
    if cursor == len(text):
        target = (len(rows), col)
    rows.append(current)
    return rows, target[0], target[1]


def read_key() -> str:
    """Read one key outside a line-edit session (used for y/n prompts)."""
    if not _is_tty():
        return "enter"
    with RawTerminal():
        return _read_key()


def _is_tty() -> bool:
    try:
        return sys.stdin.isatty() and sys.stdout.isatty()
    except Exception:
        return False


class RawTerminal:
    def __init__(self):
        self._old = None
        self._fd = None

    def __enter__(self):
        if IS_WINDOWS:
            return self
        try:
            import termios
            import tty

            self._fd = sys.stdin.fileno()
            self._old = termios.tcgetattr(self._fd)
            tty.setraw(self._fd)
        except Exception:
            self._old = None
        return self

    def __exit__(self, exc_type, exc, tb):
        if IS_WINDOWS or not self._old or self._fd is None:
            return False
        try:
            import termios

            termios.tcsetattr(self._fd, termios.TCSADRAIN, self._old)
        except Exception:
            pass
        return False


def _read_char() -> str:
    if IS_WINDOWS:
        import msvcrt

        return msvcrt.getwch()
    fd = sys.stdin.fileno()
    data = os.read(fd, 1)
    if not data:
        return ""
    first = data[0]
    if first < 0x80:
        return chr(first)
    length = 2 if first < 0xE0 else 3 if first < 0xF0 else 4
    for _ in range(length - 1):
        data += os.read(fd, 1)
    return data.decode("utf-8", errors="replace")


def _input_pending() -> bool:
    if IS_WINDOWS:
        try:
            import msvcrt

            return bool(msvcrt.kbhit())
        except Exception:
            return False
    try:
        import select

        ready, _, _ = select.select([sys.stdin.fileno()], [], [], 0)
        return bool(ready)
    except Exception:
        return False


def _read_escape_tail() -> str:
    """Read the remainder of an escape sequence without hanging on a lone Esc."""
    if IS_WINDOWS:
        import msvcrt
        import time

        tail = ""
        # Terminal escape sequences arrive as a burst; 30 ms is enough to tell
        # a sequence from a lone Esc key without a noticeable delay.
        deadline = time.monotonic() + 0.03
        while time.monotonic() < deadline and len(tail) < 32:
            if msvcrt.kbhit():
                tail += msvcrt.getwch()
            else:
                time.sleep(0.001)
        return tail
    import select

    fd = sys.stdin.fileno()
    tail = ""
    for _ in range(32):
        ready, _, _ = select.select([fd], [], [], 0.02)
        if not ready:
            break
        tail += os.read(fd, 1).decode("utf-8", errors="replace")
        if tail and (tail[-1].isalpha() or tail[-1] == "~"):
            break
    return tail


def _decode_escape(tail: str) -> str:
    mouse = re.match(r"^\[<(\d+);(\d+);(\d+)([Mm])$", tail)
    if mouse:
        button, x, y, action = mouse.groups()
        return f"mouse:{button}:{x}:{y}:{action}"
    cursor = re.match(r"^\[(\d+);(\d+)R$", tail)
    if cursor:
        return f"cursor:{cursor.group(1)}:{cursor.group(2)}"
    if tail.endswith("[200~"):
        return "paste_start"
    if tail.endswith("[201~"):
        return "paste_end"
    if tail.endswith("A"):
        return "up"
    if tail.endswith("B"):
        return "down"
    if tail.endswith("C"):
        return "right"
    if tail.endswith("D"):
        return "left"
    if tail.endswith(("H", "1~", "7~", "OH")):
        return "home"
    if tail.endswith(("F", "4~", "8~", "OF")):
        return "end"
    if tail.endswith("3~"):
        return "delete"
    if tail.endswith("Z"):
        return "backtab"
    return "escape"


def _read_key() -> str:
    try:
        char = _read_char()
    except KeyboardInterrupt:
        return "ctrl-c"
    if char == "":
        return "eof"
    if IS_WINDOWS and char in ("\x00", "\xe0"):
        import msvcrt

        code = msvcrt.getwch()
        return {
            "H": "up",
            "P": "down",
            "M": "right",
            "K": "left",
            "G": "home",
            "O": "end",
            "S": "delete",
        }.get(code, "")
    if char == "\x1b":
        tail = _read_escape_tail()
        if not tail:
            return "escape"
        return _decode_escape(tail)
    mapping = {
        "\r": "enter",
        "\n": "ctrl-j",
        "\x7f": "backspace",
        "\x08": "backspace",
        "\t": "tab",
        "\x01": "ctrl-a",
        "\x02": "ctrl-b",
        "\x03": "ctrl-c",
        "\x04": "ctrl-d",
        "\x05": "ctrl-e",
        "\x06": "ctrl-f",
        "\x07": "ctrl-g",
        "\x0b": "ctrl-k",
        "\x0c": "ctrl-l",
        "\x0e": "ctrl-n",
        "\x10": "ctrl-p",
        "\x15": "ctrl-u",
        "\x17": "ctrl-w",
    }
    if char in mapping:
        return mapping[char]
    if ord(char) < 32:
        return ""
    return char


def _read_paste() -> str:
    chunks: list[str] = []
    while True:
        key = _read_key()
        if key in ("paste_end", "eof"):
            break
        if key == "enter":
            chunks.append("\n")
        elif len(key) == 1:
            chunks.append(key)
        if sum(len(chunk) for chunk in chunks) > PASTE_MAX:
            break
    return "".join(chunks)


def read_secret(prompt: str = "API key: ") -> str | None:
    """Read one line without echoing it. Returns None on cancel or EOF."""
    if not _is_tty():
        try:
            value = input(prompt)
        except EOFError:
            return None
        return value or None
    with RawTerminal():
        sys.stdout.write(prompt)
        sys.stdout.flush()
        chars: list[str] = []
        while True:
            key = _read_key()
            if key == "enter":
                sys.stdout.write("\r\n")
                sys.stdout.flush()
                return "".join(chars) or None
            if key in ("ctrl-c", "eof", "escape"):
                sys.stdout.write("\r\n")
                sys.stdout.flush()
                return None
            if key == "backspace":
                if chars:
                    chars.pop()
                    sys.stdout.write("\b \b")
                    sys.stdout.flush()
            elif key == "ctrl-u":
                while chars:
                    chars.pop()
                    sys.stdout.write("\b \b")
                sys.stdout.flush()
            elif key == "paste_start":
                for char in _read_paste():
                    if char.isprintable():
                        chars.append(char)
                        sys.stdout.write("*")
                sys.stdout.flush()
            elif len(key) == 1 and key.isprintable():
                chars.append(key)
                sys.stdout.write("*")
                sys.stdout.flush()


def load_history(path: Path) -> list[str]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    if isinstance(data, list):
        return [str(item) for item in data if str(item).strip()][-300:]
    return []


def save_history(path: Path, history: list[str]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(history[-300:], ensure_ascii=False, indent=0), encoding="utf-8")
    except OSError:
        pass


class LineReader:
    def __init__(
        self,
        history: list[str] | None = None,
        commands: list[str] | None = None,
        history_path: Path | None = None,
        descriptions: dict[str, str] | None = None,
        color: bool = True,
        redraw: bool = True,
    ):
        self.history = history if history is not None else (load_history(history_path) if history_path else [])
        self.history_path = history_path
        self.commands = commands or []
        self.descriptions = descriptions or {}
        self.color = color
        # False: the terminal cannot move the cursor, so read a line with the
        # terminal's own echo and never repaint the prompt.
        self.redraw = redraw
        self.buffer = LineBuffer()
        self.prompt = "> "
        self._drawn = False
        self._cursor_row = 0
        self._history_index: int | None = None
        self._draft = ""
        self._bracketed = False
        self._menu_index = 0
        self._menu_dismissed = False
        self._pending_keys: list[str] = []
        # Optional status row drawn above the prompt (e.g. the context meter)
        # and a callback invoked when it is clicked or Ctrl+G is pressed.
        self.status_provider: Callable[[], str] | None = None
        self.on_status: Callable[[], None] | None = None
        self.mouse = False

    def read(self, prompt: str = "> ") -> str | None:
        self.prompt = prompt
        self.buffer = LineBuffer()
        self._history_index = None
        self._draft = ""
        self._menu_index = 0
        self._menu_dismissed = False
        if not _is_tty() or not self.redraw:
            try:
                if not _is_tty():
                    line = input(prompt)
                else:
                    sys.stdout.write(prompt)
                    sys.stdout.flush()
                    line = sys.stdin.readline()
                    if not line:
                        return None
                    line = line.rstrip("\r\n")
                    self._remember(line)
            except EOFError:
                return None
            return line
        self._bracketed = not bool(os.environ.get("HEADS_NO_BRACKETED_PASTE"))
        self._mouse_active = bool(self.mouse and self.on_status)
        with RawTerminal():
            try:
                if self._bracketed:
                    self._write("\x1b[?2004h")
                if self._mouse_active:
                    self._write("\x1b[?1000h\x1b[?1006h")
                self._redraw()
                while True:
                    key = self._pending_keys.pop(0) if self._pending_keys else _read_key()
                    if key in ("ctrl-c",):
                        self._clear_block()
                        self._write("^C\r\n")
                        raise KeyboardInterrupt
                    if key in ("eof",) or (key == "ctrl-d" and not self.buffer.text):
                        self._clear_block()
                        self._write("\r\n")
                        return None
                    if key == "ctrl-g":
                        self._open_status()
                        self._redraw()
                        continue
                    if key.startswith("mouse:"):
                        if self._handle_mouse(key):
                            self._redraw()
                        continue
                    if key == "enter":
                        # On Windows without bracketed paste, a multiline paste
                        # arrives as Enter plus buffered text. Treat that Enter
                        # as a newline rather than submitting.
                        if not self._bracketed and _input_pending():
                            self.buffer.insert("\n")
                            self._redraw()
                            continue
                        menu = self._menu_candidates()
                        if menu:
                            # Enter on the palette runs the highlighted command,
                            # matching the behavior of a command menu in an IDE.
                            chosen = menu[self._menu_index_clamped(menu)]
                            self._clear_block()
                            self._write("\r\n")
                            self._remember(chosen)
                            return chosen
                        text = self.buffer.text
                        self._clear_block()
                        self._write("\r\n")
                        self._remember(text)
                        return text
                    self._handle(key)
                    self._redraw()
            finally:
                if self._mouse_active:
                    self._write("\x1b[?1006l\x1b[?1000l")
                if self._bracketed:
                    self._write("\x1b[?2004l")

    def _remember(self, text: str) -> None:
        if not text.strip():
            return
        if not self.history or self.history[-1] != text:
            self.history.append(text)
            self.history = self.history[-300:]
        self._history_index = None
        if self.history_path:
            save_history(self.history_path, self.history)

    def _handle(self, key: str) -> None:
        before = self.buffer.text
        if key == "backspace":
            self.buffer.backspace()
        elif key == "delete":
            self.buffer.delete()
        elif key == "left":
            self.buffer.left()
        elif key == "right":
            self.buffer.right()
        elif key == "ctrl-b":
            self.buffer.left()
        elif key == "ctrl-f":
            self.buffer.right()
        elif key == "home" or key == "ctrl-a":
            self.buffer.home()
        elif key == "end" or key == "ctrl-e":
            self.buffer.end()
        elif key == "ctrl-u":
            self.buffer.kill_before()
        elif key == "ctrl-k":
            self.buffer.kill_after()
        elif key == "ctrl-w":
            self.buffer.kill_word()
        elif key == "ctrl-j":
            self.buffer.insert("\n")
        elif key == "ctrl-d":
            self.buffer.delete()
        elif key in ("ctrl-n", "down"):
            menu = self._menu_candidates()
            if menu:
                self._menu_index = (self._menu_index_clamped(menu) + 1) % len(menu)
            else:
                self._history_move(1)
        elif key in ("ctrl-p", "up"):
            menu = self._menu_candidates()
            if menu:
                self._menu_index = (self._menu_index_clamped(menu) - 1) % len(menu)
            else:
                self._history_move(-1)
        elif key == "tab":
            menu = self._menu_candidates()
            if menu:
                self._accept_menu(menu)
            else:
                self._complete()
        elif key == "paste_start":
            pasted = _read_paste()
            if pasted:
                self.buffer.insert(pasted)
        elif key == "escape":
            # Dismiss the palette without clearing what has been typed.
            if self._menu_candidates():
                self._menu_dismissed = True
            return
        elif key == "paste_end" or key == "backtab":
            return
        elif key == "ctrl-l":
            self._write("\x1b[2J\x1b[H")
            self._drawn = False
            self.buffer.cursor = self.buffer.cursor
        elif len(key) == 1:
            self.buffer.insert(key)
            self._history_index = None
        else:
            return
        if self.buffer.text != before:
            # A new prefix invalidates the previous highlight.
            self._menu_index = 0
            self._menu_dismissed = False
        if key not in ("up", "down", "ctrl-p", "ctrl-n"):
            if key not in ("tab",):
                self._history_index = None

    # ---- command palette ------------------------------------------------------

    def _menu_candidates(self) -> list[str]:
        """Commands matching the current line, shown while typing a slash command."""
        text = self.buffer.text
        if self._menu_dismissed or not self.commands:
            return []
        if not text.startswith("/") or " " in text or "\n" in text:
            return []
        needle = text.lower()
        return [command for command in self.commands if command.lower().startswith(needle)]

    def _menu_index_clamped(self, items: list[str]) -> int:
        if not items:
            return 0
        self._menu_index = max(0, min(self._menu_index, len(items) - 1))
        return self._menu_index

    def _accept_menu(self, items: list[str]) -> None:
        name = items[self._menu_index_clamped(items)]
        self.buffer.text = name + " "
        self.buffer.cursor = len(self.buffer.text)
        self._menu_index = 0

    def _render_menu(self, items: list[str], width: int, used_rows: int) -> list[str]:
        if not items:
            return []
        index = self._menu_index_clamped(items)
        try:
            height = shutil.get_terminal_size().lines
        except OSError:
            height = 24
        # Keep the palette above the terminal edge; scrolling would invalidate
        # the cursor arithmetic that clears the previous frame.
        limit = max(1, min(8, height - used_rows - 2))
        start = 0
        if index >= limit:
            start = index - limit + 1
        visible = items[start : start + limit]
        name_width = max(len(name) for name in items)
        rows: list[str] = []
        for offset, name in enumerate(visible):
            description = self.descriptions.get(name, "")
            label = f"  {name.ljust(name_width)}  {description}"[: max(1, width - 1)]
            if start + offset == index:
                if self.color:
                    rows.append("\x1b[7m" + label.ljust(width - 1) + "\x1b[0m")
                else:
                    rows.append("> " + label[2:])
            else:
                rows.append(("\x1b[2m" + label + "\x1b[0m") if self.color else label)
        remaining = len(items) - len(visible)
        if remaining > 0:
            hint = f"  ... {remaining} more"
            rows.append(("\x1b[2m" + hint + "\x1b[0m") if self.color else hint)
        return rows

    def _history_move(self, direction: int) -> None:
        if not self.history:
            return
        if self._history_index is None:
            if direction > 0:
                return
            self._draft = self.buffer.text
            self._history_index = len(self.history)
        next_index = self._history_index + direction
        if next_index >= len(self.history):
            self._history_index = None
            self.buffer.text = self._draft
            self.buffer.cursor = len(self.buffer.text)
            return
        next_index = max(0, next_index)
        self._history_index = next_index
        self.buffer.text = self.history[next_index]
        self.buffer.cursor = len(self.buffer.text)

    def _complete(self) -> None:
        text = self.buffer.text
        if not text.startswith("/") or "\n" in text:
            return
        matches = [command for command in self.commands if command.startswith(text)]
        if not matches:
            return
        common = os.path.commonprefix(matches)
        if common and common != text:
            self.buffer.text = common
            self.buffer.cursor = len(common)
        if len(matches) == 1 and not self.buffer.text.endswith(" "):
            self.buffer.text += " "
            self.buffer.cursor = len(self.buffer.text)
        self._history_index = None

    def _status_row(self, text: str, width: int) -> str:
        text = text.replace("\r", " ").replace("\n", " ")
        if display_width(text) > width:
            text = text[: max(1, width - 1)] + "..."
        pad = " " * max(0, width - display_width(text))
        styled = ("\x1b[2m" + text + "\x1b[0m") if self.color else text
        return pad + styled

    def _open_status(self) -> None:
        if not self.on_status:
            return
        self._clear_block()
        try:
            self.on_status()
        except Exception:
            pass

    def _handle_mouse(self, key: str) -> bool:
        parts = key.split(":")
        if len(parts) != 5:
            return False
        _, button, _x, y, action = parts
        if action != "M" or button != "0":
            return False
        position = self._query_cursor()
        if not position:
            return False
        row, _col = position
        try:
            clicked = int(y)
        except ValueError:
            return False
        # The status row is the first row of the prompt block. The cursor
        # sits on _cursor_row within that block, so subtracting it gives the
        # absolute row where the block starts.
        if clicked != row - self._cursor_row:
            return False
        self._open_status()
        return True

    def _query_cursor(self) -> tuple[int, int] | None:
        """Ask the terminal where the cursor is (DSR). Returns 1-based row/col."""
        self._write("\x1b[6n")
        deadline = time.monotonic() + 0.15
        while time.monotonic() < deadline:
            if not _input_pending():
                time.sleep(0.002)
                continue
            key = _read_key()
            if key.startswith("cursor:"):
                parts = key.split(":")
                if len(parts) == 3:
                    try:
                        return int(parts[1]), int(parts[2])
                    except ValueError:
                        return None
                return None
            if key in ("", "escape"):
                continue
            # A real keystroke or another mouse event arrived before the
            # reply; keep it for the loop and keep waiting for the position.
            self._pending_keys.append(key)
            continue
        return None

    def _redraw(self) -> None:
        width = max(20, terminal_width() - 1)
        rows, target_row, target_col = layout(self.prompt, self.buffer.text, self.buffer.cursor, width)
        status = ""
        if self.status_provider:
            try:
                status = self.status_provider() or ""
            except Exception:
                status = ""
        if status:
            rows = [self._status_row(status, width)] + rows
            target_row += 1
        menu = self._render_menu(self._menu_candidates(), width, len(rows))
        chunks: list[str] = []
        if self._drawn:
            chunks.append("\r")
            if self._cursor_row:
                chunks.append(f"\x1b[{self._cursor_row}A")
            chunks.append("\x1b[J")
        chunks.append("\r\n".join(rows))
        for line in menu:
            chunks.append("\r\n")
            chunks.append(line)
        up = len(rows) - 1 - target_row + len(menu)
        if up > 0:
            chunks.append(f"\x1b[{up}A")
        chunks.append("\r")
        if target_col > 0:
            chunks.append(f"\x1b[{target_col}C")
        self._write("".join(chunks))
        self._cursor_row = target_row
        self._drawn = True

    def _clear_block(self) -> None:
        if not self._drawn:
            return
        chunks = ["\r"]
        if self._cursor_row:
            chunks.append(f"\x1b[{self._cursor_row}A")
        chunks.append("\x1b[J")
        self._write("".join(chunks))
        self._drawn = False

    @staticmethod
    def _write(text: str) -> None:
        try:
            sys.stdout.write(text)
            sys.stdout.flush()
        except (OSError, ValueError):
            pass
