"""Compatibility CLI shim forwarding to ``tools.packaging.inventory``."""

from __future__ import annotations

import sys
from pathlib import Path

if __package__ in {None, ""}:
    _repo_root = str(Path(__file__).resolve().parents[1])
    if _repo_root not in sys.path:
        sys.path.insert(0, _repo_root)

from tools.packaging.inventory import (
    REQUIRED_DYNAMIC_QT6_DLLS,
    REQUIRED_RUNTIME_BINARIES,
    build_inventory,
    check_budget,
    classify,
    compute_deflated_zip_bytes,
    git_revision,
    main,
)

__all__ = [
    "REQUIRED_DYNAMIC_QT6_DLLS",
    "REQUIRED_RUNTIME_BINARIES",
    "build_inventory",
    "check_budget",
    "classify",
    "compute_deflated_zip_bytes",
    "git_revision",
    "main",
]


if __name__ == "__main__":
    raise SystemExit(main())
