"""Line editor layout/buffer and renderer tests."""

from __future__ import annotations

import contextlib
import io
import os
import unittest
from unittest import mock

from heads.ui import lineedit
from heads.ui.lineedit import LineBuffer, LineReader, layout, read_secret
from heads.ui.logo import MARK_LINES, MARK_WIDTH, terminal_mark
from heads.ui.render import (
    StreamRenderer,
    Theme,
    inline_markdown,
    print_diff,
    redraw_supported,
    sanitize,
)
from heads.ui.summary import tool_line


class RedrawSupportTests(unittest.TestCase):
    def test_desktop_panel_uses_plain_mode(self):
        with mock.patch.dict(os.environ, {"FREEBUFF_APP_VERSION": "0.0.211"}, clear=True):
            self.assertFalse(redraw_supported({}))

    def test_override_and_dumb_terminal(self):
        stream = mock.Mock()
        stream.isatty.return_value = True
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertTrue(redraw_supported({"redraw": True}, stream))
            self.assertFalse(redraw_supported({"redraw": False}, stream))
        with mock.patch.dict(os.environ, {"HEADS_NO_ANIMATION": "1"}, clear=True):
            self.assertFalse(redraw_supported({"redraw": True}, stream))
        with mock.patch.dict(os.environ, {"TERM": "dumb"}, clear=True):
            self.assertFalse(redraw_supported({}, stream))

    def test_plain_renderer_prints_each_line_once(self):
        out = io.StringIO()
        renderer = StreamRenderer(Theme(False), stream=out)
        renderer.animate = False
        for chunk in ("hel", "lo wor", "ld", "\n", "second", "\n"):
            renderer.feed(chunk)
        renderer.finish()
        self.assertEqual(out.getvalue(), "hello world\nsecond\n")


class BufferTests(unittest.TestCase):
    def test_editing(self):
        buf = LineBuffer()
        buf.insert("hello world")
        self.assertEqual(buf.cursor, 11)
        buf.left()
        buf.left()
        buf.backspace()
        self.assertEqual(buf.text, "hello wold")
        buf.home()
        buf.delete()
        self.assertEqual(buf.text, "ello wold")
        buf.end()
        buf.kill_word()
        self.assertEqual(buf.text, "ello ")
        buf.insert("there")
        buf.word_left()
        buf.kill_before()
        self.assertEqual(buf.text, "there")
        self.assertEqual(buf.cursor, 0)

    def test_insert_tab(self):
        buf = LineBuffer()
        buf.insert("\t")
        self.assertEqual(buf.text, "    ")


class LayoutTests(unittest.TestCase):
    def test_single_line_cursor(self):
        rows, row, col = layout("> ", "abc", 1, 40)
        self.assertEqual(rows, ["> abc"])
        self.assertEqual((row, col), (0, 3))

    def test_wrap(self):
        rows, row, col = layout("> ", "abcdef", 6, 7)
        self.assertEqual(rows, ["> abcde", "  f"])
        self.assertEqual((row, col), (1, 3))

    def test_multiline(self):
        rows, row, col = layout("> ", "ab\ncd", 5, 40)
        self.assertEqual(rows, ["> ab", "  cd"])
        self.assertEqual((row, col), (1, 4))

    def test_trailing_newline(self):
        rows, row, col = layout("> ", "ab\n", 3, 40)
        self.assertEqual(rows, ["> ab", "  "])
        self.assertEqual((row, col), (1, 2))

    def test_wide_characters(self):
        rows, row, col = layout("> ", "界", 1, 40)
        self.assertEqual(rows, ["> 界"])
        self.assertEqual((row, col), (0, 4))


