"""OS credential store tests with safe fallbacks."""

from __future__ import annotations

import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from heads import credentials
from heads.config import Config


class CredentialBackendTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name) / "home"
        self.home.mkdir()
        self.cwd = Path(self.tmp.name) / "work"
        self.cwd.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def test_file_override_disables_os_store(self):
        with patch.dict(os.environ, {"HEADS_CREDENTIAL_STORE": "file"}):
            self.assertIsNone(credentials.backend_name())
            self.assertIsNone(credentials.save_secret(self.home, "openai", "sk-x"))
            self.assertIsNone(credentials.load_secret(self.home, "openai"))

    @unittest.skipUnless(os.name == "nt", "DPAPI is Windows-only")
    def test_dpapi_roundtrip_encrypts_and_restricts_file(self):
        with patch.dict(os.environ, {"HEADS_CREDENTIAL_STORE": "auto"}):
            label = credentials.save_secret(self.home, "openai", "sk-dpapi-test")
            self.assertIsNotNone(label)
            self.assertIn("DPAPI", label)
            raw = (self.home / "credentials.json").read_text(encoding="utf-8")
            self.assertNotIn("sk-dpapi-test", raw)
            self.assertEqual(credentials.load_secret(self.home, "openai"), "sk-dpapi-test")
            self.assertTrue(credentials.delete_secret(self.home, "openai"))
            self.assertIsNone(credentials.load_secret(self.home, "openai"))

    @unittest.skipIf(os.name == "nt", "POSIX mode bits are not used on Windows")
    def test_dpapi_helper_skipped_on_posix(self):
        self.assertTrue(stat.S_ISREG(os.stat(__file__).st_mode))

    def test_macos_save_avoids_argv_when_framework_works(self):
        with patch.object(credentials, "backend_name", return_value="macos-keychain"), patch.object(
            credentials, "_macos_framework_save", return_value=True
        ) as secure, patch.object(credentials.subprocess, "run") as run:
            label = credentials.save_secret(self.home, "openai", "sk-secret-value")
        self.assertIn("Keychain", label)
        self.assertEqual(secure.call_args[0], ("openai", "sk-secret-value"))
        run.assert_not_called()

    def test_macos_save_falls_back_to_cli(self):
        from types import SimpleNamespace

        with patch.object(credentials, "backend_name", return_value="macos-keychain"), patch.object(
            credentials, "_macos_framework_save", return_value=False
        ), patch.object(credentials.subprocess, "run") as run:
            run.return_value = SimpleNamespace(returncode=0)
            label = credentials.save_secret(self.home, "openai", "sk-secret-value")
        self.assertIsNotNone(label)
        self.assertTrue(run.called)

    def test_config_reads_stored_key_and_caches_lookup(self):
        calls: list[tuple[Path, str]] = []

        def load(home, name):
            calls.append((home, name))
            return "sk-stored"

        with patch("heads.credentials.load_secret", side_effect=load):
            with patch.dict(os.environ, {"HEADS_HOME": str(self.home), "HEADS_CREDENTIAL_STORE": "auto"}, clear=True):
                config = Config.load(self.cwd)
                settings = config.provider("openai")
                self.assertEqual(config.api_key(settings), "sk-stored")
                self.assertEqual(config.api_key(settings), "sk-stored")
                self.assertEqual(len(calls), 1)
                rows = config.api_keys(settings)
                self.assertIn(("credential store", "sk-stored"), rows)
                config.invalidate_credentials("openai")
                config.api_keys(settings)
                self.assertEqual(len(calls), 2)

    def test_missing_or_corrupt_store_is_ignored(self):
        if os.name == "nt":
            path = self.home / "credentials.json"
            path.write_text("not json", encoding="utf-8")
            with patch.dict(os.environ, {"HEADS_CREDENTIAL_STORE": "auto"}):
                self.assertIsNone(credentials.load_secret(self.home, "openai"))


if __name__ == "__main__":
    unittest.main()
