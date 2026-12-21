"""Interactive selection menu and approval flow."""

from __future__ import annotations

import contextlib
import io
import unittest
from unittest import mock

from heads.ui.render import Theme
from heads.ui.terminal import choose_option


def drive(options, keys, **kwargs) -> tuple[int, str]:
    remaining = iter(keys)
    buffer = io.StringIO()
    with mock.patch("heads.ui.terminal.read_key", lambda: next(remaining)):
        choice = choose_option(options, Theme(False), stream=buffer, **kwargs)
    return choice, buffer.getvalue()


class ChooseOptionTests(unittest.TestCase):
    OPTIONS = ["Allow once", "Always allow shell", "Deny"]

    def test_enter_picks_the_default(self):
        choice, output = drive(self.OPTIONS, ["enter"])
        self.assertEqual(choice, 0)
        self.assertIn("Allow once", output)
        self.assertIn("Deny", output)

    def test_down_and_up_move_the_selection(self):
        choice, _ = drive(self.OPTIONS, ["down", "down", "up", "enter"])
        self.assertEqual(choice, 1)

    def test_selection_wraps_at_both_ends(self):
        self.assertEqual(drive(self.OPTIONS, ["up", "enter"])[0], 2)
        self.assertEqual(drive(self.OPTIONS, ["down", "down", "down", "enter"])[0], 0)

    def test_shortcuts_select_directly(self):
        self.assertEqual(drive(self.OPTIONS, ["y"], shortcuts={"y": 0, "a": 1, "n": 2})[0], 0)
        self.assertEqual(drive(self.OPTIONS, ["a"], shortcuts={"y": 0, "a": 1, "n": 2})[0], 1)
        self.assertEqual(drive(self.OPTIONS, ["n"], shortcuts={"y": 0, "a": 1, "n": 2})[0], 2)

    def test_escape_denies(self):
        choice, _ = drive(self.OPTIONS, ["escape"])
        self.assertEqual(choice, len(self.OPTIONS) - 1)

    def test_redraw_clears_previous_rows(self):
        _, output = drive(self.OPTIONS, ["down", "enter"])
        self.assertGreaterEqual(output.count("\x1b[2K"), len(self.OPTIONS) * 2)
        self.assertIn("\x1b[3A", output)

    def test_unknown_keys_do_not_choose(self):
        choice, output = drive(self.OPTIONS, ["z", "enter"])
        self.assertEqual(choice, 0)
        self.assertIn("\a", output)


class ApprovalTests(unittest.TestCase):
    def build_ui(self):
        from heads.ui.terminal import TerminalUI

        config = mock.Mock()
        config.ui = {"color": False, "spinner": False}
        with mock.patch("heads.ui.terminal.color_enabled", return_value=False):
            return TerminalUI(config)

    def test_approval_renders_a_menu_and_returns_the_choice(self):
        ui = self.build_ui()
        buffer = io.StringIO()
        with mock.patch("heads.ui.terminal._interactive", return_value=True), mock.patch(
            "heads.ui.terminal.choose_option", return_value=1
        ), contextlib.redirect_stdout(buffer):
            answer = ui.request_approval(
                "shell", {"command": "git status"}, "Run shell command", "$ git status", "needs approval"
            )
        text = buffer.getvalue()
        self.assertEqual(answer, "always")
        self.assertIn("Run shell command", text)
        self.assertIn("(shell)", text)
        self.assertIn("$ git status", text)
        self.assertIn("up/down choose", text)
        self.assertNotIn("[y]es", text)
        self.assertIn("allowed shell for this session", text)

    def test_approval_denies_when_input_is_not_a_tty(self):
        ui = self.build_ui()
        buffer = io.StringIO()
        with mock.patch("heads.ui.terminal._interactive", return_value=False), contextlib.redirect_stdout(buffer):
            answer = ui.request_approval("shell", {"command": "rm -rf x"}, "Run shell command", "", "needs approval")
        self.assertEqual(answer, "no")
        self.assertIn("not interactive", buffer.getvalue())


class ChoiceTests(unittest.TestCase):
    def build_ui(self):
        from heads.ui.terminal import TerminalUI

        config = mock.Mock()
        config.ui = {"color": False, "spinner": False}
        with mock.patch("heads.ui.terminal.color_enabled", return_value=False):
            return TerminalUI(config)

    def test_request_choice_returns_menu_index(self):
        ui = self.build_ui()
        buffer = io.StringIO()
        with mock.patch("heads.ui.terminal._interactive", return_value=True), mock.patch(
            "heads.ui.terminal.choose_option", return_value=1
        ), contextlib.redirect_stdout(buffer):
            answer = ui.request_choice("Pick a key", ["A", "B", "Cancel"])
        self.assertEqual(answer, 1)
        self.assertIn("Pick a key", buffer.getvalue())

    def test_request_choice_is_none_without_a_tty(self):
        ui = self.build_ui()
        with mock.patch("heads.ui.terminal._interactive", return_value=False):
            self.assertIsNone(ui.request_choice("Pick a key", ["A", "Cancel"]))


if __name__ == "__main__":
    unittest.main()
