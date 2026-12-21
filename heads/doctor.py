"""Self-check for the local Heads setup."""

from __future__ import annotations

import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from . import __version__
from .config import Config
from .providers import RoutingProvider
from .tools import default_registry
from .util import clean_subprocess_env

STATUS_LABELS = {"ok": "ok", "warn": "warn", "fail": "FAIL"}


def _check(name: str, status: str, detail: str) -> dict[str, str]:
    return {"name": name, "status": status, "detail": detail}


def _live_check(provider) -> dict[str, str]:
    """Run one small real request to check auth, model, streaming, and tools."""
    import time

    from .providers.base import ProviderError

    settings = getattr(provider, "settings", provider)
    tool = {
        "type": "function",
        "function": {
            "name": "heads_ping",
            "description": "Connection test. Reply with value ok. It has no side effects.",
            "parameters": {
                "type": "object",
                "properties": {"value": {"type": "string"}},
                "required": ["value"],
            },
        },
    }
    chunks: list[str] = []
    started = time.monotonic()
    try:
        response = provider.complete(
            [{"role": "user", "content": "Run the connection check."}],
            [tool],
            'Call the heads_ping tool once with value "ok". Do not add other text.',
            on_text=chunks.append,
        )
    except ProviderError as exc:
        message = " ".join(str(getattr(exc, "message", exc)).split())[:200]
        return _check("live", "fail", f"request failed: {message or 'provider error'}")
    except Exception as exc:
        message = " ".join(str(exc).split())[:200]
        return _check("live", "fail", f"request failed: {type(exc).__name__}: {message}")
    elapsed = time.monotonic() - started
    calls = response.tool_calls or []
    called = any(call.name == "heads_ping" and not call.parse_error for call in calls)
    streamed = bool("".join(chunks).strip())
    has_text = bool((response.content or "").strip())
    if not calls and not has_text:
        return _check("live", "fail", f"empty response from {settings.name}/{settings.model} in {elapsed:.2f}s")
    if settings.tool_protocol == "prompted":
        tool_note = "tool call not tested (prompted protocol)"
    elif called:
        tool_note = "tool call ok"
    else:
        tool_note = "model did not call the test tool"
    stream_note = "streaming text ok" if streamed else "no text stream seen"
    detail = f"{settings.name}/{settings.model} replied in {elapsed:.2f}s; {stream_note}; {tool_note}"
    status = "ok" if (called or (settings.tool_protocol == "prompted" and streamed)) else "warn"
    return _check("live", status, detail)


