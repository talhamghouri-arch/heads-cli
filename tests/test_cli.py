"""End-to-end CLI tests against a local fake OpenAI-compatible endpoint."""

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
from tests.helpers import FakeOpenAIServer, text_chunks


class CliTests(unittest.TestCase):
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

    def run_cli(self, argv: list[str]) -> tuple[int, str, str]:
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(argv)
        return code, out.getvalue(), err.getvalue()

    def base_args(self, server: FakeOpenAIServer) -> list[str]:
        return [
            "--cwd",
            str(self.cwd),
            "--base-url",
            server.base_url,
            "-m",
            "fake-model",
            "--no-color",
        ]

    def test_headless_text(self):
        with FakeOpenAIServer([text_chunks("hello from fake")]) as server:
            code, out, err = self.run_cli([*self.base_args(server), "-p", "say hello", "--yolo"])
        self.assertEqual(code, 0, err)
        self.assertIn("hello from fake", out)
        sessions = list((self.cwd / ".heads" / "sessions").glob("*.json"))
        self.assertEqual(len(sessions), 1)
        saved = json.loads(sessions[0].read_text(encoding="utf-8"))
        self.assertEqual(saved["model"], "fake-model")
        self.assertEqual([message["role"] for message in saved["messages"]], ["user", "assistant"])

    def test_headless_json(self):
        with FakeOpenAIServer([text_chunks("json answer")]) as server:
            code, out, err = self.run_cli([*self.base_args(server), "--json", "-p", "hello"])
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertEqual(payload["text"], "json answer")
        self.assertEqual(payload["requests"], 1)
        self.assertFalse(payload["error"])

    def test_missing_prompt_is_usage_error(self):
        with FakeOpenAIServer([]) as server:
            with patch("sys.stdin") as fake_stdin:
                fake_stdin.isatty.return_value = True
                code, out, err = self.run_cli([*self.base_args(server), "-p"])
        self.assertEqual(code, 2)
        self.assertIn("requires a prompt", err)


if __name__ == "__main__":
    unittest.main()
