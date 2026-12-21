"""OS-backed storage for saved API keys.

Saved keys go to the operating system's credential protection when one is
available: Windows DPAPI, the macOS Keychain, or the Linux Secret Service
(``secret-tool``). When no store is available, or ``HEADS_CREDENTIAL_STORE=file``
is set, callers fall back to the existing owner-readable user config file.
"""

from __future__ import annotations

import base64
import getpass
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

from .util import ensure_parent, restrict_file, write_json

SERVICE_PREFIX = "heads-cli"


def backend_name() -> str | None:
    """Return the selected OS credential backend, or None for file fallback."""
    forced = os.environ.get("HEADS_CREDENTIAL_STORE", "").strip().lower()
    if forced in ("file", "plaintext", "off", "0", "false", "no"):
        return None
    if os.name == "nt" or sys.platform == "win32":
        return "windows-dpapi"
    if sys.platform == "darwin":
        return "macos-keychain" if shutil.which("security") else None
    if shutil.which("secret-tool"):
        return "linux-secret-service"
    return None


def backend_label(name: str | None = None) -> str:
    name = name or backend_name()
    labels = {
        "windows-dpapi": "Windows DPAPI credential store",
        "macos-keychain": "macOS Keychain",
        "linux-secret-service": "Linux Secret Service (secret-tool)",
    }
    return labels.get(name or "", "user config file (no OS credential store available)")


# ---- Windows DPAPI -----------------------------------------------------------


def _dpapi_file(home: Path) -> Path:
    return home / "credentials.json"


def _dpapi_protect(data: bytes) -> bytes:
    import ctypes
    from ctypes import wintypes

    class DataBlob(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    def blob(raw: bytes) -> tuple[DataBlob, object]:
        if raw:
            buffer = ctypes.create_string_buffer(raw, len(raw))
        else:
            buffer = ctypes.create_string_buffer(1)
        value = DataBlob(len(raw), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_char)))
        return value, buffer

    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    crypt32.CryptProtectData.argtypes = [
        ctypes.POINTER(DataBlob),
        wintypes.LPCWSTR,
        ctypes.POINTER(DataBlob),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(DataBlob),
    ]
    crypt32.CryptProtectData.restype = wintypes.BOOL
    source, _keep = blob(data)
    output = DataBlob()
    if not crypt32.CryptProtectData(
        ctypes.byref(source), None, None, None, None, 0x1, ctypes.byref(output)
    ):
        raise OSError(ctypes.get_last_error(), "CryptProtectData failed")
    try:
        return ctypes.string_at(output.pbData, output.cbData)
    finally:
        kernel32.LocalFree(output.pbData)


def _dpapi_unprotect(data: bytes) -> bytes:
    import ctypes
    from ctypes import wintypes

    class DataBlob(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    def blob(raw: bytes) -> tuple[DataBlob, object]:
        if raw:
            buffer = ctypes.create_string_buffer(raw, len(raw))
        else:
            buffer = ctypes.create_string_buffer(1)
        value = DataBlob(len(raw), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_char)))
        return value, buffer

    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(DataBlob),
        ctypes.c_void_p,
        ctypes.POINTER(DataBlob),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(DataBlob),
    ]
    crypt32.CryptUnprotectData.restype = wintypes.BOOL
    source, _keep = blob(data)
    output = DataBlob()
    if not crypt32.CryptUnprotectData(
        ctypes.byref(source), None, None, None, None, 0x1, ctypes.byref(output)
    ):
        raise OSError(ctypes.get_last_error(), "CryptUnprotectData failed")
    try:
        return ctypes.string_at(output.pbData, output.cbData)
    finally:
        kernel32.LocalFree(output.pbData)


def _dpapi_read(home: Path) -> dict[str, str]:
    try:
        data = json.loads(_dpapi_file(home).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(key): value for key, value in data.items() if isinstance(value, str)}


def _dpapi_save(home: Path, provider: str, key: str) -> bool:
    path = _dpapi_file(home)
    entries = _dpapi_read(home)
    entries[provider] = base64.b64encode(_dpapi_protect(key.encode("utf-8"))).decode("ascii")
    ensure_parent(path)
    write_json(path, entries)
    restrict_file(path)
    return True


def _dpapi_load(home: Path, provider: str) -> str | None:
    raw = _dpapi_read(home).get(provider)
    if not raw:
        return None
    try:
        return _dpapi_unprotect(base64.b64decode(raw)).decode("utf-8")
    except (OSError, ValueError, UnicodeDecodeError):
        return None


def _dpapi_delete(home: Path, provider: str) -> bool:
    path = _dpapi_file(home)
    entries = _dpapi_read(home)
    if provider not in entries:
        return False
    entries.pop(provider, None)
    if entries:
        write_json(path, entries)
        restrict_file(path)
    else:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            return False
    return True


