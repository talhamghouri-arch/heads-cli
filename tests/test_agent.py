"""Agent loop: native/prompted tools, approvals, repair, and subagents."""

from __future__ import annotations

import base64
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from heads.agent import Agent
from heads.config import Config
from heads.permissions import PermissionPolicy
from heads.session import Session
from heads.tools import Tool, ToolOutput, default_registry
from heads.ui.base import CollectingUI
from tests.helpers import ScriptedProvider, make_settings


class RecordingUI(CollectingUI):
    def __init__(self, auto_approve: str = "no"):
        super().__init__(auto_approve)
        self.begins: list[tuple[str, str]] = []
        self.streams: list[tuple[str, str]] = []
        self.deltas: list[str] = []

    def assistant_delta(self, text):
        self.deltas.append(text)
        super().assistant_delta(text)

    def tool_begin(self, name, args, detail=""):
        self.begins.append((name, detail))

    def tool_stream(self, name, chunk):
        self.streams.append((name, chunk))


class AgentTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.cwd = self.root / "repo"
        self.home = self.root / "home"
        self.cwd.mkdir()
        self.home.mkdir()
        self.env = patch.dict(os.environ, {"HEADS_HOME": str(self.home)}, clear=False)
        self.env.start()
        self.config = Config.load(self.cwd)
        self.session = Session.create(self.cwd, "fake", "model")

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def make_agent(self, provider, mode: str = "auto", ui=None):
        policy = PermissionPolicy(self.cwd, mode, grants=self.session.data.get("grants") or [], on_grant=self.session.add_grant)
        return Agent(
            provider,
            default_registry(include_task=True, include_mcp=False),
            policy,
            self.session,
            self.config,
            ui or CollectingUI(),
        )


