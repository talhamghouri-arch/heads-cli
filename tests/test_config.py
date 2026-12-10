"""Config layering and provider resolution tests."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from heads.config import Config, ConfigError, example_config


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.cwd = self.root / "project"
        self.home = self.root / "home"
        self.cwd.mkdir()
        self.home.mkdir()
        self.env = patch.dict(os.environ, {"HEADS_HOME": str(self.home)}, clear=False)
        self.env.start()
        for key in ("HEADS_PROVIDER", "HEADS_MODEL", "HEADS_BASE_URL", "HEADS_MODE", "HEADS_TOOL_PROTOCOL", "HEADS_API_KEY"):
            os.environ.pop(key, None)

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def test_defaults(self):
        config = Config.load(self.cwd)
        self.assertEqual(config.mode, "ask")
        settings = config.provider()
        self.assertEqual(settings.name, "openai")
        self.assertEqual(settings.kind, "openai")
        self.assertEqual(settings.model, "gpt-4o-mini")
        self.assertEqual(settings.tool_protocol, "native")

    def test_user_and_project_layers(self):
        self.home.joinpath("config.json").write_text(
            json.dumps({"model": "user-model", "ui": {"color": False}}), encoding="utf-8"
        )
        (self.cwd / ".heads").mkdir()
        (self.cwd / ".heads" / "config.json").write_text(
            json.dumps({"model": "project-model", "providers": {"special": {"type": "openai", "base_url": "http://127.0.0.1:1234/v1", "model": "special-model", "api_key_env": ""}}}),
            encoding="utf-8",
        )
        config = Config.load(self.cwd)
        self.assertEqual(config.provider().model, "project-model")
        self.assertEqual(config.ui["color"], False)
        special = config.provider("special")
        self.assertEqual(special.model, "special-model")
        self.assertEqual(special.api_key_env, "")
        self.assertTrue(special.is_local)
        self.assertIn("special", config.redacted()["providers"])

    def test_explicit_config_wins_over_project(self):
        (self.cwd / ".heads").mkdir()
        (self.cwd / ".heads" / "config.json").write_text(json.dumps({"model": "project"}), encoding="utf-8")
        extra = self.root / "extra.json"
        extra.write_text(json.dumps({"model": "explicit"}), encoding="utf-8")
        config = Config.load(self.cwd, config_path=extra)
        self.assertEqual(config.provider().model, "explicit")
        self.assertEqual(len(config.loaded_files), 2)

    def test_environment_overrides(self):
        os.environ["HEADS_PROVIDER"] = "ollama"
        os.environ["HEADS_MODEL"] = "env-model"
        os.environ["HEADS_MODE"] = "auto"
        config = Config.load(self.cwd)
        self.assertEqual(config.mode, "auto")
        settings = config.provider()
        self.assertEqual(settings.name, "ollama")
        self.assertEqual(settings.model, "env-model")
        self.assertEqual(settings.tool_protocol, "prompted")

    def test_unknown_provider(self):
        config = Config.load(self.cwd)
        with self.assertRaises(ConfigError):
            config.provider("does-not-exist")
        with self.assertRaises(ConfigError):
            config.provider("openai", protocol="weird")

    def test_cli_overrides_provider(self):
        config = Config.load(self.cwd)
        settings = config.provider(name="ollama", model="override", base_url="http://127.0.0.1:9999/v1", protocol="native")
        self.assertEqual(settings.kind, "openai")
        self.assertEqual(settings.model, "override")
        self.assertTrue(settings.is_local)
        self.assertEqual(settings.tool_protocol, "native")
        with self.assertRaises(ConfigError):
            config.provider("anthropic", base_url="not-a-url")

    def test_api_key_resolution(self):
        config = Config.load(self.cwd)
        settings = config.provider("openai")
        with patch.dict(os.environ, {"OPENAI_API_KEY": "sk-test"}, clear=False):
            self.assertEqual(config.api_key(settings), "sk-test")
        with patch.dict(os.environ, {"HEADS_API_KEY": "global"}, clear=False):
            os.environ.pop("OPENAI_API_KEY", None)
            self.assertEqual(config.api_key(settings), "global")
        local = config.provider("ollama")
        with patch.dict(os.environ, {"HEADS_API_KEY": "global"}, clear=False):
            self.assertIsNone(config.api_key(local))

    def test_invalid_mode(self):
        os.environ["HEADS_MODE"] = "banana"
        with self.assertRaises(ConfigError):
            Config.load(self.cwd)

    def test_example_config_is_valid_json(self):
        data = json.loads(example_config())
        self.assertIn("providers", data)

    def test_example_config_file_matches_the_generator(self):
        # /config init writes example_config(); the checked-in file must stay
        # identical so copying it gives exactly the same starting point.
        path = Path(__file__).resolve().parents[1] / "config.example.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(data, json.loads(example_config()))

    def test_config_path_missing(self):
        with self.assertRaises(ConfigError):
            Config.load(self.cwd, config_path=self.root / "nope.json")


class ProviderCatalogTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.cwd = self.root / "project"
        self.home = self.root / "home"
        self.cwd.mkdir()
        self.home.mkdir()
        self.env = patch.dict(os.environ, {"HEADS_HOME": str(self.home)}, clear=True)
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def test_builtin_catalog(self):
        config = Config.load(self.cwd)
        expected = {
            "openai": "https://api.openai.com/v1",
            "anthropic": "https://api.anthropic.com",
            "grok": "https://api.x.ai/v1",
            "openrouter": "https://openrouter.ai/api/v1",
            "groq": "https://api.groq.com/openai/v1",
            "google": "https://generativelanguage.googleapis.com/v1beta/openai",
            "qwen": "https://dashscope-intl.aliyuncs.com/compatible-mode/v1",
            "glm": "https://api.z.ai/api/paas/v4",
            "ollama": "http://127.0.0.1:11434/v1",
            "lmstudio": "http://127.0.0.1:1234/v1",
        }
        for name, base_url in expected.items():
            settings = config.provider(name)
            self.assertEqual(settings.name, name)
            self.assertEqual(settings.base_url, base_url)
            self.assertTrue(settings.model)
            if name == "anthropic":
                self.assertEqual(settings.kind, "anthropic")
            else:
                self.assertEqual(settings.kind, "openai")
        self.assertEqual(config.provider("lmstudio").tool_protocol, "prompted")

    def test_aliases(self):
        config = Config.load(self.cwd)
        self.assertEqual(config.provider("claude").name, "anthropic")
        self.assertEqual(config.provider("gemini").name, "google")
        self.assertEqual(config.provider("zai").name, "glm")
        self.assertEqual(config.provider("lm-studio").name, "lmstudio")

    def test_is_local_uses_parsed_hostname(self):
        config = Config.load(self.cwd)
        self.assertTrue(config.provider("openai", base_url="http://localhost:8080/v1").is_local)
        self.assertTrue(config.provider("openai", base_url="http://127.0.0.1:8080/v1").is_local)
        self.assertTrue(config.provider("openai", base_url="http://[::1]:8080/v1").is_local)
        self.assertTrue(config.provider("openai", base_url="http://box.localhost:8080/v1").is_local)
        self.assertFalse(config.provider("openai", base_url="http://localhost.evil.com/v1").is_local)
        self.assertFalse(config.provider("openai", base_url="http://127.0.0.1.evil.com/v1").is_local)

    def test_api_key_order_and_deduplication(self):
        self.home.joinpath("config.json").write_text(
            json.dumps(
                {
                    "providers": {
                        "openai": {
                            "api_key": "literal",
                            "api_keys": ["second", "literal"],
                            "api_key_env": "PRIMARY_KEY",
                            "api_key_envs": ["ALT_KEY"],
                        }
                    }
                }
            ),
            encoding="utf-8",
        )
        os.environ["PRIMARY_KEY"] = "primary"
        os.environ["ALT_KEY"] = "alternate"
        config = Config.load(self.cwd)
        settings = config.provider("openai")
        rows = config.api_keys(settings)
        self.assertEqual([key for _, key in rows], ["literal", "second", "alternate", "primary"])
        self.assertEqual(config.api_key(settings), "literal")

    def test_fallback_does_not_inherit_primary_overrides(self):
        self.home.joinpath("config.json").write_text(
            json.dumps(
                {
                    "provider": "openai",
                    "model": "primary-model",
                    "base_url": "http://127.0.0.1:9999/v1",
                    "api_key": "primary-key",
                }
            ),
            encoding="utf-8",
        )
        config = Config.load(self.cwd)
        primary = config.provider()
        self.assertEqual(primary.model, "primary-model")
        fallback = config.provider("anthropic", inherit_model=False, inherit_base=False, inherit_key=False)
        self.assertEqual(fallback.model, "claude-sonnet-4-5")
        self.assertEqual(fallback.base_url, "https://api.anthropic.com")
        self.assertIsNone(fallback.api_key)

    def test_routing_order_auto_detects_credentials(self):
        os.environ["OPENAI_API_KEY"] = "openai-key"
        os.environ["ANTHROPIC_API_KEY"] = "anthropic-key"
        os.environ["GROQ_API_KEY"] = "groq-key"
        config = Config.load(self.cwd)
        order = config.routing_order("openai")
        self.assertEqual(order, ["openai", "anthropic", "groq"])
        self.assertNotIn("ollama", order)

    def test_routing_order_explicit_and_disabled(self):
        self.home.joinpath("config.json").write_text(
            json.dumps({"routing": {"providers": ["grok"]}}), encoding="utf-8"
        )
        config = Config.load(self.cwd)
        self.assertEqual(config.routing_order("openai"), ["openai", "grok"])

        self.home.joinpath("config.json").write_text(
            json.dumps({"routing": {"enabled": False, "providers": ["grok"]}}), encoding="utf-8"
        )
        config = Config.load(self.cwd)
        self.assertEqual(config.routing_order("openai"), ["openai"])

    def test_routing_rejects_unknown_provider_and_bad_limits(self):
        self.home.joinpath("config.json").write_text(
            json.dumps({"routing": {"providers": ["nope"]}}), encoding="utf-8"
        )
        config = Config.load(self.cwd)
        with self.assertRaises(ConfigError):
            config.routing_order("openai")

        self.home.joinpath("config.json").write_text(
            json.dumps({"routing": {"cooldown": -1}}), encoding="utf-8"
        )
        with self.assertRaises(ConfigError):
            Config.load(self.cwd)


if __name__ == "__main__":
    unittest.main()