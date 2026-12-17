"""API-key detection, verification, and persistence tests."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from heads.apikey import candidate_providers, detect_provider, probe_provider, save_api_key
from heads.config import Config
from tests.helpers import FakeOpenAIServer


def load_config(tmp: str) -> Config:
    cwd = Path(tmp) / "work"
    cwd.mkdir()
    home = Path(tmp) / "home"
    with mock.patch.dict(os.environ, {"HEADS_HOME": str(home)}, clear=True):
        return Config.load(cwd)


class CandidateTests(unittest.TestCase):
    def test_known_prefixes_identify_the_issuer(self):
        cases = {
            "sk-ant-api03-abc": ["anthropic"],
            "sk-or-v1-abc": ["openrouter"],
            "gsk_abc": ["groq"],
            "xai-abc": ["grok"],
            "AIzaSyABC": ["google"],
            "sk-proj-abc": ["openai"],
            "sk-svcacct-abc": ["openai"],
            "0123456789abcdef0123456789abcdef.abcdef1234567890": ["glm"],
        }
        for key, expected in cases.items():
            self.assertEqual(candidate_providers(key), expected, key)

    def test_bare_sk_checks_openai_then_qwen(self):
        self.assertEqual(candidate_providers("sk-abc123"), ["openai", "qwen"])

    def test_unknown_key_falls_back_to_hosted_providers(self):
        names = candidate_providers("plain-key-value")
        self.assertEqual(names[0], "openai")
        self.assertIn("anthropic", names)
        self.assertNotIn("ollama", names)
        self.assertNotIn("lmstudio", names)


class DetectTests(unittest.TestCase):
    def test_first_accepting_candidate_wins_in_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = load_config(tmp)
            calls: list[str] = []

            def probe(cfg, name, key, timeout):
                calls.append(name)
                return name == "anthropic", "accepted" if name == "anthropic" else "401"

            name, attempts = detect_provider(
                config, "plain-key", names=["openai", "anthropic"], probe=probe
            )
        self.assertEqual(name, "anthropic")
        self.assertEqual([row[0] for row in attempts], ["openai", "anthropic"])
        self.assertEqual(len(calls), 2)

    def test_preference_limits_the_probe(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = load_config(tmp)
            calls: list[str] = []

            def probe(cfg, name, key, timeout):
                calls.append(name)
                return True, "accepted"

            name, _ = detect_provider(config, "key", preferred="anthropic", probe=probe)
        self.assertEqual(name, "anthropic")
        self.assertEqual(calls, ["anthropic"])

    def test_every_rejection_is_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = load_config(tmp)

            def probe(cfg, name, key, timeout):
                return False, "401 invalid key"

            name, attempts = detect_provider(
                config, "key", names=["openai", "anthropic"], probe=probe
            )
        self.assertIsNone(name)
        self.assertEqual([row[0] for row in attempts], ["openai", "anthropic"])
        self.assertTrue(all(not row[1] for row in attempts))
        self.assertTrue(all(row[2] == "401 invalid key" for row in attempts))

    def test_live_openai_compatible_probe(self):
        with FakeOpenAIServer([]) as server:
            with tempfile.TemporaryDirectory() as tmp:
                config = load_config(tmp)
                config.raw["providers"]["fake-live"] = {
                    "type": "openai",
                    "base_url": server.base_url,
                    "model": "fake-model",
                    "api_key_env": "",
                }
                ok, message = probe_provider(config, "fake-live", "sk-test", timeout=5)
        self.assertTrue(ok, message)


class SaveTests(unittest.TestCase):
    def test_merges_and_keeps_other_settings(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            home.mkdir()
            (home / "config.json").write_text(
                json.dumps(
                    {
                        "providers": {
                            "anthropic": {"api_key": "old", "model": "claude-sonnet-4-5"},
                            "openai": {"api_key": "keep-me"},
                        }
                    }
                ),
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {"HEADS_HOME": str(home)}, clear=True):
                (Path(tmp) / "work").mkdir()
                config = Config.load(Path(tmp) / "work")
                path = save_api_key(config, "anthropic", "new-key")
            data = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(data["providers"]["anthropic"]["api_key"], "new-key")
        self.assertEqual(data["providers"]["anthropic"]["model"], "claude-sonnet-4-5")
        self.assertEqual(data["providers"]["openai"]["api_key"], "keep-me")

    def test_saved_key_is_private_to_the_user(self):
        if os.name == "nt":
            self.skipTest("POSIX mode bits are not used on Windows")
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            home.mkdir()
            with mock.patch.dict(os.environ, {"HEADS_HOME": str(home)}, clear=True):
                (Path(tmp) / "work").mkdir()
                config = Config.load(Path(tmp) / "work")
                path = save_api_key(config, "anthropic", "secret")
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)


if __name__ == "__main__":
    unittest.main()
