"""Compatibility CLI shim forwarding to ``tools.packaging.measure_startup``."""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

if __package__ in {None, ""}:
    _repo_root = str(Path(__file__).resolve().parents[1])
    if _repo_root not in sys.path:
        sys.path.insert(0, _repo_root)

from tools.packaging.measure_startup import (
    DEFAULT_TIMEOUT_SECONDS,
    EXIT_MARKER,
    READY_MARKER,
    main,
    measure,
)

__all__ = [
    "DEFAULT_TIMEOUT_SECONDS",
    "EXIT_MARKER",
    "READY_MARKER",
    "main",
    "measure",
    "subprocess",
    "time",
]


if __name__ == "__main__":
    raise SystemExit(main())
