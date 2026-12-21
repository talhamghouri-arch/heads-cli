"""Filesystem tools: read, write, edit, glob, grep, list_dir."""

from __future__ import annotations

import fnmatch
import json
import os
import re
import shutil
import uuid
from pathlib import Path
from typing import Any

from ..util import truncate_middle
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


def multi_edit_tool(ctx: ToolContext, args: dict[str, Any]) -> ToolOutput:
    edits = args.get("edits")
    if not isinstance(edits, list) or not edits:
        raise ValueError("edits must be a non-empty array")
    if len(edits) > 50:
        raise ValueError("at most 50 edits per call")
    staged: dict[Path, str] = {}
    originals: dict[Path, str] = {}
    order: list[Path] = []
    replacements = 0
    for index, item in enumerate(edits):
        if not isinstance(item, dict):
            raise ValueError(f"edits[{index}] must be an object")
        path = ctx.path(str(item.get("path") or ""))
        if not path.exists():
            raise FileNotFoundError(f"edits[{index}]: no such file: {item.get('path')} (use write for new files)")
        if path.is_dir():
            raise IsADirectoryError(f"edits[{index}]: {item.get('path')} is a directory")
        if path not in staged:
            before = read_text_raw(path, strict=True)
            staged[path] = before
            originals[path] = before
            order.append(path)
        current = staged[path]
        old = item.get("old_string")
        new = item.get("new_string")
        if not isinstance(old, str) or not isinstance(new, str):
            raise ValueError(f"edits[{index}].old_string and new_string must be strings")
        if not old:
            raise ValueError(f"edits[{index}].old_string must not be empty")
        if old == new:
            raise ValueError(f"edits[{index}]: old_string and new_string are identical")
        if len(old) > 200_000 or len(new) > 200_000:
            raise ValueError(f"edits[{index}] is too large")
        old, new = _expand_edit_strings(current, old, new)
        count = current.count(old)
        if count == 0:
            raise ValueError(f"edits[{index}]: old_string was not found in {ctx.relative(path)}")
        replace_all = bool(item.get("replace_all", False))
        if count > 1 and not replace_all:
            raise ValueError(
                f"edits[{index}]: old_string occurs {count} times in {ctx.relative(path)}; "
                "add context or set replace_all=true"
            )
        staged[path] = current.replace(old, new) if replace_all else current.replace(old, new, 1)
        replacements += count if replace_all else 1
    changed = [path for path in order if staged[path] != originals[path]]
    if not changed:
        return ToolOutput(text="No change: every edit was already applied.", display="Multi-edit (unchanged)")
    diffs: list[str] = []
    for path in changed:
        rel = ctx.relative(path)
        diffs.append(unified_diff(originals[path], staged[path], rel))
        checkpoint = ctx.session.begin_checkpoint(path, "edit")
        try:
            write_text_raw(path, staged[path])
        finally:
            ctx.session.finish_checkpoint(checkpoint, path)
    rels = [ctx.relative(path) for path in changed]
    body = "\n".join(diffs)
    return ToolOutput(
        text=(
            f"Edited {len(rels)} file(s) with {replacements} replacement(s):\n"
            + "\n".join(rels)
        ),
        display=f"Edited {len(rels)} files ({replacements} changes)",
        diff=body,
        detail=body,
        data={"paths": rels},
    )


def _preview_multi_edit(ctx: ToolContext, args: dict[str, Any]) -> tuple[str, str]:
    edits = args.get("edits")
    if not isinstance(edits, list):
        return "Multi-edit", "edits must be an array"
    lines = []
    for index, item in enumerate(edits[:20]):
        if isinstance(item, dict):
            lines.append(f"{index + 1}. {item.get('path', '')}")
    if len(edits) > 20:
        lines.append(f"... {len(edits) - 20} more edits")
    return f"Edit {len(edits)} file(s) in one call", "\n".join(lines)


def _notebook_source(text: str) -> list[str]:
    """nbformat stores source as a list of lines that keep their newlines."""
    return text.splitlines(keepends=True)


