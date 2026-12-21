"""Compatibility CLI shim forwarding to ``tools.packaging.smoke``."""

from __future__ import annotations

import sys
from pathlib import Path

if __package__ in {None, ""}:
    _repo_root = str(Path(__file__).resolve().parents[1])
    if _repo_root not in sys.path:
        sys.path.insert(0, _repo_root)

from tools.packaging.smoke import (
    FORBIDDEN_LOG_MARKERS,
    REQUIRED_BUNDLE_LICENSE_FILES,
    REQUIRED_LOG_MARKERS,
    main,
    run_smoke,
    verify_bundled_licenses,
)

__all__ = [
    "FORBIDDEN_LOG_MARKERS",
    "REQUIRED_BUNDLE_LICENSE_FILES",
    "REQUIRED_LOG_MARKERS",
    "main",
    "run_smoke",
    "verify_bundled_licenses",
]


if __name__ == "__main__":
    raise SystemExit(main())
