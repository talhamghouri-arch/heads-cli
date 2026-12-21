"""Workspace index tool: a compact map of files, symbols, and imports.

Uses only the Python standard library (``ast`` for Python, small line-based
patterns for other languages). It scans on demand with bounded output, so it
stays useful on large repositories without external indexers.
"""

from __future__ import annotations

import ast
import os
import re
from pathlib import Path
from typing import Any

from .base import IGNORED_DIRS, Tool, ToolContext, ToolOutput

MAX_MAP_FILES = 2000
DEFAULT_MAP_FILES = 300
MAX_FILE_BYTES = 512_000
MAX_SYMBOLS_PER_FILE = 25

LANGUAGE_BY_SUFFIX = {
    ".py": "python",
    ".pyi": "python",
    ".js": "javascript",
    ".jsx": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".go": "go",
    ".rs": "rust",
    ".java": "java",
    ".kt": "kotlin",
    ".kts": "kotlin",
    ".cs": "csharp",
    ".c": "c",
    ".h": "c",
    ".cc": "cpp",
    ".cpp": "cpp",
    ".cxx": "cpp",
    ".hpp": "cpp",
    ".rb": "ruby",
    ".php": "php",
    ".swift": "swift",
    ".sh": "shell",
    ".bash": "shell",
    ".zsh": "shell",
    ".ps1": "powershell",
    ".sql": "sql",
}

BINARY_SUFFIXES = {
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".ico",
    ".bmp",
    ".pdf",
    ".zip",
    ".gz",
    ".tar",
    ".tgz",
    ".7z",
    ".rar",
    ".exe",
    ".dll",
    ".so",
    ".dylib",
    ".pyc",
    ".pyo",
    ".class",
    ".jar",
    ".whl",
    ".woff",
    ".woff2",
    ".ttf",
    ".otf",
    ".mp3",
    ".mp4",
    ".mov",
    ".avi",
    ".wasm",
    ".sqlite",
    ".db",
}

SPECIAL_NAMES = {"Dockerfile", "Makefile", "Justfile", "Procfile"}

KEYWORD_RE = re.compile(
    r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?"
    r"(?P<kind>class|function|def|func|fn|type|struct|enum|trait|interface|record|module|namespace)\s+"
    r"(?P<name>[A-Za-z_][A-Za-z0-9_]*)"
)
JS_CONST_FUNCTION_RE = re.compile(
    r"^\s*(?:export\s+)?(?:const|let|var)\s+(?P<name>[A-Za-z_$][A-Za-z0-9_$]*)\s*=\s*"
    r"(?:async\s+)?(?:\([^)]*\)|[A-Za-z_$][A-Za-z0-9_$]*)\s*=>"
)
JS_IMPORT_RE = re.compile(r"""^\s*import\s+(?:.+?\s+from\s+)?['"]([^'"]+)['"]""")
JS_REQUIRE_RE = re.compile(r"""require\(\s*['"]([^'"]+)['"]\s*\)""")
GO_FUNC_RE = re.compile(r"^func\s+(?:\([^)]*\)\s*)?(?P<name>[A-Za-z_][A-Za-z0-9_]*)")
GO_TYPE_RE = re.compile(r"^type\s+(?P<name>[A-Za-z_][A-Za-z0-9_]*)\s+")
GO_IMPORT_RE = re.compile(r'^\s*(?:import\s+)?(?:[A-Za-z_.]+\s+)?"([^"]+)"')
RUST_FN_RE = re.compile(r"^\s*(?:pub\s+)?(?:async\s+)?(?:unsafe\s+)?fn\s+(?P<name>[A-Za-z_][A-Za-z0-9_]*)")
RUST_ITEM_RE = re.compile(r"^\s*(?:pub\s+)?(?:struct|enum|trait|impl|mod)\s+(?P<name>[A-Za-z_][A-Za-z0-9_]*)")
RUST_USE_RE = re.compile(r"^\s*(?:pub\s+)?use\s+([^;]+);")
RUBY_RE = re.compile(r"^\s*(?:class|module|def)\s+(?P<name>[A-Za-z_][A-Za-z0-9_!?=:]*)")
SHELL_FUNC_RE = re.compile(r"^\s*function\s+(?P<name>[A-Za-z_][A-Za-z0-9_]*)\s*\(?|^\s*(?P<name2>[A-Za-z_][A-Za-z0-9_]*)\s*\(\)\s*\{")


def _python_outline(text: str) -> tuple[list[str], list[str]]:
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return [], []
    symbols: list[str] = []
    imports: list[str] = []

    def add_symbol(label: str) -> None:
        if label not in symbols and len(symbols) < MAX_SYMBOLS_PER_FILE:
            symbols.append(label)

    def add_import(name: str) -> None:
        if name and name not in imports and len(imports) < 10:
            imports.append(name)

    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                add_import(alias.name)
        elif isinstance(node, ast.ImportFrom):
            base = "." * int(getattr(node, "level", 0) or 0) + (node.module or "")
            for alias in node.names:
                full = f"{base}.{alias.name}" if base else alias.name
                add_import(full)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            add_symbol(f"def {node.name}")
        elif isinstance(node, ast.ClassDef):
            add_symbol(f"class {node.name}")
            for child in node.body:
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    add_symbol(f"{node.name}.{child.name}")
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id.isupper():
                    add_symbol(f"{target.id} = ...")
    return symbols, imports


