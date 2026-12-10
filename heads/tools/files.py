"""Filesystem tools: read, write, edit, glob, grep, list_dir."""

from __future__ import annotations

import fnmatch
import os
import re
from pathlib import Path
from typing import Any

from ..util import display_width, truncate_middle
from .base import (
    IGNORED_DIRS,
    MAX_READ_BYTES,
    Tool,
    ToolContext,
    ToolOutput,
    read_text_raw,
    unified_diff,
    write_text_raw,
)

MAX_LINE_CHARS = 2000
MAX_GLOB_RESULTS = 300
MAX_GREP_RESULTS = 200
MAX_GREP_FILES = 10_000
MAX_PATTERN_CHARS = 2000


def _int_arg(args: dict[str, Any], key: str, default: int) -> int:
    value = args.get(key, default)
    try:
        return int(value)
    except (TypeError, ValueError):
        raise ValueError(f"{key} must be an integer") from None


def _ignored(path: Path, root: Path) -> bool:
    try:
        parts = path.relative_to(root).parts
    except ValueError:
        parts = path.parts
    return any(part in IGNORED_DIRS for part in parts)


def _numbered(lines: list[str], start: int, width: int) -> str:
    rows = []
    for number, line in enumerate(lines, start=start):
        if len(line) > MAX_LINE_CHARS:
            line = line[:MAX_LINE_CHARS] + f" ... [line truncated, {len(line)} chars]"
        rows.append(f"{number:>{width}}\t{line}")
    return "\n".join(rows)


def read_tool(ctx: ToolContext, args: dict[str, Any]) -> ToolOutput:
    path = ctx.path(str(args.get("path") or ""))
    offset = _int_arg(args, "offset", 1)
    limit = _int_arg(args, "limit", 2000)
    if offset < 1:
        raise ValueError("offset must be >= 1")
    limit = max(1, min(limit, 2000))
    if not path.exists():
        raise FileNotFoundError(f"no such file: {args.get('path')}")
    if path.is_dir():
        raise IsADirectoryError(f"{args.get('path')} is a directory; use list_dir")
    text = read_text_raw(path)
    lines = text.splitlines()
    total = len(lines)
    if not lines:
        return ToolOutput(text=f"{ctx.relative(path)} is empty.", display=f"Read {ctx.relative(path)} (empty)")
    if offset > total:
        raise ValueError(f"offset {offset} is past the end of the file ({total} lines)")
    selected = lines[offset - 1 : offset - 1 + limit]
    body = _numbered(selected, offset, len(str(total)))
    header = f"File: {ctx.relative(path)} ({total} lines, {len(text.encode('utf-8'))} bytes)"
    if offset > 1 or offset - 1 + len(selected) < total:
        last = offset + len(selected) - 1
        header += f"\nShowing lines {offset}-{last}. Use offset/limit for more."
    return ToolOutput(
        text=header + "\n\n" + body,
        display=f"Read {ctx.relative(path)} ({len(selected)} of {total} lines)",
    )


def _line_count(value: str) -> str:
    return f"{len(value.splitlines())} lines"


def write_tool(ctx: ToolContext, args: dict[str, Any]) -> ToolOutput:
    path = ctx.path(str(args.get("path") or ""))
    content = args.get("content")
    if not isinstance(content, str):
        raise ValueError("content must be a string")
    if path.exists() and path.is_dir():
        raise IsADirectoryError(f"{args.get('path')} is a directory")
    existed = path.exists()
    before = read_text_raw(path, strict=True) if existed else ""
    if existed and before == content:
        return ToolOutput(
            text=f"No change: {ctx.relative(path)} already has exactly that content.",
            display=f"Write {ctx.relative(path)} (unchanged)",
        )
    checkpoint = ctx.session.begin_checkpoint(path, "write")
    try:
        write_text_raw(path, content)
    finally:
        ctx.session.finish_checkpoint(checkpoint, path)
    rel = ctx.relative(path)
    diff = unified_diff(before, content, rel)
    verb = "Updated" if existed else "Created"
    text = f"{verb} {rel} ({_line_count(content)})."
    if "\n" not in content and content:
        text += " Note: file has no trailing newline."
    return ToolOutput(
        text=text,
        display=f"{verb} {rel} ({_line_count(content)})",
        diff=diff,
        detail=diff,
        data={"path": rel},
    )


def _preview_write(ctx: ToolContext, args: dict[str, Any]) -> tuple[str, str]:
    path = ctx.path(str(args.get("path") or ""))
    content = str(args.get("content") or "")
    before = read_text_raw(path, strict=True) if path.exists() and not path.is_dir() else ""
    return f"{'Update' if path.exists() else 'Create'} {ctx.relative(path)}", unified_diff(before, content, ctx.relative(path))


