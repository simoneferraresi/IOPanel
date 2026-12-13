"""Checks for the source and compiled Qt resource bundle."""

from __future__ import annotations

import importlib
import xml.etree.ElementTree as ET
from pathlib import Path

from PySide6.QtCore import QFile, QIODevice

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
RESOURCE_COLLECTION = REPOSITORY_ROOT / "resources" / "resources.qrc"
REQUIRED_RESOURCE_ENTRIES = {
    ("/icons", "check.svg", "icons/check.svg"),
    ("/icons", "chevron-down.svg", "icons/chevron-down.svg"),
    ("/icons", "connect.svg", "icons/connect.svg"),
    ("/icons", "refresh.svg", "icons/refresh.svg"),
    ("/icons", "record.svg", "icons/record.svg"),
    ("/icons", "eraser.svg", "icons/eraser.svg"),
    ("/icons", "camera.svg", "icons/camera.svg"),
    ("/icons", "camera-white.svg", "icons/camera-white.svg"),
    ("/icons", "disconnect.svg", "icons/disconnect.svg"),
    ("/icons", "exit.svg", "icons/exit.svg"),
    ("/icons", "laser.svg", "icons/laser.svg"),
    ("/icons", "play.svg", "icons/play.svg"),
    ("/icons", "radio-checked.svg", "icons/radio-checked.svg"),
    ("/icons", "spinner.svg", "icons/spinner.svg"),
    ("/icons", "save.svg", "icons/save.svg"),
    ("/icons", "snowflake.svg", "icons/snowflake.svg"),
    ("/icons", "stop-circle.svg", "icons/stop-circle.svg"),
    ("/icons", "stop.svg", "icons/stop.svg"),
    *(
        ("/icons/app", f"{name}/{size}.png", f"icons/app/{name}/{size}.png")
        for name in ("optical_burst", "prism_spectrum")
        for size in (16, 24, 32, 48, 64, 128, 256)
    ),
    ("/fonts", "Geist-Variable.ttf", "fonts/Geist-Variable.ttf"),
    ("/fonts", "GeistMono-Variable.ttf", "fonts/GeistMono-Variable.ttf"),
    ("/fonts", "OFL.txt", "fonts/OFL.txt"),
}


def test_resource_collection_sources_exist() -> None:
    root = ET.parse(RESOURCE_COLLECTION).getroot()
    declared_entries = [
        (qresource.get("prefix"), entry.get("alias"), entry.text or "")
        for qresource in root.findall("./qresource")
        for entry in qresource.findall("./file")
    ]
    resource_entries = set(declared_entries)
    source_paths = [RESOURCE_COLLECTION.parent / source for _prefix, _alias, source in declared_entries]

    assert REQUIRED_RESOURCE_ENTRIES <= resource_entries
    assert len(set(source_paths)) == len(source_paths)
    assert all(path.is_file() for path in source_paths)


def test_compiled_resource_aliases_are_registered(qapp) -> None:
    importlib.import_module("resources.resources_rc")

    for alias in (
        ":/icons/laser.svg",
        ":/icons/play.svg",
        ":/icons/camera.svg",
        ":/icons/camera-white.svg",
        ":/icons/record.svg",
        ":/icons/app/optical_burst/16.png",
        ":/icons/app/optical_burst/256.png",
        ":/icons/app/prism_spectrum/16.png",
        ":/icons/app/prism_spectrum/256.png",
        ":/fonts/Geist-Variable.ttf",
        ":/fonts/GeistMono-Variable.ttf",
        ":/fonts/OFL.txt",
    ):
        resource_file = QFile(alias)
        assert resource_file.open(QIODevice.OpenModeFlag.ReadOnly), alias
        try:
            assert not resource_file.readAll().isEmpty(), alias
        finally:
            resource_file.close()
