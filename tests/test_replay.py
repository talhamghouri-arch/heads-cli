"""Replay bench tests: scripted provider comparison of answers, tools, tokens."""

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
from heads.providers.base import ProviderError
from heads.replay import (
    ReplayError,
    ScriptedReplayProvider,
    format_report,
    load_script,
    recorded_turns,
    replay_session,
)
from heads.session import Session
from tests.helpers import make_settings


class ReplayTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.cwd = self.root / "repo"
        self.home = self.root / "home"
        self.cwd.mkdir()
        self.home.mkdir()
        self.env = patch.dict(os.environ, {"HEADS_HOME": str(self.home)}, clear=True)
        self.env.start()
        (self.cwd / "note.txt").write_text("hello note\n", encoding="utf-8")
        self.session = Session.create(self.cwd, "openai", "gpt-4o-mini")
        self.session.append({"role": "user", "content": "read note"})
        self.session.append(
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "read", "arguments": '{"path": "note.txt"}'},
                    }
                ],
            }
        )
        self.session.append({"role": "tool", "tool_call_id": "call_1", "name": "read", "content": "hello note"})
        self.session.append({"role": "assistant", "content": "done read"})
        self.session.append({"role": "user", "content": "say hi"})
        self.session.append({"role": "assistant", "content": "hi"})
        self.session.data["usage"] = {"input_tokens": 45, "output_tokens": 14, "requests": 3}
        self.session.save()
        self.script = {
            "responses": [
                {
                    "content": "",
                    "tool_calls": [{"name": "read", "arguments": {"path": "note.txt"}}],
                    "usage": {"input": 20, "output": 7},
                },
                {"content": "done read", "usage": {"input": 10, "output": 3}},
                {"content": "hi", "usage": {"input": 15, "output": 4}},
            ]
        }
        self.script_path = self.root / "script.json"
        self.script_path.write_text(json.dumps(self.script), encoding="utf-8")

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def run_cli(self, argv):
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_recorded_turns_extracts_prompts_and_baseline(self):
        turns = recorded_turns(self.session)
        self.assertEqual([turn["prompt"] for turn in turns], ["read note", "say hi"])
        self.assertEqual([turn["final_text"] for turn in turns], ["done read", "hi"])
        self.assertEqual([turn["tool_calls"] for turn in turns], [1, 0])

    def test_replay_matches_baseline(self):
        config = Config.load(self.cwd)
        responses = load_script(self.script_path)
        report = replay_session(self.session, config, responses, mode="readonly")
        self.assertTrue(report["ok"], format_report(report))
        self.assertTrue(report["text_match"])
        self.assertTrue(report["tool_calls_match"])
        self.assertTrue(report["tokens_match"])
        self.assertEqual(report["baseline"]["tool_calls"], 1)
        self.assertEqual(report["replay"]["tool_calls"], 1)
        self.assertEqual(report["replay"]["input_tokens"], 45)
        self.assertEqual(report["replay"]["output_tokens"], 14)
        lines = "\n".join(format_report(report))
        self.assertIn("matches baseline", lines)

    def test_replay_reports_answer_and_token_differences(self):
        self.script["responses"][-1]["content"] = "hello"
        self.script["responses"][-1]["usage"] = {"input": 20, "output": 4}
        self.script_path.write_text(json.dumps(self.script), encoding="utf-8")
        code, out, err = self.run_cli(
            [
                "replay",
                self.session.id,
                "--script",
                str(self.script_path),
                "--cwd",
                str(self.cwd),
                "--json",
            ]
        )
        self.assertEqual(code, 1, err)
        report = json.loads(out)
        self.assertFalse(report["ok"])
        self.assertFalse(report["text_match"])
        self.assertFalse(report["tokens_match"])
        self.assertTrue(report["turns"][0]["text_match"])
        self.assertFalse(report["turns"][1]["text_match"])

    def test_cli_replay_text_output(self):
        code, out, err = self.run_cli(
            ["replay", self.session.id, "--script", str(self.script_path), "--cwd", str(self.cwd)]
        )
        self.assertEqual(code, 0, err)
        self.assertIn("replay session:", out)
        self.assertIn("matches baseline", out)

    def test_replay_errors_are_clear(self):
        code, out, err = self.run_cli(
            ["replay", self.session.id, "--script", str(self.root / "missing.json"), "--cwd", str(self.cwd)]
        )
        self.assertEqual(code, 2)
        self.assertIn("cannot read script", err)
        bad = self.root / "bad.json"
        bad.write_text("[]", encoding="utf-8")
        code, out, err = self.run_cli(
            ["replay", self.session.id, "--script", str(bad), "--cwd", str(self.cwd)]
        )
        self.assertEqual(code, 2)
        self.assertIn("non-empty responses", err)
        code, out, err = self.run_cli(["replay", "missing-id", "--script", str(self.script_path), "--cwd", str(self.cwd)])
        self.assertEqual(code, 2)
        self.assertIn("session not found", err)
        with self.assertRaises(ReplayError):
            load_script(bad)
        empty = Session.create(self.cwd, "openai", "gpt-4o-mini")
        with self.assertRaises(ReplayError):
            replay_session(empty, Config.load(self.cwd), load_script(self.script_path))

    def test_scripted_provider_runs_out_and_validates_tool_arguments(self):
        provider = ScriptedReplayProvider(make_settings(), [{"content": "only"}])
        first = provider.complete([{"role": "user", "content": "x"}], [], "")
        self.assertEqual(first.content, "only")
        with self.assertRaises(ProviderError):
            provider.complete([{"role": "user", "content": "x"}], [], "")
        bad = ScriptedReplayProvider(make_settings(), [{"tool_calls": [{"name": "read", "arguments": []}]}])
        with self.assertRaises(ProviderError):
            bad.complete([], [], "")

    def test_replay_readonly_denies_write_tools_but_keeps_counts(self):
        (self.cwd / "note2.txt").write_text("x", encoding="utf-8")
        script = {
            "responses": [
                {
                    "content": "",
                    "tool_calls": [{"name": "write", "arguments": {"path": "note2.txt", "content": "changed"}}],
                    "usage": {"input": 5, "output": 2},
                },
                {"content": "wrote", "usage": {"input": 3, "output": 1}},
            ]
        }
        report = replay_session(self.session, Config.load(self.cwd), script["responses"], mode="readonly")
        self.assertEqual(report["turns"][0]["replay_text"], "wrote")
        self.assertEqual(report["turns"][0]["replay_tool_calls"], 1)
        self.assertEqual((self.cwd / "note2.txt").read_text(encoding="utf-8"), "x")


if __name__ == "__main__":
    unittest.main()