def _expand_edit_strings(original: str, old: str, new: str) -> tuple[str, str]:
    """Match the model's LF strings to a CRLF file, or vice versa."""
    if "\r\n" in original:
        if "\r\n" not in old and "\n" in old:
            old = old.replace("\n", "\r\n")
        if "\r\n" not in new and "\n" in new:
            new = new.replace("\n", "\r\n")
    elif "\r\n" in old:
        old = old.replace("\r\n", "\n")
        new = new.replace("\r\n", "\n")
    return old, new


def _edit_core(ctx: ToolContext, args: dict[str, Any], apply: bool) -> tuple[ToolOutput | None, str, str, str]:
    path = ctx.path(str(args.get("path") or ""))
    old = args.get("old_string")
    new = args.get("new_string")
    replace_all = bool(args.get("replace_all", False))
    if not isinstance(old, str) or not isinstance(new, str):
        raise ValueError("old_string and new_string must be strings")
    if not old:
        raise ValueError("old_string must not be empty; use write for new files")
    if old == new:
        raise ValueError("old_string and new_string are identical")
    if not path.exists():
        raise FileNotFoundError(f"no such file: {args.get('path')} (use write for new files)")
    if path.is_dir():
        raise IsADirectoryError(f"{args.get('path')} is a directory")
    before = read_text_raw(path, strict=True)
    old, new = _expand_edit_strings(before, old, new)
    count = before.count(old)
    if count == 0:
        raise ValueError("old_string was not found verbatim; re-read the file and copy the exact text")
    if count > 1 and not replace_all:
        occurrences = []
        cursor = 0
        for _ in range(min(count, 10)):
            cursor = before.find(old, cursor) + 1
            occurrences.append(before[:cursor].count("\n") + 1)
        raise ValueError(
            f"old_string occurs {count} times (lines {', '.join(map(str, occurrences))}); "
            "include more surrounding context or set replace_all=true"
        )
    after = before.replace(old, new) if replace_all else before.replace(old, new, 1)
    diff = unified_diff(before, after, ctx.relative(path))
    if not apply:
        return None, before, after, diff
    rel = ctx.relative(path)
    checkpoint = ctx.session.begin_checkpoint(path, "edit")
    try:
        write_text_raw(path, after)
    finally:
        ctx.session.finish_checkpoint(checkpoint, path)
    replacements = count if replace_all else 1
    text = f"Edited {rel} ({replacements} replacement{'s' if replacements != 1 else ''})."
    # A short context window helps small models confirm the right location without
    # shipping the whole diff back into the context.
    after_lines = after.splitlines()
    first_new = 0
    for index, line in enumerate(after_lines):
        if line in new.splitlines() and line:
            first_new = max(0, index - 2)
            break
    snippet = after_lines[first_new : first_new + 8]
    if snippet:
        text += "\n\n" + "\n".join(f"{first_new + i + 1}\t{line}" for i, line in enumerate(snippet))
    return (
        ToolOutput(
            text=text,
            display=f"Edited {rel} (+{max(0, len(after.splitlines()) - len(before.splitlines()))} lines)",
            diff=diff,
            detail=diff,
            data={"path": rel},
        ),
        before,
        after,
        diff,
    )


def edit_tool(ctx: ToolContext, args: dict[str, Any]) -> ToolOutput:
    output, _, _, _ = _edit_core(ctx, args, apply=True)
    assert output is not None
    return output


def _preview_edit(ctx: ToolContext, args: dict[str, Any]) -> tuple[str, str]:
    _, _, _, diff = _edit_core(ctx, args, apply=False)
    return f"Edit {ctx.relative(ctx.path(str(args.get('path') or '')))}", diff


