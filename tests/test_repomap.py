"""Workspace index (repo_map) tool tests."""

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


class RepoMapTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.cwd = self.root / "repo"
        self.home = self.root / "home"
        self.cwd.mkdir()
        self.home.mkdir()
        self.env = patch.dict(os.environ, {"HEADS_HOME": str(self.home)}, clear=True)
        self.env.start()
        self.config = Config.load(self.cwd)
        self.session = Session.create(self.cwd, "fake", "model")
        self.policy = PermissionPolicy(self.cwd, "auto")
        self.ctx = ToolContext(self.cwd, self.config, self.session, self.policy)
        self.registry = default_registry(include_task=False, include_mcp=False)
        (self.cwd / "src").mkdir()
        (self.cwd / "src" / "app.py").write_text(
            "import os\nfrom pathlib import Path\n\nclass App:\n    def run(self):\n        pass\n\ndef main():\n    return App()\n",
            encoding="utf-8",
        )
        (self.cwd / "src" / "web.js").write_text(
            "import React from 'react';\nexport function render() { return 1; }\nconst helper = (x) => x;\n",
            encoding="utf-8",
        )
        (self.cwd / "main.go").write_text(
            'package main\nimport "fmt"\nfunc main() { fmt.Println("hi") }\ntype Server struct{}\n',
            encoding="utf-8",
        )
        (self.cwd / "lib.rs").write_text(
            "use std::io;\nfn start() {}\npub struct Engine {}\n",
            encoding="utf-8",
        )
        (self.cwd / "notes.md").write_text("# Notes\n", encoding="utf-8")
        (self.cwd / "node_modules").mkdir()
        (self.cwd / "node_modules" / "ignored.js").write_text("function hidden() {}", encoding="utf-8")
        (self.cwd / "image.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 10)

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def test_repo_map_lists_files_symbols_and_imports(self):
        result = self.registry.run("repo_map", {}, self.ctx)
        self.assertFalse(result.is_error, result.text)
        self.assertIn("src/app.py", result.text)
        self.assertIn("imports: os, pathlib.Path", result.text)
        self.assertIn("class App", result.text)
        self.assertIn("App.run", result.text)
        self.assertIn("def main", result.text)
        self.assertIn("src/web.js", result.text)
        self.assertIn("render", result.text)
        self.assertIn("react", result.text)
        self.assertIn("main.go", result.text)
        self.assertIn("Server", result.text)
        self.assertIn("lib.rs", result.text)
        self.assertIn("Engine", result.text)
        self.assertIn("std::io", result.text)
        self.assertIn("notes.md", result.text)
        self.assertNotIn("node_modules", result.text)
        self.assertNotIn("image.png", result.text)
        self.assertGreaterEqual(result.data["skipped"], 1)
        self.assertIn("python", result.data["languages"])

    def test_repo_map_respects_path_max_files_and_readonly_mode(self):
        result = self.registry.run("repo_map", {"path": "src", "max_files": 1}, self.ctx)
        self.assertFalse(result.is_error, result.text)
        self.assertEqual(result.data["files"], 1)
        self.assertTrue(result.data["truncated"])
        readonly = PermissionPolicy(self.cwd, "readonly")
        ctx = ToolContext(self.cwd, self.config, self.session, readonly)
        result = self.registry.run("repo_map", {}, ctx)
        self.assertFalse(result.is_error, result.text)

    def test_repo_map_rejects_bad_paths_and_args(self):
        result = self.registry.run("repo_map", {"path": "../outside"}, self.ctx)
        self.assertTrue(result.is_error)
        self.assertIn("outside the workspace", result.text)
        result = self.registry.run("repo_map", {"path": "notes.md"}, self.ctx)
        self.assertTrue(result.is_error)
        self.assertIn("is a file", result.text)
        result = self.registry.run("repo_map", {"max_files": "many"}, self.ctx)
        self.assertTrue(result.is_error)
        self.assertIn("max_files", result.text)

    def test_repo_map_survives_syntax_errors_and_special_files(self):
        (self.cwd / "src" / "broken.py").write_text("def broken(:\n", encoding="utf-8")
        (self.cwd / "Dockerfile").write_text("FROM python:3.12\n", encoding="utf-8")
        result = self.registry.run("repo_map", {}, self.ctx)
        self.assertFalse(result.is_error, result.text)
        self.assertIn("src/broken.py", result.text)
        self.assertIn("Dockerfile", result.text)


if __name__ == "__main__":
    unittest.main()
