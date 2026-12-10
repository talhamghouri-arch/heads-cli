"""Custom slash command discovery and expansion."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from heads.commands import discover_commands, expand_command


class CommandTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.cwd = self.root / "repo"
        self.home = self.root / "home"
        (self.cwd / ".heads" / "commands").mkdir(parents=True)
        (self.home / "commands").mkdir(parents=True)

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, folder: Path, name: str, text: str) -> Path:
        path = folder / f"{name}.md"
        path.write_text(text, encoding="utf-8")
        return path

    def test_discovers_frontmatter_and_body(self):
        self.write(
            self.cwd / ".heads" / "commands",
            "review",
            "---\ndescription: Review the diff\n---\nReview this change:\n$ARGUMENTS",
        )
        commands = discover_commands(self.cwd, self.home)
        self.assertIn("review", commands)
        self.assertEqual(commands["review"].description, "Review the diff")
        self.assertEqual(expand_command(commands["review"], "src/app.py"), "Review this change:\nsrc/app.py")

    def test_appends_arguments_without_placeholder(self):
        self.write(self.home / "commands", "explain", "Explain the selected code.")
        commands = discover_commands(self.cwd, self.home)
        self.assertEqual(expand_command(commands["explain"], "app.py"), "Explain the selected code.\n\napp.py")

    def test_project_overrides_user(self):
        self.write(self.home / "commands", "test", "user version")
        self.write(self.cwd / ".heads" / "commands", "test", "project version")
        commands = discover_commands(self.cwd, self.home)
        self.assertEqual(commands["test"].template, "project version")

    def test_invalid_names_and_empty_files_ignored(self):
        self.write(self.cwd / ".heads" / "commands", "bad name", "nope")
        self.write(self.cwd / ".heads" / "commands", "empty", "   ")
        commands = discover_commands(self.cwd, self.home)
        self.assertEqual(commands, {})


if __name__ == "__main__":
    unittest.main()
