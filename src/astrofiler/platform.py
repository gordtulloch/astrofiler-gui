"""OS-specific helpers used by the Library."""

from __future__ import annotations

import os
import sys
from pathlib import Path

from astrofiler.paths import get_app_dir


def get_cache_dir() -> Path:
    path = get_app_dir() / "cache"
    path.mkdir(parents=True, exist_ok=True)
    return path


def get_reports_dir() -> Path:
    path = get_app_dir() / "reports"
    path.mkdir(parents=True, exist_ok=True)
    return path


def process_alive(pid: int) -> bool:
    """Whether a process with *pid* is running. (``os.kill(pid, 0)`` cannot be used on Windows: it ends it.)"""
    if pid <= 0:
        return False
    if sys.platform == "win32":
        import ctypes

        query_limited, still_active = 0x1000, 259
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(query_limited, False, pid)
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            return bool(kernel32.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == still_active
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True
