"""`/review` turns the current diff into a model review request."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from heads.slash import SlashCommands


class _ReviewApp(SlashCommands):
    def __init__(self, cwd: Path):
        self.config = SimpleNamespace(cwd=cwd, shell={"env_deny": []})
        self.lines: list[str] = []
        self.notices: list[tuple[str, str]] = []
        self.turns: list[str] = []
        self.ui = SimpleNamespace(
            write_line=self.lines.append,
            print_dim=self.lines.append,
            show_markdown=self.lines.append,
            notice=lambda text, level="info": self.notices.append((text, level)),
        )

    def _turn(self, text: str) -> None:
        self.turns.append(text)


def _completed(stdout: str, returncode: int = 0):
    return SimpleNamespace(returncode=returncode, stdout=stdout, stderr="")


class ReviewCommandTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cwd = Path(self.tmp.name) / "repo"
        self.cwd.mkdir()

    def test_review_sends_the_diff_to_the_model(self):
        app = _ReviewApp(self.cwd)
        diff = "diff --git a/app.py b/app.py\n+print('hi')\n"
        with mock.patch("heads.slash.subprocess.run", return_value=_completed(diff)) as run:
            app._slash("/review")
        self.assertEqual(len(app.turns), 1)
        prompt = app.turns[0]
        self.assertIn("```diff", prompt)
        self.assertIn("print('hi')", prompt)
        self.assertIn("missing tests", prompt)
        argv = run.call_args[0][0]
        self.assertEqual(argv[:4], ["git", "--no-pager", "diff", "--no-color"])

    def test_review_accepts_a_git_ref(self):
        app = _ReviewApp(self.cwd)
        with mock.patch("heads.slash.subprocess.run", return_value=_completed("diff")) as run:
            app._slash("/review main")
        self.assertEqual(run.call_args[0][0][-1], "main")
        self.assertIn("Extra focus: main", app.turns[0])

    def test_review_without_changes_warns(self):
        app = _ReviewApp(self.cwd)
        with mock.patch("heads.slash.subprocess.run", return_value=_completed("")):
            app._slash("/review")
        self.assertEqual(app.turns, [])
        self.assertTrue(any("No changes to review" in text for text, _ in app.notices))

    def test_review_rejects_a_bad_ref(self):
        app = _ReviewApp(self.cwd)
        app._slash("/review main; rm -rf /")
        self.assertEqual(app.turns, [])
        self.assertTrue(any("usage: /review" in text for text, _ in app.notices))

    def test_review_reports_missing_git(self):
        app = _ReviewApp(self.cwd)
        with mock.patch("heads.slash.subprocess.run", side_effect=OSError("no git")):
            app._slash("/review")
        self.assertEqual(app.turns, [])
        self.assertTrue(any("git is not available" in text for text, _ in app.notices))


class ReviewPrecedenceTests(unittest.TestCase):
    def test_builtin_review_wins_over_a_custom_command(self):
        from heads.slash import RESERVED_COMMANDS

        self.assertIn("review", RESERVED_COMMANDS)


if __name__ == "__main__":
    unittest.main()
