"""Windows process working-set memory helpers via Win32 ``GetProcessMemoryInfo``."""

from __future__ import annotations

import ctypes
import sys


class _ProcessMemoryCounters(ctypes.Structure):
    _fields_ = [
        ("cb", ctypes.c_ulong),
        ("page_fault_count", ctypes.c_ulong),
        ("peak_working_set", ctypes.c_size_t),
        ("working_set", ctypes.c_size_t),
        ("quota_peak_paged_pool", ctypes.c_size_t),
        ("quota_paged_pool", ctypes.c_size_t),
        ("quota_peak_nonpaged_pool", ctypes.c_size_t),
        ("quota_nonpaged_pool", ctypes.c_size_t),
        ("pagefile_usage", ctypes.c_size_t),
        ("peak_pagefile_usage", ctypes.c_size_t),
    ]


def process_memory_mb() -> dict[str, float]:
    """Return current and peak process working sets in MiB on Windows, else empty dict."""
    if sys.platform != "win32":
        return {}
    counters = _ProcessMemoryCounters()
    counters.cb = ctypes.sizeof(counters)
    kernel = ctypes.windll.kernel32
    psapi = ctypes.windll.psapi
    kernel.GetCurrentProcess.restype = ctypes.c_void_p
    psapi.GetProcessMemoryInfo.argtypes = [ctypes.c_void_p, ctypes.POINTER(_ProcessMemoryCounters), ctypes.c_ulong]
    psapi.GetProcessMemoryInfo.restype = ctypes.c_int
    if not psapi.GetProcessMemoryInfo(kernel.GetCurrentProcess(), ctypes.byref(counters), counters.cb):
        return {}
    return {
        "working_set_mb": float(counters.working_set / (1024**2)),
        "peak_working_set_mb": float(counters.peak_working_set / (1024**2)),
    }


def working_set_mb() -> float | None:
    """Return current process working set in MiB on Windows, else ``None``."""
    return process_memory_mb().get("working_set_mb")
