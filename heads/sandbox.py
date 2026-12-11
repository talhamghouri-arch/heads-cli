"""OS-level sandboxing for shell commands.

The policy is intentionally small: commands run with read access to the
machine, write access to the workspace or only to temporary directories, and
network access on or off. Each platform uses its native containment primitive:

- Linux: bubblewrap (``bwrap``)
- macOS: Seatbelt (``sandbox-exec``)
- Windows: Heads' own write-restricted token (``native``), no admin needed.
  Docker and WSL with bubblewrap are still available and are the only
  Windows backends that can block network access.

If the selected backend is unavailable, shell calls fail closed instead of
silently running unsandboxed. File tools are confined separately by the
permission policy; this module covers subprocesses only.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

MODES = ("off", "workspace", "read-only")
BACKENDS = ("auto", "native", "bwrap", "seatbelt", "docker", "wsl")

DEFAULTS: dict[str, Any] = {
    "mode": "off",
    "network": False,
    "backend": "auto",
    # Extra paths writable inside the sandbox, relative to the workspace.
    "allow_write": [],
    "docker_image": "debian:stable-slim",
}

WINDOWS_HINT = (
    "The native Windows sandbox could not start. Check that this user can "
    "create a write-restricted token, or use backend \"docker\" or \"wsl\" "
    "with bubblewrap. Pass --no-sandbox to run commands directly."
)


class SandboxError(RuntimeError):
    """The requested sandbox backend is unavailable or misconfigured."""


@dataclass(frozen=True)
class Plan:
    """A command ready to hand to subprocess together with its backend."""

    argv: list[str]
    cwd: Path
    backend: str = "none"
    mode: str = "off"
    network: bool = False
    network_enforced: bool = True

    @property
    def enabled(self) -> bool:
        return self.backend != "none"

    def label(self) -> str:
        if not self.enabled:
            return ""
        network = network_label(self.network, self.network_enforced)
        return f"{self.backend}, {self.mode}, {network}"


def network_label(network: bool, enforced: bool = True) -> str:
    """The network part of a sandbox label, honest about an unconfined backend."""
    if not enforced:
        return "network not restricted"
    return "network on" if network else "no network"


def settings(config: Any) -> dict[str, Any]:
    """Merge built-in sandbox defaults with the loaded config."""
    merged = dict(DEFAULTS)
    raw = (getattr(config, "raw", {}) or {}).get("sandbox")
    if isinstance(raw, dict):
        merged.update(raw)
    if merged.get("mode") not in MODES:
        merged["mode"] = "off"
    if merged.get("backend") not in BACKENDS:
        merged["backend"] = "auto"
    merged["network"] = bool(merged.get("network", False))
    writes = merged.get("allow_write")
    if not isinstance(writes, list):
        merged["allow_write"] = []
    return merged


def _which(name: str) -> str:
    return shutil.which(name) or ""


def resolve_backend(cfg: dict[str, Any]) -> tuple[str, str]:
    """Return (backend, reason). backend is empty when nothing is usable."""
    requested = str(cfg.get("backend") or "auto")
    if requested != "auto":
        reason = _unavailable_reason(requested)
        return (requested, "") if not reason else ("", reason)
    if os.name == "nt":
        if _native_available():
            return "native", ""
        if _which("docker"):
            return "docker", ""
        if _wsl_ready():
            return "wsl", ""
        return "", WINDOWS_HINT
    if _which("bwrap"):
        return "bwrap", ""
    if os.uname().sysname == "Darwin":  # type: ignore[attr-defined]
        if _which("sandbox-exec") or Path("/usr/bin/sandbox-exec").exists():
            return "seatbelt", ""
        return "", "sandbox-exec (Seatbelt) is not available on this Mac"
    return "", "bubblewrap (bwrap) is not installed; install it to enable the sandbox"


def _unavailable_reason(backend: str) -> str:
    if backend == "bwrap":
        if os.name == "nt":
            return "bubblewrap is Linux-only; use backend \"docker\" on Windows"
        return "" if _which("bwrap") else "bubblewrap (bwrap) is not installed"
    if backend == "seatbelt":
        if os.name == "nt" or os.uname().sysname != "Darwin":  # type: ignore[attr-defined]
            return "Seatbelt (sandbox-exec) is macOS-only"
        return ""
    if backend == "docker":
        return "" if _which("docker") else "docker is not installed or not on PATH"
    if backend == "native":
        if os.name != "nt":
            return "the native backend is Windows-only"
        return "" if _native_available() else WINDOWS_HINT
    if backend == "wsl":
        if os.name != "nt":
            return "the wsl backend is Windows-only"
        if not _which("wsl"):
            return "wsl is not installed or not on PATH"
        return "" if _wsl_ready() else WINDOWS_HINT
    return "unknown sandbox backend"


def network_enforced(backend: str) -> bool:
    """Whether this backend really blocks network when ``network`` is false.

    The native Windows sandbox confines writes with a restricted token, which
    cannot stop sockets without an administrator firewall rule.
    """
    return backend != "native"


def _native_available() -> bool:
    if os.name != "nt":
        return False
    from .sandbox_native import available

    return available()


def _wsl_ready() -> bool:
    """Whether the default WSL distro can run bubblewrap."""
    exe = _which("wsl")
    if not exe:
        return False
    try:
        result = subprocess.run(
            [exe, "-e", "sh", "-lc", "command -v bwrap >/dev/null 2>&1"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=20,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


def status(config: Any) -> dict[str, Any]:
    cfg = settings(config)
    mode = str(cfg["mode"])
    if mode == "off":
        return {
            "mode": mode,
            "enabled": False,
            "network": bool(cfg["network"]),
            "network_enforced": True,
            "backend": "none",
            "available": True,
            "detail": "",
            "docker_image": str(cfg.get("docker_image") or ""),
        }
    backend, reason = resolve_backend(cfg)
    return {
        "mode": mode,
        "enabled": True,
        "network": bool(cfg["network"]),
        "network_enforced": network_enforced(backend) if backend else True,
        "backend": backend or "unavailable",
        "available": bool(backend),
        "detail": reason,
        "docker_image": str(cfg.get("docker_image") or ""),
    }


def _workspace(config: Any) -> Path:
    root = getattr(config, "cwd", None)
    return Path(root).resolve() if root else Path.cwd().resolve()


def _writable_roots(cfg: dict[str, Any], config: Any, cwd: Path) -> list[Path]:
    workspace = _workspace(config)
    roots: list[Path] = []
    if str(cfg.get("mode")) == "workspace":
        roots.append(workspace)
        if cwd != workspace and not _inside(cwd, workspace):
            roots.append(cwd)
    roots.append(Path(tempfile.gettempdir()).resolve())
    for raw in cfg.get("allow_write") or []:
        try:
            candidate = Path(str(raw)).expanduser()
            if not candidate.is_absolute():
                candidate = workspace / candidate
            resolved = candidate.resolve()
        except (OSError, RuntimeError):
            continue
        if resolved.exists() and resolved not in roots:
            roots.append(resolved)
    return roots


def _inside(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _bwrap_argv(
    command_argv: list[str],
    cwd: Path,
    writable: list[Path],
    network: bool,
) -> list[str]:
    args = [
        "bwrap",
        "--die-with-parent",
        "--new-session",
        "--unshare-pid",
        "--unshare-ipc",
        "--unshare-uts",
        "--ro-bind",
        "/",
        "/",
        "--dev",
        "/dev",
        "--proc",
        "/proc",
    ]
    if not network:
        args.append("--unshare-net")
    for path in writable:
        args.extend(["--bind", str(path), str(path)])
    args.extend(["--chdir", str(cwd), "--", *command_argv])
    return args


def _seatbelt_profile(writable: list[Path], network: bool) -> str:
    def subpath(path: Path) -> str:
        text = str(path).replace("\\", "\\\\").replace('"', '\\"')
        return f'(subpath "{text}")'

    rules = ["(version 1)", "(allow default)"]
    if not network:
        rules.append("(deny network*)")
    rules.append("(deny file-write*)")
    if writable:
        rules.append("(allow file-write* " + " ".join(subpath(path) for path in writable) + ")")
    return "\n".join(rules) + "\n"


def _docker_argv(
    command: str,
    cwd: Path,
    config: Any,
    cfg: dict[str, Any],
    writable: list[Path],
) -> list[str]:
    workspace = _workspace(config)
    mount = workspace if _inside(cwd, workspace) else cwd
    relative = cwd.relative_to(mount).as_posix() if _inside(cwd, mount) else "."
    container_cwd = "/workspace" if relative in (".", "") else f"/workspace/{relative}"
    read_only = str(cfg.get("mode")) != "workspace"
    image = str(cfg.get("docker_image") or DEFAULTS["docker_image"])
    args = [
        "docker",
        "run",
        "--rm",
        "--init",
        "-i",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--network",
        "bridge" if cfg.get("network") else "none",
        "-e",
        "HOME=/tmp",
        "-v",
        f"{Path(mount).as_posix()}:/workspace" + (":ro" if read_only else ""),
        "-w",
        container_cwd,
    ]
    if os.name != "nt":
        args.extend(["--user", f"{os.getuid()}:{os.getgid()}"])
    # Extra writable paths stay writable in both modes.
    for path in writable:
        if _inside(path, mount):
            continue
        args.extend(["-v", f"{path.as_posix()}:{path.as_posix()}"])
    args.extend([image, "sh", "-lc", command])
    return args


def _wsl_path(path: str | Path) -> str:
    """Translate a Windows path to its WSL mount path (``C:\\x`` -> /mnt/c/x)."""
    text = str(path).replace("\\", "/")
    if len(text) >= 2 and text[1] == ":":
        rest = text[2:].lstrip("/")
        drive = text[0].lower()
        return f"/mnt/{drive}/{rest}" if rest else f"/mnt/{drive}"
    return text


def _wsl_argv(
    command: str,
    cwd: Path,
    cfg: dict[str, Any],
    writable: list[Path],
) -> list[str]:
    """Run bubblewrap inside WSL with Windows interop turned off.

    The workspace is visible under /mnt/<drive>. Unsetting WSL_INTEROP stops
    a command from starting Windows programs, which would leave the namespace.
    """
    exe = "wsl"
    mapped_cwd = _wsl_path(cwd)
    args = [
        exe,
        "-e",
        "bwrap",
        "--die-with-parent",
        "--new-session",
        "--unshare-pid",
        "--unshare-ipc",
        "--unshare-uts",
        "--ro-bind",
        "/",
        "/",
        "--dev",
        "/dev",
        "--proc",
        "/proc",
        "--unsetenv",
        "WSL_INTEROP",
        "--unsetenv",
        "WSLENV",
    ]
    if not cfg.get("network"):
        args.append("--unshare-net")
    seen: set[str] = set()
    for path in writable:
        target = _wsl_path(path)
        if target in seen or target == "/":
            continue
        seen.add(target)
        args.extend(["--bind", target, target])
    args.extend(["--chdir", mapped_cwd, "--", "sh", "-lc", command])
    return args


def _native_shell() -> tuple[str, str]:
    """The shell a normal command would use, as (kind, executable)."""
    pwsh = _which("pwsh")
    if pwsh and "WindowsApps" not in pwsh:
        return "powershell", pwsh
    program_files = Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
    for candidate in (
        program_files / "PowerShell" / "7" / "pwsh.exe",
        Path(os.environ.get("SystemRoot", r"C:\Windows"))
        / "System32"
        / "WindowsPowerShell"
        / "v1.0"
        / "powershell.exe",
    ):
        if candidate.is_file():
            return "powershell", str(candidate)
    cmd = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "cmd.exe"
    return "cmd", str(cmd) if cmd.is_file() else "cmd.exe"


def _native_argv(command: str, cwd: Path, config: Any, cfg: dict[str, Any]) -> list[str]:
    """Run the native launcher; it grants access and captures output."""
    home = getattr(config, "home", None) or (Path.home() / ".heads")
    kind, shell = _native_shell()
    payload = {
        "command": command,
        "cwd": str(cwd),
        "mode": str(cfg.get("mode")),
        "network": bool(cfg.get("network")),
        "home": str(home),
        "shell": shell,
        "shell_kind": kind,
        "temp": str(Path(tempfile.gettempdir()).resolve()),
        "writable": [str(path) for path in _writable_roots(cfg, config, cwd)],
    }
    return [sys.executable, "-m", "heads.sandbox_native", json.dumps(payload, separators=(",", ":"))]


def plan(command: str, command_argv: list[str], cwd: Path, config: Any) -> Plan:
    """Build the sandboxed command, or return the original when disabled."""
    cfg = settings(config)
    mode = str(cfg.get("mode") or "off")
    cwd = Path(cwd).resolve()
    if mode == "off":
        return Plan(argv=list(command_argv), cwd=cwd)
    if mode not in MODES:
        raise SandboxError(f"unknown sandbox mode: {mode}")

    backend, reason = resolve_backend(cfg)
    if not backend:
        raise SandboxError("sandbox backend unavailable: " + (reason or "no usable backend"))
    writable = _writable_roots(cfg, config, cwd)
    network = bool(cfg.get("network"))

    if backend == "bwrap":
        argv = _bwrap_argv(command_argv, cwd, writable, network)
    elif backend == "seatbelt":
        profile = _seatbelt_profile(writable, network)
        seatbelt = _which("sandbox-exec") or "/usr/bin/sandbox-exec"
        argv = [seatbelt, "-p", profile, "--", *command_argv]
    elif backend == "docker":
        argv = _docker_argv(command, cwd, config, cfg, writable)
    elif backend == "native":
        argv = _native_argv(command, cwd, config, cfg)
    elif backend == "wsl":
        argv = _wsl_argv(command, cwd, cfg, writable)
    else:  # pragma: no cover - resolve_backend only returns known names
        raise SandboxError(f"unknown sandbox backend: {backend}")
    return Plan(
        argv=argv,
        cwd=cwd,
        backend=backend,
        mode=mode,
        network=network,
        network_enforced=network_enforced(backend),
    )


def describe(config: Any) -> str:
    """A one-line sandbox description for previews, including problems."""
    info = status(config)
    if not info["enabled"]:
        return ""
    if not info["available"]:
        return f"unavailable ({info['detail']})"
    network = network_label(info["network"], info.get("network_enforced", True))
    return f"{info['backend']}, {info['mode']}, {network}"
