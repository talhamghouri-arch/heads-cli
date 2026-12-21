"""Opt-in shell sandbox configuration, argv builders, and fail-closed behavior."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from heads.config import Config, ConfigError
from heads.doctor import run_doctor
from heads.permissions import PermissionPolicy
from heads.session import Session
from heads.tools import ToolContext, default_registry
from heads.tools.shell import sandbox_argv


class SandboxConfigTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.cwd = self.root / "repo"
        self.home = self.root / "home"
        self.cwd.mkdir()
        self.home.mkdir()
        self.env = patch.dict(os.environ, {"HEADS_HOME": str(self.home)}, clear=True)
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def test_default_is_off_and_unknown_backend_is_rejected(self):
        config = Config.load(self.cwd)
        self.assertEqual(config.shell["sandbox"], "off")
        (self.cwd / ".heads").mkdir()
        (self.cwd / ".heads" / "config.json").write_text(
            '{"shell": {"sandbox": "magic"}}', encoding="utf-8"
        )
        with self.assertRaises(ConfigError):
            Config.load(self.cwd, trust_project=True)

    def test_docker_requires_an_image(self):
        (self.cwd / ".heads").mkdir()
        (self.cwd / ".heads" / "config.json").write_text(
            '{"shell": {"sandbox": "docker", "sandbox_image": ""}}', encoding="utf-8"
        )
        with self.assertRaises(ConfigError):
            Config.load(self.cwd, trust_project=True)

    def test_bwrap_argv_binds_workspace_and_disables_network(self):
        workdir = self.cwd / "sub"
        workdir.mkdir()
        argv = sandbox_argv("bwrap", ["bash", "-c", "echo hi"], workdir, self.cwd)
        self.assertEqual(argv[:3], ["bwrap", "--ro-bind", "/"])
        self.assertIn("--bind", argv)
        self.assertEqual(argv[argv.index("--bind") + 1], str(workdir))
        self.assertIn("--unshare-net", argv)
        self.assertEqual(argv[-4:], ["--", "bash", "-c", "echo hi"])
        networked = sandbox_argv(
            "bwrap", ["bash", "-c", "x"], workdir, self.cwd, network=True
        )
        self.assertNotIn("--unshare-net", networked)

    def test_bwrap_can_hide_home_directories(self):
        workdir = self.cwd / "sub"
        workdir.mkdir()
        argv = sandbox_argv(
            "bwrap",
            ["bash", "-c", "echo hi"],
            workdir,
            self.cwd,
            hide_home=True,
            home=self.home,
        )
        self.assertIn("--tmpfs", argv)
        self.assertEqual(argv[argv.index("--tmpfs", argv.index("/tmp")) + 1], str(self.home))
        # The workspace bind must come after the tmpfs so a project in home stays visible.
        self.assertGreater(argv.index("--bind"), argv.index(str(self.home)))
        plain = sandbox_argv("bwrap", ["bash", "-c", "x"], workdir, self.cwd, home=self.home)
        self.assertNotIn(str(self.home), plain)

    def test_sandbox_exec_argv_limits_writes_and_network(self):
        argv = sandbox_argv("sandbox-exec", ["sh", "-c", "ls"], self.cwd, self.cwd)
        self.assertEqual(argv[0], "sandbox-exec")
        self.assertEqual(argv[1], "-p")
        profile = argv[2]
        self.assertIn("(deny file-write*)", profile)
        self.assertIn(str(self.cwd).replace("\\", "\\\\"), profile)
        self.assertIn("(deny network*)", profile)
        self.assertEqual(argv[-3:], ["sh", "-c", "ls"])
        networked = sandbox_argv(
            "sandbox-exec", ["sh", "-c", "ls"], self.cwd, self.cwd, network=True
        )
        self.assertNotIn("(deny network*)", networked[2])

    def test_docker_argv_mounts_workspace_and_rejects_outside_workdir(self):
        sub = self.cwd / "pkg"
        sub.mkdir()
        argv = sandbox_argv(
            "docker", ["sh", "-c", "pwd"], sub, self.cwd, image="python:3.12-slim"
        )
        self.assertEqual(argv[:3], ["docker", "run", "--rm"])
        self.assertIn(f"{self.cwd}:/workspace", argv)
        self.assertEqual(argv[argv.index("-w") + 1], "/workspace/pkg")
        self.assertIn("none", argv)
        self.assertEqual(argv[-4:], ["python:3.12-slim", "sh", "-c", "pwd"])
        outside = self.root / "other"
        outside.mkdir()
        with self.assertRaises(ValueError):
            sandbox_argv("docker", ["sh", "-c", "pwd"], outside, self.cwd)


class SandboxRuntimeTests(unittest.TestCase):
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

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def test_missing_backend_fails_closed(self):
        self.config.raw["shell"]["sandbox"] = "bwrap"
        with patch("heads.tools.shell.shutil.which", return_value=None):
            result = self.registry.run("shell", {"command": "echo should-not-run"}, self.ctx)
        self.assertTrue(result.is_error)
        self.assertIn("not installed", result.text)

    def test_off_backend_keeps_normal_shell(self):
        result = self.registry.run("shell", {"command": "echo plain"}, self.ctx)
        self.assertFalse(result.is_error, result.text)
        self.assertIn("plain", result.text)

    def test_doctor_reports_sandbox_read_limits(self):
        self.config.raw["shell"]["sandbox"] = "bwrap"
        with patch("heads.tools.shell.shutil.which", return_value="/usr/bin/bwrap"):
            report = run_doctor(self.config, self.config.provider())
        checks = {check["name"]: check for check in report["checks"]}
        self.assertEqual(checks["sandbox"]["status"], "ok")
        self.assertIn("host files stay readable", checks["sandbox"]["detail"])
        self.assertIn("sandbox_hide_home", checks["sandbox"]["detail"])

    def test_doctor_reports_sandbox_state(self):
        report = run_doctor(self.config, self.config.provider())
        checks = {check["name"]: check for check in report["checks"]}
        self.assertEqual(checks["sandbox"]["status"], "ok")
        self.assertIn("off", checks["sandbox"]["detail"])

        self.config.raw["shell"]["sandbox"] = "docker"
        with patch("heads.tools.shell.shutil.which", return_value=None):
            failing = run_doctor(self.config, self.config.provider())
        checks = {check["name"]: check for check in failing["checks"]}
        self.assertEqual(checks["sandbox"]["status"], "fail")
        self.assertFalse(failing["ok"])


if __name__ == "__main__":
    unittest.main()
