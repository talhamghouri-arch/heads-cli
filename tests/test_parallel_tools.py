"""Parallel read-only tool execution tests."""

from __future__ import annotations

import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from heads.agent import Agent
from heads.config import Config
from heads.permissions import PermissionPolicy
from heads.providers.base import LLMResponse, ToolCall, Usage
from heads.session import Session
from heads.tools import Tool, ToolOutput, ToolRegistry
from heads.ui.base import NullUI
from tests.helpers import ScriptedProvider, make_settings


class ParallelTests(unittest.TestCase):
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

    def build(self, parallel=True, concurrency=4):
        config = Config.load(self.cwd)
        config.raw["agent"]["parallel_tools"] = parallel
        config.raw["agent"]["tool_concurrency"] = concurrency
        state = {"active": 0, "max_active": 0, "events": []}
        lock = threading.Lock()

        def read_handler(ctx, args):
            group = args.get("group", "default")
            with lock:
                state["active"] += 1
                state["max_active"] = max(state["max_active"], state["active"])
                state["events"].append(("begin", group))
            time.sleep(0.15)
            with lock:
                state["active"] -= 1
                state["events"].append(("end", group))
            return ToolOutput(text=f"read {group}", display=f"read {group}")

        def write_handler(ctx, args):
            group = args.get("group", "write")
            with lock:
                state["events"].append(("write", group))
            return ToolOutput(text=f"wrote {group}")

        tools = [
            Tool("read", "fake read", {"type": "object", "properties": {}}, read_handler),
            Tool("glob", "fake glob", {"type": "object", "properties": {}}, read_handler),
            Tool("grep", "fake grep", {"type": "object", "properties": {}}, read_handler),
            Tool("write", "fake write", {"type": "object", "properties": {}}, write_handler),
        ]
        first = LLMResponse(
            content="",
            tool_calls=[
                ToolCall("c1", "read", {"group": "a"}),
                ToolCall("c2", "glob", {"group": "b"}),
                ToolCall("c3", "grep", {"group": "c"}),
            ],
            usage=Usage(5, 2),
            stop_reason="tool_calls",
        )
        second = LLMResponse(content="done", usage=Usage(5, 2), stop_reason="stop")
        provider = ScriptedProvider([first, second], settings=make_settings())
        session = Session.create(self.cwd, "fake", "fake-model")
        policy = PermissionPolicy(self.cwd, "auto")
        agent = Agent(provider, ToolRegistry(tools), policy, session, config, ui=NullUI())
        return agent, provider, session, state

    def test_read_only_batch_runs_concurrently_and_keeps_order(self):
        agent, provider, session, state = self.build(parallel=True)
        result = agent.ask("read three things")
        self.assertFalse(result.error, result.error)
        self.assertEqual(result.tool_calls, 3)
        self.assertGreaterEqual(state["max_active"], 2)
        tool_messages = [m for m in session.messages if m["role"] == "tool"]
        self.assertEqual([m["tool_call_id"] for m in tool_messages], ["c1", "c2", "c3"])
        self.assertEqual([m["content"] for m in tool_messages], ["read a", "read b", "read c"])

    def test_parallel_can_be_disabled(self):
        agent, provider, session, state = self.build(parallel=False)
        result = agent.ask("read three things")
        self.assertFalse(result.error, result.error)
        self.assertEqual(state["max_active"], 1)

    def test_concurrency_limit_is_respected(self):
        agent, provider, session, state = self.build(parallel=True, concurrency=1)
        result = agent.ask("read three things")
        self.assertFalse(result.error, result.error)
        self.assertEqual(state["max_active"], 1)

    def test_mutating_calls_break_batches_and_keep_order(self):
        agent, provider, session, state = self.build(parallel=True)
        calls = [
            ToolCall("c1", "read", {"group": "before"}),
            ToolCall("c2", "write", {"group": "middle"}),
            ToolCall("c3", "read", {"group": "after"}),
        ]
        provider.responses = [
            LLMResponse(content="", tool_calls=calls, usage=Usage(1, 1), stop_reason="tool_calls"),
            LLMResponse(content="done", usage=Usage(1, 1), stop_reason="stop"),
        ]
        result = agent.ask("mixed")
        self.assertFalse(result.error, result.error)
        self.assertEqual(result.tool_calls, 3)
        events = state["events"]
        write_at = events.index(("write", "middle"))
        before_end = events.index(("end", "before"))
        after_begin = events.index(("begin", "after"))
        self.assertLess(before_end, write_at)
        self.assertLess(write_at, after_begin)

    def test_mixed_batch_in_one_response(self):
        agent, provider, session, state = self.build(parallel=True)
        calls = [
            ToolCall("c1", "read", {"group": "before"}),
            ToolCall("c2", "write", {"group": "middle"}),
            ToolCall("c3", "read", {"group": "after"}),
        ]
        provider.responses = [
            LLMResponse(content="", tool_calls=calls, usage=Usage(1, 1), stop_reason="tool_calls"),
            LLMResponse(content="done", usage=Usage(1, 1), stop_reason="stop"),
        ]
        result = agent.ask("mixed")
        self.assertFalse(result.error, result.error)
        events = state["events"]
        write_at = events.index(("write", "middle"))
        self.assertLess(events.index(("end", "before")), write_at)
        self.assertLess(write_at, events.index(("begin", "after")))


if __name__ == "__main__":
    unittest.main()
