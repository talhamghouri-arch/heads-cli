"""Native Windows sandbox: a write-restricted process, no admin rights needed.

The launcher derives a ``WRITE_RESTRICTED`` token from its own token and adds
the built-in ``NT AUTHORITY\\WRITE RESTRICTED`` SID (S-1-5-33) to the
restricting list. Windows then checks write access twice: once with the user's
normal SIDs and once with the restricted SID. Reads use the normal SIDs, so
the command can read the machine as usual. Writes succeed only on paths whose
ACL grants the write-restricted SID, which Heads adds only to the workspace,
``allow_write`` paths, and the temp directory.

The token stays at the user's integrity level, so no admin step is needed and
the project folder is not relabeled. The grants are removed again when the
command ends.

The token is hardened further: Administrator and logon SIDs are deny-only, and
all privileges except ``SeChangeNotifyPrivilege`` are removed, so an elevated
session cannot use debug or take-ownership rights inside the sandbox. The
command runs in the same shell as a normal command (pwsh or Windows PowerShell
when installed, cmd otherwise), and every child process joins a job object
that kills it if the launcher dies.

Two limits are worth knowing:

- Network access cannot be blocked without an administrator rule in the
  firewall, so ``sandbox.network`` is not enforced by this backend. Plans
  report ``network_enforced=False`` and the UI says "network not restricted".
  Use Docker or WSL when network isolation is required.
- Reads are not confined. The command can read every file the user can read,
  including credentials outside the workspace. This backend confines writes.

The workspace rule stays after a run, so a long build is never blocked by
another command; it is inert for every process that does not carry the SID.
ACL changes are serialised with a lock file in the Heads home directory. A run
in read-only mode clears the rule first.

The child gets a hidden console (CREATE_NO_WINDOW) and inherited output
handles that point at a file, because a console-less console program cannot
start other programs. The trusted launcher copies that file to its own stdout,
which gives the CLI live output.
"""

from __future__ import annotations

import ctypes
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from ctypes import wintypes as w
from pathlib import Path
from typing import Any

WRITE_RESTRICTED = 0x00000008
DISABLE_MAX_PRIVILEGE = 0x00000001
LUA_TOKEN = 0x00000004
RESTRICTED_FLAGS = WRITE_RESTRICTED
WRITE_RESTRICTED_SID = "S-1-5-33"
# Kernel objects (pipes, image sections, events) get a default DACL that names
# Everyone; the restricted pass must be able to read them, or the loader fails
# with 0xC0000142 and children cannot start. These two SIDs add no write
# access to files the workspace grant does not already cover.
RESTRICTING_SIDS = (WRITE_RESTRICTED_SID, "S-1-1-0", "S-1-5-12")
INCLUDE_LOGON_SID = True
# Kernel objects a sandboxed process creates (processes, pipes, events) take
# their DACL from the token's default DACL. The default names only the user
# and SYSTEM, which the restricted pass cannot satisfy, so child processes
# would fail to start. This default DACL names Everyone instead, which the
# restricting list carries. It does not weaken file access: files inherit
# their directory's DACL, not this one.
SANDBOX_DEFAULT_DACL = "D:(A;;GA;;;WD)"
SET_DEFAULT_DACL = True
HARDEN_PRIVILEGES = True
HARDEN_SIDS = True
CREATE_NO_WINDOW = 0x08000000
CREATE_UNICODE_ENVIRONMENT = 0x00000400
# cmd.exe needs a console to start other programs; without one a nested
# process dies silently. CREATE_NO_WINDOW gives it a hidden console.
LAUNCH_FLAGS = CREATE_NO_WINDOW
STARTF_USESTDHANDLES = 0x00000100
HANDLE_FLAG_INHERIT = 1
TOKEN_ASSIGN_PRIMARY = 0x0001
TOKEN_DUPLICATE = 0x0002
TOKEN_QUERY = 0x0008
TOKEN_ADJUST_DEFAULT = 0x0080
TOKEN_GROUPS_CLASS = 2
TOKEN_PRIVILEGES_CLASS = 3
TOKEN_DEFAULT_DACL_CLASS = 6
SE_GROUP_LOGON_ID = 0xC0000000
SDDL_REVISION_1 = 1
SE_WINDOW_OBJECT = 7
DACL_SECURITY_INFORMATION = 4
GENERIC_ALL = 0x10000000
SET_ACCESS = 2
TRUSTEE_IS_SID = 0
TRUSTEE_IS_WELL_KNOWN_GROUP = 5
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9