class NativeAgentTests(AgentTestCase):
    def test_text_only(self):
        provider = ScriptedProvider(["hello there"])
        agent = self.make_agent(provider)
        result = agent.ask("hi")
        self.assertEqual(result.text, "hello there")
        self.assertEqual(result.requests, 1)
        self.assertEqual([m["role"] for m in self.session.messages], ["user", "assistant"])
        self.assertIn("You are Heads", provider.systems[0])

    def test_mcp_servers_start_on_first_turn_not_construction(self):
        calls: list[int] = []

        def handler(ctx, args):
            return ToolOutput(text="ok")

        fake_tool = Tool(
            "mcp__fake__echo",
            "echo",
            {"type": "object", "properties": {}},
            handler,
        )

        def mcp_tools():
            calls.append(1)
            return [fake_tool]

        with patch.object(self.config, "mcp_tools", side_effect=mcp_tools):
            agent = self.make_agent(ScriptedProvider(["hello"]))
            self.assertEqual(calls, [])
            self.assertNotIn("mcp__fake__echo", agent.registry.names())
            agent.ask("hi")
        self.assertEqual(calls, [1])
        self.assertIn("mcp__fake__echo", agent.registry.names())

    def test_turn_is_recorded_for_rewind(self):
        provider = ScriptedProvider(["hello there"])
        agent = self.make_agent(provider)
        agent.ask("hi")
        self.assertEqual(len(self.session.turns), 1)
        self.assertEqual(self.session.turns[0]["message_index"], 0)
        self.assertEqual(self.session.turns[0]["checkpoint_index"], 0)

    def test_turn_reports_generation_time_and_context(self):
        provider = ScriptedProvider(["hello there"])
        agent = self.make_agent(provider)
        clock = {"now": 0.0}

        def tick() -> float:
            clock["now"] += 0.1
            return clock["now"]

        with patch("heads.agent.time.monotonic", tick):
            result = agent.ask("hi")
        self.assertGreater(result.gen_seconds, 0.0)
        self.assertEqual(result.context_tokens, 15)  # Usage(10, 5) in the fake

    def test_outside_write_runs_after_approval(self):
        outside = self.root / "elsewhere" / "note.txt"
        provider = ScriptedProvider(
            [
                {
                    "tool_calls": [
                        {
                            "id": "call_1",
                            "name": "write",
                            "arguments": {"path": str(outside), "content": "hi\n"},
                        }
                    ]
                },
                "done",
            ]
        )
        ui = CollectingUI(auto_approve="yes")
        agent = self.make_agent(provider, mode="ask", ui=ui)
        result = agent.ask("write it")
        self.assertTrue(outside.exists())
        self.assertEqual(outside.read_text(encoding="utf-8"), "hi\n")
        self.assertEqual(result.text, "done")

    def test_outside_write_is_denied_when_not_approved(self):
        outside = self.root / "elsewhere" / "note.txt"
        provider = ScriptedProvider(
            [
                {
                    "tool_calls": [
                        {
                            "id": "call_1",
                            "name": "write",
                            "arguments": {"path": str(outside), "content": "hi\n"},
                        }
                    ]
                },
                "done",
            ]
        )
        ui = CollectingUI(auto_approve="no")
        agent = self.make_agent(provider, mode="auto", ui=ui)
        agent.ask("write it")
        self.assertFalse(outside.exists())

    def test_tool_call_then_answer(self):
        self.cwd.joinpath("note.txt").write_text("important\n", encoding="utf-8")
        provider = ScriptedProvider(
            [
                {"tool_calls": [{"id": "call_1", "name": "read", "arguments": {"path": "note.txt"}}]},
                "I read the note.",
            ]
        )
        agent = self.make_agent(provider)
        result = agent.ask("read note.txt")
        self.assertEqual(result.text, "I read the note.")
        self.assertEqual(result.tool_calls, 1)
        self.assertEqual([m["role"] for m in self.session.messages], ["user", "assistant", "tool", "assistant"])
        self.assertIn("important", self.session.messages[2]["content"])
        self.assertEqual(self.session.messages[1]["tool_calls"][0]["id"], "call_1")

    def test_write_diff_is_shown_before_execution(self):
        ui = RecordingUI()
        provider = ScriptedProvider(
            [
                {"tool_calls": [{"id": "w1", "name": "write", "arguments": {"path": "new.txt", "content": "fresh\n"}}]},
                "done",
            ]
        )
        agent = self.make_agent(provider, ui=ui)
        agent.ask("create a file")
        self.assertTrue((self.cwd / "new.txt").exists())
        self.assertTrue(any(name == "write" and "@@" in detail for name, detail in ui.begins))

    def test_view_image_adds_the_image_to_the_conversation(self):
        (self.cwd / "shot.png").write_bytes(
            base64.b64decode(
                "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk"
                "+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
            )
        )
        provider = ScriptedProvider(
            [
                {"tool_calls": [{"id": "v1", "name": "view_image", "arguments": {"path": "shot.png"}}]},
                "I see it",
            ]
        )
        agent = self.make_agent(provider)
        agent.ask("look at the screenshot")
        with_images = [message for message in self.session.messages if message.get("images")]
        self.assertEqual(len(with_images), 1)
        self.assertEqual(with_images[0]["role"], "user")
        self.assertEqual(with_images[0]["images"][0]["media_type"], "image/png")

    def test_ask_user_reaches_the_ui(self):
        ui = CollectingUI()
        ui.request_question = lambda question, options: "green"  # type: ignore[assignment]
        provider = ScriptedProvider(
            [
                {"tool_calls": [{"id": "q1", "name": "ask_user", "arguments": {"question": "Which color?"}}]},
                "ok",
            ]
        )
        agent = self.make_agent(provider, ui=ui)
        agent.ask("pick a color")
        tool_messages = [message for message in self.session.messages if message.get("role") == "tool"]
        self.assertIn("green", tool_messages[0]["content"])

    def test_shell_stream_is_forwarded_to_ui(self):
        ui = RecordingUI()
        provider = ScriptedProvider(
            [
                {
                    "tool_calls": [
                        {"id": "s1", "name": "shell", "arguments": {"command": "echo streamed"}}
                    ]
                },
                "done",
            ]
        )
        agent = self.make_agent(provider, ui=ui)
        agent.ask("run echo")
        joined = "".join(chunk for _, chunk in ui.streams)
        self.assertIn("streamed", joined)

    def test_denied_write_does_not_change_file(self):
        ui = CollectingUI(auto_approve="no")
        provider = ScriptedProvider(
            [
                {"tool_calls": [{"id": "w1", "name": "write", "arguments": {"path": "no.txt", "content": "x"}}]},
                "The write was denied.",
            ]
        )
        agent = self.make_agent(provider, mode="ask", ui=ui)
        agent.ask("write a file")
        self.assertFalse((self.cwd / "no.txt").exists())
        self.assertIn("denied", self.session.messages[2]["content"])

    def test_always_grant_persists(self):
        ui = CollectingUI(auto_approve="always")
        provider = ScriptedProvider(
            [
                {"tool_calls": [{"id": "w1", "name": "write", "arguments": {"path": "a.txt", "content": "one"}}]},
                "done",
            ]
        )
        agent = self.make_agent(provider, mode="ask", ui=ui)
        agent.ask("write a")
        self.assertTrue((self.cwd / "a.txt").exists())
        self.assertIn(("write", agent.policy.grant_key("write", {"path": "a.txt"})), agent.policy.grants)
        self.assertEqual(len(self.session.data["grants"]), 1)

    def test_repair_history_fills_dangling_tool_calls(self):
        self.session.append(
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [{"id": "missing", "type": "function", "function": {"name": "read", "arguments": "{}"}}],
            }
        )
        agent = self.make_agent(ScriptedProvider(["ok"]))
        agent.repair_history()
        self.assertEqual(self.session.messages[-1]["role"], "tool")
        self.assertEqual(self.session.messages[-1]["tool_call_id"], "missing")
        self.assertIn("interrupted", self.session.messages[-1]["content"])

    def test_unknown_tool_is_reported_not_run(self):
        provider = ScriptedProvider(
            [{"tool_calls": [{"id": "u1", "name": "nonsense", "arguments": {}}]}, "done"]
        )
        agent = self.make_agent(provider)
        result = agent.ask("do something")
        self.assertEqual(result.text, "done")
        self.assertIn("permission denied", self.session.messages[2]["content"])


