"""Desktop hand-off tool: open a file, a URL, or an application."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import webbrowser
from pathlib import Path
from typing import Any

from .base import Tool, ToolContext, ToolOutput

URL_PREFIXES = ("http://", "https://")


def _is_url(target: str) -> bool:
    return target.lower().startswith(URL_PREFIXES)


def _detached(command: list[str], cwd: Path) -> int:
    """Start a process that outlives Heads and has no attached console."""
    kwargs: dict[str, Any] = {}
    if os.name == "nt":
        flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(
            subprocess, "CREATE_NEW_PROCESS_GROUP", 0
        )
        if flags:
            kwargs["creationflags"] = flags
    else:
        kwargs["start_new_session"] = True
    process = subprocess.Popen(
        command,
        cwd=str(cwd),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
        **kwargs,
    )
    return process.pid


def _open_with_os(target: str) -> None:
    """Hand a file or URL to the desktop's default handler, no shell involved."""
    if os.name == "nt":
        os.startfile(target)  # type: ignore[attr-defined]
        return
    opener = "open" if sys.platform == "darwin" else "xdg-open"
    subprocess.Popen(
        [opener, target],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


def open_tool(ctx: ToolContext, args: dict[str, Any]) -> ToolOutput:
    target = str(args.get("target") or "").strip()
    if not target:
        raise ValueError("target is required")
    if "\x00" in target or "\n" in target:
        raise ValueError("target must be a single line without control characters")
    raw_arguments = args.get("arguments") or []
    if not isinstance(raw_arguments, list):
        raise ValueError("arguments must be an array of strings")
    extras = [str(item) for item in raw_arguments]
    application = bool(args.get("application", False))

    if application:
        if _is_url(target):
            raise ValueError("application must be an executable name or path, not a URL")
        resolved = shutil.which(target)
        if not resolved and Path(target).is_file():
            resolved = str(Path(target))
        if not resolved:
            raise ValueError(f"application not found on PATH: {target}")
        pid = _detached([resolved, *extras], ctx.cwd)
        name = Path(resolved).name
        return ToolOutput(
            text=f"Started {resolved} (pid {pid}). It runs in the background.",
            display=f"Opened app {name}",
            detail=f"{resolved} {' '.join(extras)}".strip(),
            data={"target": resolved, "pid": pid, "application": True},
        )

    if _is_url(target):
        if not webbrowser.open(target):
            raise ValueError(f"no browser accepted the URL: {target}")
        return ToolOutput(
            text=f"Opened {target} in the default browser.",
            display="Opened URL in the browser",
            detail=target,
            data={"target": target, "url": True},
        )

    path = ctx.path(target)
    if not path.exists():
        raise FileNotFoundError(f"no such file or folder: {target}")
    _open_with_os(str(path))
    rel = ctx.relative(path)
    kind = "folder" if path.is_dir() else "file"
    return ToolOutput(
        text=f"Opened {rel} ({kind}) with the default application.",
        display=f"Opened {rel}",
        detail=str(path),
        data={"target": rel},
    )


def _preview_open(ctx: ToolContext, args: dict[str, Any]) -> tuple[str, str]:
    target = str(args.get("target") or "").strip()
    if args.get("application"):
        return f"Start application {target}", f"{target} {' '.join(map(str, args.get('arguments') or []))}".strip()
    if _is_url(target):
        return "Open URL in the browser", target
    return f"Open {target}", "with the default application for this file type"


SYSTEM_TOOLS = [
    Tool(
        name="open",
        description=(
            "Open a file, folder, URL, or application on the user's desktop. Use target for a workspace "
            "path or an http(s) URL; the operating system opens it with the default handler. Set "
            "application=true to start an installed program by name, with optional arguments. "
            "The tool returns immediately; it does not wait for the app to close."
        ),
        parameters={
            "type": "object",
            "properties": {
                "target": {
                    "type": "string",
                    "description": "Workspace path, http(s) URL, or application name when application=true",
                },
                "application": {
                    "type": "boolean",
                    "description": "Start target as an application instead of opening it with its default handler",
                },
                "arguments": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Command-line arguments for an application launch",
                },
            },
            "required": ["target"],
        },
        handler=open_tool,
        preview_handler=_preview_open,
    )
]
