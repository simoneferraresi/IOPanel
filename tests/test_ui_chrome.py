"""Consolidated UI chrome tests: icons, appearance, Fusion style, typography, layout, and discovery dialog."""

from __future__ import annotations

import logging
import threading

import pytest
from PySide6 import QtWidgets
from PySide6.QtCore import QDir, QSettings, QSize, Qt
from PySide6.QtGui import QFont, QFontInfo
from PySide6.QtWidgets import QApplication, QDialog, QScrollArea, QSizePolicy, QWidget

import app
from hardware.pm5020_types import PowerChannel
from logic.application_icon_registry import APPLICATION_ICON_IDS, APPLICATION_ICONS, DEFAULT_APPLICATION_ICON_ID
from logic.config_model import CameraConfig
from tests.qt_helpers import build_test_mainwindow, make_in_memory_config, make_settings
from ui import application_icons as application_icon_ui
from ui import assets, discovery_dialog, typography
from ui.active_page_tabs import ActivePageTabWidget
from ui.app_settings import AppSettings
from ui.appearance_dialog import AppearanceDialog
from ui.application_icons import APPLICATION_ICON_SIZES, application_icon
from ui.camera_widgets import CameraPanel
from ui.discovery_dialog import CameraDiscoveryDialog
from ui.pm5020_panel import PM5020ChannelControls


@pytest.fixture
def preserved_application_font(qapp):
    original_font = QFont(qapp.font())
    try:
        yield qapp
    finally:
        qapp.setFont(original_font)


def test_application_icon_registry_and_resources_render_with_transparent_corners(qapp, monkeypatch, tmp_path):
    assert AppSettings.APPLICATION_ICON_IDS is APPLICATION_ICON_IDS
    assert application_icon_ui.APPLICATION_ICON_IDS is APPLICATION_ICON_IDS
    assert application_icon_ui.APPLICATION_ICONS is APPLICATION_ICONS
    assert application_icon_ui.application_icon_names() is APPLICATION_ICONS
    assert [icon_id for icon_id, _name in APPLICATION_ICONS] == ["optical_burst", "prism_spectrum"]
    assert DEFAULT_APPLICATION_ICON_ID == "optical_burst"

    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)

    for icon_id, _ in APPLICATION_ICONS:
        icon = application_icon(icon_id)
        assert not icon.isNull()
        assert {(s, s) for s in APPLICATION_ICON_SIZES} <= {(sz.width(), sz.height()) for sz in icon.availableSizes()}
        for size in APPLICATION_ICON_SIZES:
            pixmap = icon.pixmap(QSize(size, size))
            assert not pixmap.isNull() and pixmap.toImage().pixelColor(0, 0).alpha() == 0
    assert application_icon("unknown") is application_icon("optical_burst")


def test_appearance_dialog_selection_keyboard_navigation_and_dismissals(qapp, qtbot):
    d = AppearanceDialog("prism_spectrum")
    qtbot.addWidget(d)
    d.show()
    d.activateWindow()
    qapp.processEvents()
    b, ind, rows = d.selection_buttons, d.selection_indicators, d.card_label_rows
    try:
        assert d.windowTitle() == "Appearance" and d.selected_icon_id == "prism_spectrum"
        assert b["prism_spectrum"].isChecked() and not b["optical_burst"].isChecked()
        assert ind["prism_spectrum"].isChecked() and not ind["optical_burst"].isChecked()

        b["optical_burst"].click()
        assert d.selected_icon_id == "optical_burst" and b["optical_burst"].isChecked()
        assert ind["optical_burst"].isChecked()
        optical, prism = b["optical_burst"], b["prism_spectrum"]
        optical.setFocus()
        qapp.processEvents()
        assert rows["optical_burst"].property("keyboardFocus") is True
        qtbot.keyClick(optical, Qt.Key.Key_Tab)
        assert d.focusWidget() is prism
        qtbot.waitUntil(lambda: rows["optical_burst"].property("keyboardFocus") is False)
        assert rows["prism_spectrum"].property("keyboardFocus") is True
        qtbot.keyClick(prism, Qt.Key.Key_Space)
        assert prism.isChecked() and d.selected_icon_id == "prism_spectrum"

        d.apply_button.click()
        assert d.result() == QDialog.DialogCode.Accepted and d.selected_icon_id == "prism_spectrum"

        # Cancel, Escape, and Close dismissals all reject provisional choice.
        for dismissal in ("cancel", "escape", "close"):
            d.setResult(QDialog.DialogCode.Accepted)
            d.show()
            b["optical_burst"].click()
            b["prism_spectrum"].click()
            assert d.selected_icon_id == "prism_spectrum"
            if dismissal == "cancel":
                d.cancel_button.click()
            elif dismissal == "escape":
                qtbot.keyClick(d, Qt.Key.Key_Escape)
            else:
                d.close()
            qapp.processEvents()
            assert d.result() == QDialog.DialogCode.Rejected
    finally:
        d.close()
        qapp.processEvents()


