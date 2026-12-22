"""Pure Layer 2A hash-verified Thorlabs PM5020 SDK loader and staging helpers.

Enforces explicit SHA-256 verification of both the Thorlabs native DLL and the
pinned Python wrapper before staging them into an application-owned directory
under ``%LOCALAPPDATA%`` and importing ``TLPMX``.
"""

from __future__ import annotations

import hashlib
import hmac
import importlib.util
import logging
import os
import re
import shutil
import sys
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from hardware.pm5020_types import PM5020DependencyError

logger = logging.getLogger("LabApp.PM5020")

# Thorlabs support case CAS-778044-M8W8F1: vendor fix supplied Nov 2025;
# physically validated with 330 PM5020 samples on 2026-10-21.
VERIFIED_PM5020_DLL_X64_SHA256 = "0e340f2abab40b15ad692d3b7621d5738ae40a571404fcaa986ae7860d4a08b8"
KNOWN_BROKEN_PM5020_DLL_X64_SHA256 = "fbbe8cc3ebea45a5a42b437413adf862e9becbdf0d4bb132e2b768eafa2a4fef"
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")

__all__ = [
    "KNOWN_BROKEN_PM5020_DLL_X64_SHA256",
    "VERIFIED_PM5020_DLL_X64_SHA256",
    "file_sha256",
    "load_thorlabs_factory",
    "normalize_sha256",
    "release_dll_directory_handles",
    "replace_staged_file",
    "require_verified_pm5020_sdk",
    "resolve_sdk_cache_root",
]


def file_sha256(path: Path) -> str:
    """Return the lowercase hexadecimal SHA-256 digest of *path*."""
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def normalize_sha256(digest: str | None, *, field_name: str) -> str:
    """Validate and normalize a 64-character hexadecimal SHA-256 digest."""
    if not isinstance(digest, str) or not digest.strip():
        raise PM5020DependencyError(
            f"Physical PM5020 requires an explicitly configured {field_name} SHA-256 digest; "
            "no physical PM5020 session was opened."
        )
    normalized = digest.strip().lower()
    if _SHA256_HEX_RE.fullmatch(normalized) is None:
        raise PM5020DependencyError(
            f"Invalid {field_name} SHA-256 digest (expected 64 hexadecimal characters); "
            "no physical PM5020 session was opened."
        )
    return normalized


def resolve_sdk_cache_root() -> Path:
    """Resolve the application-owned PM5020 SDK staging root under ``LOCALAPPDATA``."""
    local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
    if not local_app_data:
        raise PM5020DependencyError(
            "LOCALAPPDATA is not set; refusing to stage Thorlabs PM5020 SDK files in a shared temporary directory."
        )
    base = Path(local_app_data).expanduser()
    if not base.is_absolute():
        raise PM5020DependencyError("LOCALAPPDATA must be an absolute path to stage Thorlabs PM5020 SDK files.")
    return base / "IOPanel" / "pm5020-sdk"


def replace_staged_file(source: Path, target: Path, expected_hash: str) -> None:
    """Copy *source* into *target* via a temporary file, verifying SHA-256 before atomic replacement."""
    expected = normalize_sha256(expected_hash, field_name=target.name)
    if target.is_file() and hmac.compare_digest(file_sha256(target), expected):
        return
    temporary = target.with_name(f"{target.name}.{uuid.uuid4().hex}.tmp")
    try:
        shutil.copyfile(source, temporary)
        staged_hash = file_sha256(temporary)
        if not hmac.compare_digest(staged_hash, expected):
            raise PM5020DependencyError(
                f"Staged PM5020 SDK file {target.name} failed SHA-256 verification before activation "
                f"(got {staged_hash}; expected {expected}). No physical PM5020 session was opened."
            )
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)


def _stage_verified_sdk_files(
    wrapper_path: Path,
    dll_path: Path,
    wrapper_hash: str,
    dll_hash: str,
) -> tuple[Path, Path]:
    cache_root = resolve_sdk_cache_root()
    cache_dir = cache_root / f"{wrapper_hash[:16]}-{dll_hash[:16]}"
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        staged_wrapper = cache_dir / "TLPMX.py"
        dll_name = "TLPMX_64.dll" if sys.maxsize > 2**32 else "TLPMX_32.dll"
        staged_dll = cache_dir / dll_name
        replace_staged_file(wrapper_path, staged_wrapper, wrapper_hash)
        replace_staged_file(dll_path, staged_dll, dll_hash)
        if not hmac.compare_digest(file_sha256(staged_wrapper), wrapper_hash):
            raise PM5020DependencyError(
                f"Staged Thorlabs wrapper {staged_wrapper} failed SHA-256 verification before import."
            )
        if not hmac.compare_digest(file_sha256(staged_dll), dll_hash):
            raise PM5020DependencyError(
                f"Staged Thorlabs native DLL {staged_dll} failed SHA-256 verification before load."
            )
    except PM5020DependencyError:
        raise
    except OSError as exc:
        raise PM5020DependencyError(f"Could not stage the Thorlabs SDK under {cache_dir}: {exc}") from exc
    return cache_dir, staged_wrapper


