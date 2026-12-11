"""Tool types and execution registry."""

from __future__ import annotations

import difflib
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from ..config import Config
from ..permissions import PermissionPolicy, WorkspacePathError
from ..session import Session
from ..util import truncate_middle

IGNORED_DIRS = {
    ".git",
    ".hg",
    ".svn",
    ".heads",
    "__pycache__",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    "node_modules",
    ".venv",
    "venv",
    "env",
    ".tox",
    "dist",
    "build",
    "target",
    ".next",
    ".nuxt",
    "coverage",
}

MAX_READ_BYTES = 5 * 1024 * 1024
MAX_WRITE_BYTES = 5 * 1024 * 1024


@dataclass
class ToolOutput:
    text: str
    display: str = ""
    detail: str = ""
    diff: str = ""
    is_error: bool = False
    data: dict[str, Any] = field(default_factory=dict)


@dataclass
class ToolContext:
    cwd: Path
    config: Config
    session: Session
    policy: PermissionPolicy
    subagent_runner: Callable[[str, str, bool], str] | None = None
    # Set by the interactive UI so the ask_user tool can reach the user.
    ask_user: Callable[[str, list[str]], str] | None = None
    # Set by an embedding server (the IDE bridge) so long-running tools can
    # stop promptly when the user presses Stop.
    cancel_event: Any = None
    # Set by the agent around each tool call. Tools that produce incremental
    # output (currently shell) use it to show real work instead of a canned
    # progress animation.
    output_callback: Callable[[str], None] | None = None

    def path(self, raw: str | None, default: str = ".") -> Path:
        return self.policy.allow_path(raw, default)

    def path_allowed(self, path: Path) -> bool:
        """Whether a discovered entry is safe to read (no symlink escapes)."""
        try:
            self.policy.validate_path(path)
            return True
        except WorkspacePathError:
            return False

    def emit_output(self, text: str) -> None:
        if not text or self.output_callback is None:
            return
        try:
            self.output_callback(text)
        except Exception:
            # A broken UI must never break the command that is running.
            pass

    def relative(self, path: Path) -> str:
        try:
            return path.resolve().relative_to(self.cwd.resolve()).as_posix()
        except ValueError:
            return str(path)

    def clip(self, text: str, limit: int | None = None) -> str:
        cap = limit or int(self.config.agent.get("max_tool_output", 20_000))
        return truncate_middle(text, cap)


@dataclass
class Tool:
    name: str
    description: str
    parameters: dict[str, Any]
    handler: Callable[[ToolContext, dict[str, Any]], ToolOutput]
    preview_handler: Callable[[ToolContext, dict[str, Any]], tuple[str, str]] | None = None

    def schema(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }

    def preview(self, ctx: ToolContext, args: dict[str, Any]) -> tuple[str, str]:
        if self.preview_handler:
            try:
                return self.preview_handler(ctx, args)
            except Exception as exc:  # previews must never block execution
                return f"{self.name}", f"preview unavailable: {exc}"
        return self.name, json.dumps(args, indent=2, ensure_ascii=False)


class ToolRegistry:
    def __init__(self, tools: list[Tool] | None = None):
        self.tools: dict[str, Tool] = {}
        for tool in tools or []:
            self.register(tool)

    def register(self, tool: Tool) -> None:
        if tool.name in self.tools:
            raise ValueError(f"duplicate tool: {tool.name}")
        self.tools[tool.name] = tool

    def subset(self, names: set[str]) -> "ToolRegistry":
        return ToolRegistry([tool for name, tool in self.tools.items() if name in names])

    def get(self, name: str) -> Tool | None:
        return self.tools.get(name)

    def names(self) -> list[str]:
        return list(self.tools)

    def schemas(self) -> list[dict[str, Any]]:
        return [tool.schema() for tool in self.tools.values()]

    def run(self, name: str, args: dict[str, Any], ctx: ToolContext) -> ToolOutput:
        tool = self.tools.get(name)
        if not tool:
            return ToolOutput(text=f"Error: unknown tool {name!r}", display=f"unknown tool {name}", is_error=True)
        # Defense in depth: the agent already made this decision, but direct
        # registry callers (the ! shell escape, tests, future integrations)
        # must not be able to bypass a hard deny.
        decision = ctx.policy.decide(name, args or {})
        if decision.action == "deny":
            return ToolOutput(
                text=f"Error: permission denied: {decision.reason}",
                display=f"{name} denied",
                detail=decision.reason,
                is_error=True,
            )
        try:
            output = tool.handler(ctx, args or {})
            if not isinstance(output, ToolOutput):
                output = ToolOutput(text=str(output))
            if output.text:
                output.text = ctx.clip(output.text)
            return output
        except KeyboardInterrupt:
            raise
        except Exception as exc:
            return ToolOutput(
                text=f"Error: {type(exc).__name__}: {exc}",
                display=f"{name} failed",
                detail=str(exc),
                is_error=True,
            )


def unified_diff(before: str, after: str, path: str, context: int = 3) -> str:
    before_lines = before.splitlines()
    after_lines = after.splitlines()
    diff = list(
        difflib.unified_diff(
            before_lines,
            after_lines,
            fromfile=f"a/{path}",
            tofile=f"b/{path}",
            n=context,
            lineterm="",
        )
    )
    if len(diff) > 400:
        diff = diff[:400] + ["... diff truncated ..."]
    return "\n".join(diff)


def read_text_raw(path: Path, strict: bool = False) -> str:
    """Read text without newline translation so edits preserve CRLF.

    strict=True refuses files that are not valid UTF-8 instead of silently
    replacing bytes; mutating tools use it to avoid corrupting unknown data.
    """
    data = path.read_bytes()
    if len(data) > MAX_READ_BYTES:
        raise ValueError(f"file is too large ({len(data)} bytes; limit {MAX_READ_BYTES})")
    if b"\x00" in data[:8192]:
        raise ValueError("file appears to be binary")
    if strict:
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError(f"file is not valid UTF-8 ({exc}); refusing to modify it") from None
    return data.decode("utf-8", errors="replace")


def write_text_raw(path: Path, text: str) -> None:
    if len(text.encode("utf-8")) > MAX_WRITE_BYTES:
        raise ValueError(f"content is too large (limit {MAX_WRITE_BYTES} bytes)")
    if "\x00" in text:
        raise ValueError("refusing to write binary content")
    path.parent.mkdir(parents=True, exist_ok=True)
    # newline="" keeps exactly the line endings the model supplied.
    with open(path, "w", encoding="utf-8", newline="") as handle:
        handle.write(text)