_IS_WINDOWS = os.name == "nt"
_AVAILABLE: bool | None = None
_RESTRICTING: tuple[Any, ...] = ()

DWORD = w.DWORD
HANDLE = w.HANDLE
LPVOID = w.LPVOID
LPCWSTR = w.LPCWSTR
BOOL = w.BOOL
ULONG_PTR = ctypes.c_size_t

if _IS_WINDOWS:
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    _user32 = ctypes.WinDLL("user32", use_last_error=True)

    _kernel32.OpenProcessToken.argtypes = [HANDLE, DWORD, ctypes.POINTER(HANDLE)]
    _kernel32.OpenProcessToken.restype = BOOL
    _kernel32.GetCurrentProcess.restype = HANDLE
    _kernel32.GetCurrentThreadId.restype = DWORD
    _kernel32.GetOEMCP.restype = ctypes.c_uint
    _kernel32.SetHandleInformation.argtypes = [HANDLE, DWORD, DWORD]
    _kernel32.SetHandleInformation.restype = BOOL
    _kernel32.WaitForSingleObject.argtypes = [HANDLE, DWORD]
    _kernel32.WaitForSingleObject.restype = DWORD
    _kernel32.GetExitCodeProcess.argtypes = [HANDLE, ctypes.POINTER(DWORD)]
    _kernel32.GetExitCodeProcess.restype = BOOL
    _kernel32.CloseHandle.argtypes = [HANDLE]
    _advapi32.GetTokenInformation.argtypes = [
        HANDLE, ctypes.c_int, LPVOID, DWORD, ctypes.POINTER(DWORD)
    ]
    _advapi32.GetTokenInformation.restype = BOOL
    _advapi32.ConvertSidToStringSidW.argtypes = [LPVOID, ctypes.POINTER(LPCWSTR)]
    _advapi32.ConvertSidToStringSidW.restype = BOOL
    _advapi32.LookupPrivilegeValueW.argtypes = [LPCWSTR, LPCWSTR, ctypes.c_void_p]
    _advapi32.LookupPrivilegeValueW.restype = BOOL
    _advapi32.SetTokenInformation.argtypes = [HANDLE, ctypes.c_int, LPVOID, DWORD]
    _advapi32.SetTokenInformation.restype = BOOL
    _advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        LPCWSTR, DWORD, ctypes.POINTER(LPVOID), ctypes.POINTER(ctypes.c_size_t)
    ]
    _advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = BOOL
    _advapi32.GetSecurityDescriptorDacl.argtypes = [
        LPVOID, ctypes.POINTER(BOOL), ctypes.POINTER(LPVOID), ctypes.POINTER(BOOL)
    ]
    _advapi32.GetSecurityDescriptorDacl.restype = BOOL
    _kernel32.CreateJobObjectW.argtypes = [LPVOID, LPCWSTR]
    _kernel32.CreateJobObjectW.restype = HANDLE
    _kernel32.SetInformationJobObject.argtypes = [HANDLE, ctypes.c_int, LPVOID, DWORD]
    _kernel32.SetInformationJobObject.restype = BOOL
    _kernel32.AssignProcessToJobObject.argtypes = [HANDLE, HANDLE]
    _kernel32.AssignProcessToJobObject.restype = BOOL
    _advapi32.CreateRestrictedToken.argtypes = [
        HANDLE, DWORD, DWORD, LPVOID, DWORD, LPVOID, DWORD, LPVOID, ctypes.POINTER(HANDLE)
    ]
    _advapi32.CreateRestrictedToken.restype = BOOL
    _advapi32.CreateProcessAsUserW.argtypes = [
        HANDLE, LPCWSTR, LPCWSTR, LPVOID, LPVOID, BOOL, DWORD, LPVOID, LPCWSTR, LPVOID, LPVOID
    ]
    _advapi32.CreateProcessAsUserW.restype = BOOL
    _advapi32.ConvertStringSidToSidW.argtypes = [LPCWSTR, ctypes.POINTER(LPVOID)]
    _advapi32.ConvertStringSidToSidW.restype = BOOL
    _advapi32.GetSecurityInfo.argtypes = [
        HANDLE, DWORD, DWORD, LPVOID, LPVOID, ctypes.POINTER(LPVOID), ctypes.POINTER(LPVOID),
        ctypes.POINTER(LPVOID),
    ]
    _advapi32.SetSecurityInfo.argtypes = [HANDLE, DWORD, DWORD, LPVOID, LPVOID, LPVOID, LPVOID]
    _advapi32.SetEntriesInAclW.argtypes = [DWORD, LPVOID, LPVOID, ctypes.POINTER(LPVOID)]
    _user32.GetProcessWindowStation.restype = HANDLE
    _user32.GetThreadDesktop.argtypes = [DWORD]
    _user32.GetThreadDesktop.restype = HANDLE