def _import_staged_tlpmx_factory(
    staged_wrapper: Path,
    wrapper_path: Path,
    module_name: str,
) -> Callable[[], Any]:
    module = sys.modules.get(module_name)
    if module is None:
        spec = importlib.util.spec_from_file_location(module_name, staged_wrapper)
        if spec is None or spec.loader is None:
            raise PM5020DependencyError(f"Could not create an import loader for Thorlabs wrapper: {staged_wrapper}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        try:
            spec.loader.exec_module(module)
        except Exception:
            sys.modules.pop(module_name, None)
            raise
    factory = getattr(module, "TLPMX", None)
    if not callable(factory):
        raise PM5020DependencyError(f"Thorlabs wrapper does not define a callable TLPMX class: {wrapper_path}")
    return factory


def _add_sdk_dll_directories(cache_dir: Path, dll_path: Path) -> tuple[Any, ...] | None:
    if not hasattr(os, "add_dll_directory"):
        return None
    handles: list[Any] = []
    try:
        handles.append(os.add_dll_directory(str(cache_dir)))
        if dll_path.parent != cache_dir:
            handles.append(os.add_dll_directory(str(dll_path.parent)))
    except OSError:
        for handle in reversed(handles):
            handle.close()
        raise
    return tuple(handles)


def release_dll_directory_handles(handles: Any | None) -> None:
    """Release DLL search-directory handles in reverse acquisition order."""
    if handles is None:
        return
    for handle in reversed(handles if isinstance(handles, tuple) else (handles,)):
        try:
            handle.close()
        except Exception:
            logger.exception("Failed to release a PM5020 DLL search-directory handle")


def load_thorlabs_factory(
    wrapper_path: Path | None,
    dll_path: Path | None,
    *,
    expected_wrapper_sha256: str | None = None,
    expected_dll_sha256: str | None = None,
) -> tuple[Callable[[], Any], Any | None]:
    """Load configured vendor files from a hash-validated, application-owned stage."""
    if wrapper_path is None or dll_path is None:
        raise PM5020DependencyError(
            "Physical PM5020 requires explicitly configured pm5020_wrapper_path "
            "and pm5020_dll_path; implicit SDK imports are disabled."
        )
    if not wrapper_path.is_file():
        raise PM5020DependencyError(f"Thorlabs wrapper was not found: {wrapper_path}")
    if not dll_path.is_file():
        raise PM5020DependencyError(f"Thorlabs native DLL was not found: {dll_path}")

    wrapper_hash = normalize_sha256(expected_wrapper_sha256, field_name="pm5020_wrapper_sha256")
    dll_hash = normalize_sha256(
        expected_dll_sha256 if expected_dll_sha256 is not None else VERIFIED_PM5020_DLL_X64_SHA256,
        field_name="pm5020_dll_sha256",
    )
    cache_dir, staged_wrapper = _stage_verified_sdk_files(wrapper_path, dll_path, wrapper_hash, dll_hash)
    module_name = f"_iopanel_tlpmx_{wrapper_hash[:16]}_{dll_hash[:16]}"
    factory = _import_staged_tlpmx_factory(staged_wrapper, wrapper_path, module_name)
    return factory, _add_sdk_dll_directories(cache_dir, dll_path)


def require_verified_pm5020_sdk(
    dll_path: Path | None,
    wrapper_path: Path | None = None,
    *,
    wrapper_sha256: str | None = None,
) -> tuple[str, str]:
    """Require the lab-verified native DLL and pinned Python wrapper before opening any physical PM5020 session.

    Simulated and explicitly injected fake drivers remain vendor-independent.
    """
    if sys.maxsize <= 2**32:
        raise PM5020DependencyError("Verified physical PM5020 connection currently requires 64-bit Python")
    if dll_path is None:
        raise PM5020DependencyError("Physical PM5020 requires an explicitly configured pm5020_dll_path")
    if wrapper_path is None:
        raise PM5020DependencyError("Physical PM5020 requires an explicitly configured pm5020_wrapper_path")
    try:
        actual_dll_sha = file_sha256(dll_path)
    except OSError as exc:
        raise PM5020DependencyError(f"Cannot verify PM5020 native DLL at {dll_path}: {exc}") from exc
    if not hmac.compare_digest(actual_dll_sha, VERIFIED_PM5020_DLL_X64_SHA256):
        condition = (
            "known-broken" if hmac.compare_digest(actual_dll_sha, KNOWN_BROKEN_PM5020_DLL_X64_SHA256) else "unverified"
        )
        raise PM5020DependencyError(
            f"PM5020 {condition} native DLL for physical connection: {dll_path} "
            f"(SHA-256 {actual_dll_sha}); require lab-verified SHA-256 "
            f"{VERIFIED_PM5020_DLL_X64_SHA256}. No physical PM5020 session was opened."
        )
    expected_wrapper_sha = normalize_sha256(wrapper_sha256, field_name="pm5020_wrapper_sha256")
    try:
        actual_wrapper_sha = file_sha256(wrapper_path)
    except OSError as exc:
        raise PM5020DependencyError(f"Cannot verify PM5020 Python wrapper at {wrapper_path}: {exc}") from exc
    if not hmac.compare_digest(actual_wrapper_sha, expected_wrapper_sha):
        raise PM5020DependencyError(
            f"PM5020 unverified Python wrapper for physical connection: {wrapper_path} "
            f"(SHA-256 {actual_wrapper_sha}); require pinned pm5020_wrapper_sha256 "
            f"{expected_wrapper_sha}. No physical PM5020 session was opened."
        )
    return expected_wrapper_sha, VERIFIED_PM5020_DLL_X64_SHA256
