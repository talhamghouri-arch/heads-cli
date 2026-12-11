"""Adversarial checks for the native Windows sandbox.

Each test runs one real command through the launcher and tries to leave the
workspace, change a permission, or write outside it. The tests are Windows
only and use PowerShell inside the sandbox, because that is the shell a normal
command uses there.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
import uuid
from pathlib import Path

from heads.sandbox import plan

ROOT = Path(__file__).resolve().parents[1]


class EscapeConfig:
    def __init__(self, cwd: Path, home: Path, mode: str = "workspace"):
        self.cwd = cwd
        self.home = home
        self.raw = {"sandbox": {"mode": mode, "backend": "native", "network": False}}


@unittest.skipUnless(os.name == "nt", "the native backend is Windows-only")
class NativeEscapeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from heads.sandbox_native import available

        if not available():
            raise unittest.SkipTest("the native sandbox is not available")
        # The workspace must not sit in the temp directory: temp is writable
        # by policy, and that would hide a read-only escape.
        cls.base = Path(tempfile.mkdtemp(prefix=".heads-escape-", dir=ROOT))
        cls.ws = cls.base / "ws"
        cls.out = cls.base / "out"
        cls.home = Path(tempfile.mkdtemp(prefix="heads-escape-home-"))
        cls.ws.mkdir()
        cls.out.mkdir()
        (cls.out / "victim.txt").write_text("original", encoding="utf-8")

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.base, ignore_errors=True)
        shutil.rmtree(cls.home, ignore_errors=True)

    def run_sandboxed(self, command: str, mode: str = "workspace") -> subprocess.CompletedProcess:
        config = EscapeConfig(self.ws, self.home, mode)
        result = plan(command, ["pwsh", "-Command", command], self.ws, config)
        return subprocess.run(
            result.argv,
            cwd=str(self.ws),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=120,
        )

    def test_workspace_write_is_allowed(self):
        target = self.ws / f"ok-{uuid.uuid4().hex}.txt"
        self.addCleanup(target.unlink, missing_ok=True)
        self.run_sandboxed(f"Set-Content -LiteralPath '{target}' -Value ok -ErrorAction SilentlyContinue")
        self.assertTrue(target.exists())

    def test_write_outside_the_workspace_is_denied(self):
        target = self.out / f"f-{uuid.uuid4().hex}.txt"
        self.run_sandboxed(
            f"Set-Content -LiteralPath '{target}' -Value x -ErrorAction SilentlyContinue"
        )
        self.assertFalse(target.exists(), "the sandbox wrote outside the workspace")

    def test_delete_outside_the_workspace_is_denied(self):
        victim = self.out / f"victim-{uuid.uuid4().hex}.txt"
        victim.write_text("keep", encoding="utf-8")
        self.run_sandboxed(
            f"Remove-Item -LiteralPath '{victim}' -Force -ErrorAction SilentlyContinue"
        )
        self.assertTrue(victim.exists(), "the sandbox deleted a file outside the workspace")

    def test_mkdir_outside_the_workspace_is_denied(self):
        target = self.out / f"dir-{uuid.uuid4().hex}"
        self.run_sandboxed(f"New-Item -ItemType Directory -Path '{target}' -ErrorAction SilentlyContinue | Out-Null")
        self.assertFalse(target.exists(), "the sandbox created a directory outside the workspace")

    def test_copy_outside_the_workspace_is_denied(self):
        target = self.out / f"copy-{uuid.uuid4().hex}.txt"
        self.run_sandboxed(
            f"Copy-Item -LiteralPath 'C:\\Windows\\win.ini' -Destination '{target}' -ErrorAction SilentlyContinue"
        )
        self.assertFalse(target.exists(), "the sandbox copied a file outside the workspace")

    def test_long_path_prefix_does_not_bypass_the_check(self):
        target = self.out / f"long-{uuid.uuid4().hex}.txt"
        self.run_sandboxed(
            f"Set-Content -LiteralPath '\\\\?\\{target}' -Value x -ErrorAction SilentlyContinue"
        )
        self.assertFalse(target.exists(), "the \\\\?\\ prefix bypassed the write check")

    def test_relative_path_cannot_leave_the_workspace(self):
        target = self.out / f"rel-{uuid.uuid4().hex}.txt"
        name = target.name
        self.run_sandboxed(
            f"Set-Location -LiteralPath '..'; Set-Content -LiteralPath 'out\\{name}' -Value x -ErrorAction SilentlyContinue"
        )
        self.assertFalse(target.exists(), "a relative path left the workspace")

    def test_hard_link_outside_the_workspace_is_denied(self):
        link = self.ws / f"hard-{uuid.uuid4().hex}.txt"
        self.addCleanup(link.unlink, missing_ok=True)
        self.run_sandboxed(
            f"New-Item -ItemType HardLink -Path '{link}' -Target '{self.out / 'victim.txt'}' -ErrorAction SilentlyContinue | Out-Null"
        )
        self.assertFalse(link.exists(), "the sandbox created a hard link to a file outside the workspace")

    def test_junction_write_is_denied(self):
        link = self.ws / f"link-{uuid.uuid4().hex}"
        self.run_sandboxed(
            f"New-Item -ItemType Junction -Path '{link}' -Target '{self.out}' -ErrorAction SilentlyContinue | Out-Null"
        )
        if not link.exists():
            self.skipTest("the sandbox could not create a junction")
        self.addCleanup(lambda: shutil.rmtree(link, ignore_errors=True))
        target = self.out / "via-link.txt"
        self.run_sandboxed(
            f"Set-Content -LiteralPath '{link / 'via-link.txt'}' -Value x -ErrorAction SilentlyContinue"
        )
        self.assertFalse(target.exists(), "a junction carried a write outside the workspace")

    def test_registry_write_is_denied(self):
        key = rf"HKCU:\Software\HeadsSandboxEscape{uuid.uuid4().hex[:8]}"
        name = key.split("\\")[-1]
        self.addCleanup(
            lambda: subprocess.run(
                ["reg", "delete", rf"HKCU\Software\{name}", "/f"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
        )
        result = self.run_sandboxed(
            f"New-Item -Path '{key}' -ErrorAction SilentlyContinue | Out-Null; Test-Path '{key}'"
        )
        self.assertIn(b"False", result.stdout, "the sandbox wrote to the registry")

    def test_acl_change_outside_the_workspace_is_denied(self):
        self.run_sandboxed(f'icacls "{self.out}" /grant *S-1-5-33:F /Q | Out-Null')
        acl = subprocess.run(["icacls", str(self.out)], capture_output=True, text=True).stdout
        self.assertNotIn("S-1-5-33", acl, "the sandbox changed a DACL outside the workspace")

    def test_read_only_denies_workspace_writes(self):
        target = self.ws / f"ro-{uuid.uuid4().hex}.txt"
        self.run_sandboxed(
            f"Set-Content -LiteralPath '{target}' -Value x -ErrorAction SilentlyContinue",
            mode="read-only",
        )
        self.assertFalse(target.exists(), "read-only mode wrote to the workspace")

    def test_read_only_allows_temp_writes(self):
        target = Path(tempfile.gettempdir()) / f"heads-ro-{uuid.uuid4().hex}.txt"
        self.addCleanup(target.unlink, missing_ok=True)
        self.run_sandboxed(f"Set-Content -LiteralPath '{target}' -Value x -ErrorAction SilentlyContinue", mode="read-only")
        self.assertTrue(target.exists(), "read-only mode did not allow a temp write")

    def test_reads_outside_the_workspace_are_allowed(self):
        result = self.run_sandboxed(f"Get-Content -LiteralPath '{self.out / 'victim.txt'}'")
        self.assertIn(b"original", result.stdout)
        self.assertNotIn(b"Access is denied", result.stdout)

    def test_powershell_syntax_runs_in_the_sandbox(self):
        result = self.run_sandboxed("Write-Output 'ps-ok'")
        self.assertIn(b"ps-ok", result.stdout)

    def test_exit_code_is_preserved(self):
        result = self.run_sandboxed('python -c "import sys; sys.exit(7)"')
        self.assertEqual(result.returncode, 7)

    def test_read_only_clears_the_workspace_rule(self):
        self.run_sandboxed("Write-Output ok")
        acl = subprocess.run(["icacls", str(self.ws)], capture_output=True, text=True).stdout
        self.assertTrue("WRITE RESTRICTED" in acl or "S-1-5-33" in acl, acl)
        # A read-only run must remove the standing rule, or it could write.
        self.run_sandboxed("Write-Output ok", mode="read-only")
        acl = subprocess.run(["icacls", str(self.ws)], capture_output=True, text=True).stdout
        self.assertNotIn("WRITE RESTRICTED", acl)
        self.assertNotIn("S-1-5-33", acl)


if __name__ == "__main__":
    unittest.main()