def test_view_menu_dialog_applies_only_after_accept_and_persists(qapp, qtbot, monkeypatch, tmp_path):
    original_icon, path = qapp.windowIcon(), tmp_path / "appearance.ini"
    settings = make_settings(path)
    settings.set_application_icon("optical_burst")
    w = build_test_mainwindow(qtbot, monkeypatch, config=make_in_memory_config(), settings=settings)
    try:
        view_menu = next(a.menu() for a in w.menuBar().actions() if a.text().replace("&", "") == "View")
        assert isinstance(view_menu, QtWidgets.QMenu)
        assert [a.text() for a in view_menu.actions()] == ["Application Icon…", "Log Console", "Cinema Mode"]
        opt_key = application_icon("optical_burst").cacheKey()
        assert w.windowIcon().cacheKey() == opt_key and qapp.windowIcon().cacheKey() == opt_key
        opened = []

        def run_exec(accept: bool):
            def _exec(dialog):
                opened.append(dialog)
                assert dialog.selected_icon_id == "optical_burst"
                dialog.selection_buttons["prism_spectrum"].click()
                dialog.apply_button.click() if accept else dialog.reject()
                return dialog.result()

            return _exec

        monkeypatch.setattr(AppearanceDialog, "exec", run_exec(False))
        w.application_icon_action.trigger()
        assert len(opened) == 1 and settings.application_icon() == "optical_burst"
        assert w.application_icon_id == "optical_burst"
        monkeypatch.setattr(AppearanceDialog, "exec", run_exec(True))
        w.application_icon_action.trigger()
        prism_key = application_icon("prism_spectrum").cacheKey()
        assert settings.application_icon() == "prism_spectrum" and w.application_icon_id == "prism_spectrum"
        assert w.windowIcon().cacheKey() == prism_key and qapp.windowIcon().cacheKey() == prism_key
        settings.sync()
        assert AppSettings(QSettings(str(path), QSettings.Format.IniFormat)).application_icon() == "prism_spectrum"

        # Help -> Third-Party Notices dialog embeds OFL 1.1, LGPL-3.0, THIRD_PARTY_NOTICES.md, and MIT LICENSE.
        help_menu = next(a.menu() for a in w.menuBar().actions() if a.text().replace("&", "") == "Help")
        assert isinstance(help_menu, QtWidgets.QMenu)
        help_labels = [a.text() for a in help_menu.actions() if not a.isSeparator()]
        assert help_labels == ["&Third-Party Notices…", "&About"]

        # Triggering the action opens/closes cleanly, embeds all 4 notice tabs, and is suppressed during shutdown.
        notice_execs: list[str] = []
        notice_texts: dict[str, str] = {}

        def _inspect_notices_dialog(dlg: QDialog) -> int:
            notice_execs.append(dlg.objectName())
            tabs = dlg.findChild(QtWidgets.QTabWidget, "ThirdPartyNoticesTabs")
            assert isinstance(tabs, QtWidgets.QTabWidget) and tabs.count() == 4
            notice_texts.update(
                {
                    tabs.tabText(i): tabs.widget(i).toPlainText()  # type: ignore[union-attr]
                    for i in range(tabs.count())
                }
            )
            return 0

        monkeypatch.setattr(QDialog, "exec", _inspect_notices_dialog)
        w.third_party_notices_action.trigger()
        assert notice_execs == ["ThirdPartyNoticesDialog"]
        assert (
            "PySide6" in notice_texts["Notices"]
            and "LGPL-3.0" in notice_texts["Notices"]
            and "OpenCV" not in notice_texts["Notices"]
        )
        assert "SIL OPEN FONT LICENSE Version 1.1" in notice_texts["Geist Font (OFL 1.1)"]
        assert "GNU LESSER GENERAL PUBLIC LICENSE" in notice_texts["Qt / PySide6 (LGPL-3.0)"]
        assert "MIT License" in notice_texts["IOPanel (MIT)"] and "[2025]" not in notice_texts["IOPanel (MIT)"]
        w.shutdown_coordinator.shutdown_requested = True
        w.third_party_notices_action.trigger()
        assert notice_execs == ["ThirdPartyNoticesDialog"]
        w.shutdown_coordinator.shutdown_requested = False
    finally:
        w.close()
        qapp.setWindowIcon(original_icon)


