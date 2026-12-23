"""Central loading and lookup for the supported application icons."""

from __future__ import annotations

from PySide6.QtCore import QSize
from PySide6.QtGui import QIcon

from logic.application_icon_registry import APPLICATION_ICON_IDS, APPLICATION_ICONS, DEFAULT_APPLICATION_ICON_ID
from ui.assets import ensure_asset_search_paths, icon_uri, ui_icon

APPLICATION_ICON_SIZES = (16, 24, 32, 48, 64, 128, 256)
_ICON_CACHE: dict[str, QIcon] = {}


def application_icon_names() -> tuple[tuple[str, str], ...]:
    """Return supported stable identifiers and their user-facing names."""
    return APPLICATION_ICONS


def application_icon(icon_id: str) -> QIcon:
    """Load and cache a multi-resolution icon, using the legacy icon as fallback."""
    if not isinstance(icon_id, str) or icon_id not in APPLICATION_ICON_IDS:
        icon_id = DEFAULT_APPLICATION_ICON_ID
    cached = _ICON_CACHE.get(icon_id)
    if cached is not None:
        return cached

    ensure_asset_search_paths()
    icon = QIcon()
    for size in APPLICATION_ICON_SIZES:
        icon.addFile(icon_uri(f"app/{icon_id}/{size}.png"), QSize(size, size))
    available = {(size.width(), size.height()) for size in icon.availableSizes()}
    expected = {(size, size) for size in APPLICATION_ICON_SIZES}
    if icon.isNull() or not expected <= available:
        icon = ui_icon("laser.svg")
    _ICON_CACHE[icon_id] = icon
    return icon