def run_doctor(config: Config, provider, live: bool = False) -> dict[str, Any]:
    """Return local setup checks. Never prints or returns a secret value."""
    checks: list[dict[str, str]] = []
    version = sys.version_info
    checks.append(
        _check(
            "python",
            "ok" if version >= (3, 10) else "fail",
            f"Python {platform.python_version()} (need 3.10 or newer)",
        )
    )
    checks.append(_check("version", "ok", f"heads {__version__}"))

    try:
        cwd_ok = config.cwd.is_dir()
    except OSError:
        cwd_ok = False
    checks.append(_check("workspace", "ok" if cwd_ok else "fail", str(config.cwd)))
    if config.project_root != config.cwd:
        checks.append(_check("project root", "ok", str(config.project_root)))

    state_dir = config.data_dir
    state_writable = os.access(state_dir if state_dir.exists() else config.cwd, os.W_OK)
    checks.append(
        _check(
            "state directory",
            "ok" if state_writable else "fail",
            f"{state_dir} ({'writable' if state_writable else 'not writable'})",
        )
    )

    loaded = ", ".join(config.loaded_files) if config.loaded_files else "built-in defaults"
    if config.project_path and not config.project_trusted:
        loaded += " (project config untrusted: restrictive settings only; use --trust-project to enable hooks/MCP)"
    checks.append(_check("config", "ok", loaded))
    warnings = list(getattr(config, "warnings", []) or [])
    if warnings:
        shown = "; ".join(warnings[:5])
        more = f"; ... {len(warnings) - 5} more" if len(warnings) > 5 else ""
        checks.append(_check("config keys", "warn", shown + more))
    else:
        checks.append(_check("config keys", "ok", "all keys recognized"))

    from .skills import project_skill_count

    project_skills = project_skill_count(config.cwd)
    if project_skills and not config.project_trusted:
        checks.append(
            _check(
                "skills",
                "warn",
                f"{project_skills} project skill file(s) in .heads/skills are not loaded; use --trust-project",
            )
        )
    else:
        checks.append(
            _check(
                "skills",
                "ok",
                f"{project_skills} project skill file(s)" if project_skills else "no project skills",
            )
        )

    settings = getattr(provider, "settings", provider)
    checks.append(
        _check(
            "provider",
            "ok",
            f"{settings.name}/{settings.model} at {settings.base_url} ({settings.tool_protocol} tools)",
        )
    )

    if isinstance(provider, RoutingProvider):
        routes = provider.routes
        usable = [route for route in routes if route.key or route.settings.is_local]
        checks.append(
            _check("routing", "ok", f"enabled with {len(routes)} route(s), {len(usable)} usable")
        )
        if usable:
            names = []
            for route in routes:
                if route.settings.is_local:
                    source = "local"
                elif route.key:
                    source = route.key_label or "key"
                else:
                    source = "no key"
                names.append(f"{route.settings.name} ({source})")
            checks.append(_check("credential", "ok", ", ".join(names)))
        else:
            env = settings.api_key_env or "HEADS_API_KEY"
            checks.append(
                _check("credential", "warn", f"no key or local route for {settings.name}; run /api or export {env}")
            )
    else:
        if settings.is_local:
            checks.append(_check("credential", "ok", "local endpoint; no API key needed"))
        elif config.api_key(settings):
            label = next((name for name, value in config.api_keys(settings) if value), "api_key")
            checks.append(_check("credential", "ok", f"configured ({label})"))
        else:
            env = settings.api_key_env or "HEADS_API_KEY"
            checks.append(_check("credential", "warn", f"no key for {settings.name}; run /api or export {env}"))

    permissions = config.permissions
    rules = permissions.get("rules") if isinstance(permissions.get("rules"), dict) else {}
    allow_rules = len(rules.get("allow") or []) if isinstance(rules.get("allow"), list) else 0
    deny_rules = len(rules.get("deny") or []) if isinstance(rules.get("deny"), list) else 0
    checks.append(
        _check(
            "permissions",
            "ok",
            f"mode {config.mode}; {allow_rules} allow and {deny_rules} deny rule(s)",
        )
    )

    from .tools.shell import SANDBOX_EXECUTABLES, sandbox_available

    sandbox = str(config.shell.get("sandbox") or "off").strip().lower()
    if sandbox == "off":
        checks.append(_check("sandbox", "ok", "off; shell guardrails only (set shell.sandbox to enable OS confinement)"))
    elif sandbox in SANDBOX_EXECUTABLES:
        available = sandbox_available(sandbox)
        detail = (
            f"{sandbox} required by config; "
            f"{'found ' + str(shutil.which(SANDBOX_EXECUTABLES[sandbox])) if available else 'executable not found'}"
        )
        if available and sandbox in ("bwrap", "sandbox-exec"):
            detail += "; writes and network are confined, host files stay readable"
            if sandbox == "bwrap" and not bool(config.shell.get("sandbox_hide_home", False)):
                detail += "; shell.sandbox_hide_home can hide home directories"
        checks.append(_check("sandbox", "ok" if available else "fail", detail))
    else:
        checks.append(_check("sandbox", "fail", f"unknown shell.sandbox value: {sandbox!r}"))

    from .credentials import backend_label, backend_name

    store = backend_name()
    checks.append(
        _check(
            "credential store",
            "ok" if store else "warn",
            backend_label(store) if store else "not available; saved keys use owner-only config file",
        )
    )

    hooks = config.hooks
    hook_count = sum(len(value) for value in hooks.values() if isinstance(value, list))
    checks.append(_check("hooks", "ok", f"{hook_count} configured"))

    mcp = config.mcp
    servers = mcp.get("servers") if isinstance(mcp, dict) else None
    server_count = len(servers) if isinstance(servers, dict) else 0
    checks.append(_check("mcp", "ok", f"{server_count} server(s) configured (doctor does not start them)"))

    try:
        registry = default_registry(config, include_task=True, include_mcp=False)
        checks.append(_check("tools", "ok", f"{len(registry.names())} tools available"))
    except Exception as exc:  # diagnostics must still report the other checks
        checks.append(_check("tools", "fail", f"could not build tool registry: {exc}"))

    git = shutil.which("git")
    if not git:
        checks.append(_check("git", "warn", "git not found; /diff and git-aware features are limited"))
    else:
        root = _git_root(config.cwd, list(config.shell.get("env_deny") or []))
        if root:
            checks.append(_check("git", "ok", f"repository at {root}"))
        else:
            checks.append(_check("git", "ok", "not a git repository (/diff uses file checkpoints)"))

    stdin_tty = bool(getattr(sys.stdin, "isatty", lambda: False)())
    stdout_tty = bool(getattr(sys.stdout, "isatty", lambda: False)())
    tty = stdin_tty and stdout_tty
    checks.append(
        _check(
            "terminal",
            "ok" if tty else "warn",
            "interactive TTY" if tty else "not a TTY; use -p or --stream-json for headless runs",
        )
    )

    if live:
        checks.append(_live_check(provider))

    return {
        "heads_version": __version__,
        "ok": not any(check["status"] == "fail" for check in checks),
        "checks": checks,
    }


def _git_root(cwd: Path, env_deny: list[str] | None = None) -> str:
    try:
        proc = subprocess.run(
            ["git", "-C", str(cwd), "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            env=clean_subprocess_env(env_deny or [], {"GIT_OPTIONAL_LOCKS": "0"}),
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    if proc.returncode != 0:
        return ""
    return proc.stdout.strip()


def format_checks(checks: list[dict[str, str]]) -> list[str]:
    lines = []
    for check in checks:
        label = STATUS_LABELS.get(check.get("status", ""), check.get("status", "?"))
        lines.append(f"[{label}] {check.get('name')}: {check.get('detail')}")
    return lines
