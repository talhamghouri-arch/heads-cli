"""Custom slash command discovery and expansion."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from heads.commands import discover_commands, expand_command
from heads.config import Config
from heads.session import Session
from heads.slash import SlashCommands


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


class _FakeSlashApp(SlashCommands):
    def __init__(self, config):
        self.config = config
        self.lines: list[str] = []
        self.notices: list[tuple[str, str]] = []
        self.ui = SimpleNamespace(
            write_line=self.lines.append,
            print_dim=self.lines.append,
            show_markdown=self.lines.append,
            notice=lambda text, level="info": self.notices.append((text, level)),
        )


class _RewindSlashApp(SlashCommands):
    def __init__(self, config, session):
        self.config = config
        self.session = session
        self.lines: list[str] = []
        self.notices: list[tuple[str, str]] = []
        self._pending_images = []
        self._context_tokens = 1
        self.ui = SimpleNamespace(
            write_line=self.lines.append,
            print_dim=self.lines.append,
            show_markdown=self.lines.append,
            notice=lambda text, level="info": self.notices.append((text, level)),
        )

    def _estimate_context(self):
        return 0


class BuiltinSlashTests(unittest.TestCase):
    def test_rewind_restores_last_turn_and_clears_pending_images(self):
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp) / "repo"
            home = Path(tmp) / "home"
            cwd.mkdir()
            home.mkdir()
            with patch.dict(os.environ, {"HEADS_HOME": str(home)}):
                config = Config.load(cwd)
                session = Session.create(cwd, "fake", "model")
                target = cwd / "note.txt"
                session.begin_turn()
                session.append({"role": "user", "content": "make note"})
                checkpoint = session.begin_checkpoint(target, "write")
                target.write_text("hello", encoding="utf-8")
                session.finish_checkpoint(checkpoint, target)
                session.append({"role": "assistant", "content": "made"})
                app = _RewindSlashApp(config, session)
                app._pending_images = [{"name": "shot.png"}]

                app._slash("/rewind")
                self.assertEqual(app._pending_images, [])
                self.assertEqual(session.messages, [])
                self.assertFalse(target.exists())
                self.assertTrue(any("Rewound 1 turn" in text for text, _ in app.notices))

                app._slash("/rewind nope")
                self.assertTrue(any("usage: /rewind" in text for text, _ in app.notices))

    def test_memory_lists_and_shows_project_instructions(self):
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp) / "repo"
            home = Path(tmp) / "home"
            cwd.mkdir()
            home.mkdir()
            (cwd / "HEADS.md").write_text("Use pytest for checks.\n", encoding="utf-8")
            with patch.dict(os.environ, {"HEADS_HOME": str(home)}):
                config = Config.load(cwd)
                app = _FakeSlashApp(config)
                app._slash("/memory")
                self.assertTrue(any("HEADS.md" in line for line in app.lines))
                self.assertEqual(app.notices, [])
                app.lines.clear()
                app._slash("/memory show")
                self.assertTrue(any("Use pytest for checks." in line for line in app.lines))


if __name__ == "__main__":
    unittest.main()
