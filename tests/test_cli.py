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
from tests.helpers import FakeOpenAIServer, text_chunks, tool_chunks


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

    def test_allowed_tools_flag_adds_a_rule(self):
        code, out, err = self.run_cli(
            [
                "--cwd",
                str(self.cwd),
                "--allowed-tools",
                "Bash(git status:*)",
                "--print-config",
                "--no-color",
            ]
        )
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        rules = payload["config"]["permissions"]["rules"]["allow"]
        self.assertIn("Bash(git status:*)", rules)

    def test_headless_json(self):
        with FakeOpenAIServer([text_chunks("json answer")]) as server:
            code, out, err = self.run_cli([*self.base_args(server), "--json", "-p", "hello"])
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertEqual(payload["text"], "json answer")
        self.assertEqual(payload["requests"], 1)
        self.assertFalse(payload["error"])

    def test_headless_stream_json(self):
        with FakeOpenAIServer([text_chunks("stream answer")]) as server:
            code, out, err = self.run_cli([*self.base_args(server), "--stream-json", "-p", "hello", "--yolo"])
        self.assertEqual(code, 0, err)
        events = [json.loads(line) for line in out.splitlines() if line.strip()]
        types = [event["type"] for event in events]
        self.assertIn("text_delta", types)
        self.assertIn("request_start", types)
        self.assertEqual(events[-1]["type"], "result")
        self.assertEqual(events[-1]["text"], "stream answer")
        self.assertEqual(events[-1]["requests"], 1)

    def test_headless_stream_json_emits_tool_events(self):
        (self.cwd / "note.txt").write_text("data", encoding="utf-8")
        script = [tool_chunks("read", {"path": "note.txt"}), text_chunks("read it")]
        with FakeOpenAIServer(script) as server:
            code, out, err = self.run_cli([*self.base_args(server), "--stream-json", "-p", "read note", "--yolo"])
        self.assertEqual(code, 0, err)
        events = [json.loads(line) for line in out.splitlines() if line.strip()]
        types = [event["type"] for event in events]
        self.assertIn("tool_begin", types)
        self.assertIn("tool_result", types)
        result = events[-1]
        self.assertEqual(result["type"], "result")
        self.assertEqual(result["tool_calls"], 1)

    def test_missing_prompt_is_usage_error(self):
        with FakeOpenAIServer([]) as server:
            with patch("sys.stdin") as fake_stdin:
                fake_stdin.isatty.return_value = True
                code, out, err = self.run_cli([*self.base_args(server), "-p"])
        self.assertEqual(code, 2)
        self.assertIn("requires a prompt", err)

    def test_headless_attaches_image(self):
        png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
        image_path = self.cwd / "shot.png"
        image_path.write_bytes(png)
        with FakeOpenAIServer([text_chunks("seen")]) as server:
            code, out, err = self.run_cli(
                [*self.base_args(server), "-p", "what is this", "--image", "shot.png", "--yolo"]
            )
            request = server.requests[0]
        self.assertEqual(code, 0, err)
        user = [item for item in request["messages"] if item["role"] == "user"][0]
        self.assertIsInstance(user["content"], list)
        self.assertEqual(user["content"][1]["type"], "image_url")
        sessions = list((self.cwd / ".heads" / "sessions").glob("*.json"))
        saved = json.loads(sessions[0].read_text(encoding="utf-8"))
        self.assertEqual(saved["messages"][0]["images"][0]["name"], "shot.png")

    def test_missing_image_is_usage_error(self):
        with FakeOpenAIServer([]) as server:
            code, out, err = self.run_cli(
                [*self.base_args(server), "-p", "look", "--image", "missing.png"]
            )
        self.assertEqual(code, 2)
        self.assertIn("image not found", err)


if __name__ == "__main__":
    unittest.main()
