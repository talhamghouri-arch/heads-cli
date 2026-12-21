"""Permission decisions and workspace path confinement.

This is a guardrail, not an OS sandbox. Shell commands run with the user's
privileges; approval prompts and dangerous-command patterns reduce accidents,
but a determined command can still escape the workspace.
"""

from __future__ import annotations

import fnmatch
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .util import unique

READ_TOOLS = {
    "read",
    "glob",
    "grep",
    "list_dir",
    "task",
    "todo_write",
    "web_fetch",
    "web_search",
    "view_image",
    "ask_user",
    "shell_output",
    "repo_map",
    "skill",
}
EDIT_TOOLS = {"write", "edit", "multi_edit", "notebook_edit", "delete", "move"}
FILE_TOOLS = {
    "read",
    "write",
    "edit",
    "multi_edit",
    "notebook_edit",
    "delete",
    "move",
    "glob",
    "grep",
    "list_dir",
    "view_image",
    "diagnostics",
    "repo_map",
}
MUTATING_TOOLS = {*EDIT_TOOLS, "shell", "shell_background", "shell_kill"}
KNOWN_TOOLS = FILE_TOOLS | MUTATING_TOOLS | {
    "open",
    "task",
    "todo_write",
    "web_fetch",
    "web_search",
    "ask_user",
    "shell_output",
    "skill",
}

# Rule names use the familiar Tool(specifier) spelling; the canonical tool
# names are lowercase. ``*`` matches every tool.
TOOL_NAME_ALIASES = {
    "bash": "shell",
    "shell": "shell",
    "read": "read",
    "write": "write",
    "edit": "edit",
    "glob": "glob",
    "grep": "grep",
    "listdir": "list_dir",
    "list_dir": "list_dir",
    "repomap": "repo_map",
    "repo_map": "repo_map",
    "task": "task",
    "todowrite": "todo_write",
    "todo_write": "todo_write",
    "delete": "delete",
    "move": "move",
    "webfetch": "web_fetch",
    "web_fetch": "web_fetch",
    "websearch": "web_search",
    "web_search": "web_search",
    "open": "open",
    "launch": "open",
    "skill": "skill",
    "skills": "skill",
}

# Obviously destructive commands are blocked even in full-auto mode. These
# are guardrails for common mistakes and prompt-injection payloads, not a
# sandbox: an approved shell command still runs with the user's privileges.
DANGEROUS_PATTERNS: list[tuple[str, str]] = [
    (
        r"\brm\s+(?:-[a-zA-Z]*[rf][a-zA-Z]*\s+)+(?:/|~|\.\.?|\*|/\*|\$HOME|\$\{HOME\}|%USERPROFILE%|\$env:(?:USERPROFILE|HOME))(?:\s|$)",
        "recursive delete of a root, home, current, or wildcard path",
    ),
    (r"\b(mkfs|fdisk|diskpart)\b", "disk partitioning or formatting"),
    (r"\bformat\s+[a-zA-Z]:", "drive format"),
    (r"\bdd\s+[^\n]*of=/dev/(sd|nvme|disk)", "raw disk write"),
    (r":\(\)\s*\{\s*:\s*\|\s*:\s*&\s*\}\s*;\s*:", "fork bomb"),
    (r"\b(shutdown|reboot|halt|poweroff)\b", "machine shutdown"),
    (
        r"\b(?:Remove-Item|rmdir|rd)\b[^\n]*(?:-Recurse|-r)\b[^\n]*(?:-Force|-f)\b[^\n]*(?:[A-Za-z]:\\|~|\$HOME|\$env:(?:USERPROFILE|HOME)|\*|\.\.?)(?:\s|$)",
        "recursive forced delete of a root, home, current, or wildcard path",
    ),
    (r"\bgit\b[^\n]*\bpush\b[^\n]*--force(?!-with-lease)", "force push"),
    (r"\bgit\b[^\n]*\bclean\b[^\n]*-[a-zA-Z]*f", "destructive git clean"),
    (r"\bgit\b[^\n]*\breset\s+--hard\b", "discarding working-tree changes with git reset --hard"),
    (r"\bfind\b[^\n]*\s-delete\b", "find -delete"),
    (
        r"\b(?:curl|wget)\b[^\n]*\|\s*(?:sudo\s+)?(?:ba|z|k|da)?sh\b",
        "piping a download into a shell",
    ),
    (
        r"\b(?:curl|wget)\b[^\n]*\|\s*(?:sudo\s+)?(?:python[0-9.]*|perl|ruby|node|pwsh|powershell)\b",
        "piping a download into an interpreter",
    ),
    (
        r"\b(?:curl|wget|Invoke-WebRequest|iwr)\b[^\n]*\|\s*(?:iex|Invoke-Expression)\b",
        "executing downloaded code",
    ),
    (
        r"\b(?:iex|Invoke-Expression)\b[^\n]*(?:DownloadString|Invoke-WebRequest|iwr|curl|wget)",
        "executing downloaded code",
    ),
    (r">\s*/dev/(sd|nvme|disk)", "raw disk write"),
    (r"\bchmod\s+-R\s+777\s+/", "world-writable root"),
    (r"\bwipefs\b", "wipe filesystem signatures"),
]

