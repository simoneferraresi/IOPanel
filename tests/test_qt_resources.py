"""Checks for packaged Option B runtime icon and font assets."""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest
from PySide6.QtCore import QDir, QFile, QIODevice, QSize
from PySide6.QtGui import QIcon

from ui import assets

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
RESOURCES_ROOT = REPOSITORY_ROOT / "resources"
ICONS_DIR = RESOURCES_ROOT / "icons"
FONTS_DIR = RESOURCES_ROOT / "fonts"

EXPECTED_SVG_ICONS = frozenset(
    {
        "camera-white.svg",
        "camera.svg",
        "check.svg",
        "connect.svg",
        "copy.svg",
        "disconnect.svg",
        "eraser.svg",
        "exit.svg",
        "filter-lowpass.svg",
        "folder-open.svg",
        "laser.svg",
        "pause.svg",
        "play.svg",
        "record.svg",
        "refresh.svg",
        "save.svg",
        "settings.svg",
        "snowflake.svg",
        "spinner.svg",
        "stop-circle.svg",
        "stop.svg",
    }
)
EXPECTED_APP_PNGS = frozenset(
    f"app/{icon_id}/{size}.png"
    for icon_id in ("optical_burst", "prism_spectrum")
    for size in (16, 24, 32, 48, 64, 128, 256)
)
EXPECTED_FONTS = frozenset({"Geist-Variable.ttf", "GeistMono-Variable.ttf"})

_SVG_REF_RE = re.compile(r"^(?:icons:)?([a-z0-9-]+\.svg)$")
_LEGACY_ICON_PREFIX = ":" + "/icons/"
_LEGACY_FONT_PREFIX = ":" + "/fonts/"


def test_runtime_asset_tree_and_ofl_license_layout() -> None:
    on_disk_svgs = {path.name for path in ICONS_DIR.glob("*.svg") if path.is_file()}
    on_disk_pngs = {
        f"app/{path.relative_to(ICONS_DIR / 'app').as_posix()}"
        for path in (ICONS_DIR / "app").rglob("*.png")
        if path.is_file()
    }
    on_disk_fonts = {path.name for path in FONTS_DIR.glob("*.ttf") if path.is_file()}

    assert on_disk_svgs == EXPECTED_SVG_ICONS
    assert len(on_disk_svgs) == 21
    assert on_disk_pngs == EXPECTED_APP_PNGS
    assert len(on_disk_pngs) == 14
    assert on_disk_fonts == EXPECTED_FONTS

    for retired_rel in (
        "resources/resources_rc.py",
        "resources/resources.qrc",
        "resources/icons/chevron-down.svg",
        "resources/icons/radio-checked.svg",
        "resources/fonts/OFL.txt",
    ):
        assert not (REPOSITORY_ROOT / retired_rel).exists(), retired_rel

    ofl_path = REPOSITORY_ROOT / "packaging" / "licenses" / "OFL.txt"
    assert ofl_path.is_file()
    assert "SIL OPEN FONT LICENSE Version 1.1" in ofl_path.read_text(encoding="utf-8")


