"""Cross-provider model discovery tests."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from heads.config import Config
from heads.models import collect_models, is_chat_model, provider_names
from tests.helpers import FakeOpenAIServer


def load_config(tmp: str) -> tuple[Config, Path]:
    """Build a config in a scratch home, returning it with that home path.

    The environment is restored before tests call ``collect_models``, so each
    test re-enters ``isolated(home)`` around the call. Otherwise a key exported
    in the developer's shell would be picked up as a real provider credential.
    """
    cwd = Path(tmp) / "work"
    cwd.mkdir()
    home = Path(tmp) / "home"
    with isolated(home):
        return Config.load(cwd), home


def isolated(home: Path):
    return mock.patch.dict(os.environ, {"HEADS_HOME": str(home)}, clear=True)


class ProviderOrderTests(unittest.TestCase):
    def test_active_provider_comes_first(self):
        with tempfile.TemporaryDirectory() as tmp:
            config, _ = load_config(tmp)
            names = provider_names(config, "anthropic")
        self.assertEqual(names[0], "anthropic")
        self.assertIn("openai", names)


class ChatFilterTests(unittest.TestCase):
    def test_audio_and_guard_models_are_not_selectable(self):
        for model in ("whisper-large-v3", "playai-tts", "canopylabs/orpheus-v1-english"):
            self.assertFalse(is_chat_model(model), model)
        for model in ("meta-llama/llama-prompt-guard-2-22m", "openai/gpt-oss-safeguard-20b"):
            self.assertFalse(is_chat_model(model), model)

    def test_chat_models_are_kept(self):
        for model in ("openai/gpt-oss-120b", "qwen/qwen3.8-27b", "claude-sonnet-4-5", "gpt-4o"):
            self.assertTrue(is_chat_model(model), model)


class CollectTests(unittest.TestCase):
    def test_lists_models_from_every_provider_even_when_one_fails(self):
        with FakeOpenAIServer([]) as good, FakeOpenAIServer([], get_status=404) as bad:
            with tempfile.TemporaryDirectory() as tmp:
                config, home = load_config(tmp)
                config.raw["routing"]["providers"] = ["alpha", "beta"]
                config.raw["providers"] = {
                    "alpha": {
                        "type": "openai",
                        "base_url": good.base_url,
                        "model": "fake-model",
                        "api_key_env": "",
                    },
                    "beta": {
                        "type": "openai",
                        "base_url": bad.base_url,
                        "model": "gone",
                        "api_key_env": "",
                    },
                }
                with isolated(home):
                    catalog = collect_models(config, "alpha")
        self.assertEqual([row[0] for row in catalog.choices], ["alpha", "alpha"])
        self.assertEqual({row[1] for row in catalog.choices}, {"fake-model", "other-model"})
        self.assertEqual([row[0] for row in catalog.failures], ["beta"])
        self.assertIn("404", catalog.failures[0][1])

    def test_non_chat_models_are_hidden_from_the_list(self):
        models = ["gpt-4o", "whisper-large-v3", "playai-tts", "text-embedding-3-small", "qwen3-32b"]
        with FakeOpenAIServer([], models=models) as server:
            with tempfile.TemporaryDirectory() as tmp:
                config, home = load_config(tmp)
                config.raw["routing"]["providers"] = ["alpha"]
                config.raw["providers"] = {
                    "alpha": {
                        "type": "openai",
                        "base_url": server.base_url,
                        "model": "gpt-4o",
                        "api_key_env": "",
                    }
                }
                with isolated(home):
                    catalog = collect_models(config, "alpha")
        self.assertEqual({row[1] for row in catalog.choices}, {"gpt-4o", "qwen3-32b"})

    def test_provider_without_a_key_is_reported_as_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            config, home = load_config(tmp)
            config.raw["routing"]["providers"] = ["paid"]
            config.raw["providers"] = {
                "paid": {
                    "type": "openai",
                    "base_url": "https://api.example.invalid/v1",
                    "model": "m",
                    "api_key_env": "HEADS_TEST_MISSING_KEY",
                }
            }
            with isolated(home):
                catalog = collect_models(config, "paid")
        self.assertEqual(catalog.choices, [])
        self.assertEqual(catalog.failures, [])
        self.assertEqual(catalog.skipped, [("paid", "no API key")])

    def test_unlisted_local_providers_are_not_probed(self):
        with FakeOpenAIServer([]) as server:
            with tempfile.TemporaryDirectory() as tmp:
                config, home = load_config(tmp)
                config.raw["routing"]["providers"] = []
                config.raw["providers"] = {
                    "openai": {
                        "type": "openai",
                        "base_url": server.base_url,
                        "model": "fake-model",
                        "api_key_env": "",
                    }
                }
                # Ollama/LM Studio are in the default catalog but not running
                # and not listed, so they must not add connection errors.
                with isolated(home):
                    catalog = collect_models(config, "openai")
        self.assertTrue(catalog.choices)
        self.assertTrue(all(row[0] == "openai" for row in catalog.choices))
        self.assertFalse(any(name in ("ollama", "lmstudio", "llamacpp") for name, _ in catalog.failures))
        self.assertFalse(any(name in ("ollama", "lmstudio", "llamacpp") for name, _ in catalog.skipped))


if __name__ == "__main__":
    unittest.main()
