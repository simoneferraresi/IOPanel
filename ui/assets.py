"""Resolve and register packaged runtime icon and font search paths."""

from __future__ import annotations

import sys
from pathlib import Path

from PySide6.QtCore import QDir
from PySide6.QtGui import QIcon

ICONS_SEARCH_PREFIX = "icons"
FONTS_SEARCH_PREFIX = "fonts"

_SOURCE_RESOURCE_ROOT = Path(__file__).resolve().parents[1] / "resources"


def resolve_resource_root(
    *,
    meipass: str | Path | None = None,
    frozen: bool = False,
    executable: str | Path | None = None,
    source_root: Path | None = None,
) -> Path:
    """Resolve the runtime ``resources/`` root for source and frozen layouts."""
    if meipass:
        return Path(meipass).resolve() / "resources"
    if frozen and executable:
        return Path(executable).resolve().parent / "_internal" / "resources"
    return source_root if source_root is not None else _SOURCE_RESOURCE_ROOT


def resource_root() -> Path:
    """Return the active runtime ``resources/`` directory for this process."""
    return resolve_resource_root(
        meipass=getattr(sys, "_MEIPASS", None),
        frozen=bool(getattr(sys, "frozen", False)),
        executable=sys.executable,
    )


def register_asset_search_paths(root: Path | None = None) -> tuple[Path, Path]:
    """Idempotently register Qt ``icons:`` and ``fonts:`` search paths."""
    base = root.resolve() if root is not None else resource_root()
    icons_dir = base / "icons"
    fonts_dir = base / "fonts"
    for prefix, directory in ((ICONS_SEARCH_PREFIX, icons_dir), (FONTS_SEARCH_PREFIX, fonts_dir)):
        target = str(directory)
        if QDir.searchPaths(prefix) != [target]:
            QDir.setSearchPaths(prefix, [target])
    return icons_dir, fonts_dir


def ensure_asset_search_paths() -> None:
    """Register default Qt ``icons:`` and ``fonts:`` search paths only if missing."""
    if not QDir.searchPaths(ICONS_SEARCH_PREFIX) or not QDir.searchPaths(FONTS_SEARCH_PREFIX):
        register_asset_search_paths()


def _asset_uri(prefix: str, name: str) -> str:
    cleaned = name.strip()
    if cleaned.startswith(":/"):
        raise ValueError(f"Legacy Qt resource URI is unsupported: {name!r}")
    expected_prefix = f"{prefix}:"
    if cleaned.startswith(expected_prefix):
        cleaned = cleaned.removeprefix(expected_prefix)
    relative = cleaned.lstrip("/")
    if not relative:
        raise ValueError(f"Asset name for '{prefix}:' must not be empty.")
    return f"{prefix}:{relative}"


def icon_uri(name: str) -> str:
    """Build a validated Qt ``icons:<relative>`` URI."""
    return _asset_uri(ICONS_SEARCH_PREFIX, name)


def font_uri(name: str) -> str:
    """Build a validated Qt ``fonts:<relative>`` URI."""
    return _asset_uri(FONTS_SEARCH_PREFIX, name)


def ui_icon(name: str) -> QIcon:
    """Load a UI icon through the registered Qt ``icons:`` search path."""
    ensure_asset_search_paths()
    return QIcon(icon_uri(name))


register_asset_search_paths()
