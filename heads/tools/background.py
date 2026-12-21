"""Background shell sessions: start a long command, read it, stop it.

A normal ``shell`` call blocks until the command ends. This module keeps a
session-scoped table of running processes so a dev server or a watch task can
start and keep working. Output is buffered (bounded) and read incrementally.
"""

from __future__ import annotations

import atexit
import codecs
import os
import subprocess
import threading
import time
import uuid
from typing import Any

from ..util import format_duration
from .base import Tool, ToolContext, ToolOutput
from .shell import (
    _clean_env,
    _kill_tree,
    _shell_argv,
    sandbox_argv,
    sandbox_available,
    sandbox_backend,
)

MAX_JOBS = 8
MAX_BUFFER = 200_000

_JOBS: dict[str, dict[str, "_Job"]] = {}
_JOBS_LOCK = threading.Lock()


class _Job:
    def __init__(self, command: str, process: subprocess.Popen, workdir: str):
        self.id = uuid.uuid4().hex[:8]
        self.command = command
        self.process = process
        self.workdir = workdir
        self.started = time.monotonic()
        self.finished: float | None = None
        self.exit_code: int | None = None
        self.killed = False
        self.lock = threading.Lock()
        self.chunks: list[str] = []
        self.size = 0
        self.offset = 0
        self.reader = threading.Thread(target=self._read, name=f"heads-bg-{self.id}", daemon=True)
        self.reader.start()

    @property
    def running(self) -> bool:
        return self.process.poll() is None

    def _read(self) -> None:
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        stream = self.process.stdout
        try:
            if stream is not None:
                fd = stream.fileno()
                while True:
                    try:
                        raw = os.read(fd, 8192)
                    except (OSError, ValueError):
                        break
                    if not raw:
                        break
                    text = decoder.decode(raw)
                    if not text:
                        continue
                    with self.lock:
                        self.chunks.append(text)
                        self.size += len(text)
                        self._trim()
        finally:
            code = self.process.wait()
            with self.lock:
                self.exit_code = code
                self.finished = time.monotonic()

    def _trim(self) -> None:
        """Keep the buffer bounded, dropping text the model already read."""
        while self.size > MAX_BUFFER and self.chunks:
            dropped = self.chunks.pop(0)
            self.size -= len(dropped)
            self.offset = max(0, self.offset - len(dropped))

    def new_output(self) -> str:
        with self.lock:
            text = "".join(self.chunks)
            fresh = text[self.offset :]
            self.offset = len(text)
            self._trim()
        return fresh

    def kill(self) -> None:
        self.killed = True
        _kill_tree(self.process)


def _table(ctx: ToolContext) -> dict[str, _Job]:
    key = str(getattr(ctx.session, "id", "") or id(ctx.session))
    with _JOBS_LOCK:
        return _JOBS.setdefault(key, {})


def _find(ctx: ToolContext, job_id: str) -> _Job:
    table = _table(ctx)
    job = table.get(str(job_id or "").strip())
    if job is None:
        known = ", ".join(sorted(table)) or "none"
        raise ValueError(f"no background job {job_id!r} (known: {known})")
    return job


def _running(table: dict[str, _Job]) -> int:
    return sum(1 for job in table.values() if job.running)