def test_application_configuration_selects_fusion_without_stylesheet(qapp, monkeypatch):
    stylesheet_calls, font_calls = [], []
    monkeypatch.setattr(qapp, "setStyleSheet", lambda *args, **kwargs: stylesheet_calls.append((args, kwargs)))
    monkeypatch.setattr(app, "install_application_fonts", font_calls.append)
    QDir.setSearchPaths(assets.ICONS_SEARCH_PREFIX, [])
    QDir.setSearchPaths(assets.FONTS_SEARCH_PREFIX, [])
    try:
        app.configure_qt_application(qapp, "IOPanel test")
        assert qapp.style().objectName().lower() == "fusion" and not stylesheet_calls and font_calls == [qapp]
        expected_root = assets.resource_root()
        assert QDir.searchPaths(assets.ICONS_SEARCH_PREFIX) == [str(expected_root / "icons")]
        assert QDir.searchPaths(assets.FONTS_SEARCH_PREFIX) == [str(expected_root / "fonts")]
    finally:
        assets.register_asset_search_paths()


def test_camera_panel_title_distinguishes_physical_and_simulated_modes(qtbot):
    phys = CameraPanel(None, "Top Camera", CameraConfig(identifier="physical-1", name="Top Camera", backend="vimba"))
    qtbot.addWidget(phys)
    vc_lay, oa_lay = phys.video_container.layout(), phys.overlay_actions.layout()
    assert phys.title_label is None and phys.main_layout.indexOf(phys.video_container) == 1
    assert vc_lay.indexOf(phys.video_label) == 0 and vc_lay.indexOf(phys.overlay_actions) == 1
    assert oa_lay.indexOf(phys.screenshot_btn) == 0 and oa_lay.indexOf(phys.settings_button) == 1

    sim_cfg = CameraConfig(identifier="sim-1", name="Top Camera", backend="simulation")
    sim = CameraPanel(None, "Top Camera [SIMULATED]", sim_cfg)
    qtbot.addWidget(sim)
    assert sim.title_label is not None and "[SIMULATED]" in sim.title_label.text()


def test_bundled_fonts_baseline_group_box_and_load_failure(preserved_application_font, qtbot, monkeypatch, caplog):
    qapp = preserved_application_font
    for incoming_points, incoming_pixels, expected_size in (
        (9.0, None, 10.0),
        (10.0, None, 10.0),
        (11.0, None, 11.0),
        (None, 14, 10.0),
    ):
        font = QFont("Sans Serif")
        font.setPixelSize(incoming_pixels) if incoming_pixels is not None else font.setPointSizeF(incoming_points)
        qapp.setFont(font)
        sans, mono = typography.install_application_fonts(qapp)
        assert (sans, mono) == ("Geist", "Geist Mono")
        assert typography.loaded_font_families() == ("Geist", "Geist Mono")
        assert qapp.font().family() == sans and qapp.font().pointSizeF() == expected_size

    # Group box title styling must not bold or resize children.
    group = QtWidgets.QGroupBox("Section")
    qtbot.addWidget(group)
    children = [
        QtWidgets.QLabel("Normal child", group),
        QtWidgets.QLineEdit(group),
        QtWidgets.QCheckBox("Normal option", group),
        QtWidgets.QPushButton("Normal action", group),
    ]
    layout = QtWidgets.QVBoxLayout(group)
    for child in children:
        layout.addWidget(child)
    typography.style_group_box_title(group)
    group.ensurePolished()
    for child in children:
        child.ensurePolished()
    qapp.processEvents()
    assert QFontInfo(group.font()).bold()
    for child in children:
        info = QFontInfo(child.font())
        assert not info.bold() and info.family() == qapp.font().family()
        assert child.font().pointSizeF() == qapp.font().pointSizeF()

    # Font load failure keeps existing application font and logs a warning.
    fallback = QFont("Sans Serif", 13)
    qapp.setFont(fallback)
    monkeypatch.setattr(typography, "_FONT_FAMILIES", {"sans": None, "mono": None})
    monkeypatch.setattr(typography, "_load_application_font", lambda _path: None)
    with caplog.at_level(logging.WARNING, logger="LabApp.Typography"):
        families = typography.install_application_fonts(qapp)
    assert families == (None, None)
    assert typography.loaded_font_families() == (None, None)
    assert qapp.font().family() == fallback.family() and qapp.font().pointSize() == fallback.pointSize()
    assert "keeping Qt's existing application font" in caplog.text


