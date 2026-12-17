"""Run a Windows process tree in a kill-on-close Job Object.

The child is created suspended, assigned to the job, then resumed, so it cannot start children before the
job owns it. When the job handle closes (timeout, error or Ctrl+C) Windows kills every process in the tree,
which `subprocess.run(timeout=...)` does not: it only kills the direct child, and a CLI that spawned shells,
servers or browsers leaves them running after the session ends.
"""

from __future__ import annotations

import ctypes as C
import os
import subprocess
import time
from ctypes import wintypes as W
from pathlib import Path
from typing import Any, Mapping, Sequence


class STARTUPINFO(C.Structure):
    _fields_ = [
        ("cb", W.DWORD), ("lpReserved", W.LPWSTR), ("lpDesktop", W.LPWSTR), ("lpTitle", W.LPWSTR),
        ("dwX", W.DWORD), ("dwY", W.DWORD), ("dwXSize", W.DWORD), ("dwYSize", W.DWORD),
        ("dwXCountChars", W.DWORD), ("dwYCountChars", W.DWORD), ("dwFillAttribute", W.DWORD),
        ("dwFlags", W.DWORD), ("wShowWindow", W.WORD), ("cbReserved2", W.WORD),
        ("lpReserved2", C.POINTER(W.BYTE)), ("hStdInput", W.HANDLE), ("hStdOutput", W.HANDLE),
        ("hStdError", W.HANDLE),
    ]


class PROCESS_INFORMATION(C.Structure):
    _fields_ = [("hProcess", W.HANDLE), ("hThread", W.HANDLE), ("dwProcessId", W.DWORD), ("dwThreadId", W.DWORD)]


class BASIC_LIMIT(C.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", C.c_int64), ("PerJobUserTimeLimit", C.c_int64), ("LimitFlags", W.DWORD),
        ("MinimumWorkingSetSize", C.c_size_t), ("MaximumWorkingSetSize", C.c_size_t),
        ("ActiveProcessLimit", W.DWORD), ("Affinity", C.c_size_t), ("PriorityClass", W.DWORD),
        ("SchedulingClass", W.DWORD),
    ]