class RenderTests(unittest.TestCase):
    def test_sanitize(self):
        self.assertEqual(sanitize("a\x1b[31mb\x07c"), "a[31mbc")

    def test_sanitize_removes_overwrite_c1_bidi_and_coerces(self):
        self.assertEqual(sanitize("safe\rEVIL\x9b31m"), "safeEVIL31m")
        self.assertEqual(sanitize("a\u202eb\u2066c"), "abc")
        self.assertEqual(sanitize(1234), "1234")

    def test_tool_line_strips_tool_name_injection(self):
        line = tool_line("bad\x1b[31mname\x07", {})
        self.assertNotIn("\x1b", line)
        self.assertNotIn("\x07", line)
        self.assertTrue(line.startswith("bad[31mname"))

    def test_inline_markdown_plain(self):
        theme = Theme(False)
        self.assertEqual(inline_markdown("**bold** and `code`", theme), "bold and code")

    def test_inline_markdown_color(self):
        theme = Theme(True)
        rendered = inline_markdown("**bold** and `code`", theme)
        self.assertIn("\x1b[1m", rendered)
        self.assertIn("\x1b[36m", rendered)

    def test_stream_renderer_code_fence(self):
        stream = io.StringIO()
        renderer = StreamRenderer(Theme(False), stream)
        renderer.feed("Hello\n```python\nprint(1)\n```\nBye")
        renderer.finish()
        text = stream.getvalue()
        self.assertIn("Hello", text)
        self.assertIn("print(1)", text)
        self.assertIn("Bye", text)
        self.assertNotIn("```", text)

    def test_stream_renderer_holds_partial(self):
        stream = io.StringIO()
        renderer = StreamRenderer(Theme(False), stream)
        renderer.feed("partial")
        self.assertEqual(stream.getvalue(), "")
        renderer.finish()
        self.assertIn("partial", stream.getvalue())

    def test_stream_renderer_live_partial_line(self):
        stream = io.StringIO()
        renderer = StreamRenderer(Theme(False), stream, marker="* ", animate=True)
        renderer.feed("Hel")
        self.assertIn("Hel", stream.getvalue())
        renderer._last_live = 0
        renderer.feed("lo")
        self.assertGreaterEqual(stream.getvalue().count("\x1b[2K"), 2)
        renderer.feed("\n")
        text = stream.getvalue()
        self.assertIn("* Hello\n", text)
        renderer.finish()

    def test_stream_renderer_marker_is_not_repeated_on_continuations(self):
        stream = io.StringIO()
        renderer = StreamRenderer(Theme(False), stream, marker="* ", animate=True)
        renderer.feed("Hello\nWorld\n")
        renderer.finish()
        text = stream.getvalue()
        self.assertIn("* Hello\n  World\n", text)

    def test_stream_renderer_live_code_gutter(self):
        stream = io.StringIO()
        renderer = StreamRenderer(Theme(False), stream, marker="* ", animate=True)
        renderer.feed("```python\nprint(1)")
        self.assertIn("print(1)", stream.getvalue())
        renderer.finish()
        self.assertIn("│ print(1)", stream.getvalue())

    def test_decode_mouse_and_cursor_sequences(self):
        self.assertEqual(lineedit._decode_escape("[<0;12;5M"), "mouse:0:12:5:M")
        self.assertEqual(lineedit._decode_escape("[<0;12;5m"), "mouse:0:12:5:m")
        self.assertEqual(lineedit._decode_escape("[7;20R"), "cursor:7:20")

    def test_status_row_is_right_aligned(self):
        reader = LineReader(color=False)
        row = reader._status_row("ctx 1.2K/128K", 40)
        self.assertTrue(row.endswith("ctx 1.2K/128K"))
        self.assertEqual(len(row), 40)

    def test_ctrl_g_opens_status(self):
        reader = LineReader(color=False)
        opened: list[bool] = []
        reader.on_status = lambda: opened.append(True)
        reader._open_status()
        self.assertEqual(opened, [True])

    def test_diff(self):
        stream = io.StringIO()
        print_diff("--- a/x\n+++ b/x\n@@ -1 +1 @@\n-a\n+b", Theme(True), stream)
        text = stream.getvalue()
        self.assertIn("\x1b[32m", text)
        self.assertIn("\x1b[31m", text)

    def test_diff_strips_terminal_escape_injection(self):
        stream = io.StringIO()
        print_diff("+++ b/x\n+\x1b]0;owned\x07\n+\x1b[2J", Theme(False), stream)
        text = stream.getvalue()
        self.assertNotIn("\x1b", text)
        self.assertNotIn("\x07", text)

    def test_tool_line_strips_terminal_escape_injection(self):
        line = tool_line("shell", {"command": "echo \x1b[31mred\x07"})
        self.assertNotIn("\x1b", line)
        self.assertNotIn("\x07", line)