def _page(control_height: int) -> tuple[QWidget, QWidget]:
    page, controls, plot = QWidget(), QWidget(), QWidget()
    controls.setMinimumSize(180, control_height)
    plot.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Ignored)
    layout = QtWidgets.QHBoxLayout(page)
    layout.addWidget(controls)
    layout.addWidget(plot, stretch=1)
    return page, controls


def test_tabs_splitter_and_pm5020_plot_surface_shrink_without_scroll_areas(qtbot):
    host = QWidget()
    qtbot.addWidget(host)
    splitter = QtWidgets.QSplitter(Qt.Orientation.Vertical)
    splitter.setChildrenCollapsible(False)
    camera = QWidget()
    camera.setMinimumHeight(80)
    tabs = ActivePageTabWidget()
    small, controls = _page(180)
    tabs.addTab(small, "Power Monitor")
    tabs.addTab(_page(600)[0], "Auto Alignment")
    splitter.addWidget(camera)
    splitter.addWidget(tabs)
    QtWidgets.QVBoxLayout(host).addWidget(splitter)
    small_h = tabs.minimumSizeHint().height()
    tabs.setCurrentIndex(1)
    assert tabs.minimumSizeHint().height() >= small_h + 350
    tabs.setCurrentIndex(0)
    assert tabs.minimumSizeHint().height() == small_h
    host.resize(900, 800)
    host.show()
    for idx in (None, 1, 0):
        if idx is not None:
            tabs.setCurrentIndex(idx)
        QApplication.processEvents()
    splitter.setSizes([650, 150])
    QApplication.processEvents()
    assert splitter.sizes()[1] < 400 and controls.height() >= controls.minimumHeight()
    assert not host.findChildren(QScrollArea)

    # HistogramWidget & PowerMonitorTraceWidget vertical-shrinking checks live in test_plot_histogram_widget.py.
    channel = PM5020ChannelControls(PowerChannel.CH1, default_wavelength_nm=1550.0, default_unit="mW")
    qtbot.addWidget(channel)
    assert not channel.findChildren(QScrollArea)
    assert channel.plot.sizePolicy().verticalPolicy() == QSizePolicy.Policy.Ignored
    assert channel.plot.minimumHeight() == 0


def test_camera_discovery_dialog_unavailable_vimba_and_off_gui_listing(qtbot, monkeypatch):
    monkeypatch.setattr(discovery_dialog, "VIMBA_AVAILABLE", False)
    unavailable = CameraDiscoveryDialog()
    qtbot.addWidget(unavailable)
    assert not unavailable.refresh_button.icon().isNull()
    assert unavailable.refresh_button.toolTip() == "Refresh the detected camera list"
    assert unavailable.refresh_button.accessibleName() == "Refresh camera discovery list"
    unavailable.close()

    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    monkeypatch.setattr(discovery_dialog, "VIMBA_AVAILABLE", True)
    monkeypatch.setattr(
        discovery_dialog.VimbaCam, "list_cameras", lambda **_kw: (entered.set(), release.wait(1), finished.set(), [])[3]
    )
    dialog = CameraDiscoveryDialog()
    qtbot.addWidget(dialog)
    try:
        assert entered.wait(1.0)
        qtbot.waitUntil(lambda: dialog.refresh_button.isEnabled() is False, timeout=1000)
        dialog.close()
    finally:
        release.set()
    assert finished.wait(1.0)
