"""Session persistence, checkpoints, and export tests."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from heads.session import Session, SessionError, ensure_project_dirs


class SessionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cwd = Path(self.tmp.name)
        self.session = Session.create(self.cwd, "fake", "model-x")

    def tearDown(self):
        self.tmp.cleanup()

    def test_create_and_load(self):
        self.assertTrue(self.session.file_path.exists())
        self.assertTrue((self.cwd / ".heads" / ".gitignore").exists())
        self.session.append({"role": "user", "content": "hello world"})
        self.session.append({"role": "assistant", "content": "hi"})
        loaded = Session.load(self.cwd, self.session.id)
        self.assertEqual(len(loaded.messages), 2)
        self.assertEqual(loaded.data["title"], "hello world")
        self.assertEqual(Session.latest(self.cwd).id, self.session.id)
        self.assertEqual(Session.list(self.cwd)[0]["messages"], 2)

    def test_usage_and_grants(self):
        self.session.add_usage(10, 4)
        self.session.add_usage(2, 3)
        self.assertEqual(self.session.usage["input_tokens"], 12)
        self.assertEqual(self.session.usage["requests"], 2)
        self.session.add_grant("write", "path:x")
        loaded = Session.load(self.cwd, self.session.id)
        self.assertEqual(loaded.data["grants"], [{"tool": "write", "key": "path:x"}])

    def test_checkpoint_undo_existing_file(self):
        target = self.cwd / "a.txt"
        target.write_text("before", encoding="utf-8")
        checkpoint = self.session.begin_checkpoint(target, "write")
        target.write_text("after", encoding="utf-8")
        self.session.finish_checkpoint(checkpoint, target)
        results = self.session.undo()
        self.assertEqual(target.read_text(encoding="utf-8"), "before")
        self.assertEqual(results[0]["action"], "restored")
        self.assertEqual(self.session.checkpoints, [])

    def test_checkpoint_undo_new_file(self):
        target = self.cwd / "new.txt"
        checkpoint = self.session.begin_checkpoint(target, "write")
        target.write_text("new", encoding="utf-8")
        self.session.finish_checkpoint(checkpoint, target)
        results = self.session.undo()
        self.assertFalse(target.exists())
        self.assertEqual(results[0]["action"], "removed")

    def test_undo_refuses_changed_file(self):
        target = self.cwd / "a.txt"
        target.write_text("one", encoding="utf-8")
        checkpoint = self.session.begin_checkpoint(target, "edit")
        target.write_text("two", encoding="utf-8")
        self.session.finish_checkpoint(checkpoint, target)
        target.write_text("changed later", encoding="utf-8")
        results = self.session.undo()
        self.assertEqual(results[0]["action"], "skipped")
        self.assertEqual(target.read_text(encoding="utf-8"), "changed later")
        results = self.session.undo(force=True)
        self.assertEqual(results[0]["action"], "restored")
        # Forcing an undo overwrites the manual edit with the snapshot taken
        # before the tool ran, not with the tool's output.
        self.assertEqual(target.read_text(encoding="utf-8"), "one")

    def test_rewind_restores_files_and_messages_to_turn_start(self):
        first = self.cwd / "a.txt"
        first.write_text("original", encoding="utf-8")
        self.session.begin_turn()
        self.session.append({"role": "user", "content": "turn one"})
        checkpoint = self.session.begin_checkpoint(first, "write")
        first.write_text("changed by turn one", encoding="utf-8")
        self.session.finish_checkpoint(checkpoint, first)
        self.session.append({"role": "assistant", "content": "done one"})

        second = self.cwd / "b.txt"
        self.session.begin_turn()
        self.session.append({"role": "user", "content": "turn two"})
        checkpoint = self.session.begin_checkpoint(second, "write")
        second.write_text("new file", encoding="utf-8")
        self.session.finish_checkpoint(checkpoint, second)
        self.session.append({"role": "assistant", "content": "done two"})
        self.assertEqual(len(self.session.messages), 4)

        result = self.session.rewind(1)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["turns"], 1)
        self.assertEqual(result["messages_removed"], 2)
        self.assertEqual(len(self.session.messages), 2)
        self.assertEqual(self.session.messages[0]["content"], "turn one")
        self.assertFalse(second.exists())
        self.assertEqual(first.read_text(encoding="utf-8"), "changed by turn one")
        self.assertEqual(len(self.session.turns), 1)

        result = self.session.rewind(1)
        self.assertTrue(result["ok"], result)
        self.assertEqual(first.read_text(encoding="utf-8"), "original")
        self.assertEqual(self.session.messages, [])
        self.assertEqual(self.session.turns, [])

        loaded = Session.load(self.cwd, self.session.id)
        self.assertEqual(loaded.messages, [])
        self.assertEqual(loaded.turns, [])

    def test_rewind_refuses_changed_file_without_force(self):
        target = self.cwd / "a.txt"
        target.write_text("before", encoding="utf-8")
        self.session.begin_turn()
        self.session.append({"role": "user", "content": "edit"})
        checkpoint = self.session.begin_checkpoint(target, "edit")
        target.write_text("after", encoding="utf-8")
        self.session.finish_checkpoint(checkpoint, target)
        target.write_text("manual", encoding="utf-8")

        result = self.session.rewind(1)
        self.assertFalse(result["ok"])
        self.assertIn("changed after this checkpoint", result["reason"])
        self.assertEqual(target.read_text(encoding="utf-8"), "manual")
        self.assertEqual(len(self.session.messages), 1)
        self.assertEqual(len(self.session.checkpoints), 1)

        result = self.session.rewind(1, force=True)
        self.assertTrue(result["ok"], result)
        self.assertEqual(target.read_text(encoding="utf-8"), "before")
        self.assertEqual(self.session.messages, [])

    def test_rewind_restores_shell_style_changes_not_in_checkpoints(self):
        target = self.cwd / "a.txt"
        target.write_text("before", encoding="utf-8")
        self.session.begin_turn()
        self.session.append({"role": "user", "content": "change things"})
        # Simulate a shell command: no file checkpoint is recorded.
        target.write_text("changed by shell", encoding="utf-8")
        (self.cwd / "created.txt").write_text("new", encoding="utf-8")
        self.session.finish_turn()
        self.assertEqual(self.session.checkpoints, [])

        result = self.session.rewind(1)
        self.assertTrue(result["ok"], result)
        self.assertEqual(target.read_text(encoding="utf-8"), "before")
        self.assertFalse((self.cwd / "created.txt").exists())
        self.assertEqual(self.session.messages, [])

    def test_rewind_refuses_manual_change_after_finished_turn_without_force(self):
        target = self.cwd / "a.txt"
        target.write_text("before", encoding="utf-8")
        self.session.begin_turn()
        target.write_text("shell edit", encoding="utf-8")
        self.session.finish_turn()
        target.write_text("manual edit", encoding="utf-8")
        result = self.session.rewind(1)
        self.assertFalse(result["ok"])
        self.assertIn("changed after this turn", result["reason"])
        self.assertEqual(target.read_text(encoding="utf-8"), "manual edit")

        result = self.session.rewind(1, force=True)
        self.assertTrue(result["ok"], result)
        self.assertEqual(target.read_text(encoding="utf-8"), "before")

    def test_rewind_without_turns_reports_reason(self):
        result = self.session.rewind()
        self.assertFalse(result["ok"])
        self.assertIn("no recorded turns", result["reason"])

    def test_rewind_rejects_mismatched_turn_history(self):
        self.session.begin_turn()
        self.session.turns[-1]["message_index"] = 99
        result = self.session.rewind(1)
        self.assertFalse(result["ok"])
        self.assertIn("does not match", result["reason"])

    def test_rewind_rejects_snapshot_path_escape(self):
        outside = self.cwd.parent / "heads-outside-rewind.txt"
        self.addCleanup(outside.unlink, missing_ok=True)
        self.session.begin_turn()
        folder = self.session._snapshot_path(int(self.session.turns[-1]["snapshot_index"]))
        (folder / "evil.bak").write_text("evil", encoding="utf-8")
        meta_path = folder / "meta.json"
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        meta["files"]["../heads-outside-rewind.txt"] = {"sha256": "0" * 64, "backup": "evil.bak"}
        meta_path.write_text(json.dumps(meta), encoding="utf-8")
        result = self.session.rewind(1)
        self.assertFalse(result["ok"])
        self.assertIn("unsafe path", result["reason"])
        self.assertFalse(outside.exists())

    def test_rewind_rolls_back_when_a_restore_fails(self):
        target = self.cwd / "a.txt"
        target.write_text("before", encoding="utf-8")
        self.session.begin_turn()
        self.session.append({"role": "user", "content": "edit"})
        checkpoint = self.session.begin_checkpoint(target, "write")
        target.write_text("after", encoding="utf-8")
        self.session.finish_checkpoint(checkpoint, target)
        self.session.finish_turn()

        original_write = Path.write_bytes
        calls: list[str] = []
        failed = {"done": False}

        def flaky_write(path, data):
            if path.name == "a.txt":
                calls.append(path.name)
                if len(calls) == 2 and not failed["done"]:
                    failed["done"] = True
                    raise OSError("disk full")
            return original_write(path, data)

        with mock.patch.object(Path, "write_bytes", flaky_write):
            result = self.session.rewind(1, force=True)
        self.assertFalse(result["ok"])
        self.assertIn("could not restore a.txt", result["reason"])
        self.assertEqual(target.read_text(encoding="utf-8"), "after")
        self.assertEqual(len(self.session.checkpoints), 1)
        self.assertEqual(len(self.session.messages), 1)
        self.assertEqual(len(self.session.turns), 1)
        # The checkpoint backup survived the rollback, so a later undo still works.
        undo = self.session.undo(force=True)
        self.assertEqual(undo[0]["action"], "restored")
        self.assertEqual(target.read_text(encoding="utf-8"), "before")

    def test_export(self):
        self.session.append({"role": "user", "content": "do work"})
        self.session.append(
            {
                "role": "assistant",
                "content": "calling",
                "tool_calls": [{"id": "1", "type": "function", "function": {"name": "read", "arguments": "{\"path\":\"x\"}"}}],
            }
        )
        self.session.append({"role": "tool", "tool_call_id": "1", "name": "read", "content": "data"})
        path = self.session.export_markdown()
        text = path.read_text(encoding="utf-8")
        self.assertIn("do work", text)
        self.assertIn("Tool call", text)
        self.assertIn("data", text)

    def test_ensure_project_dirs_idempotent(self):
        ensure_project_dirs(self.cwd)
        ensure_project_dirs(self.cwd)
        self.assertTrue((self.cwd / ".heads" / "sessions").is_dir())

    def test_load_rejects_embedded_id_mismatch(self):
        path = self.session.file_path
        data = json.loads(path.read_text(encoding="utf-8"))
        data["id"] = "../outside"
        path.write_text(json.dumps(data), encoding="utf-8")
        with self.assertRaises(SessionError):
            Session.load(self.cwd, self.session.id)

    def test_undo_refuses_checkpoint_outside_workspace(self):
        outside = Path(self.tmp.name).parent / "heads-outside-undo.txt"
        outside.write_text("do not touch", encoding="utf-8")
        self.addCleanup(outside.unlink, missing_ok=True)
        self.session.data["checkpoints"].append(
            {
                "id": 1,
                "tool": "write",
                "path": str(outside),
                "display": "outside",
                "existed": True,
                "backup": None,
                "after_sha256": None,
            }
        )
        results = self.session.undo()
        self.assertEqual(results[0]["action"], "skipped")
        self.assertIn("outside the workspace", results[0]["reason"])
        self.assertEqual(outside.read_text(encoding="utf-8"), "do not touch")

    def test_undo_refuses_forged_protected_checkpoint(self):
        target = self.cwd / ".git" / "config"
        target.parent.mkdir()
        target.write_text("real git config", encoding="utf-8")
        self.session.data["checkpoints"].append(
            {
                "id": 1,
                "tool": "write",
                "path": str(target),
                "display": ".git/config",
                "existed": True,
                "backup": None,
                "after_sha256": None,
            }
        )
        results = self.session.undo()
        self.assertEqual(results[0]["action"], "skipped")
        self.assertIn("protected", results[0]["reason"])
        self.assertEqual(target.read_text(encoding="utf-8"), "real git config")


if __name__ == "__main__":
    unittest.main()