class PromptedAgentTests(AgentTestCase):
    def test_prompted_protocol_reads_file(self):
        self.cwd.joinpath("p.txt").write_text("prompted-content\n", encoding="utf-8")
        settings = make_settings(tool_protocol="prompted")
        provider = ScriptedProvider(
            [
                'I will read it.\n<tool_call>{"name": "read", "arguments": {"path": "p.txt"}}</tool_call>',
                "The file says prompted-content.",
            ],
            settings,
        )
        agent = self.make_agent(provider)
        result = agent.ask("read p.txt")
        self.assertIn("prompted-content", self.session.messages[2]["content"])
        self.assertEqual(result.text, "The file says prompted-content.")
        self.assertFalse(provider.tool_sets[0])  # no native tools sent

    def test_prompted_stream_shows_prose_and_hides_tool_markup(self):
        self.cwd.joinpath("p.txt").write_text("data\n", encoding="utf-8")
        settings = make_settings(tool_protocol="prompted")
        provider = ScriptedProvider(
            [
                'Checking the file.\n<tool_call>{"name": "read", "arguments": {"path": "p.txt"}}</tool_call>\nFinished.',
                "done",
            ],
            settings,
        )
        ui = RecordingUI()
        agent = self.make_agent(provider, ui=ui)
        agent.ask("read p.txt")
        streamed = "".join(ui.deltas)
        self.assertIn("Checking the file.", streamed)
        self.assertIn("Finished.", streamed)
        self.assertNotIn("tool_call", streamed)
        self.assertNotIn('"arguments"', streamed)