# Shell substitution markers. Semicolons and pipes inside quotes are data, not
# command separators, so segmenting uses a small quote-aware scanner.
_SUBSTITUTION_RE = re.compile(r"`|\$\(")
_WRAPPER_RE = re.compile(
    r"^(?:sudo(?:\s+-\S+)*|doas|command|builtin|nohup|time|busybox|"
    r"env(?:\s+[A-Za-z_][A-Za-z0-9_]*=\S*)*)\s+"
)


def shell_segments(command: str) -> list[str]:
    """Split a shell command on unquoted separators for rule matching."""
    text = str(command or "").replace("\r", "\n")
    parts: list[str] = []
    buffer: list[str] = []
    quote: str | None = None
    escaped = False
    index = 0
    while index < len(text):
        char = text[index]
        if escaped:
            buffer.append(char)
            escaped = False
            index += 1
            continue
        if char == "\\" and quote != "'":
            buffer.append(char)
            escaped = True
            index += 1
            continue
        if quote:
            buffer.append(char)
            if char == quote:
                quote = None
            index += 1
            continue
        if char in ("'", '"'):
            quote = char
            buffer.append(char)
            index += 1
            continue
        pair = text[index : index + 2]
        if pair in ("&&", "||"):
            parts.append("".join(buffer))
            buffer = []
            index += 2
            continue
        if char in ";|&\n":
            parts.append("".join(buffer))
            buffer = []
            index += 1
            continue
        buffer.append(char)
        index += 1
    parts.append("".join(buffer))
    return [part.strip() for part in parts if part.strip()]


def _canonical_segment(segment: str) -> str:
    """Strip simple wrappers and quotes before dangerous-pattern checks."""
    text = " ".join(segment.strip().split()).lstrip("&").strip()
    while True:
        updated = _WRAPPER_RE.sub("", text, count=1).strip()
        if updated == text:
            break
        text = updated
    return text.replace('"', "").replace("'", "")


def dangerous_command_reason(command: str) -> str:
    """Return a block reason when any unquoted command part is dangerous."""
    candidates = [" ".join(str(command or "").split())]
    candidates.extend(_canonical_segment(part) for part in shell_segments(command))
    for candidate in candidates:
        for pattern, reason in DANGEROUS_PATTERNS:
            if re.search(pattern, candidate, flags=re.IGNORECASE):
                return reason
    return ""


def _shell_parse_error(command: str) -> str:
    """Return a reason when the command structure cannot be read safely."""
    text = str(command or "")
    if "\x00" in text:
        return "command contains a null byte"
    quote: str | None = None
    escaped = False
    for char in text:
        if escaped:
            escaped = False
            continue
        if char == "\\" and quote != "'":
            escaped = True
            continue
        if quote:
            if char == quote:
                quote = None
            continue
        if char in ("'", '"'):
            quote = char
    if quote:
        return "unterminated quote"
    return ""


def is_simple_shell_command(command: str) -> bool:
    """True for one simple command with no chain, pipeline, redirect, or substitution."""
    text = str(command or "")
    if not text.strip() or _shell_parse_error(text):
        return False
    if len(shell_segments(text)) > 1 or _SUBSTITUTION_RE.search(text):
        return False
    if "<" in text or ">" in text:
        return False
    return True


class WorkspacePathError(Exception):
    """Domain error used by tools when a path cannot be used."""


@dataclass
class Decision:
    action: str  # allow | deny | ask
    reason: str = ""
    grant_key: str = ""