class SID_AND_ATTRIBUTES(ctypes.Structure):
    _fields_ = [("Sid", LPVOID), ("Attributes", DWORD)]


class LUID(ctypes.Structure):
    _fields_ = [("LowPart", DWORD), ("HighPart", ctypes.c_long)]


class LUID_AND_ATTRIBUTES(ctypes.Structure):
    _fields_ = [("Luid", LUID), ("Attributes", DWORD)]


class TOKEN_PRIVILEGES(ctypes.Structure):
    _fields_ = [("PrivilegeCount", DWORD), ("Privileges", LUID_AND_ATTRIBUTES * 1)]


class STARTUPINFOW(ctypes.Structure):
    _fields_ = [
        ("cb", DWORD),
        ("lpReserved", LPCWSTR),
        ("lpDesktop", LPCWSTR),
        ("lpTitle", LPCWSTR),
        ("dwX", DWORD),
        ("dwY", DWORD),
        ("dwXSize", DWORD),
        ("dwYSize", DWORD),
        ("dwXCountChars", DWORD),
        ("dwYCountChars", DWORD),
        ("dwFillAttribute", DWORD),
        ("dwFlags", DWORD),
        ("wShowWindow", w.WORD),
        ("cbReserved2", w.WORD),
        ("lpReserved2", ctypes.POINTER(ctypes.c_byte)),
        ("hStdInput", HANDLE),
        ("hStdOutput", HANDLE),
        ("hStdError", HANDLE),
    ]


class PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("hProcess", HANDLE),
        ("hThread", HANDLE),
        ("dwProcessId", DWORD),
        ("dwThreadId", DWORD),
    ]


class ACL(ctypes.Structure):
    _fields_ = [
        ("AclRevision", ctypes.c_byte),
        ("Sbz1", ctypes.c_byte),
        ("AclSize", ctypes.c_ushort),
        ("AceCount", ctypes.c_ushort),
        ("Sbz2", ctypes.c_ushort),
    ]


class TOKEN_DEFAULT_DACL(ctypes.Structure):
    _fields_ = [("DefaultDacl", LPVOID)]


class TOKEN_GROUPS(ctypes.Structure):
    _fields_ = [("GroupCount", DWORD), ("Groups", SID_AND_ATTRIBUTES * 1)]


class IO_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_ulonglong),
        ("WriteOperationCount", ctypes.c_ulonglong),
        ("OtherOperationCount", ctypes.c_ulonglong),
        ("ReadTransferCount", ctypes.c_ulonglong),
        ("WriteTransferCount", ctypes.c_ulonglong),
        ("OtherTransferCount", ctypes.c_ulonglong),
    ]


class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_longlong),
        ("PerJobUserTimeLimit", ctypes.c_longlong),
        ("LimitFlags", DWORD),
        ("MinimumWorkingSetSize", ULONG_PTR),
        ("MaximumWorkingSetSize", ULONG_PTR),
        ("ActiveProcessLimit", DWORD),
        ("Affinity", ULONG_PTR),
        ("PriorityClass", DWORD),
        ("SchedulingClass", DWORD),
    ]


class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
        ("IoInfo", IO_COUNTERS),
        ("ProcessMemoryLimit", ULONG_PTR),
        ("JobMemoryLimit", ULONG_PTR),
        ("PeakProcessMemoryUsed", ULONG_PTR),
        ("PeakJobMemoryUsed", ULONG_PTR),
    ]


class NativeSandboxError(RuntimeError):
    pass


def _check(ok: Any, what: str) -> None:
    if not ok:
        raise NativeSandboxError(f"{what} failed (error {ctypes.get_last_error()})")


