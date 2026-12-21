"""Compatibility CLI shim forwarding to ``tools.benchmarks.baseline``."""

from __future__ import annotations

import sys
from pathlib import Path

if __package__ in {None, ""}:
    _repo_root = str(Path(__file__).resolve().parents[1])
    if _repo_root not in sys.path:
        sys.path.insert(0, _repo_root)

from tools.benchmarks.baseline import (
    BENCHMARK_CASE_KEYS,
    CASE_KEYS,
    IO_CASE_KEYS,
    PACKAGES,
    REPORT_KIND,
    SCHEMA_VERSION,
    STARTUP_CASE_KEYS,
    STARTUP_METRICS,
    capture,
    capture_io,
    capture_startup,
    compare_reports,
    main,
    summarize_runs,
)

__all__ = [
    "BENCHMARK_CASE_KEYS",
    "CASE_KEYS",
    "IO_CASE_KEYS",
    "PACKAGES",
    "REPORT_KIND",
    "SCHEMA_VERSION",
    "STARTUP_CASE_KEYS",
    "STARTUP_METRICS",
    "capture",
    "capture_io",
    "capture_startup",
    "compare_reports",
    "main",
    "summarize_runs",
]


if __name__ == "__main__":
    raise SystemExit(main())
