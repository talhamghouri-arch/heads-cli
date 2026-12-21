"""Doctor checks and CLI output."""

from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from heads.cli import main
from heads.config import Config
from heads.doctor import format_checks, run_doctor


class DoctorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cwd = Path(self.tmp.name) / "repo"
        self.home = Path(self.tmp.name) / "home"
        self.cwd.mkdir()
        self.home.mkdir()
        self.env = patch.dict(os.environ, {"HEADS_HOME": str(self.home)}, clear=True)
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def report(self, cwd: Path | None = None):
        config = Config.load(cwd or self.cwd)
        provider = config.provider()
        return run_doctor(config, provider)

    def test_checks_cover_core_setup_and_warn_on_missing_key(self):
        report = self.report()
        checks = {check["name"]: check for check in report["checks"]}
        expected = (
            "python",
            "workspace",
            "state directory",
            "config",
            "provider",
            "credential",
            "permissions",
            "tools",
            "git",
            "terminal",
        )
        for name in expected:
            self.assertIn(name, checks)
        self.assertEqual(checks["credential"]["status"], "warn")
        self.assertTrue(report["ok"])

    def test_env_key_makes_credential_ok_without_exposing_it(self):
        with patch.dict(os.environ, {"OPENAI_API_KEY": "sk-secret-value"}):
            report = self.report()
        checks = {check["name"]: check for check in report["checks"]}
        self.assertEqual(checks["credential"]["status"], "ok")
        self.assertNotIn("sk-secret-value", json.dumps(report))

    def test_local_provider_needs_no_key(self):
        with patch.dict(os.environ, {"HEADS_PROVIDER": "ollama"}):
            report = self.report()
        checks = {check["name"]: check for check in report["checks"]}
        self.assertTrue(checks["provider"]["detail"].startswith("ollama/"))
        self.assertEqual(checks["credential"]["status"], "ok")

    def test_doctor_reports_config_key_typos(self):
        self.home.joinpath("config.json").write_text(
            json.dumps({"agent": {"max_turn": 4}}), encoding="utf-8"
        )
        report = self.report()
        checks = {check["name"]: check for check in report["checks"]}
        self.assertEqual(checks["config keys"]["status"], "warn")
        self.assertIn("agent.max_turn", checks["config keys"]["detail"])
        self.assertIn("max_turns", checks["config keys"]["detail"])
        self.assertTrue(report["ok"])

    def test_format_checks(self):
        lines = format_checks(
            [
                {"name": "git", "status": "ok", "detail": "found"},
                {"name": "x", "status": "fail", "detail": "bad"},
            ]
        )
        self.assertIn("[ok] git: found", lines[0])
        self.assertIn("[FAIL] x: bad", lines[1])

    def test_doctor_live_reports_success_without_exposing_key(self):
        from tests.helpers import ScriptedProvider, make_settings

        provider = ScriptedProvider(
            [
                {
                    "content": "",
                    "tool_calls": [{"name": "heads_ping", "arguments": {"value": "ok"}}],
                }
            ],
            settings=make_settings(name="fake", model="fake-model"),
        )
        config = Config.load(self.cwd)
        report = run_doctor(config, provider, live=True)
        checks = {check["name"]: check for check in report["checks"]}
        self.assertEqual(checks["live"]["status"], "ok", checks["live"])
        self.assertIn("tool call ok", checks["live"]["detail"])
        self.assertIn("replied in", checks["live"]["detail"])
        self.assertNotIn("sk-", json.dumps(report))

    def test_doctor_live_warns_when_model_skips_tool_and_fails_on_error(self):
        from heads.providers.base import ProviderError
        from tests.helpers import ScriptedProvider, make_settings

        provider = ScriptedProvider(["just text"], settings=make_settings())
        report = run_doctor(Config.load(self.cwd), provider, live=True)
        checks = {check["name"]: check for check in report["checks"]}
        self.assertEqual(checks["live"]["status"], "warn")
        self.assertIn("did not call the test tool", checks["live"]["detail"])

        class BrokenProvider(ScriptedProvider):
            def complete(self, *args, **kwargs):
                raise ProviderError("401 invalid key", status=401)

        broken = BrokenProvider([], settings=make_settings())
        report = run_doctor(Config.load(self.cwd), broken, live=True)
        checks = {check["name"]: check for check in report["checks"]}
        self.assertEqual(checks["live"]["status"], "fail")
        self.assertIn("request failed", checks["live"]["detail"])
        self.assertFalse(report["ok"])

    def test_live_requires_doctor_flag(self):
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(["--cwd", str(self.cwd), "--live"])
        self.assertEqual(code, 2)
        self.assertIn("--doctor", err.getvalue())

    def test_cli_doctor_live_against_fake_endpoint(self):
        from tests.helpers import FakeOpenAIServer, tool_chunks

        with FakeOpenAIServer([tool_chunks("heads_ping", {"value": "ok"})]) as server:
            out = io.StringIO()
            err = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = main(
                    [
                        "--cwd",
                        str(self.cwd),
                        "--base-url",
                        server.base_url,
                        "-m",
                        "fake-model",
                        "--doctor",
                        "--live",
                    ]
                )
        self.assertEqual(code, 0, err.getvalue())
        self.assertIn("[ok] live:", out.getvalue())

    def test_cli_doctor_text_and_json(self):
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(["--cwd", str(self.cwd), "--doctor"])
        self.assertEqual(code, 0, err.getvalue())
        self.assertIn("[ok] provider:", out.getvalue())

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = main(["--cwd", str(self.cwd), "--doctor", "--json"])
        self.assertEqual(code, 0)
        payload = json.loads(out.getvalue())
        self.assertTrue(payload["ok"])
        self.assertIn("checks", payload)


if __name__ == "__main__":
    unittest.main()