def notebook_edit_tool(ctx: ToolContext, args: dict[str, Any]) -> ToolOutput:
    path = ctx.path(str(args.get("path") or ""))
    if not path.exists():
        raise FileNotFoundError(f"no such notebook: {args.get('path')}")
    if path.is_dir():
        raise IsADirectoryError(f"{args.get('path')} is a directory")
    before = read_text_raw(path, strict=True)
    try:
        data = json.loads(before)
    except ValueError as exc:
        raise ValueError(f"not a valid notebook: {exc}") from None
    cells = data.get("cells") if isinstance(data, dict) else None
    if not isinstance(cells, list):
        raise ValueError("this file is not a notebook (no cells array)")
    action = str(args.get("action") or "replace")
    try:
        index = int(args.get("cell_index", 0))
    except (TypeError, ValueError):
        raise ValueError("cell_index must be an integer") from None
    source = args.get("source")
    cell_type = str(args.get("cell_type") or "code")
    if action == "insert":
        if not isinstance(source, str) or not source.strip():
            raise ValueError("source is required for insert")
        if cell_type not in ("code", "markdown", "raw"):
            raise ValueError("cell_type must be code, markdown, or raw")
        if not 0 <= index <= len(cells):
            raise ValueError(f"cell_index must be between 0 and {len(cells)}")
        cell: dict[str, Any] = {
            "cell_type": cell_type,
            "metadata": {},
            "source": _notebook_source(source),
        }
        if cell_type == "code":
            cell.update({"execution_count": None, "outputs": []})
        cells.insert(index, cell)
    elif action == "delete":
        if not 0 <= index < len(cells):
            raise ValueError(f"cell_index must be between 0 and {len(cells) - 1}")
        cells.pop(index)
    elif action == "replace":
        if not isinstance(source, str):
            raise ValueError("source is required for replace")
        if not 0 <= index < len(cells):
            raise ValueError(f"cell_index must be between 0 and {len(cells) - 1}")
        cells[index]["source"] = _notebook_source(source)
    else:
        raise ValueError("action must be replace, insert, or delete")
    after = json.dumps(data, indent=1, ensure_ascii=False)
    if not after.endswith("\n"):
        after += "\n"
    rel = ctx.relative(path)
    if after == before:
        return ToolOutput(text=f"No change: {rel} already has that content.", display=f"Notebook {rel} (unchanged)")
    checkpoint = ctx.session.begin_checkpoint(path, "edit")
    try:
        write_text_raw(path, after)
    finally:
        ctx.session.finish_checkpoint(checkpoint, path)
    diff = unified_diff(before, after, rel)
    return ToolOutput(
        text=f"{action.capitalize()}d cell {index} in {rel} ({len(cells)} cells now).",
        display=f"Notebook {rel} ({action} cell {index})",
        diff=diff,
        detail=diff,
        data={"path": rel, "cells": len(cells)},
    )


def _preview_notebook(ctx: ToolContext, args: dict[str, Any]) -> tuple[str, str]:
    return (
        f"{str(args.get('action') or 'replace').capitalize()} notebook cell {args.get('cell_index', 0)}",
        f"{args.get('path', '')}: {str(args.get('source', ''))[:300]}",
    )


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


def delete_tool(ctx: ToolContext, args: dict[str, Any]) -> ToolOutput:
    path = ctx.path(str(args.get("path") or ""))
    if not path.exists():
        raise FileNotFoundError(f"no such file: {args.get('path')}")
    if path.is_dir():
        raise IsADirectoryError(f"{args.get('path')} is a directory; delete only accepts files")
    ctx.policy.validate_path(path)
    rel = ctx.relative(path)
    size = path.stat().st_size
    checkpoint = ctx.session.begin_checkpoint(path, "delete")
    try:
        path.unlink()
    finally:
        ctx.session.finish_checkpoint(checkpoint, path)
    return ToolOutput(
        text=f"Deleted {rel} ({size} bytes). Use /undo to restore it.",
        display=f"Delete {rel} ({size} bytes)",
        data={"path": rel},
    )


def _preview_delete(ctx: ToolContext, args: dict[str, Any]) -> tuple[str, str]:
    path = ctx.path(str(args.get("path") or ""))
    if not path.exists():
        return "Delete file", f"no such file: {args.get('path')}"
    if path.is_dir():
        return "Delete file", f"{args.get('path')} is a directory; delete only accepts files"
    rel = ctx.relative(path)
    size = path.stat().st_size
    try:
        before = read_text_raw(path, strict=True)
    except (OSError, ValueError):
        return f"Delete {rel}", f"{size} bytes (binary or unreadable as UTF-8)"
    return f"Delete {rel}", unified_diff(before, "", rel)


