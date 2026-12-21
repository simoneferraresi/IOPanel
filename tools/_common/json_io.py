"""Shared UTF-8 JSON and JSONL I/O helpers for repository CLI tools."""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any


def write_json(
    path: Path,
    data: Any,
    *,
    indent: int = 2,
    sort_keys: bool = False,
    ensure_ascii: bool = True,
    allow_nan: bool = True,
    default: Callable[[Any], Any] | None = None,
    exclusive: bool = False,
) -> None:
    """Create parent directories and serialize ``data`` as UTF-8 JSON with a trailing newline."""
    path.parent.mkdir(parents=True, exist_ok=True)
    encoded = (
        json.dumps(
            data,
            indent=indent,
            sort_keys=sort_keys,
            ensure_ascii=ensure_ascii,
            allow_nan=allow_nan,
            default=default,
        )
        + "\n"
    )
    if exclusive:
        with path.open("x", encoding="utf-8") as handle:
            handle.write(encoded)
        return
    path.write_text(encoded, encoding="utf-8")


def append_jsonl(
    path: Path,
    row: Mapping[str, Any],
    *,
    fsync: bool = False,
    sort_keys: bool = True,
    default: Callable[[Any], Any] | None = str,
) -> None:
    """Append a single UTF-8 JSON line to ``path``, optionally flushing to disk."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(row, sort_keys=sort_keys, default=default) + "\n")
        stream.flush()
        if fsync:
            os.fsync(stream.fileno())


def read_json(path: Path) -> Any:
    """Load UTF-8 JSON content from ``path``."""
    return json.loads(path.read_text(encoding="utf-8"))
