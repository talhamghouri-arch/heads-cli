"""Contract tests for the versioned --stream-json event format."""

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
from heads.stream_protocol import EVENT_FIELDS, SCHEMA_VERSION, validate_event, validate_line
from heads.ui.plain import JsonStreamUI
from tests.helpers import FakeOpenAIServer, text_chunks, tool_chunks


class StreamRedactionTests(unittest.TestCase):
    def test_events_redact_secret_shaped_values(self):
        from heads.tools.base import ToolOutput

        stream = io.StringIO()
        ui = JsonStreamUI(stream=stream)
        ui.tool_begin(
            "shell",
            {"command": "export GH=ghp_abcdefghijklmnopqrstuvwxyz012345"},
            detail="run",
        )
        ui.tool_result(
            "read",
            ToolOutput(text="api_key = sk-ant-abcdefghijklmnop", display="Read .env", detail=""),
        )
        lines = [json.loads(line) for line in stream.getvalue().splitlines() if line.strip()]
        self.assertTrue(lines)
        for line in lines:
            self.assertEqual(validate_event(line), [], line)
        raw = stream.getvalue()
        self.assertNotIn("ghp_abcdefghijklmnopqrstuvwxyz012345", raw)
        self.assertNotIn("sk-ant-abcdefghijklmnop", raw)
        self.assertIn("[redacted]", raw)


class StreamContractTests(unittest.TestCase):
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

    def test_fixture_covers_every_event_and_is_valid(self):
        fixture = Path(__file__).resolve().parents[1] / "docs" / "fixtures" / "stream-json-v1.jsonl"
        lines = [line for line in fixture.read_text(encoding="utf-8").splitlines() if line.strip()]
        events = [json.loads(line) for line in lines]
        for line in lines:
            self.assertEqual(validate_line(line), [], line)
        self.assertEqual({event["type"] for event in events}, set(EVENT_FIELDS))
        self.assertTrue(all(event["schema_version"] == SCHEMA_VERSION for event in events))

    def test_validation_rejects_bad_events(self):
        self.assertIn("schema_version", validate_event({"type": "interrupted"})[0])
        self.assertIn("unknown event type", validate_event({"schema_version": 1, "type": "nope"})[0])
        errors = validate_event({"schema_version": 1, "type": "text_delta"})
        self.assertIn("missing field 'text'", errors[0])
        self.assertIn("invalid JSON", validate_line("{bad")[0])

    def test_json_stream_ui_adds_version_to_every_event(self):
        stream = io.StringIO()
        ui = JsonStreamUI(stream=stream)
        ui.request_start()
        ui.assistant_delta("hi")
        ui.request_end("hi")
        ui.tool_begin("read", {"path": "x"}, "")
        ui.tool_stream("shell", "out")
        ui.tool_result("read", __import__("heads.tools.base", fromlist=["ToolOutput"]).ToolOutput(text="body"))
        ui.notice("careful", "warning")
        ui.request_approval("shell", {}, "", "", "needs approval")
        ui.interrupted()
        ui.usage(__import__("heads.providers.base", fromlist=["Usage"]).Usage(3, 4), {})
        events = [json.loads(line) for line in stream.getvalue().splitlines()]
        for event in events:
            self.assertEqual(validate_event(event), [], event)
            self.assertEqual(event["schema_version"], 1)

    def test_cli_stream_json_output_matches_contract(self):
        (self.cwd / "note.txt").write_text("data", encoding="utf-8")
        script = [tool_chunks("read", {"path": "note.txt"}), text_chunks("read it")]
        out = io.StringIO()
        err = io.StringIO()
        with FakeOpenAIServer(script) as server:
            args = [
                "--cwd",
                str(self.cwd),
                "--base-url",
                server.base_url,
                "-m",
                "fake-model",
                "--no-color",
                "--stream-json",
                "-p",
                "read note",
                "--yolo",
            ]
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = main(args)
        self.assertEqual(code, 0, err.getvalue())
        lines = [line for line in out.getvalue().splitlines() if line.strip()]
        events = [json.loads(line) for line in lines]
        for line in lines:
            self.assertEqual(validate_line(line), [], line)
        self.assertEqual(events[-1]["type"], "result")
        self.assertEqual(events[-1]["schema_version"], 1)
        types = {event["type"] for event in events}
        self.assertTrue({"request_start", "text_delta", "tool_begin", "tool_result", "result"} <= types)


if __name__ == "__main__":
    unittest.main()
