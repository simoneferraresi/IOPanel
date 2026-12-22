"""Crash-safe atomic file publication, streaming SHA-256, bounded reads, and filename validation."""

from __future__ import annotations

import hashlib
import hmac
import os
import tempfile
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, BinaryIO

from logic.io.schemas import FILE_BUFFER_BYTES

_HEX_DIGITS = frozenset("0123456789abcdefABCDEF")

WINDOWS_INVALID_FILENAME_CHARS = frozenset('<>:"|?*')
WINDOWS_RESERVED_DEVICE_NAMES = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)


class StreamingSha256Writer:
    """Buffered binary stream wrapper that computes SHA-256 inline while writing."""

    def __init__(self, stream: BinaryIO) -> None:
        self._stream = stream
        self._hasher = hashlib.sha256()
        self._bytes_written = 0

    @property
    def hexdigest(self) -> str:
        return self._hasher.hexdigest()

    @property
    def bytes_written(self) -> int:
        return self._bytes_written

    def write_bytes(self, data: bytes | bytearray | memoryview) -> int:
        if not data:
            return 0
        self._hasher.update(data)
        written = self._stream.write(data)
        self._bytes_written += len(data)
        return written

    def write_text(self, text: str) -> int:
        if not text:
            return 0
        return self.write_bytes(text.encode("utf-8"))

    def flush_and_fsync(self, *, os_module: Any = os) -> str:
        self._stream.flush()
        os_module.fsync(self._stream.fileno())
        return self._hasher.hexdigest()


def publish_staged_file(
    stage: Path,
    destination: Path,
    *,
    overwrite_confirmed: bool,
    os_module: Any = os,
) -> None:
    """Publish a fully written staged file without clobbering an unconfirmed destination.

    Confirmed replacements use ``os_module.replace``. Unconfirmed publication uses
    no-clobber ``os_module.rename`` on Windows (working on virtual drives without hard
    links) and exclusive ``os_module.link`` on POSIX.
    """
    if overwrite_confirmed:
        os_module.replace(stage, destination)
    elif os_module.name == "nt":
        os_module.rename(stage, destination)
    else:
        os_module.link(stage, destination)


def atomic_write_bytes(
    target: Path,
    data: bytes | bytearray | memoryview,
    *,
    prefix: str | None = None,
    overwrite_confirmed: bool = True,
    os_module: Any = os,
) -> str:
    """Atomically write bytes via a durable sibling temp file and return the SHA-256 hex digest."""
    temp_prefix = f".{target.name}." if prefix is None else prefix
    fd, staged_name = tempfile.mkstemp(prefix=temp_prefix, suffix=".tmp", dir=target.parent)
    stage = Path(staged_name)
    try:
        try:
            stream = os_module.fdopen(fd, "wb", buffering=FILE_BUFFER_BYTES)
        except BaseException:
            close_fd = getattr(os_module, "close", None)
            if close_fd is not None:
                close_fd(fd)
            raise
        with stream:
            writer = StreamingSha256Writer(stream)
            writer.write_bytes(data)
            digest = writer.flush_and_fsync(os_module=os_module)
        publish_staged_file(stage, target, overwrite_confirmed=overwrite_confirmed, os_module=os_module)
        return digest
    finally:
        stage.unlink(missing_ok=True)


@contextmanager
def staged_external_file(
    destination: Path | str,
    *,
    prefix: str = ".iopanel-stage-",
    suffix: str | None = None,
    overwrite_confirmed: bool = True,
    require_non_empty: bool = True,
    os_module: Any = os,
) -> Generator[Path, None, None]:
    """Yield a closed sibling temp path for external writers, then fsync and atomically publish it."""
    dest = Path(destination)
    resolved_suffix = suffix if suffix is not None else (dest.suffix or ".tmp")
    fd, staged_name = tempfile.mkstemp(prefix=prefix, suffix=resolved_suffix, dir=dest.parent)
    stage_path = Path(staged_name)
    try:
        close_fd = getattr(os_module, "close", os.close)
        close_fd(fd)
        yield stage_path
        if not stage_path.is_file():
            raise OSError(f"Staged external writer did not create '{dest.name}'.")
        if require_non_empty and stage_path.stat().st_size == 0:
            raise OSError(f"Staged external writer produced empty output for '{dest.name}'.")
        with stage_path.open("r+b") as handle:
            handle.flush()
            os_module.fsync(handle.fileno())
        publish_staged_file(stage_path, dest, overwrite_confirmed=overwrite_confirmed, os_module=os_module)
    finally:
        stage_path.unlink(missing_ok=True)


