"""API-key detection, verification, and persistence tests."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from heads.apikey import (
    candidate_providers,
    detect_provider,
    probe_provider,
    remove_all_api_keys,
    remove_api_key,
    save_api_key,
    saved_key_providers,
)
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
            "AQ.Ab8RN6ExampleKey": ["google"],
            "tgp_v1_abc": ["together"],
            "fw_abc": ["fireworks"],
            "pplx-abc": ["perplexity"],
            "csk-abc": ["cerebras"],
            "nvapi-abc": ["nvidia"],
            "sk-proj-abc": ["openai"],
            "sk-svcacct-abc": ["openai"],
            "0123456789abcdef0123456789abcdef.abcdef1234567890": ["glm"],
        }
        for key, expected in cases.items():
            self.assertEqual(candidate_providers(key), expected, key)

    def test_bare_sk_requires_an_explicit_provider(self):
        self.assertEqual(candidate_providers("sk-abc123"), [])

    def test_unknown_key_requires_an_explicit_provider(self):
        self.assertEqual(candidate_providers("plain-key-value"), [])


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

    def test_unknown_key_is_not_sent_to_any_provider(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = load_config(tmp)
            calls: list[str] = []

            def probe(cfg, name, key, timeout):
                calls.append(name)
                return True, "accepted"

            name, attempts = detect_provider(config, "plain-key", probe=probe)
        self.assertIsNone(name)
        self.assertEqual(attempts, [])
        self.assertEqual(calls, [])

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
            with mock.patch.dict(os.environ, {"HEADS_HOME": str(home), "HEADS_CREDENTIAL_STORE": "file"}, clear=True):
                (Path(tmp) / "work").mkdir()
                config = Config.load(Path(tmp) / "work")
                location = save_api_key(config, "anthropic", "new-key")
                path = Path(location)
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
            with mock.patch.dict(os.environ, {"HEADS_HOME": str(home), "HEADS_CREDENTIAL_STORE": "file"}, clear=True):
                (Path(tmp) / "work").mkdir()
                config = Config.load(Path(tmp) / "work")
                path = Path(save_api_key(config, "anthropic", "secret"))
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)


    def test_os_store_save_removes_plaintext_and_keeps_settings(self):
        import heads.apikey as apikey_module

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
            with mock.patch.dict(
                os.environ,
                {"HEADS_HOME": str(home), "HEADS_CREDENTIAL_STORE": "auto"},
                clear=True,
            ):
                (Path(tmp) / "work").mkdir()
                config = Config.load(Path(tmp) / "work")
                with mock.patch.object(apikey_module, "save_secret", return_value="Test OS store"):
                    location = save_api_key(config, "anthropic", "new-key")
                data = json.loads((home / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(location, "Test OS store")
        self.assertNotIn("api_key", data["providers"]["anthropic"])
        self.assertEqual(data["providers"]["anthropic"]["model"], "claude-sonnet-4-5")
        self.assertEqual(data["providers"]["openai"]["api_key"], "keep-me")


class RemoveTests(unittest.TestCase):
    def load(self, tmp: str, providers: dict) -> tuple[Config, Path]:
        home = Path(tmp) / "home"
        home.mkdir()
        (home / "config.json").write_text(json.dumps({"providers": providers}), encoding="utf-8")
        with mock.patch.dict(
            os.environ,
            {"HEADS_HOME": str(home), "HEADS_CREDENTIAL_STORE": "file"},
            clear=True,
        ):
            (Path(tmp) / "work").mkdir()
            return Config.load(Path(tmp) / "work"), home

    def test_saved_providers_lists_only_providers_with_saved_keys(self):
        with tempfile.TemporaryDirectory() as tmp:
            config, _ = self.load(
                tmp,
                {
                    "openrouter": {"api_key": "sk-or-v1-x"},
                    "groq": {"api_key": "gsk_x"},
                    "google": {"api_key": "AIzaX"},
                    "openai": {"model": "gpt-4o"},
                },
            )
            self.assertEqual(saved_key_providers(config), ["openrouter", "groq", "google"])

    def test_remove_one_keeps_other_providers_and_settings(self):
        with tempfile.TemporaryDirectory() as tmp:
            config, home = self.load(
                tmp,
                {
                    "groq": {"api_key": "gsk_x", "model": "llama"},
                    "google": {"api_key": "AIzaX"},
                },
            )
            self.assertTrue(remove_api_key(config, "groq"))
            data = json.loads((home / "config.json").read_text(encoding="utf-8"))
            self.assertEqual(data["providers"]["groq"], {"model": "llama"})
            self.assertEqual(data["providers"]["google"]["api_key"], "AIzaX")
            self.assertEqual(saved_key_providers(config), ["google"])

    def test_remove_keeps_non_key_settings(self):
        with tempfile.TemporaryDirectory() as tmp:
            config, home = self.load(
                tmp,
                {"groq": {"api_key": "gsk_x", "model": "llama"}},
            )
            self.assertTrue(remove_api_key(config, "groq"))
            data = json.loads((home / "config.json").read_text(encoding="utf-8"))
            self.assertEqual(data["providers"]["groq"], {"model": "llama"})

    def test_remove_all_clears_every_saved_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            config, home = self.load(
                tmp,
                {
                    "openrouter": {"api_key": "sk-or-v1-x"},
                    "groq": {"api_key": "gsk_x"},
                    "google": {"api_key": "AIzaX"},
                },
            )
            removed = remove_all_api_keys(config)
            data = json.loads((home / "config.json").read_text(encoding="utf-8"))
            self.assertEqual(removed, ["openrouter", "groq", "google"])
            self.assertEqual(saved_key_providers(config), [])
            self.assertEqual(data["providers"], {})

    def test_remove_without_saved_key_returns_false(self):
        with tempfile.TemporaryDirectory() as tmp:
            config, _ = self.load(tmp, {})
            self.assertFalse(remove_api_key(config, "groq"))


if __name__ == "__main__":
    unittest.main()
