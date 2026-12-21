"""Small shared helpers. No third-party imports anywhere in this project."""

from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import re
import subprocess
import tempfile
import time
import unicodedata
from datetime import datetime, timezone
from pathlib import Path

PROJECT_MARKERS = (".git", ".heads", "pyproject.toml", "package.json", "Cargo.toml", "go.mod")

# Resolved at import so a later environment scrub (tests, sandboxes) still
# knows where the real home directory is.
try:
    _HOME: Path | None = Path.home()
except RuntimeError:
    _HOME = None


def iso_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def global_heads_dirs() -> set[Path]:
    """Directories that hold Heads state, never a project's own metadata.

    Both the default ``~/.heads`` and a ``HEADS_HOME`` override qualify. A
    project can live anywhere under the home directory, so treating the global
    state directory as a project marker would resolve the home itself as the
    project root and load the user config twice.
    """
    dirs: set[Path] = set()
    home = _HOME
    if home is None:
        try:
            home = Path.home()
        except RuntimeError:
            # HOME/USERPROFILE can be unset in sandboxes and CI. HEADS_HOME
            # below still supplies the directory that matters there.
            home = None
    if home is not None:
        dirs.add((home / ".heads").resolve())
    env = os.environ.get("HEADS_HOME")
    if env:
        dirs.add(Path(env).expanduser().resolve())
    return dirs


def find_project_root(start: Path) -> Path:
    """Return the closest ancestor that looks like a project, else *start*."""
    current = start.resolve()
    global_dirs = global_heads_dirs()
    for candidate in (current, *current.parents):
        for marker in PROJECT_MARKERS:
            path = candidate / marker
            if marker == ".heads" and path in global_dirs:
                continue
            if path.exists():
                return candidate
    return current


def ensure_parent(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)


def atomic_write_text(path: Path, text: str) -> None:
    """Write via a sibling temp file so a crash never leaves half a file."""
    ensure_parent(path)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def clean_subprocess_env(
    deny_patterns: list[str] | tuple[str, ...] = (),
    extra: dict[str, str] | None = None,
) -> dict[str, str]:
    """Build a child environment with secret-looking names removed."""
    patterns = [str(pattern).lower() for pattern in deny_patterns]
    env = {
        key: value
        for key, value in os.environ.items()
        if not any(fnmatch.fnmatch(key.lower(), pattern) for pattern in patterns)
    }
    env.update(
        {
            "PAGER": "cat",
            "GIT_PAGER": "cat",
            "GIT_TERMINAL_PROMPT": "0",
            "NO_COLOR": "1",
            "PYTHONIOENCODING": "utf-8",
        }
    )
    if extra:
        env.update(extra)
    return env


def restrict_file(path: Path) -> None:
    """Best-effort: limit a sensitive file to the current user.

    POSIX uses mode 0600. Windows removes inherited ACL entries and grants the
    current user full control with icacls. Failures are ignored because some
    filesystems do not support permissions.
    """
    try:
        if os.name == "nt":
            user = os.environ.get("USERNAME")
            if not user:
                return
            subprocess.run(
                ["icacls", str(path), "/inheritance:r", "/grant:r", f"{user}:F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
                check=False,
            )
        else:
            os.chmod(path, 0o600)
    except (OSError, subprocess.SubprocessError):
        pass


def read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace")


def write_text(path: Path, text: str) -> None:
    atomic_write_text(path, text)


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def estimate_tokens(text: str) -> int:
    """Rough and deliberately cheap: ~4 ASCII chars per token for code text."""
    if not text:
        return 0
    return max(1, (len(text) + 3) // 4)


_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"
)
_TOKEN_RES = (
    # Vendor prefixes come before the generic sk- form.
    re.compile(r"\bsk-ant-[A-Za-z0-9_-]{8,}"),
    re.compile(r"\bsk-or-v1-[A-Za-z0-9_-]{8,}"),
    re.compile(r"\bsk-proj-[A-Za-z0-9_-]{8,}"),
    re.compile(r"\bsk-[A-Za-z0-9]{20,}"),
    re.compile(r"\bgsk_[A-Za-z0-9]{16,}"),
    re.compile(r"\bxai-[A-Za-z0-9]{8,}"),
    re.compile(r"\bnvapi-[A-Za-z0-9_-]{8,}"),
    re.compile(r"\btgp_v1_[A-Za-z0-9_-]{8,}"),
    re.compile(r"\bfw_[A-Za-z0-9]{8,}"),
    re.compile(r"\bpplx-[A-Za-z0-9]{8,}"),
    re.compile(r"\bcsk-[A-Za-z0-9]{8,}"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{30,}"),
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._~+/=-]{12,}"),
)
_SECRET_PAIR_RE = re.compile(
    r"(?i)\b(api[_-]?key|token|secret|password|passwd)\b(\s*[:=]\s*['\"]?)([A-Za-z0-9._~+/=-]{8,})"
)


def redact_secrets(text: str) -> str:
    """Replace credential-looking values with a marker.

    Machine output (``--stream-json``, ``--json``) is copied into CI logs and
    tickets. A model that reads a `.env` file or prints a token must not turn
    that log into a credential leak. This is a pattern filter, not a guarantee.
    """
    if not isinstance(text, str) or not text:
        return text
    value = _PRIVATE_KEY_RE.sub("[redacted private key]", text)
    for pattern in _TOKEN_RES:
        value = pattern.sub("[redacted]", value)
    return _SECRET_PAIR_RE.sub(lambda match: f"{match.group(1)}{match.group(2)}[redacted]", value)


def strip_ansi(text: str) -> str:
    return re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", text)


def char_width(char: str) -> int:
    if char == "\t":
        return 4
    category = unicodedata.category(char)
    if category in ("Mn", "Me", "Cf"):
        return 0
    width = unicodedata.east_asian_width(char)
    return 2 if width in ("W", "F") else 1


def display_width(text: str) -> int:
    return sum(char_width(ch) for ch in text)


def truncate_middle(text: str, limit: int, marker: str = "\n... [truncated] ...\n") -> str:
    if len(text) <= limit:
        return text
    if limit <= len(marker) + 2:
        return text[:limit]
    head = (limit - len(marker)) * 2 // 3
    tail = limit - len(marker) - head
    return text[:head] + marker + text[-tail:]


def slugify(value: str, limit: int = 40) -> str:
    value = re.sub(r"[^A-Za-z0-9._-]+", "-", value).strip("-._")
    return (value or "file")[:limit]


def format_duration(seconds: float) -> str:
    if seconds < 1:
        return f"{int(seconds * 1000)}ms"
    if seconds < 60:
        return f"{seconds:.1f}s"
    minutes, rest = divmod(int(seconds), 60)
    return f"{minutes}m{rest:02d}s"


def format_count(value: int) -> str:
    if value >= 1_000_000:
        return f"{value / 1_000_000:.1f}M"
    if value >= 1_000:
        return f"{value / 1_000:.1f}k"
    return str(value)


def parse_iso(value: str | None) -> float:
    if not value:
        return 0.0
    try:
        return datetime.fromisoformat(value).timestamp()
    except ValueError:
        return 0.0


def read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"cannot read {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"{path} must contain a JSON object")
    return data


def write_json(path: Path, data: dict) -> None:
    atomic_write_text(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")


def unique(items: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            result.append(item)
    return result


def now_short() -> str:
    return time.strftime("%Y%m%d-%H%M%S")
