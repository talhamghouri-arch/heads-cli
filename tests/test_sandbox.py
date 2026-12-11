"""OS sandbox policy, backend argv generation, and fail-closed behavior."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from heads.config import Config, ConfigError
from heads.permissions import PermissionPolicy
from heads.sandbox import (
    Plan,
    SandboxError,
    _bwrap_argv,
    _docker_argv,
    _seatbelt_profile,
    _wsl_argv,
    _wsl_path,
    network_enforced,
    plan,
    settings,
    status,
)
from heads.session import Session
from heads.tools import ToolContext, default_registry


class FakeConfig:
    def __init__(self, cwd: Path, sandbox: dict | None = None):
        self.cwd = cwd
        self.raw = {"sandbox": sandbox or {}}


class SandboxPlanTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.cwd = self.root / "repo"
        self.cwd.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def config(self, **sandbox) -> FakeConfig:
        mode = sandbox.pop("mode", "workspace")
        return FakeConfig(self.cwd, {"mode": mode, **sandbox})

    def test_off_returns_the_original_argv(self):
        config = self.config(mode="off")
        result = plan("echo hi", ["sh", "-c", "echo hi"], self.cwd, config)
        self.assertFalse(result.enabled)
        self.assertEqual(result.argv, ["sh", "-c", "echo hi"])
        self.assertEqual(result.backend, "none")

    def test_unavailable_backend_fails_closed(self):
        config = self.config()
        with patch("heads.sandbox.resolve_backend", return_value=("", "no bwrap here")):
            with self.assertRaises(SandboxError) as caught:
                plan("echo hi", ["sh", "-c", "echo hi"], self.cwd, config)
        self.assertIn("no bwrap here", str(caught.exception))

    def test_bwrap_workspace_bind_and_network(self):
        config = self.config()
        argv = _bwrap_argv(["sh", "-c", "echo hi"], self.cwd, [self.cwd], False)
        self.assertEqual(argv[0], "bwrap")
        self.assertIn("--unshare-net", argv)
        index = argv.index("--bind")
        self.assertEqual(argv[index + 1], str(self.cwd))
        self.assertEqual(argv[-3:], ["sh", "-c", "echo hi"])

    def test_bwrap_network_on_omits_unshare(self):
        argv = _bwrap_argv(["sh"], self.cwd, [self.cwd], True)
        self.assertNotIn("--unshare-net", argv)

    def test_seatbelt_profile_denies_writes_and_network(self):
        profile = _seatbelt_profile([self.cwd], False)
        self.assertIn("(deny network*)", profile)
        self.assertIn("(deny file-write*)", profile)
        escaped = str(self.cwd).replace("\\", "\\\\")
        self.assertIn(f'(subpath "{escaped}")', profile)

    def test_seatbelt_profile_allows_network_when_requested(self):
        profile = _seatbelt_profile([self.cwd], True)
        self.assertNotIn("(deny network*)", profile)

    def test_seatbelt_plan_uses_the_profile(self):
        config = self.config()
        with patch("heads.sandbox.resolve_backend", return_value=("seatbelt", "")):
            with patch("heads.sandbox._which", return_value="/usr/bin/sandbox-exec"):
                result = plan("echo hi", ["sh", "-c", "echo hi"], self.cwd, config)
        self.assertIn("-p", result.argv)
        self.assertEqual(result.argv[0], "/usr/bin/sandbox-exec")
        self.assertIn("--", result.argv)

    def test_docker_mounts_the_workspace_read_only(self):
        config = self.config(mode="read-only", network=False)
        argv = _docker_argv("echo hi", self.cwd, config, settings(config), [self.cwd])
        self.assertIn("none", argv)
        mount = f"{self.cwd.as_posix()}:/workspace:ro"
        self.assertIn(mount, argv)
        self.assertEqual(argv[-3:], ["sh", "-lc", "echo hi"])

    def test_docker_workspace_is_writable_and_network_can_be_enabled(self):
        config = self.config(network=True)
        argv = _docker_argv("echo hi", self.cwd, config, settings(config), [self.cwd])
        self.assertIn("bridge", argv)
        self.assertIn(f"{self.cwd.as_posix()}:/workspace", argv)

    def test_docker_uses_configured_image(self):
        config = self.config(docker_image="alpine:3")
        argv = _docker_argv("true", self.cwd, config, settings(config), [])
        self.assertIn("alpine:3", argv)

    def test_wsl_path_maps_drives(self):
        self.assertEqual(_wsl_path("C:\\Talha\\Heads-CLI"), "/mnt/c/Talha/Heads-CLI")
        self.assertEqual(_wsl_path("d:/work"), "/mnt/d/work")

    def test_wsl_argv_uses_bwrap_and_disables_interop(self):
        config = self.config()
        argv = _wsl_argv("echo hi", self.cwd, settings(config), [self.cwd])
        self.assertTrue(argv[0].endswith("wsl") or argv[0].endswith("wsl.exe"))
        self.assertEqual(argv[1], "-e")
        self.assertIn("bwrap", argv)
        self.assertIn("WSL_INTEROP", argv)
        self.assertIn("--unshare-net", argv)
        self.assertEqual(argv[-3:], ["sh", "-lc", "echo hi"])

    def test_extra_writable_paths_are_included(self):
        extra = self.root / "cache"
        extra.mkdir()
        config = self.config(allow_write=[str(extra)])
        with patch("heads.sandbox.resolve_backend", return_value=("bwrap", "")):
            result = plan("true", ["true"], self.cwd, config)
        joined = " ".join(result.argv)
        self.assertIn(str(extra), joined)


class SandboxStatusTests(unittest.TestCase):
    def test_off_reports_none(self):
        config = FakeConfig(Path.cwd(), {})
        info = status(config)
        self.assertFalse(info["enabled"])
        self.assertEqual(info["backend"], "none")

    def test_unknown_mode_falls_back_to_off(self):
        config = FakeConfig(Path.cwd(), {"mode": "god"})
        self.assertEqual(status(config)["mode"], "off")


class NativeSandboxTests(unittest.TestCase):
    """The Windows native backend: launcher payload, labels, status."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.cwd = self.root / "repo"
        self.cwd.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def config(self, **sandbox) -> FakeConfig:
        mode = sandbox.pop("mode", "workspace")
        return FakeConfig(self.cwd, {"mode": mode, "backend": "native", **sandbox})

    def test_plan_builds_the_launcher_payload(self):
        config = self.config()
        with patch("heads.sandbox.resolve_backend", return_value=("native", "")):
            result = plan("echo hi", ["cmd.exe", "/c", "echo hi"], self.cwd, config)
        self.assertEqual(result.argv[:3], [sys.executable, "-m", "heads.sandbox_native"])
        payload = json.loads(result.argv[3])
        self.assertEqual(payload["command"], "echo hi")
        self.assertEqual(payload["cwd"], str(self.cwd))
        self.assertEqual(payload["mode"], "workspace")
        self.assertFalse(payload["network"])
        writable = [Path(item) for item in payload["writable"]]
        self.assertIn(self.cwd, writable)
        self.assertIn(Path(tempfile.gettempdir()).resolve(), writable)
        self.assertEqual(result.backend, "native")
        self.assertEqual(result.cwd, self.cwd)

    def test_read_only_payload_skips_the_workspace(self):
        config = self.config(mode="read-only")
        with patch("heads.sandbox.resolve_backend", return_value=("native", "")):
            result = plan("true", ["cmd.exe", "/c", "true"], self.cwd, config)
        payload = json.loads(result.argv[3])
        self.assertNotIn(str(self.cwd), payload["writable"])

    def test_plan_says_network_is_not_restricted(self):
        config = self.config()
        with patch("heads.sandbox.resolve_backend", return_value=("native", "")):
            result = plan("echo hi", ["cmd.exe", "/c", "echo hi"], self.cwd, config)
        self.assertFalse(result.network_enforced)
        self.assertIn("network not restricted", result.label())

    def test_plan_sends_the_shell_and_kind(self):
        config = self.config()
        with patch("heads.sandbox.resolve_backend", return_value=("native", "")):
            result = plan("echo hi", ["cmd.exe", "/c", "echo hi"], self.cwd, config)
        payload = json.loads(result.argv[3])
        self.assertIn(payload["shell_kind"], ("powershell", "cmd"))
        self.assertTrue(Path(payload["shell"]).name.lower().endswith(("powershell.exe", "pwsh.exe", "cmd.exe")))

    def test_network_enforced_is_false_only_for_native(self):
        self.assertFalse(network_enforced("native"))
        self.assertTrue(network_enforced("docker"))
        self.assertTrue(network_enforced("wsl"))
        self.assertTrue(network_enforced("bwrap"))

    def test_status_reports_network_not_enforced(self):
        config = self.config()
        with patch("heads.sandbox._native_available", return_value=True):
            info = status(config)
        self.assertEqual(info["backend"], "native")
        self.assertTrue(info["available"])
        self.assertFalse(info["network_enforced"])


