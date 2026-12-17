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

STATUS_LABELS = {"ok": "ok", "warn": "warn", "fail": "FAIL"}


def _check(name: str, status: str, detail: str) -> dict[str, str]:
    return {"name": name, "status": status, "detail": detail}


def run_doctor(config: Config, provider) -> dict[str, Any]:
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
    checks.append(_check("config", "ok", loaded))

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
        root = _git_root(config.cwd)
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

    return {
        "heads_version": __version__,
        "ok": not any(check["status"] == "fail" for check in checks),
        "checks": checks,
    }


def _git_root(cwd: Path) -> str:
    try:
        proc = subprocess.run(
            ["git", "-C", str(cwd), "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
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