def _line_outline(language: str, text: str) -> tuple[list[str], list[str]]:
    symbols: list[str] = []
    imports: list[str] = []
    in_go_import_block = False
    for raw_line in text.splitlines():
        line = raw_line.rstrip()
        if not line.strip() or len(line) > 400:
            continue
        if language in ("javascript", "typescript"):
            match = KEYWORD_RE.match(line) or JS_CONST_FUNCTION_RE.match(line)
            if match and len(symbols) < MAX_SYMBOLS_PER_FILE:
                name = match.group("name")
                if name not in symbols:
                    symbols.append(name if match.re is JS_CONST_FUNCTION_RE else f"{match.group('kind')} {name}")
            import_match = JS_IMPORT_RE.match(line) or JS_REQUIRE_RE.search(line)
            if import_match and len(imports) < 10 and import_match.group(1) not in imports:
                imports.append(import_match.group(1))
        elif language == "go":
            if line.startswith("import ("):
                in_go_import_block = True
                continue
            if in_go_import_block:
                if line.startswith(")"):
                    in_go_import_block = False
                    continue
                match = GO_IMPORT_RE.match(line)
                if match and len(imports) < 10 and match.group(1) not in imports:
                    imports.append(match.group(1))
                continue
            match = GO_FUNC_RE.match(line) or GO_TYPE_RE.match(line)
            if match and len(symbols) < MAX_SYMBOLS_PER_FILE and match.group("name") not in symbols:
                symbols.append(match.group("name"))
            import_line = re.match(r'^import\s+(?:[A-Za-z_.]+\s+)?"([^"]+)"', line)
            if import_line and len(imports) < 10 and import_line.group(1) not in imports:
                imports.append(import_line.group(1))
        elif language == "rust":
            match = RUST_FN_RE.match(line) or RUST_ITEM_RE.match(line)
            if match and len(symbols) < MAX_SYMBOLS_PER_FILE and match.group("name") not in symbols:
                symbols.append(match.group("name"))
            use_match = RUST_USE_RE.match(line)
            if use_match and len(imports) < 10 and use_match.group(1) not in imports:
                imports.append(use_match.group(1))
        elif language == "ruby":
            match = RUBY_RE.match(line)
            if match and len(symbols) < MAX_SYMBOLS_PER_FILE:
                label = match.group(0).strip()
                if label not in symbols:
                    symbols.append(label)
            require = re.match(r"""^\s*require(?:_relative)?\s+['"]([^'"]+)['"]""", line)
            if require and len(imports) < 10 and require.group(1) not in imports:
                imports.append(require.group(1))
        elif language in ("shell", "powershell"):
            match = SHELL_FUNC_RE.match(line)
            if match and len(symbols) < MAX_SYMBOLS_PER_FILE:
                name = match.group("name") or match.group("name2")
                if name and name not in symbols:
                    symbols.append(name)
        elif language in ("java", "kotlin", "csharp", "c", "cpp", "swift", "php"):
            match = KEYWORD_RE.match(line) or re.match(
                r"^\s*(?:public|private|protected|static|final|abstract|internal|open|data|sealed|\s)*"
                r"(?:class|interface|enum|struct|record|fun|void|int|char|float|double|bool|auto)\s+"
                r"(?P<name>[A-Za-z_][A-Za-z0-9_]*)",
                line,
            )
            if match and len(symbols) < MAX_SYMBOLS_PER_FILE:
                name = match.group("name")
                if name not in symbols:
                    symbols.append(name)
            include = re.match(r'^\s*#include\s+[<"]([^>"]+)[>"]', line)
            import_match = include or re.match(r"^\s*import\s+([A-Za-z0-9_.*]+)", line)
            if import_match and len(imports) < 10 and import_match.group(1) not in imports:
                imports.append(import_match.group(1))
        elif language == "sql":
            match = re.match(r"^\s*CREATE\s+(?:TABLE|VIEW|INDEX|FUNCTION)\s+(?:IF\s+NOT\s+EXISTS\s+)?([A-Za-z0-9_.\"]+)", line, re.I)
            if match and len(symbols) < MAX_SYMBOLS_PER_FILE and match.group(1) not in symbols:
                symbols.append(match.group(1))
    return symbols, imports


def _relative_root(base: Path, cwd: Path) -> str:
    """Relative root path, or "." for the workspace itself."""
    try:
        resolved_base = base.resolve()
        resolved_cwd = cwd.resolve()
    except (OSError, RuntimeError):
        return base.as_posix()
    if resolved_base == resolved_cwd:
        return "."
    try:
        return resolved_base.relative_to(resolved_cwd).as_posix()
    except ValueError:
        return base.as_posix()


def _outline(language: str, text: str) -> tuple[list[str], list[str]]:
    if language == "python":
        symbols, imports = _python_outline(text)
        if not symbols and not imports:
            return _line_outline("python", text)
        return symbols, imports
    return _line_outline(language, text)


