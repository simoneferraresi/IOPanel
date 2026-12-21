"""Lazy, driver-free runtime loaders for optional vendor and dev SDK modules."""

from __future__ import annotations

import argparse
import importlib
from importlib.metadata import PackageNotFoundError, version
from typing import Any


def import_optional_module(module_name: str) -> Any:
    """Import an optional dependency dynamically, typed as ``Any`` across all environments."""
    return importlib.import_module(module_name)


def import_vmbpy() -> Any:
    """Import optional ``vmbpy`` lazily without static SDK/feature-union type errors."""
    return import_optional_module("vmbpy")


def vmbpy_version() -> str | None:
    """Return installed ``vmbpy`` distribution version, or ``None`` if absent."""
    try:
        return version("vmbpy")
    except PackageNotFoundError:
        return None


def parse_camera_spec(value: str) -> tuple[str, str]:
    """Parse ``CAMERA_ID`` or ``CAMERA_ID=LABEL`` into ``(camera_id, label)``."""
    camera_id, sep, label = value.partition("=")
    camera_id = camera_id.strip()
    label = label.strip()
    if not camera_id or (sep and not label):
        raise argparse.ArgumentTypeError("camera must be CAMERA_ID or CAMERA_ID=LABEL")
    return camera_id, label if sep else camera_id


def display_feature_value(value: Any) -> Any:
    """Extract semantic enum name when present, otherwise return raw value."""
    return getattr(value, "name", value)


def display_feature_text(value: Any) -> str:
    """Render a camera feature or status value as a human-readable string."""
    return str(getattr(value, "name", str(value)))
