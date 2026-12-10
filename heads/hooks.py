"""User-configured lifecycle hooks.

Hooks are shell commands declared in config under ``hooks``. They receive the
event name, tool name, and JSON arguments in environment variables. A failing
``pre_tool`` hook blocks the call; a ``post_tool`` hook can add context to the
tool result. They run with a scrubbed environment and a hard timeout.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from dataclasses import dataclass
from typing import Any

from .config import Config
from .permissions import env_allowed

DEFAULT_TIMEOUT = 30.0


@dataclass
class HookOutcome:
    command: str
    ok: bool
    output: str = ""


def _shell_argv(command: str) -> list[str]:
    if os.name == "nt":
        pwsh = shutil.which("pwsh") or shutil.which("powershell")
        if pwsh:
            return [pwsh, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", command]
        return ["cmd.exe", "/d", "/s", "/c", command]
    shell = os.environ.get("SHELL") or shutil.which("bash") or shutil.which("sh") or "/bin/sh"
    return [shell, "-c", command]


def _clean_env(config: Config) -> dict[str, str]:
    deny = list(config.shell.get("env_deny") or [])
    env = {key: value for key, value in os.environ.items() if env_allowed(key, deny)}
    env.update(
        {
            "PAGER": "cat",
            "GIT_PAGER": "cat",
            "GIT_TERMINAL_PROMPT": "0",
            "NO_COLOR": "1",
            "PYTHONIOENCODING": "utf-8",
        }
    )
    return env


def _entries(config: Config, event: str, tool: str | None) -> list[str]:
    hooks = config.hooks
    raw = hooks.get(event)
    if not isinstance(raw, list):
        return []
    commands: list[str] = []
    for item in raw:
        if isinstance(item, str):
            commands.append(item)
        elif isinstance(item, dict):
            command = str(item.get("command") or "").strip()
            if not command:
                continue
            tools = item.get("tools")
            if isinstance(tools, list) and tools and tool not in tools:
                continue
            commands.append(command)
    return commands


def run_hooks(
    config: Config,
    event: str,
    tool: str | None = None,
    args: dict[str, Any] | None = None,
) -> list[HookOutcome]:
    commands = _entries(config, event, tool)
    if not commands:
        return []
    try:
        timeout = float(config.hooks.get("timeout", DEFAULT_TIMEOUT))
    except (TypeError, ValueError):
        timeout = DEFAULT_TIMEOUT
    timeout = max(1.0, timeout)
    results: list[HookOutcome] = []
    for command in commands:
        env = _clean_env(config)
        env.update(
            {
                "HEADS_EVENT": event,
                "HEADS_TOOL": tool or "",
                "HEADS_ARGS": json.dumps(args or {}, ensure_ascii=False),
            }
        )
        try:
            process = subprocess.run(
                _shell_argv(command),
                cwd=str(config.cwd),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                env=env,
            )
            output = (process.stdout or "").strip()
            results.append(HookOutcome(command, process.returncode == 0, output[:4000]))
        except subprocess.TimeoutExpired:
            results.append(HookOutcome(command, False, f"hook timed out after {timeout:.0f}s"))
        except OSError as exc:
            results.append(HookOutcome(command, False, f"{type(exc).__name__}: {exc}"))
    return results