def _set_default_dacl(token: Any) -> None:
    """Give new kernel objects a DACL the restricting list can satisfy."""
    descriptor = LPVOID()
    _check(
        _advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            SANDBOX_DEFAULT_DACL, SDDL_REVISION_1, ctypes.byref(descriptor), None
        ),
        "ConvertStringSecurityDescriptorToSecurityDescriptorW",
    )
    present = BOOL()
    dacl = LPVOID()
    defaulted = BOOL()
    _check(
        _advapi32.GetSecurityDescriptorDacl(
            descriptor, ctypes.byref(present), ctypes.byref(dacl), ctypes.byref(defaulted)
        ),
        "GetSecurityDescriptorDacl",
    )
    if not present or not dacl:
        raise NativeSandboxError("the sandbox default DACL is empty")
    if not ctypes.cast(dacl, ctypes.POINTER(ACL)).contents.AclSize:
        raise NativeSandboxError("the sandbox default DACL has no size")
    info = TOKEN_DEFAULT_DACL(dacl)
    _check(
        _advapi32.SetTokenInformation(
            token,
            TOKEN_DEFAULT_DACL_CLASS,
            ctypes.byref(info),
            ctypes.sizeof(TOKEN_DEFAULT_DACL),
        ),
        "SetTokenInformation (default DACL)",
    )


def _disable_sids() -> Any:
    """Make BUILTIN\\Administrators deny-only in the sandbox token.

    The session logon SID stays enabled: the .NET runtime needs it, and
    PowerShell fails with 0xC0000142 without it.
    """
    names = ["S-1-5-32-544"]
    entries = []
    for text in names:
        sid = LPVOID()
        if not _advapi32.ConvertStringSidToSidW(text, ctypes.byref(sid)):
            continue
        entries.append(SID_AND_ATTRIBUTES(sid, 0))
    if not entries:
        return None
    return (SID_AND_ATTRIBUTES * len(entries))(*entries)


def _privileges_to_delete(token: Any) -> Any:
    """Every privilege except SeChangeNotifyPrivilege."""
    size = DWORD(0)
    _advapi32.GetTokenInformation(token, TOKEN_PRIVILEGES_CLASS, None, 0, ctypes.byref(size))
    if not size.value:
        return None
    buffer = ctypes.create_string_buffer(size.value)
    if not _advapi32.GetTokenInformation(
        token, TOKEN_PRIVILEGES_CLASS, buffer, size.value, ctypes.byref(size)
    ):
        return None
    header = ctypes.cast(buffer, ctypes.POINTER(TOKEN_PRIVILEGES)).contents
    count = int(header.PrivilegeCount)
    items = ctypes.cast(
        ctypes.addressof(header.Privileges), ctypes.POINTER(LUID_AND_ATTRIBUTES * count)
    ).contents
    keep = LUID()
    if not _advapi32.LookupPrivilegeValueW(None, "SeChangeNotifyPrivilege", ctypes.byref(keep)):
        keep = LUID(0, 0)
    rows = [
        LUID_AND_ATTRIBUTES(item.Luid, 0)
        for item in items
        if not (item.Luid.LowPart == keep.LowPart and item.Luid.HighPart == keep.HighPart)
    ]
    if not rows:
        return None
    return (LUID_AND_ATTRIBUTES * len(rows))(*rows)


def _logon_sid_text() -> str:
    """The logon SID of this session, or "" when it cannot be read.

    Child processes and pipes carry a default DACL that names the logon SID.
    The restricted pass must satisfy it, or CreateProcess inside the sandbox
    fails and the loader reports 0xC0000142.
    """
    token = HANDLE()
    if not _kernel32.OpenProcessToken(
        _kernel32.GetCurrentProcess(), TOKEN_QUERY, ctypes.byref(token)
    ):
        return ""
    try:
        size = DWORD(0)
        _advapi32.GetTokenInformation(token, TOKEN_GROUPS_CLASS, None, 0, ctypes.byref(size))
        if not size.value:
            return ""
        buffer = ctypes.create_string_buffer(size.value)
        if not _advapi32.GetTokenInformation(
            token, TOKEN_GROUPS_CLASS, buffer, size.value, ctypes.byref(size)
        ):
            return ""
        groups = ctypes.cast(buffer, ctypes.POINTER(TOKEN_GROUPS)).contents
        count = int(groups.GroupCount)
        array_type = SID_AND_ATTRIBUTES * count
        items = ctypes.cast(ctypes.addressof(groups.Groups), ctypes.POINTER(array_type)).contents
        for item in items:
            if int(item.Attributes) & SE_GROUP_LOGON_ID == SE_GROUP_LOGON_ID:
                text = LPCWSTR()
                if _advapi32.ConvertSidToStringSidW(item.Sid, ctypes.byref(text)):
                    return str(text.value)
        return ""
    finally:
        _kernel32.CloseHandle(token)