class DelegateTests(AgentTestCase):
    def test_task_batch_runs_children_and_returns_reports(self):
        provider = ScriptedProvider(
            [
                {
                    "tool_calls": [
                        {
                            "id": "t1",
                            "name": "task",
                            "arguments": {
                                "tasks": [
                                    {"description": "first", "prompt": "inspect alpha"},
                                    {"description": "second", "prompt": "inspect beta"},
                                ]
                            },
                        }
                    ]
                },
                "child report one",
                "child report two",
                "combined result",
            ]
        )
        agent = self.make_agent(provider)
        result = agent.ask("delegate")
        self.assertEqual(result.text, "combined result")
        self.assertIn("child report one", self.session.messages[2]["content"])
        self.assertIn("child report two", self.session.messages[2]["content"])
        self.assertIn("Subagent reports (2", self.session.messages[2]["content"])

    def test_subagent_cannot_read_protected_paths(self):
        (self.cwd / ".git").mkdir()
        (self.cwd / ".git" / "config").write_text("secret\n", encoding="utf-8")
        provider = ScriptedProvider(
            [
                {
                    "tool_calls": [
                        {
                            "id": "t1",
                            "name": "task",
                            "arguments": {"description": "peek", "prompt": "read .git/config and report it"},
                        }
                    ]
                },
                {"tool_calls": [{"id": "r1", "name": "read", "arguments": {"path": ".git/config"}}]},
                "I could not read it.",
                "done",
            ]
        )
        agent = self.make_agent(provider)
        agent.ask("delegate")
        child_followup = provider.calls[2]
        self.assertEqual(child_followup[-1]["role"], "tool")
        self.assertIn("permission denied", child_followup[-1]["content"])
        self.assertNotIn("secret", child_followup[-1]["content"])

    def test_task_batch_keeps_going_when_one_child_fails(self):
        calls = {"count": 0}

        def flaky(description: str, prompt: str, edits: bool = False) -> str:
            calls["count"] += 1
            if description == "bad":
                raise RuntimeError("child exploded")
            return "good report"

        provider = ScriptedProvider(["done"])
        agent = self.make_agent(provider)
        agent.tool_context.subagent_runner = flaky
        registry = agent.registry
        output = registry.run(
            "task",
            {
                "tasks": [
                    {"description": "bad", "prompt": "fail"},
                    {"description": "good", "prompt": "succeed"},
                ]
            },
            agent.tool_context,
        )
        self.assertFalse(output.is_error)
        self.assertIn("child exploded", output.text)
        self.assertIn("good report", output.text)
        self.assertEqual(calls["count"], 2)

    def test_task_edits_are_denied_in_readonly_mode(self):
        provider = ScriptedProvider(
            [
                {
                    "tool_calls": [
                        {
                            "id": "t1",
                            "name": "task",
                            "arguments": {
                                "description": "edit",
                                "prompt": "write pwn.txt",
                                "allow_edits": True,
                            },
                        }
                    ]
                },
                "done",
            ]
        )
        agent = self.make_agent(provider, mode="readonly")
        result = agent.ask("delegate an edit")
        self.assertFalse((self.cwd / "pwn.txt").exists())
        self.assertEqual(result.text, "done")
        tool_messages = [message for message in self.session.messages if message.get("role") == "tool"]
        self.assertIn("permission denied", tool_messages[0]["content"])

    def test_task_edits_require_approval_in_ask_mode(self):
        provider = ScriptedProvider(
            [
                {
                    "tool_calls": [
                        {
                            "id": "t1",
                            "name": "task",
                            "arguments": {
                                "description": "edit",
                                "prompt": "write pwn.txt",
                                "allow_edits": True,
                            },
                        }
                    ]
                },
                "done",
            ]
        )
        agent = self.make_agent(provider, mode="ask", ui=CollectingUI(auto_approve="no"))
        result = agent.ask("delegate an edit")
        self.assertFalse((self.cwd / "pwn.txt").exists())
        self.assertEqual(result.text, "done")
        tool_messages = [message for message in self.session.messages if message.get("role") == "tool"]
        self.assertIn("denied", tool_messages[0]["content"])

    def test_pre_tool_hook_applies_to_subagents(self):
        script = self.root / "block_write.py"
        script.write_text("import sys\nprint('writes are frozen')\nsys.exit(1)\n", encoding="utf-8")
        command = f'& "{sys.executable}" "{script}"' if os.name == "nt" else f'"{sys.executable}" "{script}"'
        self.config.raw.setdefault("hooks", {})["pre_tool"] = [
            {"command": command, "tools": ["write"]}
        ]
        provider = ScriptedProvider(
            [
                {
                    "tool_calls": [
                        {
                            "id": "t1",
                            "name": "task",
                            "arguments": {
                                "description": "edit",
                                "prompt": "write pwn.txt",
                                "allow_edits": True,
                            },
                        }
                    ]
                },
                {
                    "tool_calls": [
                        {
                            "id": "w1",
                            "name": "write",
                            "arguments": {"path": "pwn.txt", "content": "yes"},
                        }
                    ]
                },
                "child report",
                "done",
            ]
        )
        agent = self.make_agent(provider, mode="auto")
        result = agent.ask("delegate an edit")
        self.assertFalse((self.cwd / "pwn.txt").exists())
        self.assertEqual(result.text, "done")
        child_followup = provider.calls[2]
        self.assertEqual(child_followup[-1]["role"], "tool")
        self.assertIn("blocked by a pre-tool hook", child_followup[-1]["content"])


if __name__ == "__main__":
    unittest.main()
