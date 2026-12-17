"""MCP stdio client: handshake, tool listing, and a real tool call."""

from __future__ import annotations

import os
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest.mock import patch

from heads.config import Config
from heads.permissions import PermissionPolicy
from heads.session import Session
from heads.tools import ToolContext, default_registry

SERVER = """
import json
import os
import sys


def send(payload):
    sys.stdout.write(json.dumps(payload) + "\\n")
    sys.stdout.flush()


for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    message = json.loads(line)
    method = message.get("method")
    request_id = message.get("id")
    if method == "initialize":
        send({"jsonrpc": "2.0", "id": request_id, "result": {
            "protocolVersion": "2024-11-05",
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "fake", "version": "1"},
        }})
    elif method == "tools/list":
        send({"jsonrpc": "2.0", "id": request_id, "result": {"tools": [
            {
                "name": "echo",
                "description": "Echo the text back",
                "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]},
            },
            {
                "name": "env",
                "description": "Return one environment variable value",
                "inputSchema": {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]},
            },
        ]}})
    elif method == "tools/call":
        params = message.get("params", {})
        arguments = params.get("arguments", {})
        if params.get("name") == "env":
            text = "env:" + str(os.environ.get(str(arguments.get("name", "")), ""))
        else:
            text = "echo:" + str(arguments.get("text", ""))
        send({"jsonrpc": "2.0", "id": request_id, "result": {
            "content": [{"type": "text", "text": text}],
        }})
    elif request_id is not None:
        send({"jsonrpc": "2.0", "id": request_id, "result": {}})
"""


class MCPTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.cwd = self.root / "repo"
        self.home = self.root / "home"
        self.cwd.mkdir()
        self.home.mkdir()
        self.env = patch.dict(os.environ, {"HEADS_HOME": str(self.home)}, clear=False)
        self.env.start()
        self.server = self.root / "server.py"
        self.server.write_text(textwrap.dedent(SERVER), encoding="utf-8")
        self.config = Config.load(self.cwd)
        self.config.raw.setdefault("mcp", {})["servers"] = {
            "fake": {"command": sys.executable, "args": [str(self.server)], "timeout": 10}
        }
        self.session = Session.create(self.cwd, "fake", "model")
        self.policy = PermissionPolicy(self.cwd, "auto")
        self.ctx = ToolContext(self.cwd, self.config, self.session, self.policy)

    def tearDown(self):
        self.config.close_mcp()
        self.env.stop()
        self.tmp.cleanup()

    def test_tools_are_listed_and_callable(self):
        registry = default_registry(self.config)
        self.assertIn("mcp__fake__echo", registry.names())
        result = registry.run("mcp__fake__echo", {"text": "hi"}, self.ctx)
        self.assertFalse(result.is_error, result.text)
        self.assertIn("echo:hi", result.text)

    def test_secret_env_is_scrubbed_unless_configured(self):
        with patch.dict(
            os.environ,
            {"OPENAI_API_KEY": "sk-test-secret", "HEADS_TEST_PLAIN": "visible"},
            clear=False,
        ):
            self.config.raw["mcp"]["servers"]["fake"]["env"] = {"MCP_ALLOWED_TOKEN": "explicit"}
            registry = default_registry(self.config)
            secret = registry.run("mcp__fake__env", {"name": "OPENAI_API_KEY"}, self.ctx)
            plain = registry.run("mcp__fake__env", {"name": "HEADS_TEST_PLAIN"}, self.ctx)
            explicit = registry.run("mcp__fake__env", {"name": "MCP_ALLOWED_TOKEN"}, self.ctx)
        self.assertFalse(secret.is_error, secret.text)
        self.assertEqual(secret.text, "env:")
        self.assertEqual(plain.text, "env:visible")
        self.assertEqual(explicit.text, "env:explicit")

    def test_no_servers_means_no_tools(self):
        self.config.raw["mcp"]["servers"] = {}
        registry = default_registry(self.config)
        self.assertFalse(any(name.startswith("mcp__") for name in registry.names()))


if __name__ == "__main__":
    unittest.main()
