"""Compatibility CLI shim forwarding to ``tools.packaging.smoke_opengl``."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

if __package__ in {None, ""}:
    _repo_root = str(Path(__file__).resolve().parents[1])
    if _repo_root not in sys.path:
        sys.path.insert(0, _repo_root)

from tools.packaging.smoke_opengl import (
    FAILURE_MARKER,
    SUCCESS_MARKER,
    UNAVAILABLE_MARKER,
    main,
    run_smoke,
)

__all__ = [
    "FAILURE_MARKER",
    "SUCCESS_MARKER",
    "UNAVAILABLE_MARKER",
    "main",
    "run_smoke",
    "subprocess",
]


if __name__ == "__main__":
    raise SystemExit(main())
