"""Non-interactive session management commands: ``heads sessions ...``."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Sequence

from .session import Session, SessionError
from .ui.render import sanitize


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="heads sessions",
        description="List, show, export, or delete saved Heads sessions in a workspace.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    list_parser = sub.add_parser("list", help="list saved sessions, newest first")
    list_parser.add_argument("--json", action="store_true", help="print JSON")
    list_parser.add_argument("--limit", type=int, default=50, help="maximum rows (default 50)")

    show_parser = sub.add_parser("show", help="show one session")
    show_parser.add_argument("session_id")
    show_parser.add_argument("--json", action="store_true", help="print full session JSON")

    export_parser = sub.add_parser("export", help="write a Markdown transcript")
    export_parser.add_argument("session_id")
    export_parser.add_argument("path", nargs="?", help="output path (default .heads/exports/session-<id>.md)")

    delete_parser = sub.add_parser("delete", help="delete a session and its checkpoints")
    delete_parser.add_argument("session_id")
    delete_parser.add_argument("--yes", action="store_true", help="skip the confirmation prompt")
    return parser


def _extract_cwd(argv: list[str]) -> tuple[list[str], str | None]:
    """Allow --cwd before or after the subcommand without confusing the path position."""
    rest: list[str] = []
    cwd: str | None = None
    index = 0
    while index < len(argv):
        arg = argv[index]
        if arg == "--cwd":
            if index + 1 >= len(argv):
                raise ValueError("--cwd needs a directory")
            cwd = argv[index + 1]
            index += 2
            continue
        if arg.startswith("--cwd="):
            cwd = arg.split("=", 1)[1]
            index += 1
            continue
        rest.append(arg)
        index += 1
    return rest, cwd


def _preview(text: str, limit: int = 160) -> str:
    clean = " ".join(str(text or "").split())
    return clean if len(clean) <= limit else clean[: limit - 1] + "..."


def _show_payload(session: Session) -> dict:
    return {
        "id": session.id,
        "title": session.data.get("title") or "(untitled)",
        "created_at": session.data.get("created_at", ""),
        "updated_at": session.data.get("updated_at", ""),
        "provider": session.data.get("provider", ""),
        "model": session.data.get("model", ""),
        "messages": len(session.messages),
        "turns": len(session.turns),
        "checkpoints": len(session.checkpoints),
        "usage": session.usage,
        "forked_from": session.data.get("forked_from", ""),
        "path": str(session.file_path),
    }


def _run_list(cwd: Path, params: argparse.Namespace) -> int:
    limit = max(1, min(int(params.limit), 1000))
    rows = Session.list(cwd, limit=limit)
    if params.json:
        print(json.dumps(rows, indent=2, ensure_ascii=False))
        return 0
    if not rows:
        print("No saved sessions in this workspace.")
        return 0
    for row in rows:
        updated = str(row.get("updated_at") or "")[:19].replace("T", " ")
        title = _preview(sanitize(str(row.get("title") or "")), 64)
        model = sanitize(str(row.get("model") or ""))[:28]
        print(f"{sanitize(str(row['id']))}  {updated:<19}  {int(row.get('messages') or 0):>4} msgs  {model:<28}  {title}")
    return 0


def _run_show(cwd: Path, params: argparse.Namespace) -> int:
    try:
        session = Session.load(cwd, params.session_id)
    except SessionError as exc:
        print(f"heads: {exc}", file=sys.stderr)
        return 2
    payload = _show_payload(session)
    if params.json:
        payload["messages"] = session.messages
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return 0
    print(f"session: {payload['id']}")
    print(f"title: {payload['title']}")
    print(f"model: {payload['provider']}/{payload['model']}")
    print(f"created: {payload['created_at']}  updated: {payload['updated_at']}")
    print(f"messages: {payload['messages']}  turns: {payload['turns']}  checkpoints: {payload['checkpoints']}")
    usage = payload["usage"]
    print(
        f"usage: {usage.get('input_tokens', 0)} input / {usage.get('output_tokens', 0)} output tokens "
        f"in {usage.get('requests', 0)} request(s)"
    )
    if payload.get("forked_from"):
        print(f"forked from: {payload['forked_from']}")
    print(f"path: {payload['path']}")
    recent = session.messages[-10:]
    if recent:
        print("\nRecent messages:")
        for message in recent:
            role = str(message.get("role") or "?")
            content = _preview(str(message.get("content") or ""), 180)
            calls = message.get("tool_calls") or []
            suffix = f" [{len(calls)} tool call(s)]" if calls else ""
            print(f"  {role}: {sanitize(content)}{suffix}")
    return 0


def _run_export(cwd: Path, params: argparse.Namespace) -> int:
    try:
        session = Session.load(cwd, params.session_id)
    except SessionError as exc:
        print(f"heads: {exc}", file=sys.stderr)
        return 2
    target = None
    if params.path:
        target = Path(params.path).expanduser()
        if not target.is_absolute():
            target = cwd / target
    try:
        path = session.export_markdown(target)
    except OSError as exc:
        print(f"heads: cannot export session: {exc}", file=sys.stderr)
        return 1
    print(f"Exported transcript to {path}")
    return 0


def _run_delete(cwd: Path, params: argparse.Namespace) -> int:
    try:
        session = Session.load(cwd, params.session_id)
    except SessionError as exc:
        print(f"heads: {exc}", file=sys.stderr)
        return 2
    if not params.yes:
        if not sys.stdin.isatty():
            print("heads: refusing to delete without --yes in non-interactive mode", file=sys.stderr)
            return 2
        try:
            answer = input(f"Delete session {session.id} and its checkpoints? [y/N] ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print("\nCancelled.")
            return 1
        if answer not in ("y", "yes"):
            print("Cancelled.")
            return 1
    try:
        session.delete()
    except OSError as exc:
        print(f"heads: cannot delete session: {exc}", file=sys.stderr)
        return 1
    print(f"Deleted session {session.id}.")
    return 0


def run_sessions(argv: Sequence[str], cwd: Path | None = None) -> int:
    raw = list(argv)
    try:
        cleaned, cwd_value = _extract_cwd(raw)
    except ValueError as exc:
        print(f"heads: {exc}", file=sys.stderr)
        return 2
    parser = _parser()
    try:
        params = parser.parse_args(cleaned)
    except SystemExit as exc:
        code = exc.code
        return int(code) if isinstance(code, int) else (0 if code is None else 2)
    workspace = Path(cwd_value).expanduser().resolve() if cwd_value else (cwd or Path.cwd()).resolve()
    if not workspace.is_dir():
        print(f"heads: workspace is not a directory: {workspace}", file=sys.stderr)
        return 2
    if params.command == "list":
        return _run_list(workspace, params)
    if params.command == "show":
        return _run_show(workspace, params)
    if params.command == "export":
        return _run_export(workspace, params)
    if params.command == "delete":
        return _run_delete(workspace, params)
    parser.print_help()
    return 2
