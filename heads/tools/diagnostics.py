"""Compiler and lint diagnostics for the workspace.

There is no language server here. The tool picks a checker that is installed
on the machine for each file family it finds, runs it, and returns the real
output. When no checker is installed it says so instead of guessing.
"""

from __future__ import annotations

import ast
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

from .base import IGNORED_DIRS, Tool, ToolContext, ToolOutput
from .shell import _clean_env

MAX_FILES = 400
TIMEOUT = 180


def _collect(ctx: ToolContext, raw: Any) -> list[Path]:
    items = raw if isinstance(raw, list) and raw else ["."]
    files: list[Path] = []
    for item in items[:50]:
        path = ctx.path(str(item))
        if path.is_file():
            files.append(path)
            continue
        if not path.exists():
            raise FileNotFoundError(f"no such path: {item}")
        for root, dirs, names in os.walk(path):
            dirs[:] = [name for name in dirs if name not in IGNORED_DIRS]
            for name in names:
                candidate = Path(root) / name
                if ctx.path_allowed(candidate):
                    files.append(candidate)
                if len(files) >= MAX_FILES:
                    return files
    return files


def _python_syntax(files: list[Path]) -> list[str]:
    problems: list[str] = []
    for path in files:
        try:
            source = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            problems.append(f"{path}: cannot read ({exc})")
            continue
        try:
            ast.parse(source, filename=str(path))
        except SyntaxError as exc:
            problems.append(f"{path}:{exc.lineno}: {exc.msg}")
    return problems


def _run(argv: list[str], cwd: Path, env: dict[str, str]) -> tuple[int, str]:
    try:
        result = subprocess.run(
            argv,
            cwd=str(cwd),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, f"{argv[0]} could not run: {exc}"
    return result.returncode, result.stdout.decode("utf-8", "replace").strip()


def diagnostics_tool(ctx: ToolContext, args: dict[str, Any]) -> ToolOutput:
    files = _collect(ctx, args.get("paths"))
    if not files:
        raise ValueError("no files to check")
    root = ctx.cwd
    env = _clean_env(ctx)
    report: list[str] = []
    failed = False
    checked = 0

    python_files = [path for path in files if path.suffix == ".py"]
    if python_files:
        checked += len(python_files)
        ruff = shutil.which("ruff")
        if ruff:
            code, text = _run([ruff, "check", "--output-format", "concise", *map(str, python_files[:50])], root, env)
            report.append(f"ruff check ({len(python_files)} file(s)): {'ok' if code == 0 else 'problems'}\n{text or '(no output)'}")
            failed = failed or code != 0
        else:
            problems = _python_syntax(python_files)
            report.append(
                "python syntax (ruff is not installed): "
                + ("ok" if not problems else f"{len(problems)} problem(s)")
            )
            if problems:
                report.append("\n".join(problems[:50]))
                failed = True

    js_files = [path for path in files if path.suffix in (".js", ".mjs", ".cjs")]
    node = shutil.which("node")
    if js_files and node:
        checked += len(js_files)
        problems = []
        for path in js_files[:50]:
            code, text = _run([node, "--check", str(path)], root, env)
            if code != 0:
                problems.append(text or str(path))
        report.append(f"node --check ({len(js_files)} file(s)): {'ok' if not problems else 'problems'}")
        if problems:
            report.append("\n".join(problems[:20]))
            failed = True

    if (root / "tsconfig.json").exists():
        tsc = shutil.which("tsc")
        if tsc:
            code, text = _run([tsc, "--noEmit", "-p", "."], root, env)
            report.append(f"tsc --noEmit: {'ok' if code == 0 else 'problems'}\n{text or '(no output)'}")
            failed = failed or code != 0

    if (root / "Cargo.toml").exists():
        cargo = shutil.which("cargo")
        if cargo:
            code, text = _run([cargo, "check", "--message-format", "short"], root, env)
            report.append(f"cargo check: {'ok' if code == 0 else 'problems'}\n{text or '(no output)'}")
            failed = failed or code != 0

    if (root / "go.mod").exists():
        go = shutil.which("go")
        if go:
            code, text = _run([go, "vet", "./..."], root, env)
            report.append(f"go vet: {'ok' if code == 0 else 'problems'}\n{text or '(no output)'}")
            failed = failed or code != 0

    if not report:
        kinds = sorted({path.suffix or "(no extension)" for path in files})
        return ToolOutput(
            text=(
                "No checker is available for " + ", ".join(kinds[:8]) + ".\n"
                "Install ruff, node, tsc, cargo, or go to get diagnostics."
            ),
            display="Diagnostics (no checker)",
        )

    body = "\n\n".join(report)
    return ToolOutput(
        text=body,
        display=f"Diagnostics ({checked or len(files)} file(s), {'problems' if failed else 'clean'})",
        detail=body,
        is_error=failed,
        data={"files": len(files), "failed": failed},
    )


def _preview(ctx: ToolContext, args: dict[str, Any]) -> tuple[str, str]:
    raw = args.get("paths")
    paths = ", ".join(str(item) for item in raw) if isinstance(raw, list) else "."
    return f"Check {paths}", "Run the installed compiler or linter for these files"


DIAGNOSTIC_TOOLS = [
    Tool(
        name="diagnostics",
        description=(
            "Run real compiler or lint checks on the workspace files: ruff or Python syntax, node --check, "
            "tsc --noEmit, cargo check, go vet. Returns the checker output. Use it after edits instead of guessing. "
            "It may execute compiler/build tooling, so it needs approval outside auto mode."
        ),
        parameters={
            "type": "object",
            "properties": {
                "paths": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Files or directories to check (default: workspace root)",
                }
            },
            "required": [],
        },
        handler=diagnostics_tool,
        preview_handler=_preview,
    )
]