def _inside(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


@dataclass
class Rule:
    """One ``Tool(specifier)`` permission rule.

    Shell rules match the command line: ``Bash(git status:*)`` allows any
    command whose first words are ``git status``. File rules match the path
    against a glob relative to the workspace: ``Edit(src/**)``. A bare tool
    name (``Read``) matches every call to that tool.
    """

    tool: str
    spec: str | None = None
    prefix: bool = False

    @classmethod
    def parse(cls, raw: str) -> "Rule | None":
        text = str(raw or "").strip()
        if not text:
            return None
        tool = text
        spec: str | None = None
        if text.endswith(")") and "(" in text:
            tool, _, tail = text.partition("(")
            spec = tail[:-1].strip() or None
        name = tool.strip().lower()
        tool = TOOL_NAME_ALIASES.get(name, name)
        prefix = False
        if spec and spec.endswith(":*"):
            spec = spec[:-2].strip() or None
            prefix = True
        return cls(tool, spec, prefix)

    def __str__(self) -> str:
        if not self.spec:
            return self.tool
        return f"{self.tool}({self.spec}{':*' if self.prefix else ''})"

    def _path_matches(self, raw: object, cwd: Path) -> bool:
        value = str(raw) if raw not in (None, "") else "."
        candidate = Path(value).expanduser()
        if not candidate.is_absolute():
            candidate = cwd / candidate
        try:
            resolved = candidate.resolve()
        except (OSError, RuntimeError):
            resolved = candidate
        try:
            rel = resolved.relative_to(cwd.resolve()).as_posix()
        except ValueError:
            rel = resolved.as_posix()
        spec = str(self.spec or "").replace("\\", "/")
        return fnmatch.fnmatch(rel, spec) or fnmatch.fnmatch(resolved.as_posix(), spec)

    def matches(self, tool: str, args: dict, cwd: Path) -> bool:
        if self.tool not in ("*", tool) and not (self.tool == "shell" and tool == "shell_background"):
            return False
        if not self.spec:
            return True
        if tool in ("shell", "shell_background"):
            spec = " ".join(self.spec.split())
            for candidate in shell_segments(str(args.get("command") or "")):
                if self.prefix:
                    if candidate == spec or candidate.startswith(spec + " "):
                        return True
                elif candidate == spec:
                    return True
            return False
        if tool == "move":
            return self._path_matches(args.get("path") or args.get("workdir"), cwd) or self._path_matches(
                args.get("destination"), cwd
            )
        if tool in FILE_TOOLS:
            return self._path_matches(args.get("path") or args.get("workdir"), cwd)
        return True



def open_path_arg(args: dict) -> str | None:
    """The workspace path an ``open`` call wants, or None for URLs and apps."""
    if args.get("application"):
        return None
    target = str(args.get("target") or "").strip()
    if not target or "://" in target:
        return None
    return target


def resolve_path(
    cwd: Path,
    raw_path: str | None,
    extra_paths: list[Path] | None = None,
    default: str = ".",
) -> Path:
    """Resolve a tool path and reject anything outside the allowed roots."""
    value = raw_path if raw_path not in (None, "") else default
    candidate = Path(str(value)).expanduser()
    if not candidate.is_absolute():
        candidate = cwd / candidate
    try:
        resolved = candidate.resolve()
    except (OSError, RuntimeError) as exc:
        raise WorkspacePathError(f"cannot resolve path: {value} ({exc})") from None
    roots = [cwd.resolve(), *(path.resolve() for path in (extra_paths or []))]
    if not any(_inside(resolved, root) for root in roots):
        allowed = ", ".join(str(root) for root in roots)
        raise WorkspacePathError(f"path outside the workspace: {value} (allowed: {allowed})")
    return resolved


class PermissionPolicy:
    def __init__(
        self,
        cwd: Path,
        mode: str = "ask",
        allow: list[str] | None = None,
        deny: list[str] | None = None,
        extra_paths: list[str | Path] | None = None,
        protected: list[str] | None = None,
        grants: list[dict[str, str]] | None = None,
        on_grant: Callable[[str, str], None] | None = None,
        rules: dict[str, list[str]] | None = None,
    ):
        if mode not in ("ask", "edits", "auto", "plan", "readonly"):
            raise ValueError(f"unknown permission mode: {mode}")
        self.cwd = cwd.resolve()
        self.mode = mode
        self.allow = set(allow or [])
        self.deny = set(deny or [])
        self.extra_paths = [Path(path).expanduser().resolve() for path in (extra_paths or [])]
        # Locations the user approved at runtime. Persistent approvals last for
        # the session; temporary ones cover a single tool call.
        self.approved_paths: list[Path] = []
        self._temp_paths: list[Path] = []
        self.protected = set(protected or [".git", ".heads"])
        self.grants = {
            (str(item.get("tool", "")), str(item.get("key", "")))
            for item in (grants or [])
            if isinstance(item, dict)
        }
        self.on_grant = on_grant
        rules = rules or {}
        self.rule_allow = [rule for rule in (Rule.parse(item) for item in rules.get("allow") or []) if rule]
        self.rule_deny = [rule for rule in (Rule.parse(item) for item in rules.get("deny") or []) if rule]


    def grant(self, tool: str, key: str) -> None:
        self.grants.add((tool, key))
        if self.on_grant:
            self.on_grant(tool, key)

    def clear_grants(self) -> None:
        self.grants.clear()

    def _roots(self) -> list[Path]:
        return [self.cwd, *self.extra_paths, *self.approved_paths, *self._temp_paths]

    def _unchecked_path(self, raw: str | None, default: str = ".") -> Path | None:
        value = raw if raw not in (None, "") else default
        candidate = Path(str(value)).expanduser()
        if not candidate.is_absolute():
            candidate = self.cwd / candidate
        try:
            return candidate.resolve()
        except (OSError, RuntimeError):
            return None

    def approve_call(self, tool: str, args: dict, persistent: bool = False) -> None:
        """Allow the location a tool asked for after the user approved it."""
        if tool in ("shell", "shell_background"):
            raw_paths = [args.get("workdir")]
        elif tool == "move":
            raw_paths = [args.get("path"), args.get("destination")]
        elif tool in FILE_TOOLS:
            raw_paths = [args.get("path")]
        else:
            return
        for raw in raw_paths:
            resolved = self._unchecked_path(raw)
            if resolved is None or any(_inside(resolved, root) for root in self._roots()):
                continue
            if persistent:
                self.approved_paths.append(resolved)
            else:
                self._temp_paths.append(resolved)

    def clear_temp_paths(self) -> None:
        self._temp_paths.clear()

    def validate_path(self, path: Path) -> Path:
        """Resolve an already-constructed path and enforce roots/protection.

        File tools use this for every candidate entry, not just the top-level
        argument. Without it, a symlink inside the workspace could point at
        ``.git/config`` or a file outside the workspace and still be read by
        grep/glob/list_dir.
        """
        try:
            resolved = path.resolve()
        except (OSError, RuntimeError) as exc:
            raise WorkspacePathError(f"cannot resolve path: {path} ({exc})") from None
        if not any(_inside(resolved, root) for root in self._roots()):
            raise WorkspacePathError(f"path outside the workspace: {path}")
        lowered = {part.lower() for part in resolved.parts}
        for part in self.protected:
            if part.lower() in lowered:
                raise WorkspacePathError(f"refusing to access protected path: {part}")
        return resolved

    def grant_key(self, tool: str, args: dict) -> str:
        if tool == "task":
            return "tool:task:edits" if args.get("allow_edits") else "tool:task"
        if tool in ("multi_edit", "diagnostics"):
            return f"tool:{tool}"
        if tool == "move":
            source = self._unchecked_path(args.get("path"))
            destination = self._unchecked_path(args.get("destination"))
            return f"path:{source}->{destination}"
        if tool in FILE_TOOLS:
            try:
                path = resolve_path(self.cwd, args.get("path"), self._roots())
                return f"path:{path}"
            except WorkspacePathError:
                # Outside the workspace: key the grant to the exact path so an
                # approval cannot silently widen into "all writes".
                resolved = self._unchecked_path(args.get("path"))
                return f"path:{resolved}" if resolved is not None else f"tool:{tool}"
        if tool in ("shell", "shell_background"):
            return f"cmd:{str(args.get('command', '')).strip()}"
        if tool == "open":
            raw = open_path_arg(args)
            if raw:
                try:
                    return f"path:{resolve_path(self.cwd, raw, self._roots())}"
                except WorkspacePathError:
                    resolved = self._unchecked_path(raw)
                    return f"path:{resolved}" if resolved is not None else "tool:open"
            return "tool:open"
        return f"tool:{tool}"

    def decide(self, tool: str, args: dict) -> Decision:
        is_mcp = tool.startswith("mcp__")
        if tool not in KNOWN_TOOLS and not is_mcp:
            return Decision("deny", f"unknown tool: {tool}")
        if tool in self.deny:
            return Decision("deny", "tool is disabled by configuration")
        key = self.grant_key(tool, args)

        # Validate locations before any mode or allowlist can approve the call.
        outside = ""
        if tool in FILE_TOOLS or tool in ("shell", "shell_background") or (tool == "open" and open_path_arg(args)):
            if tool == "multi_edit":
                raw_paths = [
                    item.get("path")
                    for item in (args.get("edits") or [])
                    if isinstance(item, dict)
                ]
            elif tool == "diagnostics":
                raw_paths = list(args.get("paths") or []) or [None]
            elif tool == "move":
                raw_paths = [args.get("path"), args.get("destination")]
            elif tool in ("shell", "shell_background"):
                raw_paths = [args.get("workdir")]
            elif tool == "open":
                raw_paths = [open_path_arg(args)]
            else:
                raw_paths = [args.get("path")]
            for raw_path in raw_paths[:50]:
                try:
                    resolved = resolve_path(self.cwd, raw_path, self._roots())
                    self.validate_path(resolved)
                except WorkspacePathError as exc:
                    message = str(exc)
                    if "outside the workspace" not in message:
                        return Decision("deny", message, key)
                    outside = message

        if tool in ("shell", "shell_background"):
            command = str(args.get("command") or "")
            if not command.strip():
                return Decision("deny", "empty command", key)
            if len(command) > 20_000:
                return Decision("deny", "command is unreasonably long", key)
            parse_error = _shell_parse_error(command)
            if parse_error:
                return Decision("deny", f"blocked shell command ({parse_error})", key)
            reason = dangerous_command_reason(command)
            if reason:
                return Decision("deny", f"blocked dangerous command ({reason})", key)

        # Explicit deny rules are a hard boundary: they win over modes,
        # allowlists, and earlier session grants.
        for rule in self.rule_deny:
            if rule.matches(tool, args, self.cwd):
                return Decision("deny", f"blocked by permission rule {rule}", key)
        rule_allowed = False
        for rule in self.rule_allow:
            if not rule.matches(tool, args, self.cwd):
                continue
            # An allow rule is a shortcut for one known command. A chained
            # command could smuggle a second action past it, so only a simple
            # command qualifies.
            if tool in ("shell", "shell_background") and not is_simple_shell_command(
                str(args.get("command") or "")
            ):
                continue
            rule_allowed = True
            break

        if outside:
            if self.mode in ("readonly", "plan"):
                return Decision("deny", outside, key)
            # A file rule names the path it approves. A shell rule names a
            # command, not a working directory, so it cannot approve an
            # outside workdir on its own.
            if rule_allowed and tool not in ("shell", "shell_background"):
                return Decision("allow", "allowed by permission rule", key)
            # An explicit approval is required before touching a location
            # outside the workspace, even in auto mode.
            return Decision("ask", "path is outside the workspace; approve to allow this location", key)

        # A subagent that may edit files is not a read-only operation. It must
        # follow the parent mode and never silently widen permissions.
        if tool == "task" and bool(args.get("allow_edits")):
            if self.mode in ("readonly", "plan"):
                return Decision("deny", f"subagent edits are disabled in {self.mode} mode", key)
            if (tool, key) in self.grants or (tool, f"tool:{tool}") in self.grants:
                return Decision("allow", "approved earlier in this session", key)
            if tool in self.allow or rule_allowed:
                return Decision("allow", "allowed by configuration", key)
            if self.mode == "auto":
                return Decision("allow", "auto mode", key)
            return Decision("ask", "subagents that change files require approval", key)

        if self.mode in ("readonly", "plan"):
            if tool in READ_TOOLS:
                return Decision("allow", f"{self.mode} mode", key)
            return Decision("deny", f"{tool} is disabled in {self.mode} mode", key)

        if tool in READ_TOOLS:
            return Decision("allow", "read-only tool", key)

        if (tool, key) in self.grants or (tool, f"tool:{tool}") in self.grants:
            return Decision("allow", "approved earlier in this session", key)

        if tool in self.allow:
            return Decision("allow", "allowed by configuration", key)

        if rule_allowed:
            return Decision("allow", "allowed by permission rule", key)

        # Opening a file, URL, or application hands control to another program,
        # so it is never auto-approved. An explicit allow rule or an earlier
        # grant still works, and the approval prompt shows the exact target.
        if tool == "open":
            return Decision("ask", "opening files, URLs, or applications requires approval", key)

        if self.mode == "auto":
            return Decision("allow", "auto mode", key)
        if self.mode == "edits" and tool in EDIT_TOOLS:
            return Decision("allow", "edits mode", key)

        if tool in ("shell", "shell_background", "shell_kill"):
            return Decision("ask", "shell commands require approval", key)
        if tool in EDIT_TOOLS:
            return Decision("ask", "file changes require approval", key)
        return Decision("ask", "tool requires approval", key)

    def allow_path(self, raw_path: str | None, default: str = ".") -> Path:
        return resolve_path(self.cwd, raw_path, self._roots(), default)


def env_allowed(env_name: str, deny_patterns: list[str]) -> bool:
    lower = env_name.lower()
    for pattern in deny_patterns:
        if fnmatch.fnmatch(lower, pattern.lower()):
            return False
    return True


def summarize_grants(policy: PermissionPolicy) -> list[str]:
    return unique(f"{tool}: {key}" for tool, key in sorted(policy.grants))
