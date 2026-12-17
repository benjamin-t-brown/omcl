"""Single-writer lease for a queue: one run (or queue edit) at a time.

The lease is a file created with O_EXCL next to queue.json. It records the owner's pid, so a lease left by a
crashed run is detected and replaced instead of blocking the queue forever.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import sys
from pathlib import Path


class LeaseHeld(RuntimeError):
    pass


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes as C
        from ctypes import wintypes as W

        k = C.WinDLL("kernel32", use_last_error=True)
        k.OpenProcess.argtypes = [W.DWORD, W.BOOL, W.DWORD]
        k.OpenProcess.restype = W.HANDLE
        k.GetExitCodeProcess.argtypes = [W.HANDLE, C.POINTER(W.DWORD)]
        k.CloseHandle.argtypes = [W.HANDLE]
        handle = k.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return C.get_last_error() == 5  # access denied: the process exists
        try:
            code = W.DWORD()
            return bool(k.GetExitCodeProcess(handle, C.byref(code))) and code.value == 259  # STILL_ACTIVE
        finally:
            k.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


class Lease:
    """Context manager: `with Lease(path, "run --loop"):` raises LeaseHeld when a live owner exists."""

    def __init__(self, path: Path, what: str) -> None:
        self.path = path
        self.what = what
        self.held = False

    def _owner(self) -> dict:
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def acquire(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        for _ in range(2):
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                owner = self._owner()
                pid = int(owner.get("pid") or 0)
                if pid_alive(pid) and pid != os.getpid():
                    raise LeaseHeld(
                        f"{self.path} is held by pid {pid} ({owner.get('what', '?')}, since "
                        f"{owner.get('started', '?')}). Wait for it to finish; if that process is gone, "
                        f"delete the file."
                    )
                print(f"Replacing a stale lease from pid {pid or '?'}.", file=sys.stderr)
                try:
                    self.path.unlink()
                except FileNotFoundError:
                    pass
                continue
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump({
                    "pid": os.getpid(),
                    "what": self.what,
                    "started": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
                }, handle)
            self.held = True
            return
        raise LeaseHeld(f"Could not take {self.path}.")

    def release(self) -> None:
        if self.held and self._owner().get("pid") == os.getpid():
            try:
                self.path.unlink()
            except FileNotFoundError:
                pass
        self.held = False

    def __enter__(self) -> "Lease":
        self.acquire()
        return self

    def __exit__(self, *exc: object) -> None:
        self.release()