class IO_COUNTERS(C.Structure):
    _fields_ = [(n, C.c_uint64) for n in (
        "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
        "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]


class EXTENDED_LIMIT(C.Structure):
    _fields_ = [
        ("BasicLimitInformation", BASIC_LIMIT), ("IoInfo", IO_COUNTERS), ("ProcessMemoryLimit", C.c_size_t),
        ("JobMemoryLimit", C.c_size_t), ("PeakProcessMemoryUsed", C.c_size_t), ("PeakJobMemoryUsed", C.c_size_t),
    ]


def run_tree(
    command: Sequence[str] | str,
    *,
    cwd: str | os.PathLike[str],
    stdin_path: str | os.PathLike[str] | None,
    stdout_path: str | os.PathLike[str],
    stderr_path: str | os.PathLike[str],
    timeout_sec: float,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Run `command` to completion or timeout and return {"reason": "exited"|"timeout", "exit_code", "pid"}.

    stdout and stderr are appended to the given files; stdin is read from `stdin_path` (or NUL). The whole
    process tree is killed when this returns, whatever the reason.
    """
    if os.name != "nt":
        raise RuntimeError("run_tree requires Windows Job Objects")
    import msvcrt

    k = C.WinDLL("kernel32", use_last_error=True)
    signatures = {
        "CreateJobObjectW": ([C.c_void_p, W.LPCWSTR], W.HANDLE),
        "SetInformationJobObject": ([W.HANDLE, C.c_int, C.c_void_p, W.DWORD], W.BOOL),
        "AssignProcessToJobObject": ([W.HANDLE, W.HANDLE], W.BOOL),
        "CreateProcessW": ([W.LPCWSTR, W.LPWSTR, C.c_void_p, C.c_void_p, W.BOOL, W.DWORD, C.c_void_p,
                            W.LPCWSTR, C.POINTER(STARTUPINFO), C.POINTER(PROCESS_INFORMATION)], W.BOOL),
        "ResumeThread": ([W.HANDLE], W.DWORD),
        "WaitForSingleObject": ([W.HANDLE, W.DWORD], W.DWORD),
        "GetExitCodeProcess": ([W.HANDLE, C.POINTER(W.DWORD)], W.BOOL),
        "TerminateProcess": ([W.HANDLE, W.UINT], W.BOOL),
        "CloseHandle": ([W.HANDLE], W.BOOL),
        "SetErrorMode": ([W.UINT], W.UINT),
    }
    for name, (args, result) in signatures.items():
        getattr(k, name).argtypes = args
        getattr(k, name).restype = result

    def check(ok: Any) -> Any:
        if not ok:
            raise C.WinError(C.get_last_error())
        return ok

    deadline = time.monotonic() + timeout_sec
    job = check(k.CreateJobObjectW(None, None))
    pi = PROCESS_INFORMATION()
    assigned = False
    try:
        # Suppress Windows modal crash/hard-error dialogs in the child tree (inherited).
        k.SetErrorMode(0x0001 | 0x0002 | 0x8000)
        limit = EXTENDED_LIMIT()
        # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE (0x2000) | JOB_OBJECT_LIMIT_DIE_ON_UNHANDLED_EXCEPTION (0x0400)
        limit.BasicLimitInformation.LimitFlags = 0x2000 | 0x0400
        check(k.SetInformationJobObject(job, 9, C.byref(limit), C.sizeof(limit)))
        with open(stdin_path or os.devnull, "rb") as inp, \
                open(stdout_path, "ab", buffering=0) as out, \
                open(stderr_path, "ab", buffering=0) as err:
            handles = [msvcrt.get_osfhandle(f.fileno()) for f in (inp, out, err)]
            for handle in handles:
                os.set_handle_inheritable(handle, True)
            si = STARTUPINFO()
            si.cb = C.sizeof(si)
            si.dwFlags = 0x100  # STARTF_USESTDHANDLES
            si.hStdInput, si.hStdOutput, si.hStdError = handles
            # A str is a ready-made command line (used for `cmd /s /c "..."`, whose quoting list2cmdline would break).
            commandline = C.create_unicode_buffer(command if isinstance(command, str) else subprocess.list2cmdline(list(command)))
            # npm installs claude/codex as .cmd shims; CreateProcess must find them through the command line.
            application = None if isinstance(command, str) or Path(command[0]).suffix.lower() in (".cmd", ".bat") else str(command[0])
            flags = 0x4 | 0x08000000  # CREATE_SUSPENDED | CREATE_NO_WINDOW
            environment = None
            if env is not None:
                flags |= 0x400  # CREATE_UNICODE_ENVIRONMENT
                # create_unicode_buffer adds a final NUL, so the block ends with the required double NUL.
                environment = C.create_unicode_buffer("".join(f"{name}={value}\0" for name, value in env.items()))
            try:
                check(k.CreateProcessW(application, commandline, None, None, True, flags, environment,
                                       str(cwd), C.byref(si), C.byref(pi)))
            finally:
                for handle in handles:
                    os.set_handle_inheritable(handle, False)
            check(k.AssignProcessToJobObject(job, pi.hProcess))
            assigned = True
            if k.ResumeThread(pi.hThread) == 0xFFFFFFFF:
                raise C.WinError(C.get_last_error())
            while True:
                if time.monotonic() >= deadline:
                    return {"reason": "timeout", "exit_code": None, "pid": pi.dwProcessId}
                wait = k.WaitForSingleObject(pi.hProcess, 100)
                if wait == 0:
                    code = W.DWORD()
                    check(k.GetExitCodeProcess(pi.hProcess, C.byref(code)))
                    return {"reason": "exited", "exit_code": code.value, "pid": pi.dwProcessId}
                if wait != 0x102:  # WAIT_TIMEOUT
                    raise C.WinError(C.get_last_error())
    finally:
        # A process that was never assigned is still suspended and must be terminated explicitly.
        if pi.hProcess and not assigned:
            k.TerminateProcess(pi.hProcess, 125)
        k.CloseHandle(job)  # kills everything the job still holds
        if pi.hProcess:
            k.WaitForSingleObject(pi.hProcess, 5000)
            k.CloseHandle(pi.hProcess)
        if pi.hThread:
            k.CloseHandle(pi.hThread)
