"""Session token and cost limit tests."""

from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from heads.agent import Agent
from heads.budget import budget_status, estimate_cost
from heads.cli import main
from heads.config import Config, ConfigError
from heads.permissions import PermissionPolicy
from heads.providers.base import LLMResponse, Usage
from heads.session import Session
from heads.tools import default_registry
from tests.helpers import FakeOpenAIServer, ScriptedProvider, make_settings, text_chunks


class NoticeUI:
    def __init__(self):
        self.notices: list[tuple[str, str]] = []

    def notice(self, text, level="info"):
        self.notices.append((text, level))

    def __getattr__(self, name):
        return lambda *args, **kwargs: None


class BudgetTests(unittest.TestCase):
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

    def make_agent(self, responses, usage=None):
        config = Config.load(self.cwd)
        provider = ScriptedProvider(responses, settings=make_settings())
        session = Session.create(self.cwd, "fake", "fake-model")
        policy = PermissionPolicy(self.cwd, "auto")
        ui = NoticeUI()
        agent = Agent(provider, default_registry(include_task=False, include_mcp=False), policy, session, config, ui)
        return agent, provider, session, ui, config

    def test_estimate_cost_uses_longest_model_prefix(self):
        config = Config.load(self.cwd)
        config.raw["prices"] = {
            "fake": {"input": 1.0, "output": 1.0},
            "fake-model": {"input": 2.0, "output": 4.0},
        }
        self.assertAlmostEqual(estimate_cost(config, "fake-model", {"input_tokens": 1_000_000, "output_tokens": 500_000}), 4.0)
        self.assertIsNone(estimate_cost(config, "unknown", {"input_tokens": 10}))

    def test_budget_status_warns_at_eighty_percent(self):
        config = Config.load(self.cwd)
        config.raw["agent"]["max_total_tokens"] = 100
        status = budget_status(config, "fake-model", {"input_tokens": 70, "output_tokens": 10})
        self.assertEqual(status["level"], "warn")
        self.assertIn("near limit", status["warning"])
        status = budget_status(config, "fake-model", {"input_tokens": 90, "output_tokens": 20})
        self.assertEqual(status["level"], "stop")
        self.assertIn("token limit reached", status["message"])

    def test_agent_stops_after_response_over_token_limit(self):
        response = LLMResponse(content="answer", usage=Usage(8, 5), stop_reason="stop")
        agent, provider, session, ui, config = self.make_agent([response])
        config.raw["agent"]["max_total_tokens"] = 10
        result = agent.ask("hello")
        self.assertIn("session token limit reached", result.error)
        self.assertEqual(len(provider.calls), 1)
        self.assertEqual(result.text, "answer")

    def test_agent_stops_before_spending_when_cost_is_unpriced(self):
        agent, provider, session, ui, config = self.make_agent(["never called"])
        config.raw["agent"]["max_cost"] = 1.0
        result = agent.ask("hello")
        self.assertIn("cannot enforce max cost", result.error)
        self.assertEqual(provider.calls, [])
        self.assertEqual(len(provider.responses), 1)

    def test_agent_stops_when_cost_limit_is_reached(self):
        response = LLMResponse(content="expensive", usage=Usage(1_000_000, 1_000_000), stop_reason="stop")
        agent, provider, session, ui, config = self.make_agent([response])
        config.raw["prices"] = {"fake-model": {"input": 1.0, "output": 2.0}}
        config.raw["agent"]["max_cost"] = 2.0
        result = agent.ask("hello")
        self.assertIn("cost limit reached", result.error)
        self.assertIn("$3.0000", result.error)

    def test_cli_rejects_negative_limits(self):
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(["--cwd", str(self.cwd), "--max-cost", "-1"])
        self.assertEqual(code, 2)
        self.assertIn("--max-cost", err.getvalue())
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(["--cwd", str(self.cwd), "--max-tokens", "-5"])
        self.assertEqual(code, 2)
        self.assertIn("--max-tokens", err.getvalue())

    def test_config_rejects_bad_limits(self):
        (self.cwd / ".heads").mkdir()
        (self.cwd / ".heads" / "config.json").write_text(
            json.dumps({"agent": {"max_cost": -0.5}}), encoding="utf-8"
        )
        with self.assertRaises(ConfigError):
            Config.load(self.cwd, trust_project=True)
        (self.cwd / ".heads" / "config.json").write_text(
            json.dumps({"agent": {"max_total_tokens": 1.5}}), encoding="utf-8"
        )
        with self.assertRaises(ConfigError):
            Config.load(self.cwd, trust_project=True)

    def test_headless_cli_token_limit_returns_error_json(self):
        with FakeOpenAIServer([text_chunks("hi")]) as server:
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
                        "--json",
                        "-p",
                        "hello",
                        "--max-tokens",
                        "5",
                    ]
                )
        self.assertEqual(code, 1)
        payload = json.loads(out.getvalue())
        self.assertIn("session token limit reached", payload["error"])


if __name__ == "__main__":
    unittest.main()