def preflight_atomic_directory(
    directory: Path | str,
    *,
    prefix: str = ".iopanel-preflight-",
    payload: bytes = b"IOPanel atomic directory preflight\n",
    os_module: Any = os,
) -> Path:
    """Create ``directory`` if needed and verify durable write, fsync, atomic replace, and cleanup."""
    raw_text = str(directory).strip()
    if not raw_text:
        raise ValueError("An export directory is required")
    target = Path(raw_text)
    target.mkdir(parents=True, exist_ok=True)
    probe_path: Path | None = None
    renamed_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(mode="wb", dir=target, prefix=prefix, delete=False) as probe:
            probe_path = Path(probe.name)
            probe.write(payload)
            probe.flush()
            os_module.fsync(probe.fileno())
        renamed_path = probe_path.with_name(probe_path.name + ".renamed")
        os_module.replace(probe_path, renamed_path)
    finally:
        if probe_path is not None:
            probe_path.unlink(missing_ok=True)
        if renamed_path is not None:
            renamed_path.unlink(missing_ok=True)
    return target


def _validate_max_bytes(max_bytes: int) -> int:
    if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes < 0:
        raise ValueError("max_bytes must be a non-negative integer")
    return max_bytes


def read_bounded_bytes(path: Path, *, max_bytes: int, label: str = "file") -> bytes:
    """Read a file enforcing ``max_bytes`` via both ``stat()`` and a bounded read."""
    limit = _validate_max_bytes(max_bytes)
    size = path.stat().st_size
    if size > limit:
        raise ValueError(f"{label} size {size} bytes exceeds maximum allowed {limit} bytes")
    with path.open("rb") as handle:
        data = handle.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f"{label} size exceeds maximum allowed {limit} bytes")
    return data


def is_valid_sha256_hex(value: object) -> bool:
    """Return True when ``value`` is a strict 64-character hexadecimal SHA-256 digest."""
    return isinstance(value, str) and len(value) == 64 and all(char in _HEX_DIGITS for char in value)


def verify_file_sha256(
    path: Path,
    expected_hex: str,
    *,
    max_bytes: int | None = None,
    label: str = "file",
) -> str:
    """Stream-hash a file with optional size cap and constant-time SHA-256 verification."""
    if not is_valid_sha256_hex(expected_hex):
        raise ValueError(f"Invalid SHA-256 hex digest for {label}")
    limit = _validate_max_bytes(max_bytes) if max_bytes is not None else None
    if limit is not None:
        size = path.stat().st_size
        if size > limit:
            raise ValueError(f"{label} size {size} bytes exceeds maximum allowed {limit} bytes")

    hasher = hashlib.sha256()
    total_bytes = 0
    with path.open("rb", buffering=FILE_BUFFER_BYTES) as handle:
        while True:
            chunk = handle.read(FILE_BUFFER_BYTES)
            if not chunk:
                break
            total_bytes += len(chunk)
            if limit is not None and total_bytes > limit:
                raise ValueError(f"{label} size exceeds maximum allowed {limit} bytes")
            hasher.update(chunk)

    actual_hex = hasher.hexdigest()
    if not hmac.compare_digest(actual_hex, expected_hex.lower()):
        raise ValueError(f"SHA-256 mismatch: {label}; archive may be modified/incomplete")
    return actual_hex


def strip_recognized_suffixes(name: str, recognized_suffixes: frozenset[str]) -> str:
    """Repeatedly strip trailing case-insensitive suffixes from ``name``."""
    result = name
    while True:
        lower = result.lower()
        for suffix in recognized_suffixes:
            if suffix and lower.endswith(suffix):
                result = result[: -len(suffix)]
                break
        else:
            return result


def _validate_filename_candidate(raw_candidate: str) -> str | None:
    candidate = raw_candidate.strip()
    if not candidate:
        return "Enter a base filename."
    if "/" in raw_candidate or "\\" in raw_candidate:
        return "Base filename cannot contain path separators."
    if any(char in WINDOWS_INVALID_FILENAME_CHARS or ord(char) < 32 for char in raw_candidate):
        return 'Base filename cannot contain Windows-forbidden characters (< > : " | ? *) or control characters.'
    if raw_candidate.endswith((".", " ")) or candidate in {".", ".."}:
        return "Base filename cannot end with a dot or space."
    device_stem = candidate.split(".", 1)[0].rstrip(" ").upper()
    if device_stem in WINDOWS_RESERVED_DEVICE_NAMES:
        return f"Base filename '{candidate}' uses a reserved Windows device name."
    return None


def validate_windows_export_filename(
    name: str,
    *,
    recognized_suffixes: frozenset[str] = frozenset(),
) -> str | None:
    """Validate a Windows export base filename, returning an error string or ``None`` if valid."""
    raw_error = _validate_filename_candidate(name)
    if raw_error is not None:
        return raw_error
    if recognized_suffixes:
        stripped = strip_recognized_suffixes(name, recognized_suffixes)
        return _validate_filename_candidate(stripped)
    return None