def _restricting_sids() -> tuple[Any, ...]:
    global _RESTRICTING
    if not _RESTRICTING:
        names = list(RESTRICTING_SIDS)
        if INCLUDE_LOGON_SID:
            logon = _logon_sid_text()
            if logon and logon not in names:
                names.append(logon)
        sids = []
        for text in names:
            sid = LPVOID()
            _check(
                _advapi32.ConvertStringSidToSidW(text, ctypes.byref(sid)),
                f"ConvertStringSidToSidW ({text})",
            )
            sids.append(sid)
        _RESTRICTING = tuple(sids)
    return _RESTRICTING


def _restricted_sid() -> Any:
    """The write-restricted capability SID carried by the workspace ACEs."""
    return _restricting_sids()[0]


def available() -> bool:
    """Whether this process can create a write-restricted token."""
    global _AVAILABLE
    if _AVAILABLE is None:
        if not _IS_WINDOWS:
            _AVAILABLE = False
        else:
            try:
                _restricting_sids()
                _AVAILABLE = True
            except NativeSandboxError:
                _AVAILABLE = False
    return _AVAILABLE


def _icacls(argv: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["icacls", *argv],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )


def _grant_path(path: Path) -> bool:
    """Add an inheritable write ACE for the restricted SID. Returns True if added."""
    if not path.exists():
        return False
    result = _icacls([str(path), "/grant", f"*{WRITE_RESTRICTED_SID}:(OI)(CI)F", "/Q"])
    if result.returncode != 0:
        raise NativeSandboxError(
            f"cannot grant the sandbox access to {path}: "
            f"{(result.stderr or result.stdout or '').strip()}"
        )
    return True


def _revoke_path(path: Path) -> None:
    """Remove the ACE again so the folder keeps its original permissions."""
    if not path.exists():
        return
    _icacls([str(path), "/remove", f"*{WRITE_RESTRICTED_SID}", "/Q"])


def _grant_window_object(handle: Any):
    """Let the restricted child use the window station and desktop.

    Returns a function that puts the original DACL back.
    """

    class TRUSTEE_W(ctypes.Structure):
        _fields_ = [
            ("pMultipleTrustee", LPVOID),
            ("MultipleTrusteeOperation", DWORD),
            ("TrusteeForm", DWORD),
            ("TrusteeType", DWORD),
            ("ptstrName", LPVOID),
        ]

    class EXPLICIT_ACCESS_W(ctypes.Structure):
        _fields_ = [
            ("grfAccessPermissions", DWORD),
            ("grfAccessMode", DWORD),
            ("grfInheritance", DWORD),
            ("Trustee", TRUSTEE_W),
        ]

    if not handle:
        raise NativeSandboxError("cannot open the window station or desktop")
    access = EXPLICIT_ACCESS_W()
    access.grfAccessPermissions = GENERIC_ALL
    access.grfAccessMode = SET_ACCESS
    access.grfInheritance = 0
    access.Trustee.pMultipleTrustee = None
    access.Trustee.MultipleTrusteeOperation = 0
    access.Trustee.TrusteeForm = TRUSTEE_IS_SID
    access.Trustee.TrusteeType = TRUSTEE_IS_WELL_KNOWN_GROUP
    access.Trustee.ptstrName = _restricted_sid()
    old_dacl = LPVOID()
    descriptor = LPVOID()
    _check(
        _advapi32.GetSecurityInfo(
            handle,
            SE_WINDOW_OBJECT,
            DACL_SECURITY_INFORMATION,
            None,
            None,
            ctypes.byref(old_dacl),
            None,
            ctypes.byref(descriptor),
        )
        == 0,
        "GetSecurityInfo (window object)",
    )
    new_dacl = LPVOID()
    _check(
        _advapi32.SetEntriesInAclW(1, ctypes.byref(access), old_dacl, ctypes.byref(new_dacl)) == 0,
        "SetEntriesInAclW",
    )
    _check(
        _advapi32.SetSecurityInfo(
            handle, SE_WINDOW_OBJECT, DACL_SECURITY_INFORMATION, None, None, new_dacl, None
        )
        == 0,
        "SetSecurityInfo (window object)",
    )

    def restore() -> None:
        _advapi32.SetSecurityInfo(
            handle, SE_WINDOW_OBJECT, DACL_SECURITY_INFORMATION, None, None, old_dacl, None
        )

    return restore