def background_tool(ctx: ToolContext, args: dict[str, Any]) -> ToolOutput:
    command = str(args.get("command") or "").strip()
    if not command:
        raise ValueError("command is required")
    workdir = ctx.path(str(args.get("workdir") or "."))
    if not workdir.is_dir():
        raise NotADirectoryError(f"workdir is not a directory: {args.get('workdir')}")
    table = _table(ctx)
    if _running(table) >= MAX_JOBS:
        raise ValueError(f"{MAX_JOBS} background jobs are already running; stop one first")
    backend = sandbox_backend(ctx)
    if backend != "off" and not sandbox_available(backend):
        raise ValueError(f"shell sandbox {backend!r} is enabled but its executable is not installed")
    argv = sandbox_argv(
        backend,
        _shell_argv(command),
        workdir,
        ctx.cwd,
        image=str(ctx.config.shell.get("sandbox_image") or "debian:stable-slim"),
        network=bool(ctx.config.shell.get("sandbox_network", False)),
    )
    kwargs: dict[str, Any] = {}
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    process = subprocess.Popen(
        argv,
        cwd=str(workdir),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        env=_clean_env(ctx),
        **kwargs,
    )
    job = _Job(command, process, ctx.relative(workdir))
    table[job.id] = job
    return ToolOutput(
        text=(
            f"Started job {job.id} in the background.\n"
            f"$ {command}\n"
            f"Use shell_output with id {job.id} to read it, and shell_kill to stop it."
        ),
        display=f"Background job {job.id} started",
        detail=f"$ {command}\nworkdir: {job.workdir}",
        data={"id": job.id, "pid": process.pid},
    )


def output_tool(ctx: ToolContext, args: dict[str, Any]) -> ToolOutput:
    job = _find(ctx, str(args.get("id") or ""))
    wait = max(0.0, min(float(args.get("wait_seconds", 0) or 0), 60.0))
    deadline = time.monotonic() + wait
    while job.running and time.monotonic() < deadline:
        time.sleep(0.1)
    fresh = job.new_output()
    status = "running" if job.running else f"exited {job.exit_code}"
    if job.killed:
        status = "killed"
    elapsed = format_duration(time.monotonic() - job.started)
    body = fresh.strip() or "(no new output)"
    if job.running:
        tail = "Still running; call shell_output again to wait for more."
    else:
        tail = "The job has finished."
    return ToolOutput(
        text=f"[{job.id}] {status} - {elapsed}\n$ {job.command}\n\n{body}\n\n{tail}",
        display=f"Background {job.id} ({status})",
        detail=f"$ {job.command}\n{body}",
        is_error=(not job.running and job.exit_code not in (0, None)),
        data={"id": job.id, "running": job.running, "exit_code": job.exit_code},
    )


def kill_tool(ctx: ToolContext, args: dict[str, Any]) -> ToolOutput:
    job = _find(ctx, str(args.get("id") or ""))
    was_running = job.running
    if was_running:
        job.kill()
        try:
            job.process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            pass
    return ToolOutput(
        text=f"Stopped job {job.id}." if was_running else f"Job {job.id} had already stopped.",
        display=f"Background {job.id} stopped",
        data={"id": job.id, "was_running": was_running},
    )


def _stop_all() -> None:
    with _JOBS_LOCK:
        jobs = [job for table in _JOBS.values() for job in table.values()]
    for job in jobs:
        try:
            if job.running:
                job.kill()
        except OSError:
            pass


atexit.register(_stop_all)

BACKGROUND_TOOLS = [
    Tool(
        name="shell_background",
        description=(
            "Start a long-running command (dev server, watcher, build) and return at once with a job id. "
            "Use shell_output to read its output and shell_kill to stop it. Do not use it for short commands."
        ),
        parameters={
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "Command line to run"},
                "workdir": {"type": "string", "description": "Workspace-relative working directory"},
            },
            "required": ["command"],
        },
        handler=background_tool,
    ),
    Tool(
        name="shell_output",
        description=(
            "Read new output from a background job started with shell_background. "
            "wait_seconds (0-60) waits for more output before returning."
        ),
        parameters={
            "type": "object",
            "properties": {
                "id": {"type": "string", "description": "Job id from shell_background"},
                "wait_seconds": {"type": "number", "description": "Seconds to wait for output (default 0, max 60)"},
            },
            "required": ["id"],
        },
        handler=output_tool,
    ),
    Tool(
        name="shell_kill",
        description="Stop a background job and its child processes.",
        parameters={
            "type": "object",
            "properties": {"id": {"type": "string", "description": "Job id from shell_background"}},
            "required": ["id"],
        },
        handler=kill_tool,
    ),
]