# ---- macOS Keychain and Linux Secret Service ---------------------------------


def _account() -> str:
    try:
        return getpass.getuser()
    except Exception:
        return os.environ.get("USER") or os.environ.get("USERNAME") or "heads"


def _service(provider: str) -> str:
    return f"{SERVICE_PREFIX}:{provider}"


def _macos_framework_save(provider: str, key: str) -> bool:
    """Store a key through the Security framework so it never enters argv.

    The ``security`` command line tool accepts the secret only as a ``-w``
    argument, which other local users can read from the process list. The
    framework call keeps the value in this process's memory instead.
    """
    if sys.platform != "darwin":
        return False
    try:
        import ctypes
        import ctypes.util

        library = ctypes.util.find_library("Security") or (
            "/System/Library/Frameworks/Security.framework/Security"
        )
        security = ctypes.cdll.LoadLibrary(library)
        add = security.SecKeychainAddGenericPassword
        add.restype = ctypes.c_int32
        add.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.c_char_p,
            ctypes.c_uint32,
            ctypes.c_char_p,
            ctypes.c_uint32,
            ctypes.c_char_p,
            ctypes.POINTER(ctypes.c_void_p),
        ]
        service = _service(provider).encode("utf-8")
        account = _account().encode("utf-8")
        data = key.encode("utf-8")
        item = ctypes.c_void_p()
        status = add(
            None, len(service), service, len(account), account, len(data), data, ctypes.byref(item)
        )
        if status == -25299:  # errSecDuplicateItem: replace the old value.
            _macos_delete(Path("."), provider)
            item = ctypes.c_void_p()
            status = add(
                None, len(service), service, len(account), account, len(data), data, ctypes.byref(item)
            )
        return status == 0
    except Exception:
        return False


def _macos_save(home: Path, provider: str, key: str) -> bool:
    # Prefer the in-process framework call; the CLI fallback puts the key in
    # argv, so it is only used when the framework call is unavailable.
    if _macos_framework_save(provider, key):
        return True
    try:
        proc = subprocess.run(
            [
                "security",
                "add-generic-password",
                "-U",
                "-a",
                _account(),
                "-s",
                _service(provider),
                "-w",
                key,
            ],
            capture_output=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0


def _macos_load(home: Path, provider: str) -> str | None:
    try:
        proc = subprocess.run(
            ["security", "find-generic-password", "-a", _account(), "-s", _service(provider), "-w"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    value = proc.stdout.strip()
    return value or None


def _macos_delete(home: Path, provider: str) -> bool:
    try:
        proc = subprocess.run(
            ["security", "delete-generic-password", "-a", _account(), "-s", _service(provider)],
            capture_output=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0


def _secret_tool_args(provider: str) -> list[str]:
    return ["service", SERVICE_PREFIX, "provider", provider]


def _linux_save(home: Path, provider: str, key: str) -> bool:
    try:
        proc = subprocess.run(
            ["secret-tool", "store", f"--label=Heads CLI {provider}", *_secret_tool_args(provider)],
            input=key,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0


def _linux_load(home: Path, provider: str) -> str | None:
    try:
        proc = subprocess.run(
            ["secret-tool", "lookup", *_secret_tool_args(provider)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    value = proc.stdout.rstrip("\r\n")
    return value or None


def _linux_delete(home: Path, provider: str) -> bool:
    try:
        proc = subprocess.run(
            ["secret-tool", "clear", *_secret_tool_args(provider)],
            capture_output=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0


# ---- public API ---------------------------------------------------------------


def save_secret(home: Path, provider: str, key: str) -> str | None:
    """Store ``key`` in the OS store. Return the backend label, or None on fallback."""
    backend = backend_name()
    if backend is None:
        return None
    try:
        if backend == "windows-dpapi":
            ok = _dpapi_save(home, provider, key)
        elif backend == "macos-keychain":
            ok = _macos_save(home, provider, key)
        else:
            ok = _linux_save(home, provider, key)
    except Exception:
        ok = False
    return backend_label(backend) if ok else None


def load_secret(home: Path, provider: str) -> str | None:
    """Read a stored key from the OS store, or return None."""
    backend = backend_name()
    if backend is None:
        return None
    try:
        if backend == "windows-dpapi":
            return _dpapi_load(home, provider)
        if backend == "macos-keychain":
            return _macos_load(home, provider)
        return _linux_load(home, provider)
    except Exception:
        return None


def delete_secret(home: Path, provider: str) -> bool:
    """Remove a stored key from the OS store."""
    backend = backend_name()
    if backend is None:
        return False
    try:
        if backend == "windows-dpapi":
            return _dpapi_delete(home, provider)
        if backend == "macos-keychain":
            return _macos_delete(home, provider)
        return _linux_delete(home, provider)
    except Exception:
        return False