def move_tool(ctx: ToolContext, args: dict[str, Any]) -> ToolOutput:
    source = ctx.path(str(args.get("path") or ""))
    destination = ctx.path(str(args.get("destination") or ""))
    ctx.policy.validate_path(source)
    ctx.policy.validate_path(destination)
    if not source.exists():
        raise FileNotFoundError(f"no such file: {args.get('path')}")
    if source.is_dir():
        raise IsADirectoryError(f"{args.get('path')} is a directory; move only accepts files")
    if destination.exists() and destination.is_dir():
        raise IsADirectoryError(f"{args.get('destination')} is a directory; move only accepts files")
    if source == destination:
        raise ValueError("source and destination are the same file")
    overwrite = bool(args.get("overwrite", False))
    if destination.exists() and not overwrite:
        raise FileExistsError(f"destination exists: {args.get('destination')} (set overwrite=true to replace it)")
    source_rel = ctx.relative(source)
    destination_rel = ctx.relative(destination)
    size = source.stat().st_size
    group = f"move-{uuid.uuid4().hex[:8]}"
    source_checkpoint = ctx.session.begin_checkpoint(source, "move", group=group)
    destination_checkpoint = ctx.session.begin_checkpoint(destination, "move", group=group)
    try:
        destination.parent.mkdir(parents=True, exist_ok=True)
        if destination.exists():
            os.replace(source, destination)
        else:
            shutil.move(str(source), str(destination))
    finally:
        ctx.session.finish_checkpoint(source_checkpoint, source)
        ctx.session.finish_checkpoint(destination_checkpoint, destination)
    return ToolOutput(
        text=f"Moved {source_rel} to {destination_rel} ({size} bytes). Use /undo to restore it.",
        display=f"Move {source_rel} -> {destination_rel}",
        data={"path": source_rel, "destination": destination_rel},
    )


def _preview_move(ctx: ToolContext, args: dict[str, Any]) -> tuple[str, str]:
    source = ctx.path(str(args.get("path") or ""))
    destination = ctx.path(str(args.get("destination") or ""))
    source_rel = ctx.relative(source)
    destination_rel = ctx.relative(destination)
    note = ""
    if source.exists() and source.is_file():
        note += f"\nsize: {source.stat().st_size} bytes"
    if destination.exists():
        note += "\ndestination exists and will be replaced" if args.get("overwrite") else "\ndestination exists (refused without overwrite)"
    return f"Move {source_rel} -> {destination_rel}", f"$ {source_rel} -> {destination_rel}{note}"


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
        name="multi_edit",
        description=(
            "Apply several exact string replacements across one or more files in a single call. Each edit needs "
            "path, old_string, and new_string. Every edit is validated before anything is written."
        ),
        parameters={
            "type": "object",
            "properties": {
                "edits": {
                    "type": "array",
                    "maxItems": 50,
                    "items": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string", "description": "Workspace-relative file path"},
                            "old_string": {"type": "string", "description": "Exact text to replace"},
                            "new_string": {"type": "string", "description": "Replacement text"},
                            "replace_all": {"type": "boolean", "description": "Replace every occurrence (default false)"},
                        },
                        "required": ["path", "old_string", "new_string"],
                    },
                }
            },
            "required": ["edits"],
        },
        handler=multi_edit_tool,
        preview_handler=_preview_multi_edit,
    ),
    Tool(
        name="delete",
        description=(
            "Delete a single workspace file. The file is checkpointed so /undo and /rewind can restore it. "
            "Use the shell only for directories or bulk deletes."
        ),
        parameters={
            "type": "object",
            "properties": {"path": {"type": "string", "description": "Workspace-relative file path to delete"}},
            "required": ["path"],
        },
        handler=delete_tool,
        preview_handler=_preview_delete,
    ),
    Tool(
        name="move",
        description=(
            "Move or rename a workspace file. The move is checkpointed so /undo and /rewind can restore it. "
            "Refuses an existing destination unless overwrite=true."
        ),
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Workspace-relative source file"},
                "destination": {"type": "string", "description": "Workspace-relative destination file"},
                "overwrite": {"type": "boolean", "description": "Replace an existing destination file (default false)"},
            },
            "required": ["path", "destination"],
        },
        handler=move_tool,
        preview_handler=_preview_move,
    ),
    Tool(
        name="notebook_edit",
        description=(
            "Change a Jupyter notebook (.ipynb) cell: replace its source, insert a new cell, or delete a cell. "
            "The notebook JSON is kept valid. Read the notebook first to see cell indexes."
        ),
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Workspace-relative .ipynb path"},
                "action": {"type": "string", "enum": ["replace", "insert", "delete"]},
                "cell_index": {"type": "integer", "description": "0-based cell index (insert accepts the length)"},
                "source": {"type": "string", "description": "New cell source"},
                "cell_type": {"type": "string", "enum": ["code", "markdown", "raw"], "description": "For insert (default code)"},
            },
            "required": ["path", "action"],
        },
        handler=notebook_edit_tool,
        preview_handler=_preview_notebook,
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