def test_asset_search_paths_open_and_render_all_runtime_assets(qapp, monkeypatch, tmp_path: Path) -> None:
    icons_dir, fonts_dir = assets.register_asset_search_paths()
    assert icons_dir == ICONS_DIR.resolve()
    assert fonts_dir == FONTS_DIR.resolve()

    # Repeated registration stays strictly idempotent (single search-path entry per prefix).
    for _ in range(3):
        assets.register_asset_search_paths()
    assert QDir.searchPaths(assets.ICONS_SEARCH_PREFIX) == [str(ICONS_DIR.resolve())]
    assert QDir.searchPaths(assets.FONTS_SEARCH_PREFIX) == [str(FONTS_DIR.resolve())]

    # Asset resolution must remain completely independent of process CWD.
    elsewhere = tmp_path / "other-cwd"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)

    for svg_name in sorted(EXPECTED_SVG_ICONS):
        uri = assets.icon_uri(svg_name)
        assert uri == f"icons:{svg_name}"
        resource_file = QFile(uri)
        assert resource_file.open(QIODevice.OpenModeFlag.ReadOnly), uri
        try:
            assert not resource_file.readAll().isEmpty(), uri
        finally:
            resource_file.close()

        icon = assets.ui_icon(svg_name)
        assert not icon.isNull(), svg_name
        assert not icon.pixmap(QSize(24, 24)).isNull(), svg_name

    for png_rel in sorted(EXPECTED_APP_PNGS):
        uri = assets.icon_uri(png_rel)
        resource_file = QFile(uri)
        assert resource_file.open(QIODevice.OpenModeFlag.ReadOnly), uri
        try:
            assert not resource_file.readAll().isEmpty(), uri
        finally:
            resource_file.close()

        icon = QIcon(uri)
        assert not icon.isNull(), png_rel
        assert not icon.pixmap(QSize(16, 16)).isNull(), png_rel

    for font_name in sorted(EXPECTED_FONTS):
        uri = assets.font_uri(font_name)
        assert uri == f"fonts:{font_name}"
        resource_file = QFile(uri)
        assert resource_file.open(QIODevice.OpenModeFlag.ReadOnly), uri
        try:
            assert not resource_file.readAll().isEmpty(), uri
        finally:
            resource_file.close()

    assert assets.ui_icon("definitely_missing_asset.svg").isNull()


def test_resource_root_resolution_uri_validation_and_custom_root_registration(qapp, tmp_path: Path) -> None:
    # 1. Source, frozen _MEIPASS, and frozen executable fallback branches.
    custom_source = tmp_path / "source-resources"
    assert assets.resolve_resource_root(source_root=custom_source) == custom_source
    assert assets.resolve_resource_root() == RESOURCES_ROOT.resolve()

    fake_meipass = tmp_path / "bundle-meipass"
    assert assets.resolve_resource_root(meipass=fake_meipass, frozen=True) == fake_meipass.resolve() / "resources"

    fake_exe = tmp_path / "dist" / "IOPanel" / "IOPanel.exe"
    assert (
        assets.resolve_resource_root(frozen=True, executable=fake_exe)
        == fake_exe.resolve().parent / "_internal" / "resources"
    )

    # 2. URI helper normalization and legacy qrc rejection.
    assert assets.icon_uri("play.svg") == "icons:play.svg"
    assert assets.icon_uri("icons:play.svg") == "icons:play.svg"
    assert assets.icon_uri("/play.svg") == "icons:play.svg"
    assert assets.font_uri("Geist-Variable.ttf") == "fonts:Geist-Variable.ttf"
    assert assets.font_uri("fonts:/Geist-Variable.ttf") == "fonts:Geist-Variable.ttf"

    for invalid_icon in (f"{_LEGACY_ICON_PREFIX}play.svg", "", "   ", "icons:", "/"):
        with pytest.raises(ValueError):
            assets.icon_uri(invalid_icon)
    for invalid_font in (f"{_LEGACY_FONT_PREFIX}Geist-Variable.ttf", "", "   ", "fonts:", "/"):
        with pytest.raises(ValueError):
            assets.font_uri(invalid_font)

    # 3. Custom resource root swaps cleanly without leaking search paths.
    tmp_assets = tmp_path / "custom-resources"
    (tmp_assets / "icons").mkdir(parents=True)
    (tmp_assets / "fonts").mkdir(parents=True)
    (tmp_assets / "icons" / "probe.svg").write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 16 16"><rect width="16" height="16"/></svg>',
        encoding="utf-8",
    )
    (tmp_assets / "fonts" / "probe.ttf").write_bytes(b"FONT")

    try:
        reg_icons, reg_fonts = assets.register_asset_search_paths(root=tmp_assets)
        assert reg_icons == (tmp_assets / "icons").resolve()
        assert reg_fonts == (tmp_assets / "fonts").resolve()
        assert QDir.searchPaths(assets.ICONS_SEARCH_PREFIX) == [str(reg_icons)]
        assert QDir.searchPaths(assets.FONTS_SEARCH_PREFIX) == [str(reg_fonts)]

        probe_icon_file = QFile(assets.icon_uri("probe.svg"))
        assert probe_icon_file.open(QIODevice.OpenModeFlag.ReadOnly)
        probe_icon_file.close()
        assert not QIcon(assets.icon_uri("probe.svg")).pixmap(QSize(16, 16)).isNull()

        probe_font_file = QFile(assets.font_uri("probe.ttf"))
        assert probe_font_file.open(QIODevice.OpenModeFlag.ReadOnly)
        assert bytes(probe_font_file.readAll().data()) == b"FONT"
        probe_font_file.close()
    finally:
        assets.register_asset_search_paths()

    assert QDir.searchPaths(assets.ICONS_SEARCH_PREFIX) == [str(ICONS_DIR.resolve())]
    assert QDir.searchPaths(assets.FONTS_SEARCH_PREFIX) == [str(FONTS_DIR.resolve())]


