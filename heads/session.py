"""Per-project sessions, checkpoints, and transcript export."""

from __future__ import annotations

import copy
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

# Workspace snapshots are a bounded safety net for shell and direct edits.
# Ignored directories and oversized files are left alone; if the workspace is
# too large the snapshot is marked incomplete and rewind will not delete files
# it did not record.
SNAPSHOT_SKIP_DIRS = {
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
MAX_SNAPSHOT_FILES = 2000
MAX_SNAPSHOT_BYTES = 25_000_000
MAX_SNAPSHOT_FILE_BYTES = 2_000_000


def _within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _safe_relative_path(cwd: Path, rel: Any) -> Path | None:
    """Resolve a snapshot-relative path and reject escapes or symlink tricks."""
    if not isinstance(rel, str) or not rel.strip() or "\x00" in rel:
        return None
    candidate = Path(rel)
    if candidate.is_absolute() or ".." in candidate.parts:
        return None
    try:
        resolved = (cwd / candidate).resolve()
    except (OSError, RuntimeError):
        return None
    if not _within(resolved, cwd.resolve()):
        return None
    return cwd / candidate


class SessionError(Exception):
    pass


def ensure_project_dirs(cwd: Path) -> None:
    data_dir = cwd / ".heads"
    (data_dir / "sessions").mkdir(parents=True, exist_ok=True)
    (data_dir / "checkpoints").mkdir(parents=True, exist_ok=True)
    ignore = data_dir / ".gitignore"
    if not ignore.exists():
        ignore.write_text("sessions/\ncheckpoints/\nexports/\nhistory.json\ncredentials.json\n", encoding="utf-8")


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

    @property
    def snapshot_dir(self) -> Path:
        return self.checkpoint_dir / "snapshots"

    def _workspace_files(self) -> tuple[dict[str, Path], bool]:
        """Return bounded workspace files keyed by relative POSIX path."""
        root = self.cwd.resolve()
        files: dict[str, Path] = {}
        total = 0
        complete = True
        if not root.is_dir():
            return files, False
        for dirpath, dirnames, filenames in os.walk(root):
            base = Path(dirpath)
            dirnames[:] = sorted(
                name
                for name in dirnames
                if name not in SNAPSHOT_SKIP_DIRS and not (base / name).is_symlink()
            )
            for name in sorted(filenames):
                path = base / name
                try:
                    if path.is_symlink() or not path.is_file():
                        complete = False
                        continue
                    rel = path.resolve().relative_to(root).as_posix()
                    size = path.stat().st_size
                except (OSError, ValueError):
                    complete = False
                    continue
                if (
                    len(files) >= MAX_SNAPSHOT_FILES
                    or size > MAX_SNAPSHOT_FILE_BYTES
                    or total + size > MAX_SNAPSHOT_BYTES
                ):
                    complete = False
                    continue
                files[rel] = path
                total += size
        return files, complete

    def _workspace_hashes(self) -> dict[str, str]:
        files, _ = self._workspace_files()
        hashes: dict[str, str] = {}
        for rel, path in files.items():
            try:
                hashes[rel] = _hash_bytes(path.read_bytes())
            except OSError:
                continue
        return hashes

    def _snapshot_path(self, index: int) -> Path:
        return self.snapshot_dir / f"{index:04d}"

    def _load_snapshot(self, index: int) -> dict[str, Any]:
        path = self._snapshot_path(index) / "meta.json"
        try:
            meta = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            raise SessionError(f"workspace snapshot is corrupt: {exc}") from exc
        if not isinstance(meta, dict) or not isinstance(meta.get("files"), dict):
            raise SessionError("workspace snapshot is corrupt")
        for rel, item in meta["files"].items():
            if _safe_relative_path(self.cwd, rel) is None or not isinstance(item, dict):
                raise SessionError("workspace snapshot contains an unsafe path")
        return meta

    def _create_snapshot(self, index: int) -> int | None:
        try:
            files, complete = self._workspace_files()
            folder = self._snapshot_path(index)
            if folder.exists():
                shutil.rmtree(folder, ignore_errors=True)
            folder.mkdir(parents=True, exist_ok=True)
            if os.name != "nt":
                try:
                    os.chmod(folder, 0o700)
                except OSError:
                    pass
            entries: dict[str, dict[str, str]] = {}
            for number, (rel, path) in enumerate(sorted(files.items()), start=1):
                data = path.read_bytes()
                backup_name = f"{number:06d}.bak"
                backup_path = folder / backup_name
                backup_path.write_bytes(data)
                if os.name != "nt":
                    try:
                        os.chmod(backup_path, 0o600)
                    except OSError:
                        pass
                entries[rel] = {"sha256": _hash_bytes(data), "backup": backup_name}
            meta = {
                "version": 1,
                "index": index,
                "created_at": iso_now(),
                "complete": complete,
                "files": entries,
                "after": None,
            }
            write_json(folder / "meta.json", meta)
            return index
        except (OSError, ValueError):
            return None

    def _finalize_snapshot(self, index: int) -> None:
        try:
            meta = self._load_snapshot(index)
            if not meta or meta.get("after") is not None:
                return
            meta["after"] = self._workspace_hashes()
            write_json(self._snapshot_path(index) / "meta.json", meta)
        except (SessionError, OSError, ValueError):
            pass

    def finish_turn(self) -> None:
        """Record the workspace state at the end of the current turn."""
        if not self.turns:
            return
        try:
            index = int(self.turns[-1].get("snapshot_index"))
        except (TypeError, ValueError):
            return
        self._finalize_snapshot(index)

    def begin_turn(self) -> dict[str, Any]:
        """Mark the start of a user turn so /rewind can return to it."""
        if self.turns:
            # Close the previous turn's snapshot before the next change starts.
            self.finish_turn()
        index = len(self.turns) + 1
        record = {
            "index": index,
            "message_index": len(self.messages),
            "checkpoint_index": len(self.checkpoints),
            "snapshot_index": self._create_snapshot(index),
            "created_at": iso_now(),
        }
        self.turns.append(record)
        self.save()
        return record

    def _snapshot_rewind_plan(
        self,
        target: dict[str, Any],
        force: bool,
    ) -> tuple[list[str], list[str], str]:
        """Plan workspace restoration from the target turn's snapshot."""
        try:
            target_snapshot = int(target.get("snapshot_index"))
        except (TypeError, ValueError):
            return [], [], ""
        meta = self._load_snapshot(target_snapshot)
        if not meta:
            return [], [], ""
        snapshot_files = meta.get("files") or {}
        current = self._workspace_hashes()
        last_index = None
        if self.turns:
            try:
                last_index = int(self.turns[-1].get("snapshot_index"))
            except (TypeError, ValueError):
                last_index = None
        expected: dict[str, str] | None = None
        if last_index is not None:
            last_meta = self._load_snapshot(last_index)
            if isinstance(last_meta.get("after"), dict):
                expected = last_meta["after"]
        if expected is None:
            # No end-of-turn record (for example a hand-built session): the
            # current workspace is the best available baseline.
            expected = current
        restore: list[str] = []
        remove: list[str] = []
        for rel, item in sorted(snapshot_files.items()):
            if not isinstance(item, dict):
                continue
            if current.get(rel) != item.get("sha256"):
                restore.append(rel)
        if meta.get("complete") is True:
            for rel in sorted(current):
                if rel not in snapshot_files:
                    remove.append(rel)
        blockers: list[str] = []
        if not force:
            for rel in (*restore, *remove):
                if expected.get(rel) != current.get(rel):
                    blockers.append(f"{rel} changed after this turn (use --force to overwrite)")
                    break
        return restore, remove, (blockers[0] if blockers else "")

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
        try:
            restore, remove, snapshot_blocker = self._snapshot_rewind_plan(target, force)
        except SessionError as exc:
            result["reason"] = str(exc)
            return result
        if snapshot_blocker:
            result["reason"] = snapshot_blocker
            return result
        # Verify snapshot blobs before touching anything.
        if restore:
            snapshot_folder = self._snapshot_path(int(target.get("snapshot_index")))
            meta = self._load_snapshot(int(target.get("snapshot_index")))
            for rel in restore:
                item = (meta.get("files") or {}).get(rel) or {}
                backup = str(item.get("backup") or "")
                if not backup or Path(backup).name != backup or not (snapshot_folder / backup).is_file():
                    result["reason"] = f"snapshot backup missing for {rel}"
                    return result
        checkpoint_before = copy.deepcopy(self.checkpoints)
        journal: dict[Path, bytes | None] = {}
        backup_journal: dict[Path, bytes] = {}

        def journal_file(path: Path) -> None:
            if path in journal:
                return
            try:
                if path.is_file() and not path.is_symlink():
                    journal[path] = path.read_bytes()
                else:
                    journal[path] = None
            except OSError:
                journal[path] = None

        def rollback() -> None:
            for path, data in journal.items():
                try:
                    if data is None:
                        if path.is_file() and not path.is_symlink():
                            path.unlink()
                    else:
                        path.parent.mkdir(parents=True, exist_ok=True)
                        path.write_bytes(data)
                except OSError:
                    pass
            for path, data in backup_journal.items():
                try:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(data)
                except OSError:
                    pass
            self.checkpoints[:] = checkpoint_before
            self.save()

        for checkpoint in pending:
            raw_path = checkpoint.get("path")
            if raw_path:
                try:
                    pending_path: Path | None = Path(str(raw_path))
                    if not pending_path.is_absolute():
                        pending_path = self.cwd / pending_path
                    pending_path = pending_path.resolve()
                except (OSError, RuntimeError, ValueError):
                    pending_path = None
                if pending_path is not None and any(_within(pending_path, root) for root in roots):
                    journal_file(pending_path)
            backup_name = str(checkpoint.get("backup") or "")
            if backup_name and Path(backup_name).name == backup_name:
                backup_path = self.checkpoint_dir / backup_name
                try:
                    if backup_path.is_file():
                        backup_journal[backup_path] = backup_path.read_bytes()
                except OSError:
                    pass
        for rel in (*restore, *remove):
            target_path = _safe_relative_path(self.cwd, rel)
            if target_path is not None:
                journal_file(target_path)

        if pending:
            results = self.undo(count=len(pending), force=force, allowed_roots=allowed_roots)
            result["files"] = results
            if len(self.checkpoints) != checkpoint_index:
                skipped = next(
                    (row.get("reason") or "file skipped" for row in results if row.get("action") == "skipped"),
                    "could not restore all files",
                )
                rollback()
                result["files"] = []
                result["reason"] = skipped
                return result
        if restore or remove:
            snapshot_index = int(target.get("snapshot_index"))
            folder = self._snapshot_path(snapshot_index)
            meta = self._load_snapshot(snapshot_index)
            for rel in restore:
                target_path = _safe_relative_path(self.cwd, rel)
                if target_path is None:
                    rollback()
                    result["files"] = []
                    result["reason"] = f"unsafe snapshot path: {rel}"
                    return result
                item = (meta.get("files") or {}).get(rel) or {}
                backup = folder / str(item.get("backup") or "")
                try:
                    target_path.parent.mkdir(parents=True, exist_ok=True)
                    target_path.write_bytes(backup.read_bytes())
                except OSError as exc:
                    rollback()
                    result["files"] = []
                    result["reason"] = f"could not restore {rel}: {exc}"
                    return result
                result["files"].append({"path": rel, "action": "restored", "reason": ""})
            for rel in remove:
                target_path = _safe_relative_path(self.cwd, rel)
                if target_path is None:
                    rollback()
                    result["files"] = []
                    result["reason"] = f"unsafe snapshot path: {rel}"
                    return result
                try:
                    if target_path.is_file() and not target_path.is_symlink():
                        target_path.unlink()
                        result["files"].append({"path": rel, "action": "removed", "reason": ""})
                except OSError as exc:
                    rollback()
                    result["files"] = []
                    result["reason"] = f"could not remove {rel}: {exc}"
                    return result
        for turn in self.turns[position:]:
            try:
                snapshot_index = int(turn.get("snapshot_index"))
            except (TypeError, ValueError):
                continue
            shutil.rmtree(self._snapshot_path(snapshot_index), ignore_errors=True)
        result["messages_removed"] = len(self.messages) - message_index
        del self.messages[message_index:]
        del self.turns[position:]
        result["ok"] = True
        result["turns"] = count
        self.save()
        return result

    def fork(self, count: int | None = None) -> "Session":
        """Create a new session with a copy of this conversation.

        With no count, all messages are copied. With count=n, only messages
        before the start of the n-th most recent turn are copied (same count
        meaning as /rewind). The new session starts with no checkpoints,
        grants, or turn history, so it cannot change files from the old run.
        """
        if count is None:
            messages = self.messages
        else:
            if count < 1:
                raise SessionError("count must be at least 1")
            if not self.turns:
                raise SessionError("no recorded turns (turn history resets after /compact or /clear)")
            if count > len(self.turns):
                raise SessionError(f"only {len(self.turns)} recorded turn(s)")
            target = self.turns[len(self.turns) - count]
            try:
                cut = int(target.get("message_index"))
            except (TypeError, ValueError):
                raise SessionError("turn history is corrupt") from None
            if not 0 <= cut <= len(self.messages):
                raise SessionError("turn history does not match this session")
            messages = self.messages[:cut]
        if not messages:
            raise SessionError("nothing to fork")
        forked = Session.create(
            self.cwd,
            str(self.data.get("provider") or ""),
            str(self.data.get("model") or ""),
        )
        title = str(self.data.get("title") or "session").strip() or "session"
        forked.data["title"] = (title[:60] + " (fork)")[:72]
        forked.data["messages"] = copy.deepcopy(messages)
        forked.data["forked_from"] = self.id
        forked.save()
        return forked

    # ---- checkpoints ----------------------------------------------------------

    @property
    def checkpoint_dir(self) -> Path:
        return self.cwd / ".heads" / "checkpoints" / self.id

    def begin_checkpoint(self, path: Path, tool: str, group: str | None = None) -> dict[str, Any]:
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
        if group:
            checkpoint["group"] = group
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
        batches = 0
        stopped = False
        while batches < max(1, count) and self.checkpoints and not stopped:
            batches += 1
            group = self.checkpoints[-1].get("group")
            is_group = bool(group)
            while self.checkpoints and not stopped:
                if is_group and self.checkpoints[-1].get("group") != group:
                    break
                checkpoint = self.checkpoints[-1]
                display = str(checkpoint.get("display") or checkpoint.get("path") or "?")
                raw_path = checkpoint.get("path")
                try:
                    path = Path(str(raw_path))
                except (TypeError, ValueError):
                    self.checkpoints.pop()
                    results.append({"path": display, "action": "skipped", "reason": "invalid checkpoint path"})
                    if not is_group:
                        break
                    continue
                if not path.is_absolute():
                    path = self.cwd / path
                try:
                    resolved = path.resolve()
                except (OSError, RuntimeError):
                    self.checkpoints.pop()
                    results.append({"path": display, "action": "skipped", "reason": "checkpoint path cannot be resolved"})
                    if not is_group:
                        break
                    continue
                if not any(_within(resolved, root) for root in roots):
                    self.checkpoints.pop()
                    results.append(
                        {"path": display, "action": "skipped", "reason": "checkpoint path is outside the workspace"}
                    )
                    if not is_group:
                        break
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
                    if not is_group:
                        break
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
                    stopped = True
                    break
                if checkpoint.get("existed"):
                    backup_name = str(checkpoint.get("backup") or "")
                    if not backup_name or Path(backup_name).name != backup_name:
                        self.checkpoints.pop()
                        results.append({"path": display, "action": "skipped", "reason": "invalid backup name"})
                        if not is_group:
                            break
                        continue
                    backup_path = self.checkpoint_dir / backup_name
                    try:
                        backup = backup_path.resolve()
                    except (OSError, RuntimeError):
                        self.checkpoints.pop()
                        results.append({"path": display, "action": "skipped", "reason": "invalid backup path"})
                        if not is_group:
                            break
                        continue
                    if not _within(backup, self.checkpoint_dir.resolve()) or not backup.is_file():
                        results.append({"path": display, "action": "skipped", "reason": "backup missing"})
                        stopped = True
                        break
                    resolved.parent.mkdir(parents=True, exist_ok=True)
                    resolved.write_bytes(backup.read_bytes())
                    backup.unlink(missing_ok=True)
                    action = "restored"
                else:
                    if resolved.exists():
                        if not resolved.is_file():
                            results.append({"path": display, "action": "skipped", "reason": "path is not a regular file"})
                            stopped = True
                            break
                        resolved.unlink()
                    action = "removed"
                self.checkpoints.pop()
                results.append({"path": display, "action": action, "reason": ""})
                if not is_group:
                    break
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
