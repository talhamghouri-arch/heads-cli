"""Per-project sessions, checkpoints, and transcript export."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import uuid
from pathlib import Path
from typing import Any

from .util import atomic_write_text, iso_now, now_short, read_json, restrict_file, slugify, write_json

SESSION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")


def _within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


class SessionError(Exception):
    pass


def ensure_project_dirs(cwd: Path) -> None:
    data_dir = cwd / ".heads"
    (data_dir / "sessions").mkdir(parents=True, exist_ok=True)
    (data_dir / "checkpoints").mkdir(parents=True, exist_ok=True)
    ignore = data_dir / ".gitignore"
    if not ignore.exists():
        ignore.write_text("sessions/\ncheckpoints/\nexports/\nhistory.json\n", encoding="utf-8")


def _hash_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class Session:
    def __init__(self, cwd: Path, data: dict[str, Any]):
        self.cwd = cwd
        self.data = data

    # ---- creation and loading -------------------------------------------------

    @classmethod
    def create(cls, cwd: Path, provider: str, model: str) -> "Session":
        ensure_project_dirs(cwd)
        session_id = f"{now_short()}-{uuid.uuid4().hex[:6]}"
        data: dict[str, Any] = {
            "version": 1,
            "id": session_id,
            "created_at": iso_now(),
            "updated_at": iso_now(),
            "cwd": str(cwd),
            "provider": provider,
            "model": model,
            "title": "",
            "messages": [],
            "usage": {"input_tokens": 0, "output_tokens": 0, "requests": 0},
            "checkpoints": [],
            "turns": [],
            "grants": [],
        }
        session = cls(cwd, data)
        session.save()
        return session

    @classmethod
    def load(cls, cwd: Path, session_id: str) -> "Session":
        if not SESSION_ID_RE.match(session_id):
            raise SessionError("invalid session id")
        path = cwd / ".heads" / "sessions" / f"{session_id}.json"
        if not path.exists():
            raise SessionError(f"session not found: {session_id}")
        try:
            data = read_json(path)
        except ValueError as exc:
            raise SessionError(str(exc)) from exc
        if not isinstance(data.get("messages"), list):
            raise SessionError(f"session is corrupt: {path}")
        # The filename is what authorizes the load. Never let embedded state
        # choose a different id, because file_path/save derive from it.
        stored_id = data.get("id", session_id)
        if not isinstance(stored_id, str) or stored_id != session_id:
            raise SessionError(f"session id does not match its filename: {path.name}")
        data["id"] = session_id
        if not all(isinstance(message, dict) for message in data["messages"]):
            raise SessionError(f"session is corrupt: {path}")
        checkpoints = data.get("checkpoints", [])
        if not isinstance(checkpoints, list):
            raise SessionError(f"session checkpoints are corrupt: {path}")
        data["checkpoints"] = [item for item in checkpoints if isinstance(item, dict)]
        turns = data.get("turns", [])
        if not isinstance(turns, list):
            raise SessionError(f"session turns are corrupt: {path}")
        data["turns"] = [item for item in turns if isinstance(item, dict)]
        grants = data.get("grants", [])
        if not isinstance(grants, list):
            raise SessionError(f"session grants are corrupt: {path}")
        data["grants"] = [item for item in grants if isinstance(item, dict)]
        usage = data.get("usage")
        if not isinstance(usage, dict):
            data["usage"] = {"input_tokens": 0, "output_tokens": 0, "requests": 0}
        data.setdefault("title", "")
        return cls(cwd, data)

    @classmethod
    def latest(cls, cwd: Path) -> "Session | None":
        sessions = cls.list(cwd)
        if not sessions:
            return None
        try:
            return cls.load(cwd, sessions[0]["id"])
        except SessionError:
            return None

    @classmethod
    def list(cls, cwd: Path, limit: int = 30) -> list[dict[str, Any]]:
        folder = cwd / ".heads" / "sessions"
        if not folder.exists():
            return []
        rows: list[dict[str, Any]] = []
        for path in folder.glob("*.json"):
            try:
                data = read_json(path)
            except ValueError:
                continue
            row_id = str(data.get("id") or path.stem)
            if row_id != path.stem or not SESSION_ID_RE.match(row_id):
                continue
            rows.append(
                {
                    "id": row_id,
                    "updated_at": data.get("updated_at", ""),
                    "created_at": data.get("created_at", ""),
                    "title": data.get("title") or "(untitled)",
                    "model": data.get("model", ""),
                    "messages": len(data.get("messages", [])),
                }
            )
        rows.sort(key=lambda row: row["updated_at"], reverse=True)
        return rows[:limit]

    # ---- persistence ----------------------------------------------------------

    @property
    def id(self) -> str:
        return self.data["id"]

    @property
    def messages(self) -> list[dict[str, Any]]:
        return self.data["messages"]

    @property
    def checkpoints(self) -> list[dict[str, Any]]:
        return self.data["checkpoints"]

    @property
    def turns(self) -> list[dict[str, Any]]:
        return self.data.setdefault("turns", [])

    @property
    def usage(self) -> dict[str, int]:
        return self.data["usage"]

    @property
    def file_path(self) -> Path:
        session_id = str(self.id)
        if not SESSION_ID_RE.match(session_id):
            raise SessionError("invalid session id")
        return self.cwd / ".heads" / "sessions" / f"{session_id}.json"

    def save(self) -> None:
        ensure_project_dirs(self.cwd)
        self.data["updated_at"] = iso_now()
        write_json(self.file_path, self.data)
        # Transcripts can contain source code and tool output. Keep them
        # private to the user (mode 0600 on POSIX, a user ACL on Windows).
        restrict_file(self.file_path)

    def append(self, message: dict[str, Any]) -> dict[str, Any]:
        allowed = {"role", "content", "tool_calls", "tool_call_id", "name", "images"}
        clean = {key: value for key, value in message.items() if key in allowed}
        if clean.get("role") not in ("user", "assistant", "tool"):
            raise SessionError("message role must be user, assistant, or tool")
        clean.setdefault("content", "")
        if clean["role"] != "assistant":
            clean.pop("tool_calls", None)
        if clean["role"] != "tool":
            clean.pop("tool_call_id", None)
            clean.pop("name", None)
        if clean["role"] != "user" or not isinstance(clean.get("images"), list):
            clean.pop("images", None)
        self.messages.append(clean)
        if clean["role"] == "user" and not self.data.get("title"):
            title = re.sub(r"\s+", " ", str(clean.get("content") or "")).strip()
            if not title and clean.get("images"):
                count = len(clean["images"])
                title = f"[{count} image{'s' if count != 1 else ''}]"
            self.data["title"] = title[:72]
        self.save()
        return clean

    def add_usage(self, input_tokens: int = 0, output_tokens: int = 0, requests: int = 1) -> None:
        usage = self.usage
        usage["input_tokens"] = int(usage.get("input_tokens", 0)) + max(0, input_tokens)
        usage["output_tokens"] = int(usage.get("output_tokens", 0)) + max(0, output_tokens)
        usage["requests"] = int(usage.get("requests", 0)) + max(0, requests)
        self.save()

    def add_grant(self, tool: str, key: str) -> None:
        grant = {"tool": tool, "key": key}
        if grant not in self.data["grants"]:
            self.data["grants"].append(grant)
            self.save()

    def clear_grants(self) -> None:
        self.data["grants"] = []
        self.save()

    # ---- turns and rewind -----------------------------------------------------

    def begin_turn(self) -> dict[str, Any]:
        """Mark the start of a user turn so /rewind can return to it."""
        record = {
            "index": len(self.turns) + 1,
            "message_index": len(self.messages),
            "checkpoint_index": len(self.checkpoints),
            "created_at": iso_now(),
        }
        self.turns.append(record)
        self.save()
        return record

    def _changed_since_checkpoint(self, checkpoint: dict[str, Any], roots: list[Path]) -> str:
        """Return a blocker message when manual edits make this checkpoint unsafe to rewind."""
        raw_path = checkpoint.get("path")
        if not raw_path:
            return ""
        try:
            path = Path(str(raw_path))
            if not path.is_absolute():
                path = self.cwd / path
            resolved = path.resolve()
        except (OSError, RuntimeError, ValueError):
            return ""
        if not any(_within(resolved, root) for root in roots):
            return ""
        relative_parts: tuple[str, ...] = ()
        for root in roots:
            try:
                relative_parts = resolved.relative_to(root).parts
                break
            except ValueError:
                continue
        if any(part.lower() in (".git", ".heads") for part in relative_parts):
            return ""
        expected = checkpoint.get("after_sha256")
        if not expected or not resolved.exists() or not resolved.is_file():
            return ""
        if _hash_bytes(resolved.read_bytes()) != expected:
            display = str(checkpoint.get("display") or resolved)
            return f"{display} changed after this checkpoint (use --force to overwrite)"
        return ""

    def rewind(
        self,
        count: int = 1,
        force: bool = False,
        allowed_roots: list[str | Path] | None = None,
    ) -> dict[str, Any]:
        """Restore files and remove messages back to the start of an earlier turn."""
        result: dict[str, Any] = {"ok": False, "turns": 0, "messages_removed": 0, "files": [], "reason": ""}
        if count < 1:
            result["reason"] = "count must be at least 1"
            return result
        if not self.turns:
            result["reason"] = "no recorded turns (turn history resets after /compact or /clear)"
            return result
        if count > len(self.turns):
            result["reason"] = f"only {len(self.turns)} recorded turn(s)"
            return result
        position = len(self.turns) - count
        target = self.turns[position]
        try:
            message_index = int(target.get("message_index"))
            checkpoint_index = int(target.get("checkpoint_index"))
        except (TypeError, ValueError):
            result["reason"] = "turn history is corrupt"
            return result
        if not 0 <= message_index <= len(self.messages) or not 0 <= checkpoint_index <= len(self.checkpoints):
            result["reason"] = "turn history does not match this session"
            return result
        roots = [self.cwd.resolve()]
        for root in allowed_roots or []:
            try:
                roots.append(Path(root).expanduser().resolve())
            except OSError:
                continue
        pending = self.checkpoints[checkpoint_index:]
        if pending and not force:
            for checkpoint in reversed(pending):
                blocker = self._changed_since_checkpoint(checkpoint, roots)
                if blocker:
                    result["reason"] = blocker
                    return result
        if pending:
            results = self.undo(count=len(pending), force=force, allowed_roots=allowed_roots)
            result["files"] = results
            if len(self.checkpoints) != checkpoint_index:
                skipped = next(
                    (row.get("reason") or "file skipped" for row in results if row.get("action") == "skipped"),
                    "could not restore all files",
                )
                result["reason"] = skipped
                return result
        result["messages_removed"] = len(self.messages) - message_index
        del self.messages[message_index:]
        del self.turns[position:]
        result["ok"] = True
        result["turns"] = count
        self.save()
        return result

    # ---- checkpoints ----------------------------------------------------------

    @property
    def checkpoint_dir(self) -> Path:
        return self.cwd / ".heads" / "checkpoints" / self.id

    def begin_checkpoint(self, path: Path, tool: str) -> dict[str, Any]:
        """Snapshot a file's exact bytes before a mutating tool touches it."""
        self.checkpoint_dir.mkdir(parents=True, exist_ok=True)
        if os.name != "nt":
            try:
                os.chmod(self.checkpoint_dir, 0o700)
            except OSError:
                pass
        index = len(self.checkpoints) + 1
        existed = path.exists()
        backup_name = None
        if existed:
            backup_name = f"{index:04d}-{slugify(path.name)}.bak"
            backup_path = self.checkpoint_dir / backup_name
            backup_path.write_bytes(path.read_bytes())
            if os.name != "nt":
                try:
                    os.chmod(backup_path, 0o600)
                except OSError:
                    pass
        try:
            display = str(path.resolve().relative_to(self.cwd.resolve()).as_posix())
        except ValueError:
            display = str(path)
        checkpoint = {
            "id": index,
            "tool": tool,
            "path": str(path.resolve()),
            "display": display,
            "existed": existed,
            "backup": backup_name,
            "after_sha256": None,
            "created_at": iso_now(),
        }
        self.checkpoints.append(checkpoint)
        self.save()
        return checkpoint

    def finish_checkpoint(self, checkpoint: dict[str, Any], path: Path) -> None:
        if path.exists():
            checkpoint["after_sha256"] = _hash_bytes(path.read_bytes())
        self.save()

    def undo(
        self,
        count: int = 1,
        force: bool = False,
        allowed_roots: list[str | Path] | None = None,
    ) -> list[dict[str, str]]:
        """Restore the most recent checkpoints. Returns one row per checkpoint considered.

        Checkpoint metadata is treated as untrusted: a loaded session must not
        be able to turn ``/undo`` into an arbitrary file write.
        """
        roots = [self.cwd.resolve()]
        for root in allowed_roots or []:
            try:
                roots.append(Path(root).expanduser().resolve())
            except OSError:
                continue
        results: list[dict[str, str]] = []
        for _ in range(max(1, count)):
            if not self.checkpoints:
                break
            checkpoint = self.checkpoints[-1]
            display = str(checkpoint.get("display") or checkpoint.get("path") or "?")
            raw_path = checkpoint.get("path")
            try:
                path = Path(str(raw_path))
            except (TypeError, ValueError):
                self.checkpoints.pop()
                results.append({"path": display, "action": "skipped", "reason": "invalid checkpoint path"})
                continue
            if not path.is_absolute():
                path = self.cwd / path
            try:
                resolved = path.resolve()
            except (OSError, RuntimeError):
                self.checkpoints.pop()
                results.append({"path": display, "action": "skipped", "reason": "checkpoint path cannot be resolved"})
                continue
            if not any(_within(resolved, root) for root in roots):
                self.checkpoints.pop()
                results.append(
                    {"path": display, "action": "skipped", "reason": "checkpoint path is outside the workspace"}
                )
                continue
            # A loaded session could contain a forged checkpoint aimed at
            # version-control or harness state. Real checkpoints never target
            # these directories, so reject them rather than delete config.
            relative_parts: tuple[str, ...] = ()
            for root in roots:
                try:
                    relative_parts = resolved.relative_to(root).parts
                    break
                except ValueError:
                    continue
            if any(part.lower() in (".git", ".heads") for part in relative_parts):
                self.checkpoints.pop()
                results.append(
                    {"path": display, "action": "skipped", "reason": "checkpoint path is protected"}
                )
                continue
            current_exists = resolved.exists()
            current_hash = _hash_bytes(resolved.read_bytes()) if current_exists and resolved.is_file() else None
            expected = checkpoint.get("after_sha256")
            changed_since = bool(expected and current_exists and current_hash != expected)
            if changed_since and not force:
                results.append(
                    {
                        "path": display,
                        "action": "skipped",
                        "reason": "file changed after this checkpoint (use --force to overwrite)",
                    }
                )
                break
            if checkpoint.get("existed"):
                backup_name = str(checkpoint.get("backup") or "")
                if not backup_name or Path(backup_name).name != backup_name:
                    self.checkpoints.pop()
                    results.append({"path": display, "action": "skipped", "reason": "invalid backup name"})
                    continue
                backup_path = self.checkpoint_dir / backup_name
                try:
                    backup = backup_path.resolve()
                except (OSError, RuntimeError):
                    self.checkpoints.pop()
                    results.append({"path": display, "action": "skipped", "reason": "invalid backup path"})
                    continue
                if not _within(backup, self.checkpoint_dir.resolve()) or not backup.is_file():
                    results.append({"path": display, "action": "skipped", "reason": "backup missing"})
                    break
                resolved.parent.mkdir(parents=True, exist_ok=True)
                resolved.write_bytes(backup.read_bytes())
                backup.unlink(missing_ok=True)
                action = "restored"
            else:
                if resolved.exists():
                    if not resolved.is_file():
                        results.append({"path": display, "action": "skipped", "reason": "path is not a regular file"})
                        break
                    resolved.unlink()
                action = "removed"
            self.checkpoints.pop()
            results.append({"path": display, "action": action, "reason": ""})
        self.save()
        return results

    # ---- export ---------------------------------------------------------------

    def export_markdown(self, path: Path | None = None) -> Path:
        lines = [
            f"# Heads session {self.id}",
            "",
            f"- created: {self.data.get('created_at')}",
            f"- model: {self.data.get('model')} ({self.data.get('provider')})",
            f"- usage: {self.usage.get('input_tokens', 0)} input / {self.usage.get('output_tokens', 0)} output tokens",
            "",
        ]
        for message in self.messages:
            role = message.get("role")
            content = str(message.get("content") or "")
            tool_calls = message.get("tool_calls") or []
            images = message.get("images") or []
            if role == "user":
                if images:
                    labels = ", ".join(str(item.get("name") or "image") for item in images)
                    content = (content + f"\n\n[{len(images)} image attachment(s): {labels}]").strip()
                lines.extend(["## User", "", content, ""])
            elif role == "assistant":
                lines.extend(["## Assistant", "", content, ""])
                for call in tool_calls:
                    name = call.get("function", {}).get("name", "?")
                    args = call.get("function", {}).get("arguments", "")
                    lines.extend([f"Tool call: `{name}`", "", "```json", str(args), "```", ""])
            elif role == "tool":
                lines.extend(["### Tool result", "", "```", content[:8000], "```", ""])
        target = path or (self.cwd / ".heads" / "exports" / f"session-{self.id}.md")
        target.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(target, "\n".join(lines))
        return target

    def delete(self) -> None:
        """Remove this session file (checkpoints are left alone deliberately)."""
        if self.file_path.exists():
            self.file_path.unlink()
        shutil.rmtree(self.checkpoint_dir, ignore_errors=True)


def message_text(message: dict[str, Any]) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        chunks = []
        for part in content:
            if isinstance(part, dict) and part.get("type") == "text":
                chunks.append(str(part.get("text", "")))
        return "".join(chunks)
    return ""


def pretty_tool_calls(message: dict[str, Any]) -> str:
    calls = message.get("tool_calls") or []
    if not calls:
        return ""
    return json.dumps(calls, indent=2, ensure_ascii=False)
