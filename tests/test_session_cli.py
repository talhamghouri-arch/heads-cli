"""Session CLI commands and /fork tests."""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from heads.cli import main
from heads.config import Config
from heads.session import Session, SessionError
from heads.slash import SlashCommands


class SessionCliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.cwd = self.root / "repo"
        self.home = self.root / "home"
        self.cwd.mkdir()
        self.home.mkdir()
        self.env = patch.dict(os.environ, {"HEADS_HOME": str(self.home)}, clear=True)
        self.env.start()
        self.first = Session.create(self.cwd, "fake", "model-a")
        self.first.append({"role": "user", "content": "first question"})
        self.first.append({"role": "assistant", "content": "first answer"})
        self.first.data["title"] = "first"
        self.first.save()
        self.second = Session.create(self.cwd, "fake", "model-b")
        self.second.append({"role": "user", "content": "second question"})
        self.second.append({"role": "assistant", "content": "second answer"})
        self.second.data["title"] = "second"
        self.second.save()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def run_cli(self, argv):
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_list_text_and_json_with_cwd_anywhere(self):
        code, out, err = self.run_cli(["sessions", "list", "--cwd", str(self.cwd)])
        self.assertEqual(code, 0, err)
        self.assertIn("first", out)
        self.assertIn("second", out)
        code, out, err = self.run_cli(["sessions", "list", f"--cwd={self.cwd}", "--json"])
        self.assertEqual(code, 0, err)
        rows = json.loads(out)
        self.assertEqual({row["id"] for row in rows}, {self.first.id, self.second.id})

    def test_show_text_and_json(self):
        code, out, err = self.run_cli(["sessions", "show", self.first.id, "--cwd", str(self.cwd)])
        self.assertEqual(code, 0, err)
        self.assertIn("fake/model-a", out)
        self.assertIn("first question", out)
        code, out, err = self.run_cli(["sessions", "show", self.first.id, "--json", "--cwd", str(self.cwd)])
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertEqual(payload["id"], self.first.id)
        self.assertEqual(len(payload["messages"]), 2)

        code, _, err = self.run_cli(["sessions", "show", "missing", "--cwd", str(self.cwd)])
        self.assertEqual(code, 2)
        self.assertIn("session not found", err)

    def test_export_to_file_and_default_path(self):
        target = self.root / "out.md"
        code, out, err = self.run_cli(
            ["sessions", "export", self.first.id, str(target), "--cwd", str(self.cwd)]
        )
        self.assertEqual(code, 0, err)
        self.assertTrue(target.exists())
        self.assertIn("first question", target.read_text(encoding="utf-8"))
        code, out, err = self.run_cli(["sessions", "export", self.first.id, "--cwd", str(self.cwd)])
        self.assertEqual(code, 0, err)
        self.assertTrue((self.cwd / ".heads" / "exports" / f"session-{self.first.id}.md").exists())

    def test_delete_requires_confirmation_or_yes(self):
        code, out, err = self.run_cli(["sessions", "delete", self.first.id, "--cwd", str(self.cwd)])
        self.assertEqual(code, 2)
        self.assertTrue(self.first.file_path.exists())
        with patch.object(sys, "stdin", SimpleNamespace(isatty=lambda: True)), patch("builtins.input", return_value="n"):
            code, out, err = self.run_cli(["sessions", "delete", self.first.id, "--cwd", str(self.cwd)])
        self.assertEqual(code, 1)
        self.assertIn("Cancelled", out)
        self.assertTrue(self.first.file_path.exists())
        with patch.object(sys, "stdin", SimpleNamespace(isatty=lambda: True)), patch("builtins.input", return_value="y"):
            code, out, err = self.run_cli(["sessions", "delete", self.first.id, "--cwd", str(self.cwd)])
        self.assertEqual(code, 0, err)
        self.assertFalse(self.first.file_path.exists())
        self.assertFalse(self.first.checkpoint_dir.exists())

        code, out, err = self.run_cli(["sessions", "delete", self.second.id, "--yes", "--cwd", str(self.cwd)])
        self.assertEqual(code, 0, err)
        self.assertFalse(self.second.file_path.exists())

    def test_bad_command_and_bad_workspace(self):
        code, out, err = self.run_cli(["sessions", "nope"])
        self.assertEqual(code, 2)
        missing = self.root / "does-not-exist"
        code, out, err = self.run_cli(["sessions", "list", "--cwd", str(missing)])
        self.assertEqual(code, 2)
        self.assertIn("not a directory", err)


class ForkTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.cwd = self.root / "repo"
        self.home = self.root / "home"
        self.cwd.mkdir()
        self.home.mkdir()
        self.env = patch.dict(os.environ, {"HEADS_HOME": str(self.home)}, clear=True)
        self.env.start()
        self.session = Session.create(self.cwd, "fake", "model")
        self.session.append({"role": "user", "content": "turn one"})
        self.session.begin_turn()
        self.session.append({"role": "assistant", "content": "answer one"})
        self.session.append({"role": "user", "content": "turn two"})
        self.session.begin_turn()
        self.session.append({"role": "assistant", "content": "answer two"})
        self.session.add_grant("write", "path:x")

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def test_fork_all_messages_resets_state(self):
        forked = self.session.fork()
        self.assertNotEqual(forked.id, self.session.id)
        self.assertEqual([m["content"] for m in forked.messages], [m["content"] for m in self.session.messages])
        self.assertEqual(forked.checkpoints, [])
        self.assertEqual(forked.turns, [])
        self.assertEqual(forked.data["grants"], [])
        self.assertEqual(forked.data["forked_from"], self.session.id)
        self.assertIn("(fork)", forked.data["title"])
        self.assertEqual(len(self.session.messages), 4)
        self.assertEqual(len(Session.list(self.cwd)), 2)

    def test_fork_at_earlier_turn_copies_prefix(self):
        forked = self.session.fork(2)
        self.assertEqual([m["content"] for m in forked.messages], ["turn one"])
        forked_one = self.session.fork(1)
        self.assertEqual([m["content"] for m in forked_one.messages], ["turn one", "answer one", "turn two"])

    def test_fork_rejects_bad_counts_and_empty_session(self):
        with self.assertRaises(SessionError):
            self.session.fork(0)
        with self.assertRaises(SessionError):
            self.session.fork(9)
        empty = Session.create(self.cwd, "fake", "model")
        with self.assertRaises(SessionError):
            empty.fork()

    def test_slash_fork_attaches_new_session(self):
        config = Config.load(self.cwd)
        attached = []
        notices = []

        original = self.session

        class App(SlashCommands):
            def __init__(self, session):
                self.config = config
                self.session = session
                self.ui = SimpleNamespace(
                    write_line=attached.append,
                    print_dim=attached.append,
                    show_markdown=attached.append,
                    notice=lambda text, level="info": notices.append((text, level)),
                )

            def _attach_session(self, session):
                attached.append(session.id)
                self.session = session

        app = App(original)
        app._slash("/fork")
        self.assertNotEqual(app.session.id, self.session.id)
        self.assertTrue(any("Forked" in text for text, _ in notices))
        self.assertTrue(any(app.session.id == item for item in attached))
        app._slash("/fork nope")
        self.assertTrue(any("usage: /fork" in text for text, _ in notices))


if __name__ == "__main__":
    unittest.main()
