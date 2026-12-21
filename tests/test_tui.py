"""Startup banner and API-key command behavior for the interactive app."""

from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from heads.config import Config
from heads.models import ModelCatalog
from heads.session import Session
from heads.tui import HeadsApp
from heads.ui.render import Spinner
from tests.helpers import FakeOpenAIServer, ScriptedProvider, make_settings


class BannerTests(unittest.TestCase):
    def build_app(self, tmp: str, env: dict[str, str]) -> HeadsApp:
        cwd = Path(tmp) / "work"
        cwd.mkdir()
        with mock.patch.dict(os.environ, {"HEADS_HOME": str(Path(tmp) / "home"), **env}, clear=True):
            config = Config.load(cwd)
        config.raw["ui"]["color"] = False
        session = Session.create(cwd, "openai", "gpt-4o-mini")
        settings = make_settings(
            name="openai",
            model="gpt-4o-mini",
            base_url="https://api.openai.com/v1",
            api_key_env="OPENAI_API_KEY",
        )
        return HeadsApp(config, session, ScriptedProvider([], settings))

    def test_banner_flags_a_missing_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = self.build_app(tmp, {})
            buffer = io.StringIO()
            with mock.patch.dict(os.environ, {"HEADS_HOME": str(Path(tmp) / "home")}, clear=True):
                with contextlib.redirect_stdout(buffer):
                    app._banner()
        text = buffer.getvalue()
        self.assertIn("no API key", text)
        self.assertIn("placeholder", text)
        self.assertIn("OPENAI_API_KEY", text)

    def test_banner_stays_quiet_when_a_key_exists(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = self.build_app(tmp, {"OPENAI_API_KEY": "sk-test"})
            buffer = io.StringIO()
            with mock.patch.dict(
                os.environ,
                {"HEADS_HOME": str(Path(tmp) / "home"), "OPENAI_API_KEY": "sk-test"},
                clear=True,
            ):
                with contextlib.redirect_stdout(buffer):
                    app._banner()
        text = buffer.getvalue()
        self.assertNotIn("no API key", text)
        self.assertNotIn("placeholder", text)


def build_app(tmp: str, base_url: str = "https://api.x.ai/v1") -> tuple[HeadsApp, Path]:
    cwd = Path(tmp) / "work"
    cwd.mkdir()
    home = Path(tmp) / "home"
    with mock.patch.dict(os.environ, {"HEADS_HOME": str(home)}, clear=True):
        config = Config.load(cwd)
    config.raw["ui"]["color"] = False
    config.raw["providers"]["grok"]["base_url"] = base_url
    session = Session.create(cwd, "openai", "gpt-4o-mini")
    settings = make_settings(
        name="openai",
        model="gpt-4o-mini",
        base_url="https://api.openai.com/v1",
        api_key_env="OPENAI_API_KEY",
    )
    app = HeadsApp(config, session, ScriptedProvider([], settings))
    app.ui.spinner = Spinner(False)
    return app, home


class ApiCommandTests(unittest.TestCase):
    def build_app(self, tmp: str, base_url: str) -> tuple[HeadsApp, Path]:
        return build_app(tmp, base_url)

    def test_api_detects_saves_and_switches(self):
        with FakeOpenAIServer([]) as server:
            with tempfile.TemporaryDirectory() as tmp:
                app, home = self.build_app(tmp, server.base_url)
                buffer = io.StringIO()
                with mock.patch.dict(os.environ, {"HEADS_CREDENTIAL_STORE": "file"}):
                    with mock.patch("heads.slash.read_secret", return_value="xai-test-key"):
                        with contextlib.redirect_stdout(buffer):
                            app._set_api_key("")
                saved = json.loads((home / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["providers"]["grok"]["api_key"], "xai-test-key")
        self.assertEqual(app.provider.settings.name, "grok")
        self.assertIn("Saved the grok key", buffer.getvalue())

    def test_api_reports_rejection_and_saves_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            app, home = self.build_app(tmp, "https://api.x.ai/v1")
            buffer = io.StringIO()
            with mock.patch("heads.slash.read_secret", return_value="sk-ant-bad"), mock.patch(
                "heads.slash.detect_provider", return_value=(None, [("openai", False, "401 invalid key")])
            ):
                with contextlib.redirect_stdout(buffer):
                    app._set_api_key("")
        self.assertIn("No provider accepted", buffer.getvalue())
        self.assertFalse((home / "config.json").exists())

    def test_api_unknown_key_asks_for_an_explicit_provider(self):
        with tempfile.TemporaryDirectory() as tmp:
            app, home = self.build_app(tmp, "https://api.x.ai/v1")
            buffer = io.StringIO()
            with mock.patch("heads.slash.read_secret", return_value="plain-key-value"), mock.patch(
                "heads.slash.detect_provider"
            ) as detect:
                with contextlib.redirect_stdout(buffer):
                    app._set_api_key("")
        detect.assert_not_called()
        self.assertIn("Cannot identify which provider", buffer.getvalue())
        self.assertFalse((home / "config.json").exists())

    def test_api_rejects_keys_containing_spaces(self):
        with tempfile.TemporaryDirectory() as tmp:
            app, _ = self.build_app(tmp, "https://api.x.ai/v1")
            buffer = io.StringIO()
            with mock.patch("heads.slash.read_secret", return_value="sk-abc def"):
                with contextlib.redirect_stdout(buffer):
                    app._set_api_key("")
        self.assertIn("does not look like a single API key", buffer.getvalue())


class RemoveCommandTests(unittest.TestCase):
    def build_app(self, tmp: str, providers: dict):
        cwd = Path(tmp) / "work"
        cwd.mkdir()
        home = Path(tmp) / "home"
        home.mkdir()
        (home / "config.json").write_text(json.dumps({"providers": providers}), encoding="utf-8")
        with mock.patch.dict(
            os.environ,
            {"HEADS_HOME": str(home), "HEADS_CREDENTIAL_STORE": "file"},
            clear=True,
        ):
            config = Config.load(cwd)
        config.raw["ui"]["color"] = False
        session = Session.create(cwd, "openai", "gpt-4o-mini")
        settings = make_settings(
            name="openai",
            model="gpt-4o-mini",
            base_url="https://api.openai.com/v1",
            api_key_env="OPENAI_API_KEY",
        )
        app = HeadsApp(config, session, ScriptedProvider([], settings))
        app.ui.spinner = Spinner(False)
        return app, home

    SAVED = {
        "openrouter": {"api_key": "sk-or-v1-x"},
        "groq": {"api_key": "gsk_x"},
        "google": {"api_key": "AIzaX"},
    }

    def test_remove_menu_lists_saved_keys_and_all_option(self):
        with tempfile.TemporaryDirectory() as tmp:
            app, _ = self.build_app(tmp, self.SAVED)
            buffer = io.StringIO()
            with mock.patch.object(app.ui, "request_choice", return_value=None) as choice:
                with contextlib.redirect_stdout(buffer):
                    app._slash("/remove")
        prompt, options = choice.call_args[0]
        self.assertIn("remove", prompt.lower())
        self.assertEqual(
            options,
            [
                "Remove OpenRouter API key",
                "Remove Groq API key",
                "Remove Google AI Studio API key",
                "Remove all API keys",
                "Cancel",
            ],
        )
        self.assertIn("Nothing removed", buffer.getvalue())

    def test_remove_menu_removes_the_selected_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            app, home = self.build_app(tmp, self.SAVED)
            buffer = io.StringIO()
            with mock.patch.object(app.ui, "request_choice", return_value=1):
                with contextlib.redirect_stdout(buffer):
                    app._slash("/remove")
            saved = json.loads((home / "config.json").read_text(encoding="utf-8"))
        self.assertNotIn("groq", saved["providers"])
        self.assertIn("openrouter", saved["providers"])
        self.assertIn("google", saved["providers"])
        self.assertIn("Removed the Groq API key", buffer.getvalue())

    def test_remove_menu_all_option_removes_every_saved_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            app, home = self.build_app(tmp, self.SAVED)
            buffer = io.StringIO()
            with mock.patch.object(app.ui, "request_choice", return_value=3):
                with contextlib.redirect_stdout(buffer):
                    app._slash("/remove")
            saved = json.loads((home / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["providers"], {})
        self.assertIn("Removed all saved API keys", buffer.getvalue())

    def test_remove_cancel_option_changes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            app, home = self.build_app(tmp, self.SAVED)
            with mock.patch.object(app.ui, "request_choice", return_value=4):
                with contextlib.redirect_stdout(io.StringIO()):
                    app._slash("/remove")
            saved = json.loads((home / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["providers"], self.SAVED)

    def test_remove_named_provider_directly(self):
        with tempfile.TemporaryDirectory() as tmp:
            app, home = self.build_app(tmp, self.SAVED)
            with contextlib.redirect_stdout(io.StringIO()):
                app._slash("/remove google")
            saved = json.loads((home / "config.json").read_text(encoding="utf-8"))
        self.assertNotIn("google", saved["providers"])
        self.assertIn("groq", saved["providers"])

    def test_remove_without_saved_keys_reports_nothing_to_remove(self):
        with tempfile.TemporaryDirectory() as tmp:
            app, _ = self.build_app(tmp, {})
            buffer = io.StringIO()
            with mock.patch.object(app.ui, "request_choice") as choice:
                with contextlib.redirect_stdout(buffer):
                    app._slash("/remove")
        choice.assert_not_called()
        self.assertIn("No saved API keys", buffer.getvalue())


class ModelPickerTests(unittest.TestCase):
    def test_models_are_numbered_and_grouped(self):
        with tempfile.TemporaryDirectory() as tmp:
            app, _ = build_app(tmp)
            choices = [
                ("anthropic", "claude-sonnet-4-5"),
                ("anthropic", "claude-haiku-4-5"),
                ("groq", "llama-3.1-8b-instant"),
            ]
            buffer = io.StringIO()
            with mock.patch(
                "heads.slash.collect_models",
                return_value=ModelCatalog(
                    choices=choices,
                    failures=[("openai", "HTTP 401: bad key")],
                    skipped=[("qwen", "no API key")],
                ),
            ):
                with contextlib.redirect_stdout(buffer):
                    app._slash("/models")
        text = buffer.getvalue()
        self.assertIn("2 providers", text)
        self.assertIn("anthropic", text)
        self.assertIn("claude-haiku-4-5", text)
        self.assertIn("llama-3.1-8b-instant", text)
        self.assertIn("HTTP 401", text)
        self.assertEqual(app._model_choices, choices)

    def test_model_number_selects_the_cached_choice(self):
        with tempfile.TemporaryDirectory() as tmp:
            app, _ = build_app(tmp)
            app._model_choices = [
                ("anthropic", "claude-sonnet-4-5"),
                ("groq", "llama-3.1-8b-instant"),
            ]
            with mock.patch.object(app, "_switch_provider") as switch:
                app._slash("/model 2")
        switch.assert_called_once_with(name="groq", model="llama-3.1-8b-instant")

    def test_model_number_without_a_list_warns(self):
        with tempfile.TemporaryDirectory() as tmp:
            app, _ = build_app(tmp)
            buffer = io.StringIO()
            with contextlib.redirect_stdout(buffer):
                app._slash("/model 4")
        self.assertIn("run /models first", buffer.getvalue())

    def test_active_model_is_moved_to_the_top_of_the_list(self):
        with tempfile.TemporaryDirectory() as tmp:
            app, _ = build_app(tmp)
            choices = [
                ("openai", "other-model"),
                ("openai", "gpt-4o-mini"),
            ]
            buffer = io.StringIO()
            with mock.patch(
                "heads.slash.collect_models", return_value=ModelCatalog(choices=choices)
            ):
                with contextlib.redirect_stdout(buffer):
                    app._slash("/models")
        self.assertEqual(app._model_choices[0], ("openai", "gpt-4o-mini"))
        first_row = [line for line in buffer.getvalue().splitlines() if "gpt-4o-mini" in line][0]
        self.assertIn("*", first_row)
        self.assertIn("  1 ", first_row)

    def test_modes_typo_lists_models(self):
        with tempfile.TemporaryDirectory() as tmp:
            app, _ = build_app(tmp)
            with mock.patch.object(app, "_list_models") as listing:
                app._slash("/modes")
        listing.assert_called_once_with()

    def test_model_name_from_the_list_switches_provider(self):
        with tempfile.TemporaryDirectory() as tmp:
            app, _ = build_app(tmp)
            app._model_choices = [("groq", "llama-3.1-8b-instant")]
            with mock.patch.object(app, "_switch_provider") as switch:
                app._slash("/model llama-3.1-8b-instant")
        switch.assert_called_once_with(name="groq", model="llama-3.1-8b-instant")


class ContextMeterTests(unittest.TestCase):
    def test_status_text_shows_k_and_percent(self):
        with tempfile.TemporaryDirectory() as tmp:
            app, _ = build_app(tmp)
            app._context_tokens = 12_400
            app._context_window = 128_000
            self.assertEqual(app._status_text(), "ctx 12.4K/128K - 10%")

    def test_status_text_without_a_window(self):
        with tempfile.TemporaryDirectory() as tmp:
            app, _ = build_app(tmp)
            app._context_tokens = 2_500
            app._context_window = 0
            self.assertEqual(app._status_text(), "ctx 2.5K")

    def test_show_context_prints_a_breakdown(self):
        with tempfile.TemporaryDirectory() as tmp:
            app, _ = build_app(tmp)
            app._context_tokens = 12_400
            app._context_window = 128_000
            buffer = io.StringIO()
            with contextlib.redirect_stdout(buffer):
                app._show_context()
            text = buffer.getvalue()
        self.assertIn("context", text)
        self.assertIn("12.4k tokens", text)
        self.assertIn("128.0k tokens", text)
        self.assertIn("9.7%", text)


class CustomCommandDispatchTests(unittest.TestCase):
    def test_custom_command_becomes_a_model_turn(self):
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp) / "work"
            cwd.mkdir()
            commands = cwd / ".heads" / "commands"
            commands.mkdir(parents=True)
            (commands / "audit.md").write_text(
                "---\ndescription: Review the diff\n---\nReview this change:\n$ARGUMENTS\n",
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {"HEADS_HOME": str(Path(tmp) / "home")}, clear=True):
                config = Config.load(cwd)
            config.raw["ui"]["color"] = False
            session = Session.create(cwd, "openai", "gpt-4o-mini")
            settings = make_settings(
                name="openai",
                model="gpt-4o-mini",
                base_url="https://api.openai.com/v1",
                api_key_env="OPENAI_API_KEY",
            )
            provider = ScriptedProvider(["looks good"], settings)
            app = HeadsApp(config, session, provider)
            app.ui.spinner = Spinner(False)
            self.assertIn("audit", app.custom_commands)
            self.assertIn("/audit", app.reader.commands)
            with contextlib.redirect_stdout(io.StringIO()):
                app._slash("/audit src/app.py")
            self.assertEqual(provider.calls[-1][-1]["content"], "Review this change:\nsrc/app.py")


class ImageCommandTests(unittest.TestCase):
    def test_image_command_queues_and_sends(self):
        with tempfile.TemporaryDirectory() as tmp:
            app, _ = build_app(tmp)
            png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
            (app.config.cwd / "shot.png").write_bytes(png)
            with contextlib.redirect_stdout(io.StringIO()):
                app._slash("/image shot.png")
                app._slash("/images")
            self.assertEqual(len(app._pending_images), 1)
            self.assertEqual(app._pending_images[0]["name"], "shot.png")
            buffer = io.StringIO()
            with contextlib.redirect_stdout(buffer):
                app._turn("what is this")
            message = app.agent.provider.calls[-1][0]
            self.assertEqual(message["role"], "user")
            self.assertEqual(len(message["images"]), 1)
            self.assertEqual(app._pending_images, [])
            self.assertEqual(app.session.messages[0]["images"][0]["name"], "shot.png")

    def test_clear_images_empties_the_queue(self):
        with tempfile.TemporaryDirectory() as tmp:
            app, _ = build_app(tmp)
            png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
            (app.config.cwd / "shot.png").write_bytes(png)
            with contextlib.redirect_stdout(io.StringIO()):
                app._slash("/image shot.png")
                app._slash("/clear-images")
            self.assertEqual(app._pending_images, [])

    def test_image_command_rejects_a_missing_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            app, _ = build_app(tmp)
            buffer = io.StringIO()
            with contextlib.redirect_stdout(buffer):
                app._slash("/image nope.png")
            self.assertIn("image not found", buffer.getvalue())
            self.assertEqual(app._pending_images, [])

    def test_dropped_image_path_is_attached(self):
        with tempfile.TemporaryDirectory() as tmp:
            app, _ = build_app(tmp)
            png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
            (app.config.cwd / "shot.png").write_bytes(png)
            with mock.patch.object(app.reader, "read", side_effect=["shot.png", "/exit"]):
                with contextlib.redirect_stdout(io.StringIO()):
                    app.run()
            self.assertEqual(len(app.session.messages), 0)
            self.assertEqual(len(app._pending_images), 1)
            self.assertEqual(app._pending_images[0]["name"], "shot.png")


if __name__ == "__main__":
    unittest.main()