def _restricted_token() -> Any:
    current = HANDLE()
    _check(
        _kernel32.OpenProcessToken(
            _kernel32.GetCurrentProcess(),
            TOKEN_ASSIGN_PRIMARY | TOKEN_DUPLICATE | TOKEN_QUERY | TOKEN_ADJUST_DEFAULT,
            ctypes.byref(current),
        ),
        "OpenProcessToken",
    )
    # Set the default DACL on the launcher's own token first: the restricted
    # token inherits it, and the restricted token itself cannot be changed
    # (its second access check would deny the write).
    if SET_DEFAULT_DACL:
        _set_default_dacl(current)
    sids = _restricting_sids()
    restrict = (SID_AND_ATTRIBUTES * len(sids))(*[SID_AND_ATTRIBUTES(sid, 0) for sid in sids])
    disable = _disable_sids() if HARDEN_SIDS else None
    privileges = _privileges_to_delete(current) if HARDEN_PRIVILEGES else None
    token = HANDLE()
    try:
        _check(
            _advapi32.CreateRestrictedToken(
                current,
                RESTRICTED_FLAGS,
                len(disable) if disable is not None else 0,
                ctypes.byref(disable) if disable is not None else None,
                len(privileges) if privileges is not None else 0,
                ctypes.byref(privileges) if privileges is not None else None,
                len(sids),
                ctypes.byref(restrict),
                ctypes.byref(token),
            ),
            "CreateRestrictedToken",
        )
    finally:
        _kernel32.CloseHandle(current)
    return token


def _environment() -> Any:
    return ctypes.create_unicode_buffer(
        "".join(f"{key}={value}\0" for key, value in os.environ.items()) + "\0"
    )


def _oem_encoding() -> str:
    """The code page cmd.exe uses to read a batch file without a console."""
    try:
        name = f"cp{int(_kernel32.GetOEMCP())}"
        "".encode(name)
        return name
    except (LookupError, ValueError):
        return "cp1252"


def _tail(stream, position: int, encoding: str) -> int:
    """Copy new bytes from the output file to stdout and return the new offset."""
    if stream is None:
        return position
    try:
        stream.seek(position)
        chunk = stream.read()
    except (OSError, ValueError):
        return position
    if not chunk:
        return position
    text = None
    try:
        text = chunk.decode("utf-8")
    except UnicodeDecodeError:
        try:
            text = chunk.decode(encoding, "replace")
        except LookupError:
            text = None
    try:
        if text is not None:
            sys.stdout.buffer.write(text.encode("utf-8", "replace"))
        else:
            sys.stdout.buffer.write(chunk)
        sys.stdout.buffer.flush()
    except AttributeError:
        sys.stdout.write(text if text is not None else chunk.decode("utf-8", "replace"))
        sys.stdout.flush()
    except (OSError, ValueError):
        pass
    return position + len(chunk)


def _cmd() -> str:
    """The real cmd.exe, not a store alias or a shim."""
    candidate = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "cmd.exe"
    return str(candidate) if candidate.is_file() else "cmd.exe"


def _write_script(run_dir: Path, payload: dict[str, Any]) -> Path:
    """Write the command to a script file for the chosen shell.

    A script file is used instead of a command line so the shell parses the
    command text directly: quotes, pipes, and redirects behave as they do in a
    normal terminal, with no extra argument quoting layer.
    """
    if str(payload.get("shell_kind") or "cmd") == "powershell":
        return _write_powershell_script(run_dir, payload)
    return _write_cmd_script(run_dir, payload)


def _write_powershell_script(run_dir: Path, payload: dict[str, Any]) -> Path:
    script = run_dir / "run.ps1"
    text = "\n".join(
        [
            "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8",
            "$ErrorActionPreference = 'Continue'",
            str(payload["command"]),
            "$headsCode = $LASTEXITCODE",
            "if ($null -eq $headsCode) { if ($?) { $headsCode = 0 } else { $headsCode = 1 } }",
            "exit $headsCode",
            "",
        ]
    )
    # The BOM makes Windows PowerShell 5.1 read the file as UTF-8.
    script.write_text(text, encoding="utf-8-sig")
    return script