def glob_tool(ctx: ToolContext, args: dict[str, Any]) -> ToolOutput:
    pattern = str(args.get("pattern") or "").strip()
    if not pattern:
        raise ValueError("pattern is required")
    if len(pattern) > MAX_PATTERN_CHARS:
        raise ValueError(f"pattern is too long (limit {MAX_PATTERN_CHARS} characters)")
    normalized = pattern.replace("\\", "/")
    if Path(normalized).is_absolute() or ".." in Path(normalized).parts:
        raise ValueError("pattern must be relative and must not contain '..'")
    base = ctx.path(str(args.get("path") or "."))
    if not base.exists():
        raise FileNotFoundError(f"no such path: {args.get('path')}")
    if base.is_file():
        candidates = [base] if fnmatch.fnmatch(base.name, normalized) else []
    else:
        candidates = []
        try:
            for path in base.glob(normalized):
                if path.is_file() and not _ignored(path, ctx.cwd) and ctx.path_allowed(path):
                    candidates.append(path)
        except (ValueError, OSError) as exc:
            raise ValueError(f"invalid glob pattern: {exc}") from None
    candidates.sort(key=lambda path: (path.stat().st_mtime if path.exists() else 0, str(path)), reverse=True)
    truncated = len(candidates) > MAX_GLOB_RESULTS
    candidates = candidates[:MAX_GLOB_RESULTS]
    if not candidates:
        return ToolOutput(text=f"No files matched {pattern!r} in {ctx.relative(base)}", display=f"Glob {pattern} (no matches)")
    rels = [ctx.relative(path) for path in candidates]
    text = f"{len(rels)} file{'s' if len(rels) != 1 else ''} matched {pattern!r}:\n" + "\n".join(rels)
    if truncated:
        text += f"\n... results capped at {MAX_GLOB_RESULTS}; narrow the pattern."
    return ToolOutput(
        text=text,
        display=f"Glob {pattern} ({len(rels)} files)",
        detail="\n".join(rels[:20]),
    )


def _include_matcher(include: str | None):
    patterns = [part.strip() for part in (include or "").split(",") if part.strip()]
    if not patterns:
        return lambda rel, name: True

    def match(rel: str, name: str) -> bool:
        return any(fnmatch.fnmatch(rel, pattern) or fnmatch.fnmatch(name, pattern) for pattern in patterns)

    return match


def grep_tool(ctx: ToolContext, args: dict[str, Any]) -> ToolOutput:
    pattern = str(args.get("pattern") or "")
    if not pattern:
        raise ValueError("pattern is required")
    if len(pattern) > MAX_PATTERN_CHARS:
        raise ValueError(f"pattern is too long (limit {MAX_PATTERN_CHARS} characters)")
    try:
        regex = re.compile(pattern, 0 if args.get("case_sensitive", True) else re.IGNORECASE)
    except re.error as exc:
        raise ValueError(f"invalid regular expression: {exc}") from None
    base = ctx.path(str(args.get("path") or "."))
    include = str(args["include"]) if args.get("include") else None
    matches_filter = _include_matcher(include)
    context = max(0, min(_int_arg(args, "context", 0), 5))
    max_results = max(1, min(_int_arg(args, "max_results", 100), MAX_GREP_RESULTS))
    files: list[Path] = []
    if base.is_file():
        files = [base]
    elif base.is_dir():
        for root, dirs, names in os.walk(base):
            dirs[:] = sorted(d for d in dirs if d not in IGNORED_DIRS)
            for name in sorted(names):
                path = Path(root) / name
                rel = ctx.relative(path)
                if matches_filter(rel, name.__str__()):
                    files.append(path)
                    if len(files) >= MAX_GREP_FILES:
                        break
            if len(files) >= MAX_GREP_FILES:
                break
    else:
        raise FileNotFoundError(f"no such path: {args.get('path')}")

    results: list[str] = []
    match_count = 0
    truncated = False
    for path in files:
        if _ignored(path, ctx.cwd) or not ctx.path_allowed(path):
            continue
        try:
            if path.stat().st_size > MAX_READ_BYTES:
                continue
            data = path.read_bytes()
        except OSError:
            continue
        if b"\x00" in data[:8192]:
            continue
        lines = data.decode("utf-8", errors="replace").splitlines()
        hit_lines = [index for index, line in enumerate(lines) if regex.search(line)]
        if not hit_lines:
            continue
        rel = ctx.relative(path)
        printed: set[int] = set()
        for hit in hit_lines:
            if match_count >= max_results:
                truncated = True
                break
            match_count += 1
            start = max(0, hit - context)
            end = min(len(lines), hit + context + 1)
            block = []
            for number in range(start, end):
                if number in printed:
                    continue
                printed.add(number)
                line = lines[number][:MAX_LINE_CHARS]
                sep = ":" if number == hit else "-"
                block.append(f"{rel}{sep}{number + 1}{sep} {line}")
            if block:
                results.append("\n".join(block))
        if truncated:
            break
    if not results:
        return ToolOutput(
            text=f"No matches for /{pattern}/ in {ctx.relative(base)}.",
            display=f"Grep /{pattern}/ (no matches)",
        )
    body = "\n--\n".join(results)
    text = f"Matches for /{pattern}/ ({match_count}{'+' if truncated else ''}):\n{body}"
    if truncated:
        text += f"\n... stopped at {max_results} matches."
    return ToolOutput(
        text=text,
        display=f"Grep /{pattern}/ ({match_count}{'+' if truncated else ''} matches)",
        detail=truncate_middle(body, 4000),
    )