@unittest.skipUnless(os.name == "nt", "the native backend is Windows-only")
class NativeLauncherTests(unittest.TestCase):
    """The batch file and target list the launcher builds."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.cwd = self.root / "repo"
        self.cwd.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def test_script_is_a_batch_file_that_keeps_the_exit_code(self):
        from heads.sandbox_native import _oem_encoding, _write_script

        script = _write_script(self.root, {"command": "echo hi & dir"})
        self.assertEqual(script.name, "run.cmd")
        text = script.read_bytes().decode(_oem_encoding(), "replace")
        self.assertTrue(text.startswith("@echo off"))
        self.assertIn("echo hi & dir", text)
        self.assertIn("exit /b %errorlevel%", text)

    def test_targets_include_the_workspace_and_drop_duplicates(self):
        from heads.sandbox_native import _targets

        payload = {"mode": "workspace", "writable": [str(self.cwd), str(self.cwd)]}
        self.assertEqual(_targets(payload, self.cwd), [self.cwd])

    def test_read_only_targets_skip_the_workspace(self):
        from heads.sandbox_native import _targets

        self.assertEqual(_targets({"mode": "read-only", "writable": []}, self.cwd), [])

    def test_restricting_sids_carry_the_write_restricted_sid(self):
        from heads.sandbox_native import (
            WRITE_RESTRICTED_SID,
            _restricting_sids,
        )

        self.assertEqual(WRITE_RESTRICTED_SID, "S-1-5-33")
        self.assertGreaterEqual(len(_restricting_sids()), 3)

    def test_powershell_script_keeps_the_exit_code(self):
        from heads.sandbox_native import _write_powershell_script

        script = _write_powershell_script(self.root, {"command": "Write-Output hi"})
        raw = script.read_bytes()
        self.assertEqual(script.name, "run.ps1")
        self.assertTrue(raw.startswith(b"\xef\xbb\xbf"))
        text = raw.decode("utf-8-sig")
        self.assertIn("Write-Output hi", text)
        self.assertIn("exit $headsCode", text)

    def test_shell_command_matches_the_shell_kind(self):
        from heads.sandbox_native import _shell_command

        powershell = _shell_command(
            self.root / "run.ps1",
            {"shell_kind": "powershell", "shell": r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"},
        )
        self.assertIn("-File", powershell)
        self.assertIn("run.ps1", powershell)
        batch = _shell_command(
            self.root / "run.cmd", {"shell_kind": "cmd", "shell": r"C:\Windows\System32\cmd.exe"}
        )
        self.assertIn("/c", batch)
        self.assertIn("run.cmd", batch)

    def test_available_reports_a_usable_token(self):
        from heads.sandbox_native import available

        self.assertTrue(available())


class SandboxToolTests(unittest.TestCase):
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
        self.ctx = ToolContext(
            self.cwd, self.config, self.session, PermissionPolicy(self.cwd, "auto")
        )
        self.registry = default_registry(include_task=False)

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def test_shell_fails_closed_when_the_backend_is_missing(self):
        self.config.raw["sandbox"]["mode"] = "workspace"
        with patch("heads.sandbox.resolve_backend", return_value=("", "no backend")):
            result = self.registry.run("shell", {"command": "echo hi"}, self.ctx)
        self.assertTrue(result.is_error)
        self.assertIn("sandbox backend unavailable", result.text)

    def test_shell_reports_the_active_sandbox(self):
        fake = Plan(
            argv=[sys.executable, "-c", "print('hi')"],
            cwd=self.cwd,
            backend="bwrap",
            mode="workspace",
            network=False,
        )
        with patch("heads.tools.shell.sandbox_plan", return_value=fake):
            result = self.registry.run("shell", {"command": "echo hi"}, self.ctx)
        self.assertFalse(result.is_error, result.text)
        self.assertIn("bwrap", result.display)
        self.assertIn("sandbox: bwrap", result.detail)
        self.assertEqual(result.data["sandbox"], "bwrap")

    def test_config_rejects_unknown_sandbox_mode(self):
        path = self.root / "bad.json"
        path.write_text('{"sandbox": {"mode": "everything"}}', encoding="utf-8")
        with self.assertRaises(ConfigError):
            Config.load(self.cwd, config_path=path)

    def test_config_rejects_unknown_backend(self):
        path = self.root / "bad.json"
        path.write_text('{"sandbox": {"backend": "firejail"}}', encoding="utf-8")
        with self.assertRaises(ConfigError):
            Config.load(self.cwd, config_path=path)


if __name__ == "__main__":
    unittest.main()