def build_repo_map(
    cwd: Path,
    base: Path,
    path_allowed: callable,
    max_files: int = DEFAULT_MAP_FILES,
) -> dict[str, Any]:
    """Return a compact, sorted index of files and symbols under base."""
    root = base.resolve()
    rows: list[dict[str, Any]] = []
    languages: dict[str, int] = {}
    skipped = 0
    truncated = False
    seen_files = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(name for name in dirnames if name not in IGNORED_DIRS)
        for name in sorted(filenames):
            file_path = Path(dirpath) / name
            try:
                if file_path.is_symlink() or not file_path.is_file():
                    continue
                if not path_allowed(file_path):
                    skipped += 1
                    continue
            except OSError:
                skipped += 1
                continue
            suffix = file_path.suffix.lower()
            if suffix in BINARY_SUFFIXES:
                skipped += 1
                continue
            try:
                size = file_path.stat().st_size
            except OSError:
                skipped += 1
                continue
            if size > MAX_FILE_BYTES:
                skipped += 1
                continue
            try:
                data = file_path.read_bytes()
            except OSError:
                skipped += 1
                continue
            if b"\x00" in data[:4096]:
                skipped += 1
                continue
            seen_files += 1
            if len(rows) >= max_files:
                truncated = True
                break
            text = data.decode("utf-8", errors="replace")
            language = LANGUAGE_BY_SUFFIX.get(suffix) or (
                "dockerfile" if name == "Dockerfile" else "makefile" if name == "Makefile" else "text"
            )
            languages[language] = languages.get(language, 0) + 1
            symbols: list[str] = []
            imports: list[str] = []
            if language not in ("text", "dockerfile", "makefile"):
                symbols, imports = _outline(language, text)
            else:
                symbols, imports = _line_outline("shell", text) if language in ("dockerfile", "makefile") else ([], [])
            try:
                relative = file_path.resolve().relative_to(cwd.resolve()).as_posix()
            except (OSError, ValueError):
                relative = file_path.relative_to(root).as_posix()
            rows.append(
                {
                    "path": relative,
                    "language": language,
                    "size": size,
                    "symbols": symbols,
                    "imports": imports,
                }
            )
        if truncated:
            break
    rows.sort(key=lambda row: row["path"])
    return {
        "root": _relative_root(base, cwd),
        "files": rows,
        "languages": dict(sorted(languages.items())),
        "skipped": skipped,
        "truncated": truncated,
    }


def _format_map(result: dict[str, Any]) -> str:
    rows = result["files"]
    if not rows:
        return "No indexable text files found."
    counts = ", ".join(f"{name} {count}" for name, count in result["languages"].items())
    lines = [f"Repo map: {len(rows)} file(s) under {result['root']} ({counts})"]
    if result["skipped"]:
        lines.append(f"Skipped {result['skipped']} binary, oversized, or disallowed file(s).")
    if result["truncated"]:
        lines.append("Output capped at max_files; narrow the path or raise max_files.")
    for row in rows:
        lines.append(row["path"])
        if row["imports"]:
            lines.append("  imports: " + ", ".join(row["imports"]))
        if row["symbols"]:
            lines.append("  symbols: " + ", ".join(row["symbols"]))
    return "\n".join(lines)


def repo_map_tool(ctx: ToolContext, args: dict[str, Any]) -> ToolOutput:
    base = ctx.path(str(args.get("path") or "."))
    if not base.exists():
        raise FileNotFoundError(f"no such path: {args.get('path')}")
    if not base.is_dir():
        raise NotADirectoryError(f"{args.get('path')} is a file; use read")
    try:
        max_files = int(args.get("max_files", DEFAULT_MAP_FILES))
    except (TypeError, ValueError):
        raise ValueError("max_files must be an integer") from None
    max_files = max(1, min(max_files, MAX_MAP_FILES))
    result = build_repo_map(ctx.cwd, base, ctx.path_allowed, max_files=max_files)
    text = _format_map(result)
    return ToolOutput(
        text=text,
        display=f"Repo map ({len(result['files'])} files)",
        detail="\n".join(row["path"] for row in result["files"][:20]),
        data={
            "files": len(result["files"]),
            "languages": result["languages"],
            "skipped": result["skipped"],
            "truncated": result["truncated"],
        },
    )


def _preview_repo_map(ctx: ToolContext, args: dict[str, Any]) -> tuple[str, str]:
    return "Map workspace files and symbols", f"path: {args.get('path') or '.'}"


REPO_MAP_TOOLS = [
    Tool(
        name="repo_map",
        description=(
            "Build a compact index of files, top-level symbols, and imports for a directory. "
            "Use it first on unknown or large repositories to find likely files, then use read, grep, or glob "
            "for details. Skips ignored directories, binary files, symlinks, and oversized files."
        ),
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Directory to index (default: workspace root)"},
                "max_files": {"type": "integer", "description": "Maximum files to index (default 300, max 2000)"},
            },
            "required": [],
        },
        handler=repo_map_tool,
        preview_handler=_preview_repo_map,
    )
]