def _write_cmd_script(run_dir: Path, payload: dict[str, Any]) -> Path:
    script = run_dir / "run.cmd"
    text = "\r\n".join(
        [
            "@echo off",
            "@setlocal",
            str(payload["command"]),
            "@exit /b %errorlevel%",
            "",
        ]
    )
    script.write_bytes(text.encode(_oem_encoding(), "replace"))
    return script


def _shell_command(script: Path, payload: dict[str, Any]) -> str:
    """The command line that starts the script in the chosen shell."""
    kind = str(payload.get("shell_kind") or "cmd")
    shell = str(payload.get("shell") or "")
    if kind == "powershell":
        argv = [
            shell or "powershell.exe",
            "-NoLogo",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(script),
        ]
    else:
        argv = [shell or _cmd(), "/d", "/s", "/c", str(script)]
    return subprocess.list2cmdline(argv)


def _acquire_lock(directory: Path) -> Any:
    """Serialise ACL grants so two runs cannot revoke each other's rule."""
    import msvcrt

    path = directory / "grant.lock"
    if not path.exists():
        path.touch()
    handle = open(path, "r+b")
    try:
        if handle.seek(0, os.SEEK_END) == 0:
            handle.write(b"\0")
            handle.flush()
        while True:
            try:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                return handle
            except OSError:
                time.sleep(0.05)
    except BaseException:
        handle.close()
        raise


def _release_lock(handle: Any) -> None:
    import msvcrt

    try:
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    except (OSError, ValueError):
        pass
    finally:
        handle.close()


def _job_object() -> Any:
    """A job that kills the child when the launcher closes its handle."""
    job = _kernel32.CreateJobObjectW(None, None)
    if not job:
        return None
    limits = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
    limits.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not _kernel32.SetInformationJobObject(
        job, JOB_OBJECT_EXTENDED_LIMIT_INFORMATION, ctypes.byref(limits), ctypes.sizeof(limits)
    ):
        _kernel32.CloseHandle(job)
        return None
    return job


def _launch(
    command_line: str,
    cwd: Path,
    token: Any,
    output: Path,
    encoding: str,
    timeout: float = 3600.0,
) -> int:
    """Start the detached child, stream its output file, and return its code."""
    info = STARTUPINFOW()
    info.cb = ctypes.sizeof(STARTUPINFOW)
    info.dwFlags = STARTF_USESTDHANDLES
    out_fd = os.open(str(output), os.O_WRONLY | os.O_CREAT | os.O_TRUNC)
    null_fd = os.open(os.devnull, os.O_RDONLY)
    out_handle = HANDLE(_get_osfhandle(out_fd))
    null_handle = HANDLE(_get_osfhandle(null_fd))
    _kernel32.SetHandleInformation(out_handle, HANDLE_FLAG_INHERIT, HANDLE_FLAG_INHERIT)
    _kernel32.SetHandleInformation(null_handle, HANDLE_FLAG_INHERIT, HANDLE_FLAG_INHERIT)
    info.hStdInput = null_handle
    info.hStdOutput = out_handle
    info.hStdError = out_handle
    process = PROCESS_INFORMATION()
    job = _job_object()
    try:
        _check(
            _advapi32.CreateProcessAsUserW(
                token,
                None,
                ctypes.create_unicode_buffer(command_line),
                None,
                None,
                True,
                LAUNCH_FLAGS | CREATE_UNICODE_ENVIRONMENT,
                _environment(),
                str(cwd),
                ctypes.byref(info),
                ctypes.byref(process),
            ),
            "CreateProcessAsUserW",
        )
    finally:
        os.close(out_fd)
        os.close(null_fd)
    if job:
        _kernel32.AssignProcessToJobObject(job, process.hProcess)
    stream = open(output, "rb")
    position = 0
    started = time.monotonic()
    try:
        while True:
            wait = _kernel32.WaitForSingleObject(process.hProcess, 100)
            position = _tail(stream, position, encoding)
            if wait == 0:
                break
            if time.monotonic() - started >= timeout:
                _kill(process)
                break
        _kernel32.WaitForSingleObject(process.hProcess, 5000)
        position = _tail(stream, position, encoding)
        code = DWORD()
        _kernel32.GetExitCodeProcess(process.hProcess, ctypes.byref(code))
        return int(code.value)
    finally:
        stream.close()
        _kernel32.CloseHandle(process.hProcess)
        _kernel32.CloseHandle(process.hThread)
        if job:
            # Closing the last job handle kills anything the command left behind.
            _kernel32.CloseHandle(job)


