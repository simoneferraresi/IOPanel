"""Shared git, lockfile, package-version, and benchmark environment metadata helpers."""

from __future__ import annotations

import hashlib
import importlib.metadata
import os
import platform
import subprocess
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_BENCHMARK_PACKAGES: tuple[str, ...] = (
    "PySide6",
    "numpy",
    "pyqtgraph",
    "scipy",
    "vmbpy",
    "matlabengine",
)


def utc_now_iso() -> str:
    """Return the current UTC timestamp in ISO-8601 format."""
    return datetime.now(UTC).isoformat()


def git_revision(root: Path | None = None, *, timeout_s: float = 5.0) -> str | None:
    """Return the HEAD commit SHA for ``root`` (or current directory), or ``None``."""
    try:
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=True,
        )
        return result.stdout.strip() or None
    except (OSError, subprocess.SubprocessError):
        return None


def uv_lock_sha256(root: Path) -> str | None:
    """Return SHA-256 hex digest of ``root / 'uv.lock'``, or ``None`` if absent/unreadable."""
    lock_path = root / "uv.lock"
    try:
        return hashlib.sha256(lock_path.read_bytes()).hexdigest() if lock_path.is_file() else None
    except OSError:
        return None


def package_version(name: str) -> str | None:
    """Return installed distribution version for ``name``, or ``None``."""
    try:
        return importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:
        return None


def package_versions(packages: Sequence[str] = DEFAULT_BENCHMARK_PACKAGES) -> dict[str, str | None]:
    """Return mapping of package name -> installed version (or ``None``)."""
    return {package: package_version(package) for package in packages}


def benchmark_environment(
    root: Path,
    qt_platform: str,
    *,
    packages: Sequence[str] = DEFAULT_BENCHMARK_PACKAGES,
) -> dict[str, Any]:
    """Build the versioned schema-v1 environment metadata block for performance baselines."""
    return {
        "commit": git_revision(root),
        "lock_sha256": uv_lock_sha256(root),
        "python": platform.python_version(),
        "implementation": platform.python_implementation(),
        "os": platform.system(),
        "os_release": platform.release(),
        "architecture": platform.machine(),
        "cpu": platform.processor() or None,
        "logical_cpu_count": os.cpu_count(),
        "qt_platform_requested": qt_platform,
        "package_versions": package_versions(packages),
    }
