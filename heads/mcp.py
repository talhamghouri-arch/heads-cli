"""Minimal Model Context Protocol client over stdio.

MCP servers are external processes that speak newline-delimited JSON-RPC on
stdin/stdout. Heads starts each configured server once, performs the
``initialize`` handshake, lists its tools, and exposes them to the model as
``mcp__<server>__<tool>``. Servers are opt-in: nothing runs unless
``mcp.servers`` names a command.

Servers start with secret-looking environment variables removed (the same
patterns as ``shell.env_deny``). Pass any credential a server needs in its own
``env`` block.
"""

from __future__ import annotations

import atexit
import json
import os
import queue
import re
import subprocess
import threading
import time
from typing import Any

from . import __version__
from .config import Config
from .permissions import env_allowed
from .tools.base import Tool, ToolOutput

PROTOCOL_VERSION = "2024-11-05"
MAX_TOOL_PAGES = 10


class MCPError(Exception):
    pass


def _clean_name(value: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_]", "_", value.strip())
    return cleaned or "tool"


def _content_text(result: dict[str, Any]) -> tuple[str, bool]:
    parts: list[str] = []
    for block in result.get("content") or []:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "text":
            parts.append(str(block.get("text") or ""))
        elif block.get("type") == "resource":
            resource = block.get("resource") or {}
            parts.append(str(resource.get("text") or resource.get("uri") or ""))
        else:
            parts.append(json.dumps(block, ensure_ascii=False))
    text = "\n".join(part for part in parts if part).strip()
    return (text or "(no output)"), bool(result.get("isError"))


class MCPClient:
    def __init__(
        self,
        name: str,
        command: str,
        args: list[str] | None = None,
        env: dict[str, str] | None = None,
        cwd: str | None = None,
        timeout: float = 30.0,
        env_deny: list[str] | None = None,
    ):
        self.name = name
        self.command = command
        self.args = list(args or [])
        self.extra_env = dict(env or {})
        self.cwd = cwd
        self.timeout = max(1.0, timeout)
        self.env_deny = list(env_deny or [])
        self.process: subprocess.Popen[str] | None = None
        self._lines: queue.Queue[str] = queue.Queue()
        self._stderr: list[str] = []
        self._next_id = 0
        self._closed = False
        self.tools: list[dict[str, Any]] = []

    def start(self) -> None:
        env = {key: value for key, value in os.environ.items() if env_allowed(key, self.env_deny)}
        env.update(self.extra_env)
        try:
            self.process = subprocess.Popen(
                [self.command, *self.args],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                cwd=self.cwd,
                env=env,
            )
        except OSError as exc:
            raise MCPError(f"cannot start {self.name}: {exc}") from None
        threading.Thread(target=self._read_stdout, name=f"mcp-{self.name}-out", daemon=True).start()
        threading.Thread(target=self._read_stderr, name=f"mcp-{self.name}-err", daemon=True).start()
        try:
            self.request(
                "initialize",
                {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "heads", "version": __version__},
                },
            )
            self.notify("notifications/initialized", {})
            self.tools = self._list_tools()
        except Exception:
            self.close()
            raise

    def _read_stdout(self) -> None:
        process = self.process
        if process is None or process.stdout is None:
            return
        try:
            for line in process.stdout:
                line = line.strip()
                if line:
                    self._lines.put(line)
        except (OSError, ValueError):
            return

    def _read_stderr(self) -> None:
        process = self.process
        if process is None or process.stderr is None:
            return
        try:
            for line in process.stderr:
                self._stderr.append(line.rstrip())
                del self._stderr[:-40]
        except (OSError, ValueError):
            return

    def _send(self, payload: dict[str, Any]) -> None:
        process = self.process
        if process is None or process.stdin is None:
            raise MCPError(f"{self.name}: server is not running")
        try:
            process.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
            process.stdin.flush()
        except (OSError, ValueError) as exc:
            raise MCPError(f"{self.name}: cannot write to server: {exc}") from None

    def request(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        if self._closed:
            raise MCPError(f"{self.name}: client is closed")
        self._next_id += 1
        request_id = self._next_id
        self._send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params or {}})
        deadline = time.monotonic() + self.timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                detail = f" (stderr: {self._stderr[-1]})" if self._stderr else ""
                raise MCPError(f"{self.name}: timed out waiting for {method}{detail}")
            try:
                line = self._lines.get(timeout=min(remaining, 0.25))
            except queue.Empty:
                if self.process is not None and self.process.poll() is not None:
                    # The reader thread may still be draining the final line
                    # the server wrote before exiting.
                    try:
                        line = self._lines.get(timeout=0.5)
                    except queue.Empty:
                        detail = f" (stderr: {self._stderr[-1]})" if self._stderr else ""
                        raise MCPError(
                            f"{self.name}: server exited while waiting for {method}{detail}"
                        ) from None
                else:
                    continue
            try:
                message = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(message, dict) or message.get("id") != request_id:
                continue
            error = message.get("error")
            if error:
                if isinstance(error, dict):
                    raise MCPError(f"{self.name}: {error.get('message') or error}")
                raise MCPError(f"{self.name}: {error}")
            result = message.get("result")
            return result if isinstance(result, dict) else {}

    def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        self._send({"jsonrpc": "2.0", "method": method, "params": params or {}})

    def _list_tools(self) -> list[dict[str, Any]]:
        tools: list[dict[str, Any]] = []
        cursor = None
        for _ in range(MAX_TOOL_PAGES):
            params = {"cursor": cursor} if cursor else {}
            result = self.request("tools/list", params)
            page = result.get("tools")
            if isinstance(page, list):
                tools.extend(item for item in page if isinstance(item, dict))
            cursor = result.get("nextCursor")
            if not cursor:
                break
        return tools

    def call_tool(self, name: str, arguments: dict[str, Any]) -> tuple[str, bool]:
        result = self.request("tools/call", {"name": name, "arguments": arguments or {}})
        return _content_text(result)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        process = self.process
        if process is None:
            return
        try:
            if process.stdin:
                process.stdin.close()
        except (OSError, ValueError):
            pass
        try:
            process.terminate()
            process.wait(timeout=3)
        except (OSError, subprocess.TimeoutExpired):
            try:
                process.kill()
            except OSError:
                pass
        for stream in (process.stdin, process.stdout, process.stderr):
            try:
                if stream:
                    stream.close()
            except (OSError, ValueError):
                pass