class PaletteTests(unittest.TestCase):
    COMMANDS = ["/help", "/model", "/models", "/provider", "/exit"]

    def make_reader(self, text: str = "", color: bool = False) -> LineReader:
        reader = LineReader(
            commands=self.COMMANDS,
            descriptions={"/model": "show or change the model"},
            color=color,
        )
        reader.buffer.text = text
        reader.buffer.cursor = len(text)
        return reader

    def test_slash_lists_every_command(self):
        reader = self.make_reader("/")
        self.assertEqual(reader._menu_candidates(), self.COMMANDS)

    def test_prefix_filters_commands(self):
        reader = self.make_reader("/mo")
        self.assertEqual(reader._menu_candidates(), ["/model", "/models"])

    def test_matching_is_case_insensitive(self):
        reader = self.make_reader("/MO")
        self.assertEqual(reader._menu_candidates(), ["/model", "/models"])

    def test_arguments_close_the_palette(self):
        reader = self.make_reader("/model gpt")
        self.assertEqual(reader._menu_candidates(), [])

    def test_arrow_keys_move_the_highlight(self):
        reader = self.make_reader("/mo")
        reader._handle("down")
        self.assertEqual(reader._menu_index, 1)
        reader._handle("up")
        self.assertEqual(reader._menu_index, 0)

    def test_tab_completes_the_highlighted_command(self):
        reader = self.make_reader("/mo")
        reader._handle("down")
        reader._handle("tab")
        self.assertEqual(reader.buffer.text, "/models ")

    def test_escape_dismisses_without_clearing(self):
        reader = self.make_reader("/mo")
        reader._handle("escape")
        self.assertEqual(reader.buffer.text, "/mo")
        self.assertEqual(reader._menu_candidates(), [])
        reader._handle("d")
        self.assertEqual(reader._menu_candidates(), ["/model", "/models"])

    def test_menu_renders_description_and_marks_selection(self):
        reader = self.make_reader("/m")
        rows = reader._render_menu(reader._menu_candidates(), 60, 1)
        self.assertTrue(any("show or change the model" in row for row in rows))
        self.assertTrue(rows[0].startswith("> "))

    def test_menu_highlight_is_inverse_when_color(self):
        reader = self.make_reader("/m", color=True)
        rows = reader._render_menu(reader._menu_candidates(), 60, 1)
        self.assertTrue(rows[0].startswith("\x1b[7m"))
        self.assertLessEqual(len(rows[0]), len("\x1b[7m") + 60 + len("\x1b[0m"))


class SecretInputTests(unittest.TestCase):
    def drive(self, keys: list[str]) -> tuple[str | None, str]:
        remaining = iter(keys)
        with mock.patch.object(lineedit, "_is_tty", lambda: True), mock.patch.object(
            lineedit, "_read_key", lambda: next(remaining)
        ):
            buffer = io.StringIO()
            with contextlib.redirect_stdout(buffer):
                value = read_secret("key: ")
        return value, buffer.getvalue()

    def test_secret_is_masked_and_returned(self):
        value, output = self.drive(["s", "k", "-", "x", "enter"])
        self.assertEqual(value, "sk-x")
        self.assertIn("****", output)
        self.assertNotIn("sk-x", output)

    def test_backspace_edits_the_secret(self):
        value, _ = self.drive(["a", "b", "backspace", "c", "enter"])
        self.assertEqual(value, "ac")

    def test_cancel_returns_none(self):
        value, _ = self.drive(["a", "ctrl-c"])
        self.assertIsNone(value)

    def test_empty_input_returns_none(self):
        value, _ = self.drive(["enter"])
        self.assertIsNone(value)


class LogoTests(unittest.TestCase):
    def test_mark_is_uniform_and_uses_blocks(self):
        lines = terminal_mark("utf-8")
        self.assertEqual(len(lines), len(MARK_LINES))
        self.assertTrue(all(len(line) == MARK_WIDTH for line in lines))
        self.assertTrue(any("█" in line for line in lines))

    def test_mark_is_empty_when_encoding_cannot_draw_blocks(self):
        self.assertEqual(terminal_mark("ascii"), [])


if __name__ == "__main__":
    unittest.main()
