"""Shell execution tool."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

from ..permissions import env_allowed
from ..sandbox import describe as sandbox_describe, plan as sandbox_plan
from ..util import format_duration, truncate_middle
from .base import Tool, ToolContext, ToolOutput


def _shell_argv(command: str) -> list[str]:
    if os.name == "nt":
        pwsh = shutil.which("pwsh") or shutil.which("powershell")
        if pwsh:
            return [pwsh, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", command]
        return ["cmd.exe", "/d", "/s", "/c", command]
    shell = os.environ.get("SHELL") or shutil.which("bash") or shutil.which("sh") or "/bin/sh"
    return [shell, "-c", command]


def _kill_tree(process: subprocess.Popen) -> None:
    if process.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(process.pid)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    else:
        try:
            os.killpg(os.getpgid(process.pid), 9)
        except OSError:
            process.kill()


def _clean_env(ctx: ToolContext) -> dict[str, str]:
    deny = list(ctx.config.shell.get("env_deny") or [])
    env = {key: value for key, value in os.environ.items() if env_allowed(key, deny)}
    # Keep pagers and credential prompts from hanging a non-interactive command.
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


def _read_process_output(
    process: subprocess.Popen,
    callback,
    limit: int,
) -> tuple[str, int, bool]:
    """Read a command's combined output without buffering an unbounded stream.

    Returns (text, total_chars, truncated). At most `limit` characters are kept,
    split between the head and tail so both the command start and the final
    error stay visible to the model.
    """
    import codecs
    import collections

    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    head_cap = max(1, limit * 2 // 3)
    tail_cap = max(1, limit - head_cap)
    head: list[str] = []
    head_len = 0
    tail: collections.deque[str] = collections.deque()
    tail_len = 0
    total = 0
    shown = 0
    truncated = False

    def keep(chunk: str) -> None:
        nonlocal head_len, tail_len, truncated
        if head_len < head_cap:
            take = chunk[: head_cap - head_len]
            head.append(take)
            head_len += len(take)
            chunk = chunk[len(take) :]
        if not chunk:
            return
        truncated = True
        tail.append(chunk)
        tail_len += len(chunk)
        while tail_len > tail_cap and tail:
            removed = tail.popleft()
            tail_len -= len(removed)
            if len(tail) == 1 and tail_len > tail_cap:
                tail[0] = tail[0][-tail_cap:]
                tail_len = len(tail[0])

    stream = process.stdout
    assert stream is not None
    fd = stream.fileno()
    while True:
        try:
            raw = os.read(fd, 8192)
        except (OSError, ValueError):
            break
        if not raw:
            break
        chunk = decoder.decode(raw)
        if not chunk:
            continue
        total += len(chunk)
        keep(chunk)
        if callback is not None and shown < limit:
            piece = chunk[: limit - shown]
            shown += len(piece)
            callback(piece)
    try:
        final = decoder.decode(b"", final=True)
        if final:
            total += len(final)
            keep(final)
            if callback is not None and shown < limit:
                callback(final[: limit - shown])
    except UnicodeDecodeError:
        pass
    return "".join(head) + "".join(tail), total, truncated


def shell_tool(ctx: ToolContext, args: dict[str, Any]) -> ToolOutput:
    command = str(args.get("command") or "").strip()
    if not command:
        raise ValueError("command is required")
    decision = ctx.policy.decide("shell", args)
    if decision.action == "deny":
        raise PermissionError(decision.reason)
    workdir = ctx.path(str(args.get("workdir") or "."))
    if not workdir.exists():
        raise FileNotFoundError(f"workdir does not exist: {args.get('workdir')}")
    if not workdir.is_dir():
        raise NotADirectoryError(f"workdir is not a directory: {args.get('workdir')}")
    timeout = float(args.get("timeout", ctx.config.shell.get("timeout", 120)))
    timeout = max(1.0, min(timeout, 600.0))
    sandbox = sandbox_plan(command, _shell_argv(command), workdir, ctx.config)
    argv = sandbox.argv
    kwargs: dict[str, Any] = {}
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True

    limit = int(ctx.config.shell.get("max_output", 20_000))
    started = time.monotonic()
    process = subprocess.Popen(
        argv,
        cwd=str(workdir),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        env=_clean_env(ctx),
        **kwargs,
    )
    holder: dict[str, Any] = {}

    def read() -> None:
        try:
            holder["result"] = _read_process_output(process, ctx.emit_output, limit)
        except Exception as exc:  # a broken reader must not kill the process
            holder["error"] = f"{type(exc).__name__}: {exc}"

    reader = threading.Thread(target=read, name="heads-shell-output", daemon=True)
    reader.start()
    timed_out = False
    cancelled = False
    try:
        try:
            while True:
                try:
                    process.wait(timeout=0.1)
                    break
                except subprocess.TimeoutExpired:
                    if ctx.cancel_event is not None and ctx.cancel_event.is_set():
                        cancelled = True
                        _kill_tree(process)
                        try:
                            process.wait(timeout=10)
                        except subprocess.TimeoutExpired:
                            pass
                        break
                    if time.monotonic() - started >= timeout:
                        timed_out = True
                        _kill_tree(process)
                        try:
                            process.wait(timeout=10)
                        except subprocess.TimeoutExpired:
                            pass
                        break
        finally:
            reader.join(timeout=10)
    except KeyboardInterrupt:
        _kill_tree(process)
        try:
            process.wait(timeout=5)
        except (subprocess.TimeoutExpired, OSError):
            pass
        reader.join(timeout=2)
        raise
    finally:
        if reader.is_alive():
            try:
                process.stdout.close()  # type: ignore[union-attr]
            except (OSError, AttributeError):
                pass
            reader.join(timeout=1)
        try:
            process.stdout.close()  # type: ignore[union-attr]
        except (OSError, AttributeError):
            pass

    duration = time.monotonic() - started
    output, total_chars, truncated = holder.get("result", ("", 0, False))
    if "error" in holder and not output:
        output = f"[output reader failed: {holder['error']}]"
    body = output.strip() or "(no output)"
    if truncated:
        body += f"\n... [output truncated after {total_chars} characters]"
    code = process.returncode
    rel_dir = ctx.relative(workdir)
    status = "cancelled" if cancelled else f"exit {code if code is not None else '?'}"
    sandbox_note = f", {sandbox.label()}" if sandbox.enabled else ""
    if cancelled:
        text = f"Command cancelled by the user and killed.\n$ {command}\n\n{body}"
    elif timed_out:
        text = f"Command timed out after {timeout:.0f}s and was killed.\n$ {command}\n\n{body}"
    else:
        text = f"Exit code: {code}\n$ {command}\n\n{body}"
    if code not in (0, None) and not cancelled:
        text = f"Command failed. {text}"
    return ToolOutput(
        text=text,
        display=f"Shell ({format_duration(duration)}, {status}{sandbox_note})",
        detail=(
            f"$ {command}\n"
            + (f"sandbox: {sandbox.label()}\n" if sandbox.enabled else "")
            + (truncate_middle(output, 5000) if output.strip() else "(no output)")
        ),
        is_error=timed_out or cancelled or code not in (0, None),
        data={
            "exit_code": code,
            "duration": duration,
            "workdir": rel_dir,
            "timed_out": timed_out,
            "cancelled": cancelled,
            "sandbox": sandbox.backend,
        },
    )


def _preview_shell(ctx: ToolContext, args: dict[str, Any]) -> tuple[str, str]:
    command = str(args.get("command") or "").strip()
    workdir = str(args.get("workdir") or ".")
    sandbox = sandbox_describe(ctx.config)
    detail = f"$ {command}\n\nworkdir: {workdir}"
    if sandbox:
        detail += "\nsandbox: " + sandbox
    return "Run shell command", detail


SHELL_TOOLS = [
    Tool(
        name="shell",
        description=(
            "Run a shell command in the workspace and return combined stdout/stderr plus the exit code. "
            "The shell is PowerShell (pwsh) on Windows and $SHELL/bash on Unix. Each call starts fresh in the "
            "workspace (or the given workdir); cd does not persist. Use a generous timeout for builds/tests. "
            "Never run interactive programs or commands that require a password."
        ),
        parameters={
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "Command line to execute"},
                "workdir": {"type": "string", "description": "Workspace-relative working directory"},
                "timeout": {"type": "number", "description": "Seconds before the process tree is killed (default 120, max 600)"},
            },
            "required": ["command"],
        },
        handler=shell_tool,
        preview_handler=_preview_shell,
    )
]
