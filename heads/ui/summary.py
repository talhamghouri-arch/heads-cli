"""One-line descriptions of tool calls for the terminal."""

from __future__ import annotations

import json
from typing import Any

from .render import sanitize


def _short(value: Any, limit: int = 90) -> str:
    text = sanitize(str(value or "")).replace("\n", " ").replace("\r", " ").strip()
    if len(text) > limit:
        return text[: limit - 1] + "..."
    return text


def describe_call(name: str, args: dict[str, Any]) -> str:
    args = args or {}
    if name in ("read", "write", "edit", "list_dir"):
        path = _short(args.get("path") or ".", 100)
        if name == "edit" and args.get("replace_all"):
            return f"{path} (all)"
        return path
    if name == "glob":
        pattern = _short(args.get("pattern"), 80)
        base = args.get("path")
        return f"{pattern}" + (f" in {_short(base, 50)}" if base else "")
    if name == "grep":
        pattern = _short(args.get("pattern"), 60)
        include = args.get("include")
        return f"/{pattern}/" + (f" [{_short(include, 40)}]" if include else "")
    if name == "shell":
        return _short(args.get("command"), 110)
    if name == "todo_write":
        todos = args.get("todos") or []
        return f"update plan ({len(todos)} items)"
    if name == "task":
        return _short(args.get("description"), 80)
    if args:
        rendered = json.dumps(args, ensure_ascii=False)
        return _short(rendered, 100)
    return ""


def tool_line(name: str, args: dict[str, Any]) -> str:
    safe_name = sanitize(name)
    summary = describe_call(name, args)
    return f"{safe_name}({summary})" if summary else safe_name
