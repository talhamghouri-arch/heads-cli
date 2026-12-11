"""The open tool: URL/file/app dispatch and permission wiring."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from heads.config import Config
from heads.permissions import PermissionPolicy
from heads.session import Session
from heads.tools import ToolContext, default_registry


class OpenToolTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.cwd = self.root / "repo"
        self.home = self.root / "home"
        self.cwd.mkdir()
        self.home.mkdir()
        self.env = patch.dict(os.environ, {"HEADS_HOME": str(self.home)}, clear=False)
        self.env.start()
        self.config = Config.load(self.cwd)
        self.session = Session.create(self.cwd, "fake", "model")
        self.registry = default_registry(include_task=False)

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def context(self, mode: str = "auto") -> ToolContext:
        policy = PermissionPolicy(self.cwd, mode)
        return ToolContext(self.cwd, self.config, self.session, policy)

    def test_open_file_uses_the_os_handler(self):
        (self.cwd / "notes.txt").write_text("hi", encoding="utf-8")
        with patch("heads.tools.system._open_with_os") as handler:
            result = self.registry.run("open", {"target": "notes.txt"}, self.context())
        self.assertFalse(result.is_error)
        handler.assert_called_once_with(str((self.cwd / "notes.txt").resolve()))
        self.assertIn("notes.txt", result.text)

    def test_open_url_goes_to_the_browser(self):
        with patch("heads.tools.system.webbrowser.open", return_value=True) as opener:
            result = self.registry.run("open", {"target": "https://example.com"}, self.context())
        self.assertFalse(result.is_error)
        opener.assert_called_once_with("https://example.com")
        self.assertIn("https://example.com", result.text)

    def test_open_missing_file_reports_an_error(self):
        result = self.registry.run("open", {"target": "missing.txt"}, self.context())
        self.assertTrue(result.is_error)
        self.assertIn("no such file", result.text)

    def test_open_application_starts_detached(self):
        with patch(
            "heads.tools.system.shutil.which", return_value="C:/Apps/notepad.exe"
        ), patch("heads.tools.system._detached", return_value=4321) as launch:
            result = self.registry.run(
                "open",
                {"target": "notepad", "application": True, "arguments": ["notes.txt"]},
                self.context(),
            )
        self.assertFalse(result.is_error)
        self.assertEqual(launch.call_args[0][0], ["C:/Apps/notepad.exe", "notes.txt"])
        self.assertIn("4321", result.text)

    def test_open_outside_the_workspace_is_denied_in_readonly(self):
        result = self.registry.run("open", {"target": "../elsewhere.txt"}, self.context("readonly"))
        self.assertTrue(result.is_error)
        self.assertIn("permission denied", result.text)


if __name__ == "__main__":
    unittest.main()