class MCPManager:
    def __init__(self, config: Config):
        self.config = config
        self.clients: dict[str, MCPClient] = {}
        self.errors: list[tuple[str, str]] = []
        self._failed: set[str] = set()
        atexit.register(self.close)

    def _server_configs(self) -> dict[str, Any]:
        servers = self.config.mcp.get("servers")
        return servers if isinstance(servers, dict) else {}

    def client(self, name: str, entry: Any) -> MCPClient | None:
        if name in self.clients:
            return self.clients[name]
        if name in self._failed:
            # Do not respawn a server that already failed this session.
            return None
        try:
            if isinstance(entry, str):
                command, args, env, cwd, timeout = entry.strip(), [], {}, None, None
            elif isinstance(entry, dict):
                command = str(entry.get("command") or "").strip()
                args = entry.get("args") or []
                env = entry.get("env") or {}
                cwd = entry.get("cwd")
                timeout = entry.get("timeout")
            else:
                raise MCPError("entry must be a command string or an object")
            if not command:
                raise MCPError("missing command")
            if not isinstance(args, list):
                raise MCPError("args must be an array")
            if not isinstance(env, dict):
                raise MCPError("env must be an object")
            client = MCPClient(
                name,
                command,
                [str(item) for item in args],
                {str(key): str(value) for key, value in env.items()},
                str(cwd) if cwd else None,
                float(timeout or self.config.mcp.get("timeout", 30)),
                env_deny=list(self.config.shell.get("env_deny") or []),
            )
            client.start()
        except Exception as exc:
            self._failed.add(name)
            message = f"{type(exc).__name__}: {exc}"
            if not any(server == name for server, _ in self.errors):
                self.errors.append((name, message))
            return None
        self.clients[name] = client
        return client

    def tools(self) -> list[Tool]:
        tools: list[Tool] = []
        seen: set[str] = set()
        for server, entry in self._server_configs().items():
            client = self.client(str(server), entry)
            if client is None:
                continue
            for spec in client.tools:
                tool = self._wrap(client, str(server), spec)
                if tool is None or tool.name in seen:
                    # Two servers whose names sanitize to the same tool name
                    # would otherwise crash registry construction.
                    continue
                seen.add(tool.name)
                tools.append(tool)
        return tools

    def _wrap(self, client: MCPClient, server: str, spec: dict[str, Any]) -> Tool | None:
        raw_name = str(spec.get("name") or "").strip()
        if not raw_name:
            return None
        schema = spec.get("inputSchema")
        if not isinstance(schema, dict):
            schema = {"type": "object", "properties": {}}
        description = str(spec.get("description") or f"MCP tool {raw_name} from {server}")[:4000]
        tool_name = f"mcp__{_clean_name(server)}__{_clean_name(raw_name)}"

        def handler(ctx, args, _client=client, _raw=raw_name, _server=server):
            text, is_error = _client.call_tool(_raw, args or {})
            return ToolOutput(
                text=text,
                display=f"MCP {_server}/{_raw}",
                detail=text[:4000],
                is_error=is_error,
            )

        return Tool(tool_name, description, schema, handler)

    def close(self) -> None:
        for client in self.clients.values():
            client.close()
        self.clients.clear()