def list_dir_tool(ctx: ToolContext, args: dict[str, Any]) -> ToolOutput:
    path = ctx.path(str(args.get("path") or "."))
    if not path.exists():
        raise FileNotFoundError(f"no such path: {args.get('path')}")
    if not path.is_dir():
        raise NotADirectoryError(f"{args.get('path')} is a file; use read")
    entries = []
    for child in sorted(path.iterdir(), key=lambda item: (not item.is_dir(), item.name.lower())):
        if not ctx.path_allowed(child):
            continue
        try:
            if child.is_dir():
                entries.append(f"{child.name}/")
            else:
                size = child.stat().st_size
                entries.append(f"{child.name} ({size} bytes)")
        except OSError:
            continue
    truncated = len(entries) > 400
    entries = entries[:400]
    display_path = ctx.relative(path)
    if not entries:
        return ToolOutput(text=f"{display_path} is empty.", display=f"List {display_path} (empty)")
    text = f"{display_path} ({len(entries)} entries):\n" + "\n".join(entries)
    if truncated:
        text += "\n... capped at 400 entries."
    return ToolOutput(
        text=text,
        display=f"List {display_path} ({len(entries)} entries)",
        detail="\n".join(entries[:25]),
    )


TOOLS = [
    Tool(
        name="read",
        description=(
            "Read a text file from the workspace. Returns numbered lines. Always read a file before editing it. "
            "Use offset/limit for large files instead of reading everything."
        ),
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Workspace-relative path or absolute path inside the workspace"},
                "offset": {"type": "integer", "description": "1-based first line to return (default 1)"},
                "limit": {"type": "integer", "description": "Maximum number of lines to return (default 2000)"},
            },
            "required": ["path"],
        },
        handler=read_tool,
    ),
    Tool(
        name="write",
        description=(
            "Create or overwrite a text file. Include the complete final content. Prefer edit for existing files; "
            "use write for new files or full rewrites. Creates parent directories."
        ),
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Workspace-relative path"},
                "content": {"type": "string", "description": "Complete file content"},
            },
            "required": ["path", "content"],
        },
        handler=write_tool,
        preview_handler=_preview_write,
    ),
    Tool(
        name="edit",
        description=(
            "Replace an exact, unique string in an existing file. old_string must match verbatim, including whitespace. "
            "Read the file first. Include enough context to make old_string unique; use replace_all only for intentional "
            "global replacements."
        ),
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Workspace-relative path"},
                "old_string": {"type": "string", "description": "Exact text to replace"},
                "new_string": {"type": "string", "description": "Replacement text"},
                "replace_all": {"type": "boolean", "description": "Replace every occurrence (default false)"},
            },
            "required": ["path", "old_string", "new_string"],
        },
        handler=edit_tool,
        preview_handler=_preview_edit,
    ),
    Tool(
        name="glob",
        description=(
            "Find files by glob pattern (for example '**/*.py' or 'src/**/*.ts'). Returns paths ranked by modification time. "
            "Use grep to search contents."
        ),
        parameters={
            "type": "object",
            "properties": {
                "pattern": {"type": "string", "description": "Glob pattern relative to the search path"},
                "path": {"type": "string", "description": "Directory to search from (default: workspace root)"},
            },
            "required": ["pattern"],
        },
        handler=glob_tool,
    ),
    Tool(
        name="grep",
        description=(
            "Search file contents with a Python regular expression. Returns path:line: text matches. "
            "Use include (for example '*.py') to narrow the search."
        ),
        parameters={
            "type": "object",
            "properties": {
                "pattern": {"type": "string", "description": "Python regular expression"},
                "path": {"type": "string", "description": "Directory or file to search (default: workspace root)"},
                "include": {"type": "string", "description": "Comma-separated glob filters, for example '*.py,*.md'"},
                "case_sensitive": {"type": "boolean", "description": "Default true"},
                "context": {"type": "integer", "description": "Context lines around each match (0-5)"},
                "max_results": {"type": "integer", "description": "Maximum matching lines to return (default 100)"},
            },
            "required": ["pattern"],
        },
        handler=grep_tool,
    ),
    Tool(
        name="list_dir",
        description="List entries in a workspace directory. Use glob when you need to match files by pattern.",
        parameters={
            "type": "object",
            "properties": {"path": {"type": "string", "description": "Directory path (default: workspace root)"}},
            "required": [],
        },
        handler=list_dir_tool,
    ),
]
