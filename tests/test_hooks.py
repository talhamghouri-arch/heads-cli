"""Lifecycle hooks: environment, filtering, blocking, and agent wiring."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from heads.agent import Agent
from heads.config import Config
from heads.hooks import run_hooks
from heads.permissions import PermissionPolicy
from heads.session import Session
from heads.tools import default_registry
from heads.ui.base import CollectingUI
from tests.helpers import ScriptedProvider


class HookTests(unittest.TestCase):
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
        self.config.raw.setdefault("hooks", {})

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def script(self, name: str, body: str) -> str:
        path = self.root / name
        path.write_text(body, encoding="utf-8")
        # PowerShell needs the call operator before a quoted executable path;
        # POSIX shells treat a quoted command name as the command itself.
        if os.name == "nt":
            return f'& "{sys.executable}" "{path}"'
        return f'"{sys.executable}" "{path}"'

    def test_post_hook_receives_tool_environment(self):
        command = self.script(
            "post.py",
            "import os\nprint('tool=' + os.environ.get('HEADS_TOOL', ''))\n",
        )
        self.config.raw["hooks"]["post_tool"] = [{"command": command, "tools": ["write"]}]
        outcomes = run_hooks(self.config, "post_tool", "write", {"path": "a.txt"})
        self.assertEqual(len(outcomes), 1)
        self.assertTrue(outcomes[0].ok)
        self.assertIn("tool=write", outcomes[0].output)
        # A different tool does not run the filtered hook.
        self.assertEqual(run_hooks(self.config, "post_tool", "read", {}), [])

    def test_failing_pre_hook_blocks_agent_write(self):
        command = self.script(
            "pre.py",
            "import sys\nprint('writes are frozen')\nsys.exit(1)\n",
        )
        self.config.raw["hooks"]["pre_tool"] = [{"command": command, "tools": ["write"]}]
        session = Session.create(self.cwd, "fake", "model")
        provider = ScriptedProvider(
            [
                {"tool_calls": [{"name": "write", "arguments": {"path": "a.txt", "content": "x"}}]},
                "done",
            ]
        )
        agent = Agent(
            provider,
            default_registry(self.config),
            PermissionPolicy(self.cwd, "auto"),
            session,
            self.config,
            CollectingUI(),
        )
        result = agent.ask("write a.txt")
        self.assertFalse((self.cwd / "a.txt").exists())
        self.assertEqual(result.text, "done")
        tool_messages = [m for m in session.messages if m["role"] == "tool"]
        self.assertIn("blocked by a pre-tool hook", tool_messages[0]["content"])
        self.assertIn("writes are frozen", tool_messages[0]["content"])

    def test_post_hook_output_is_added_to_tool_result(self):
        command = self.script("post2.py", "print('lint passed')\n")
        self.config.raw["hooks"]["post_tool"] = [{"command": command, "tools": ["write"]}]
        session = Session.create(self.cwd, "fake", "model")
        provider = ScriptedProvider(
            [
                {"tool_calls": [{"name": "write", "arguments": {"path": "b.txt", "content": "y"}}]},
                "done",
            ]
        )
        agent = Agent(
            provider,
            default_registry(self.config),
            PermissionPolicy(self.cwd, "auto"),
            session,
            self.config,
            CollectingUI(),
        )
        agent.ask("write b.txt")
        tool_messages = [m for m in session.messages if m["role"] == "tool"]
        self.assertIn("[hook output]", tool_messages[0]["content"])
        self.assertIn("lint passed", tool_messages[0]["content"])


if __name__ == "__main__":
    unittest.main()