def _kill(process: PROCESS_INFORMATION) -> None:
    subprocess.run(
        ["taskkill", "/F", "/T", "/PID", str(process.dwProcessId)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )


def _get_osfhandle(fd: int) -> int:
    import msvcrt

    return msvcrt.get_osfhandle(fd)


def _targets(payload: dict[str, Any], cwd: Path) -> list[Path]:
    """The paths the sandboxed command may write to, without duplicates."""
    candidates: list[Path] = []
    if str(payload.get("mode") or "workspace") == "workspace":
        candidates.append(cwd)
    for raw in payload.get("writable") or []:
        try:
            candidates.append(Path(str(raw)).resolve())
        except (OSError, RuntimeError):
            continue
    seen: set[str] = set()
    result: list[Path] = []
    for path in candidates:
        key = os.path.normcase(str(path))
        if key in seen:
            continue
        seen.add(key)
        result.append(path)
    return result


def run(payload: dict[str, Any]) -> int:
    """The launcher entry point: set up the token and run one command."""
    cwd = Path(str(payload["cwd"])).resolve()
    home = Path(str(payload.get("home") or (Path.home() / ".heads"))).resolve()
    mode = str(payload.get("mode") or "workspace")
    sandbox_dir = home / "sandbox"
    sandbox_dir.mkdir(parents=True, exist_ok=True)
    run_dir = sandbox_dir / f"run-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    run_dir.mkdir(parents=True, exist_ok=True)
    encoding = _oem_encoding()
    temp = Path(str(payload.get("temp") or tempfile.gettempdir())).resolve()
    targets = [
        path
        for path in _targets(payload, cwd)
        if os.path.normcase(str(path)) != os.path.normcase(str(temp))
    ]
    if mode != "workspace" and all(
        os.path.normcase(str(path)) != os.path.normcase(str(cwd)) for path in targets
    ):
        # Read-only still has to clear a standing workspace rule.
        targets.insert(0, cwd)
    restores = []
    # The lock covers the ACL change only, never the command itself: a
    # background job must not block later commands.
    lock = _acquire_lock(sandbox_dir)
    try:
        if mode == "workspace":
            for path in targets:
                _grant_path(path)
        else:
            # Clear a rule left by an earlier workspace run or a crash, so a
            # read-only command cannot write to the workspace.
            for path in targets:
                _revoke_path(path)
        # Temp stays writable in both modes: build tools need it.
        _grant_path(temp)
    finally:
        _release_lock(lock)
    try:
        restores.append(_grant_window_object(_user32.GetProcessWindowStation()))
        restores.append(_grant_window_object(_user32.GetThreadDesktop(_kernel32.GetCurrentThreadId())))

        output = run_dir / "output.txt"
        output.touch()
        script = _write_script(run_dir, payload)
        command_line = _shell_command(script, payload)
        token = _restricted_token()
        try:
            return _launch(command_line, cwd, token, output, encoding)
        finally:
            _kernel32.CloseHandle(token)
    finally:
        for restore in reversed(restores):
            try:
                restore()
            except (OSError, ValueError):
                pass
        shutil.rmtree(run_dir, ignore_errors=True)


def main(argv: list[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    if not arguments:
        print("usage: python -m heads.sandbox_native '<json>'", file=sys.stderr)
        return 2
    try:
        payload = json.loads(arguments[0])
    except json.JSONDecodeError as exc:
        print(f"invalid sandbox payload: {exc}", file=sys.stderr)
        return 2
    if not isinstance(payload, dict) or not payload.get("cwd") or not payload.get("command"):
        print("invalid sandbox payload: cwd and command are required", file=sys.stderr)
        return 2
    try:
        return run(payload)
    except NativeSandboxError as exc:
        print(f"sandbox error: {exc}", file=sys.stderr)
        return 125
    except OSError as exc:
        print(f"sandbox error: {exc}", file=sys.stderr)
        return 125


if __name__ == "__main__":
    raise SystemExit(main())
