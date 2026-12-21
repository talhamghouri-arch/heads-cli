"""Extended tools: multi-edit, notebooks, images, background jobs, questions, diagnostics."""

from __future__ import annotations

import base64
import json
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from heads.config import Config
from heads.permissions import PermissionPolicy
from heads.session import Session
from heads.tools import (
    ToolContext,
    default_registry,
    edit_registry,
    read_only_registry,
)

PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk"
    "+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
)


class SubprocessEnvTests(unittest.TestCase):
    def test_secret_variables_are_removed(self):
        from heads.util import clean_subprocess_env

        with patch.dict(os.environ, {"HEADS_TEST_TOKEN": "secret", "HEADS_TEST_PLAIN": "ok"}, clear=False):
            env = clean_subprocess_env(["*_TOKEN"])
        self.assertNotIn("HEADS_TEST_TOKEN", env)
        self.assertEqual(env.get("HEADS_TEST_PLAIN"), "ok")
        self.assertEqual(env.get("GIT_TERMINAL_PROMPT"), "0")


class ToolSetup(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.cwd = self.root / "repo"
        self.cwd.mkdir()
        self.home = self.root / "home"
        self.home.mkdir()
        self.env = patch.dict(os.environ, {"HEADS_HOME": str(self.home)}, clear=False)
        self.env.start()
        self.config = Config.load(self.cwd)
        self.session = Session.create(self.cwd, "fake", "model")
        self.policy = PermissionPolicy(self.cwd, "auto")
        self.ctx = ToolContext(self.cwd, self.config, self.session, self.policy)
        self.registry = default_registry(include_task=False)

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def write(self, name: str, text: str) -> Path:
        path = self.cwd / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path


class MultiEditTests(ToolSetup):
    def test_changes_several_files_in_one_call(self):
        a = self.write("a.txt", "one\ntwo\n")
        b = self.write("b.txt", "red\nblue\n")
        out = self.registry.run(
            "multi_edit",
            {
                "edits": [
                    {"path": "a.txt", "old_string": "two", "new_string": "2"},
                    {"path": "b.txt", "old_string": "red", "new_string": "green"},
                    {"path": "b.txt", "old_string": "blue", "new_string": "cyan"},
                ]
            },
            self.ctx,
        )
        self.assertFalse(out.is_error, out.text)
        self.assertEqual(a.read_text(encoding="utf-8"), "one\n2\n")
        self.assertEqual(b.read_text(encoding="utf-8"), "green\ncyan\n")
        self.assertIn("2 file", out.display)

    def test_writes_nothing_when_one_edit_fails(self):
        a = self.write("a.txt", "one\n")
        out = self.registry.run(
            "multi_edit",
            {
                "edits": [
                    {"path": "a.txt", "old_string": "one", "new_string": "1"},
                    {"path": "a.txt", "old_string": "missing", "new_string": "x"},
                ]
            },
            self.ctx,
        )
        self.assertTrue(out.is_error)
        self.assertEqual(a.read_text(encoding="utf-8"), "one\n")

    def test_rejects_ambiguous_matches_unless_replace_all(self):
        a = self.write("a.txt", "x\nx\n")
        out = self.registry.run(
            "multi_edit",
            {"edits": [{"path": "a.txt", "old_string": "x", "new_string": "y"}]},
            self.ctx,
        )
        self.assertTrue(out.is_error)
        self.assertEqual(a.read_text(encoding="utf-8"), "x\nx\n")
        out = self.registry.run(
            "multi_edit",
            {"edits": [{"path": "a.txt", "old_string": "x", "new_string": "y", "replace_all": True}]},
            self.ctx,
        )
        self.assertFalse(out.is_error, out.text)
        self.assertEqual(a.read_text(encoding="utf-8"), "y\ny\n")

    def test_cannot_touch_a_path_outside_the_workspace(self):
        outside = self.root / "outside.txt"
        outside.write_text("x", encoding="utf-8")
        out = self.registry.run(
            "multi_edit",
            {"edits": [{"path": str(outside), "old_string": "x", "new_string": "y"}]},
            self.ctx,
        )
        self.assertTrue(out.is_error)
        self.assertEqual(outside.read_text(encoding="utf-8"), "x")


class NotebookTests(ToolSetup):
    def make_notebook(self) -> Path:
        return self.write(
            "n.ipynb",
            json.dumps(
                {
                    "cells": [
                        {
                            "cell_type": "code",
                            "metadata": {},
                            "execution_count": None,
                            "outputs": [],
                            "source": ["print(1)\n"],
                        }
                    ],
                    "metadata": {},
                    "nbformat": 4,
                    "nbformat_minor": 5,
                },
                indent=1,
            ),
        )

    def test_replace_insert_and_delete_cells(self):
        path = self.make_notebook()
        out = self.registry.run(
            "notebook_edit",
            {"path": "n.ipynb", "action": "replace", "cell_index": 0, "source": "print(2)"},
            self.ctx,
        )
        self.assertFalse(out.is_error, out.text)
        out = self.registry.run(
            "notebook_edit",
            {
                "path": "n.ipynb",
                "action": "insert",
                "cell_index": 1,
                "source": "# note",
                "cell_type": "markdown",
            },
            self.ctx,
        )
        self.assertFalse(out.is_error, out.text)
        out = self.registry.run(
            "notebook_edit", {"path": "n.ipynb", "action": "delete", "cell_index": 0}, self.ctx
        )
        self.assertFalse(out.is_error, out.text)
        data = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(len(data["cells"]), 1)
        self.assertEqual(data["cells"][0]["cell_type"], "markdown")
        self.assertEqual(data["cells"][0]["source"], ["# note"])

    def test_rejects_a_file_that_is_not_a_notebook(self):
        self.write("notes.txt", "hello")
        out = self.registry.run(
            "notebook_edit", {"path": "notes.txt", "action": "delete", "cell_index": 0}, self.ctx
        )
        self.assertTrue(out.is_error)
        self.assertIn("notebook", out.text)


class ImageTests(ToolSetup):
    def test_attaches_a_local_image(self):
        (self.cwd / "shot.png").write_bytes(PNG)
        out = self.registry.run("view_image", {"path": "shot.png"}, self.ctx)
        self.assertFalse(out.is_error, out.text)
        image = out.data["image"]
        self.assertEqual(image["media_type"], "image/png")
        self.assertTrue(image["data"])
        self.assertEqual(image["name"], "shot.png")

    def test_rejects_a_file_that_is_not_an_image(self):
        self.write("notes.txt", "hello")
        out = self.registry.run("view_image", {"path": "notes.txt"}, self.ctx)
        self.assertTrue(out.is_error)


class AskUserTests(ToolSetup):
    def test_returns_the_users_answer(self):
        self.ctx.ask_user = lambda question, options: "blue"
        out = self.registry.run(
            "ask_user", {"question": "Which color?", "options": ["red", "blue"]}, self.ctx
        )
        self.assertIn("blue", out.text)
        self.assertFalse(out.is_error)

    def test_says_so_when_no_ui_is_present(self):
        out = self.registry.run("ask_user", {"question": "Which color?"}, self.ctx)
        self.assertIn("No interactive user", out.text)
        self.assertFalse(out.is_error)

    def test_requires_a_question(self):
        out = self.registry.run("ask_user", {}, self.ctx)
        self.assertTrue(out.is_error)


class BackgroundShellTests(ToolSetup):
    def test_start_read_and_finish(self):
        command = (
            'python -c "import time; print(\'bg-start\', flush=True); '
            'time.sleep(1); print(\'bg-done\', flush=True)"'
        )
        started = self.registry.run("shell_background", {"command": command}, self.ctx)
        self.assertFalse(started.is_error, started.text)
        job = started.data["id"]
        read = self.registry.run("shell_output", {"id": job, "wait_seconds": 10}, self.ctx)
        self.assertIn("bg-start", read.text)
        self.assertIn("bg-done", read.text)
        self.assertFalse(read.data["running"])
        self.assertEqual(read.data["exit_code"], 0)

    def test_kill_stops_a_running_job(self):
        started = self.registry.run(
            "shell_background", {"command": 'python -c "import time; time.sleep(30)"'}, self.ctx
        )
        self.assertFalse(started.is_error, started.text)
        job = started.data["id"]
        self.assertTrue(self.registry.run("shell_output", {"id": job}, self.ctx).data["running"])
        self.registry.run("shell_kill", {"id": job}, self.ctx)
        time.sleep(0.5)
        self.assertFalse(self.registry.run("shell_output", {"id": job}, self.ctx).data["running"])

    def test_unknown_job_is_an_error(self):
        out = self.registry.run("shell_output", {"id": "nope"}, self.ctx)
        self.assertTrue(out.is_error)
        self.assertIn("no background job", out.text)

    def test_sandbox_missing_fails_closed_for_background_shell(self):
        self.config.raw["shell"]["sandbox"] = "bwrap"
        with patch("heads.tools.shell.shutil.which", return_value=None):
            out = self.registry.run("shell_background", {"command": "echo hi"}, self.ctx)
        self.assertTrue(out.is_error)
        self.assertIn("not installed", out.text)


class DiagnosticsTests(ToolSetup):
    def test_reports_a_syntax_error(self):
        self.write("bad.py", "def broken(:\n")
        out = self.registry.run("diagnostics", {"paths": ["bad.py"]}, self.ctx)
        self.assertTrue(out.is_error, out.text)
        self.assertIn("bad.py", out.text)

    def test_accepts_a_clean_python_file(self):
        self.write("good.py", "x = 1\n")
        out = self.registry.run("diagnostics", {"paths": ["good.py"]}, self.ctx)
        self.assertFalse(out.is_error, out.text)

    def test_unknown_language_does_not_claim_a_result(self):
        self.write("notes.xyz", "hello")
        out = self.registry.run("diagnostics", {"paths": ["notes.xyz"]}, self.ctx)
        self.assertIn("No checker", out.text)

    def test_checker_environment_is_scrubbed(self):
        os.environ["HEADS_TEST_TOKEN"] = "super-secret"
        self.addCleanup(os.environ.pop, "HEADS_TEST_TOKEN", None)
        self.write("good.py", "x = 1\n")
        seen: dict[str, str] = {}

        def fake_run(argv, **kwargs):
            seen.update(kwargs.get("env") or {})
            return subprocess.CompletedProcess(argv, 0, b"ok")

        with patch("heads.tools.diagnostics.shutil.which", return_value="/fake/ruff"), patch(
            "heads.tools.diagnostics.subprocess.run", side_effect=fake_run
        ):
            out = self.registry.run("diagnostics", {"paths": ["good.py"]}, self.ctx)
        self.assertFalse(out.is_error, out.text)
        self.assertNotIn("HEADS_TEST_TOKEN", seen)


class RegistryAndPolicyTests(ToolSetup):
    def test_edit_subagents_get_edit_tools_but_not_shell(self):
        names = set(edit_registry(self.config).tools)
        self.assertIn("multi_edit", names)
        self.assertIn("notebook_edit", names)
        self.assertNotIn("shell", names)
        self.assertNotIn("shell_background", names)

    def test_read_only_subagents_can_view_images_but_not_write(self):
        names = set(read_only_registry(self.config).tools)
        self.assertIn("view_image", names)
        self.assertNotIn("diagnostics", names)
        self.assertNotIn("write", names)

    def test_readonly_mode_allows_questions_and_denies_background_shell(self):
        policy = PermissionPolicy(self.cwd, "readonly")
        self.assertEqual(policy.decide("ask_user", {"question": "?"}).action, "allow")
        self.assertEqual(policy.decide("shell_background", {"command": "echo hi"}).action, "deny")

    def test_shell_rules_still_apply_to_background_shell(self):
        policy = PermissionPolicy(self.cwd, "auto", rules={"deny": ["Bash(git push:*)"]})
        decision = policy.decide("shell_background", {"command": "git push origin main"})
        self.assertEqual(decision.action, "deny")


if __name__ == "__main__":
    unittest.main()