def test_ui_icon_and_ensure_preserve_custom_registered_asset_root(qapp, tmp_path: Path) -> None:
    tmp_assets = tmp_path / "override-resources"
    (tmp_assets / "icons").mkdir(parents=True)
    (tmp_assets / "fonts").mkdir(parents=True)
    (tmp_assets / "icons" / "probe.svg").write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 16 16"><circle cx="8" cy="8" r="6"/></svg>',
        encoding="utf-8",
    )

    try:
        reg_icons, reg_fonts = assets.register_asset_search_paths(root=tmp_assets)
        icon = assets.ui_icon("probe.svg")
        assert not icon.isNull()
        assert not icon.pixmap(QSize(16, 16)).isNull()
        assert QDir.searchPaths(assets.ICONS_SEARCH_PREFIX) == [str(reg_icons)]
        assert QDir.searchPaths(assets.FONTS_SEARCH_PREFIX) == [str(reg_fonts)]

        assets.ensure_asset_search_paths()
        assert QDir.searchPaths(assets.ICONS_SEARCH_PREFIX) == [str(reg_icons)]
        assert QDir.searchPaths(assets.FONTS_SEARCH_PREFIX) == [str(reg_fonts)]

        QDir.setSearchPaths(assets.ICONS_SEARCH_PREFIX, [])
        assets.ensure_asset_search_paths()
        assert QDir.searchPaths(assets.ICONS_SEARCH_PREFIX) == [str(ICONS_DIR.resolve())]
        assert QDir.searchPaths(assets.FONTS_SEARCH_PREFIX) == [str(FONTS_DIR.resolve())]
    finally:
        assets.register_asset_search_paths()

    assert QDir.searchPaths(assets.ICONS_SEARCH_PREFIX) == [str(ICONS_DIR.resolve())]
    assert QDir.searchPaths(assets.FONTS_SEARCH_PREFIX) == [str(FONTS_DIR.resolve())]


def test_zero_legacy_qrc_uris_and_production_svg_bijection() -> None:
    legacy_hits: list[str] = []
    prod_svg_refs: set[str] = set()

    py_files: list[tuple[str, Path]] = [("root", path) for path in sorted(REPOSITORY_ROOT.glob("*.py"))]
    for directory_name in ("hardware", "logic", "ui", "tools", "tests"):
        base_dir = REPOSITORY_ROOT / directory_name
        if base_dir.is_dir():
            py_files.extend((directory_name, path) for path in sorted(base_dir.rglob("*.py")))

    for scope, py_file in py_files:
        if "__pycache__" in py_file.parts or not py_file.is_file():
            continue
        source = py_file.read_text(encoding="utf-8-sig")
        rel = py_file.relative_to(REPOSITORY_ROOT).as_posix()
        for line_no, line in enumerate(source.splitlines(), start=1):
            if _LEGACY_ICON_PREFIX in line or _LEGACY_FONT_PREFIX in line:
                legacy_hits.append(f"{rel}:{line_no}")
        if scope == "ui":
            tree = ast.parse(source, filename=rel)
            for node in ast.walk(tree):
                if isinstance(node, ast.Constant) and isinstance(node.value, str):
                    match = _SVG_REF_RE.fullmatch(node.value)
                    if match:
                        prod_svg_refs.add(match.group(1))

    assert not legacy_hits, f"Legacy Qt resource URIs still present: {legacy_hits}"
    on_disk_svgs = {path.name for path in ICONS_DIR.glob("*.svg") if path.is_file()}
    assert prod_svg_refs == on_disk_svgs == EXPECTED_SVG_ICONS
