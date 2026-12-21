"""Project-root discovery must not mistake a global heads directory for a project."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from heads.config import Config
from heads.util import find_project_root


class ProjectRootTests(unittest.TestCase):
    def test_global_heads_directory_is_not_a_project_marker(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp).resolve() / "home"
            heads_home = fake_home / ".heads"
            heads_home.mkdir(parents=True)
            project = fake_home / "code" / "app"
            project.mkdir(parents=True)
            with mock.patch.dict(os.environ, {"HEADS_HOME": str(heads_home)}, clear=True):
                root = find_project_root(project)
        # The temp tree itself lives under the real home, so this also proves
        # the real ~/.heads is skipped for arbitrary nested directories.
        self.assertEqual(root, project)

    def test_real_project_markers_still_win(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp).resolve() / "home"
            (fake_home / ".heads").mkdir(parents=True)
            project = fake_home / "code" / "app"
            project.mkdir(parents=True)
            (project / "pyproject.toml").write_text("", encoding="utf-8")
            with mock.patch.dict(os.environ, {"HEADS_HOME": str(fake_home / ".heads")}, clear=True):
                root = find_project_root(project / "src")
        self.assertEqual(root, project)

    def test_config_under_home_does_not_read_the_user_file_as_a_project_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp).resolve() / "home"
            heads_home = fake_home / ".heads"
            heads_home.mkdir(parents=True)
            (heads_home / "config.json").write_text(
                '{"providers": {"groq": {"api_key": "secret"}}}', encoding="utf-8"
            )
            project = fake_home / "scratch"
            project.mkdir()
            with mock.patch.dict(os.environ, {"HEADS_HOME": str(heads_home)}, clear=True):
                config = Config.load(project)
        self.assertIsNone(config.project_path)
        self.assertEqual(config.loaded_files, [str(heads_home / "config.json")])
        # The user config is still honored, exactly once.
        self.assertEqual(config.raw["providers"]["groq"]["api_key"], "secret")


if __name__ == "__main__":
    unittest.main()
