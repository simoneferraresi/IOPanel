"""MainWindow, CameraPanel, and LogConsole preference persistence tests."""

from __future__ import annotations

from types import SimpleNamespace

from PySide6.QtCore import QByteArray, Qt
from PySide6.QtWidgets import QApplication, QDockWidget, QMainWindow

from hardware.ct400_types import Detector
from logic.config_model import CameraConfig
from tests.qt_helpers import build_test_mainwindow, make_settings
from ui.camera_widgets import CameraPanel
from ui.shell.camera_controller import create_camera_panel
from ui.shell.chrome_controller import (
    keep_dock_on_available_screen,
    place_dock_on_primary_screen,
    restore_dock_preferences,
    restore_window_preferences,
    save_window_preferences,
)


def _make_tabs():
    t = SimpleNamespace(index=0, count=lambda: 3)
    t.currentIndex, t.setCurrentIndex = (lambda: t.index), (lambda i: setattr(t, "index", i))
    return t


def _make_checkbox(initial=None):
    cb = SimpleNamespace() if initial is None else SimpleNamespace(checked=initial)
    cb.setChecked = lambda v: setattr(cb, "checked", v)
    return cb


def _make_dock(*, floating: bool = False, visible: bool = False, on_geometry=None):
    d = SimpleNamespace(floating=floating, visible=visible)
    d.setFloating, d.isFloating = (lambda v: setattr(d, "floating", v)), (lambda: d.floating)
    d.setVisible, d.isVisible = (lambda v: setattr(d, "visible", v)), (lambda: d.visible)
    d.restoreGeometry = lambda g: (on_geometry(g), True)[1] if on_geometry else True
    return d


def _make_console():
    c = SimpleNamespace()
    c.level_filter = SimpleNamespace(setCurrentText=lambda v: setattr(c, "level", v))
    return c


def _make_action():
    a = SimpleNamespace()
    a.setChecked = lambda v: setattr(a, "checked", v)
    return a


def test_mainwindow_restores_and_saves_preferences_without_hardware_operations(tmp_path):
    settings = make_settings(tmp_path / "window.ini")
    settings.set_geometry(QByteArray(b"saved-geometry"))
    settings.set_splitter_sizes([600, 400])
    settings.set_active_tab(2)
    settings.set_scan_detectors([1, 3, 4])
    settings.set_camera_controls_visible("CAM-A", True)
    settings.set_camera_controls_visible("CAM-B", False)
    camera_directory = tmp_path / "camera-a"
    camera_directory.mkdir()
    settings.set_camera_screenshot_directory("CAM-A", camera_directory)

    scan_detectors = (Detector.DE_1, Detector.DE_2, Detector.DE_3, Detector.DE_4)
    checkboxes = {detector: _make_checkbox() for detector in scan_detectors}
    pm5020_save_calls, tabs = [], _make_tabs()
    splitter = SimpleNamespace(
        restored_sizes=None,
        count=lambda: 2,
        setSizes=lambda sizes: setattr(splitter, "restored_sizes", sizes),
        sizes=lambda: splitter.restored_sizes,
    )
    pm5020_panel = SimpleNamespace(save_preferences=lambda target: pm5020_save_calls.append(target))
    control_panel = SimpleNamespace(
        scan_detector_cbs=checkboxes,
        selected_scan_detectors=lambda: [Detector.DE_1, Detector.DE_3, Detector.DE_4],
    )
    control_container = SimpleNamespace(isVisible=lambda: True)
    camera_panels = {
        "CAM-A": SimpleNamespace(get_controls_visible=lambda: True),
        "CAM-B": SimpleNamespace(get_controls_visible=lambda: False),
    }
    log_console_dock = SimpleNamespace(
        isVisible=lambda: True, isFloating=lambda: True, saveGeometry=lambda: QByteArray(b"floating-geometry")
    )
    log_console = SimpleNamespace(level_filter=SimpleNamespace(currentText=lambda: "WARNING+"))
    window = SimpleNamespace(
        restored_geometry=None,
        restoreGeometry=lambda geometry: setattr(window, "restored_geometry", geometry),
        isFullScreen=lambda: False,
        saveGeometry=lambda: QByteArray(b"new-geometry"),
        saveState=lambda: QByteArray(b"dock-state"),
    )

    restore_window_preferences(window, settings, main_splitter=splitter)
    assert window.restored_geometry == QByteArray(b"saved-geometry")
    assert splitter.restored_sizes == [600, 400] and tabs.currentIndex() == 0
    assert all(not hasattr(checkboxes[detector], "checked") for detector in scan_detectors)

    save_window_preferences(
        window,
        settings,
        widgets=(control_container, splitter, log_console, log_console_dock),
        panels=(control_panel, pm5020_panel, camera_panels),
    )
    assert pm5020_save_calls == [settings] and settings.geometry() == QByteArray(b"new-geometry")
    assert settings.active_tab(3) == 2 and settings.splitter_sizes(2) == [600, 400]
    assert settings.scan_detectors() == [1, 3, 4]
    assert settings.camera_controls_visible("CAM-A") is True and settings.camera_controls_visible("CAM-B") is False
    assert settings.log_console_visible() is True and settings.log_console_state() == QByteArray(b"dock-state")
    assert settings.log_console_layout_version() == 2
    assert settings.log_console_geometry() == QByteArray(b"floating-geometry")
    assert settings.log_console_level() == "WARNING+"
    assert settings.camera_screenshot_directory("CAM-A") == camera_directory.resolve()


def test_mainwindow_restore_preferences_ignores_invalid_splitter_and_legacy_tab(tmp_path):
    settings = make_settings(tmp_path / "invalid-window.ini")
    settings.set_geometry(QByteArray(b"saved-geometry"))
    settings.backend.setValue("MainWindow/active_tab", 99)
    settings.backend.setValue("MainWindow/splitter_sizes", [700])
    splitter = SimpleNamespace(
        restored_sizes=None, count=lambda: 2, setSizes=lambda sizes: setattr(splitter, "restored_sizes", sizes)
    )
    checkboxes = {d: _make_checkbox(False) for d in (Detector.DE_1, Detector.DE_2, Detector.DE_3, Detector.DE_4)}
    tabs = _make_tabs()
    window = SimpleNamespace(
        restored_geometry=None,
        restoreGeometry=lambda geometry: setattr(window, "restored_geometry", geometry) or False,
    )

    restore_window_preferences(window, settings, main_splitter=splitter)
    assert window.restored_geometry == QByteArray(b"saved-geometry")
    assert splitter.restored_sizes is None and tabs.currentIndex() == 0
    assert [cb.checked for cb in checkboxes.values()] == [False] * 4


def test_camera_panel_uses_persisted_screenshot_directory(qtbot, tmp_path):
    settings = make_settings(tmp_path / "camera.ini")
    screenshot_directory = tmp_path / "camera-screenshots"
    screenshot_directory.mkdir()
    settings.set_camera_controls_visible("camera-1", True)
    settings.set_camera_screenshot_directory("camera-1", screenshot_directory)

    panel = CameraPanel(
        None, "Camera A", CameraConfig(identifier="camera-1", name="Camera A", backend="simulation"), settings=settings
    )
    qtbot.addWidget(panel)
    assert settings.camera_controls_visible("camera-1") is True and panel.get_controls_visible() is False
    assert panel.last_save_dir == screenshot_directory.resolve()


def test_create_camera_panel_applies_saved_visibility_with_lightweight_double(tmp_path, monkeypatch):
    settings = make_settings(tmp_path / "panel-restore.ini")
    settings.set_camera_controls_visible("CAM-A", True)

    class FakeCameraPanel:
        def __init__(self, camera, title, *, config, parent, settings):
            self.camera, self.title, self.config, self.parent, self.settings = camera, title, config, parent, settings
            self.visibility = None
            self.video_label = SimpleNamespace(setText=lambda _t: None)
            self.maximize_requested = SimpleNamespace(connect=lambda s: setattr(self, "maximize_slot", s))

        def set_controls_visibility(self, visible):
            self.visibility = visible

    from ui import camera_widgets as camera_widgets_module

    monkeypatch.setattr(camera_widgets_module, "CameraPanel", FakeCameraPanel)
    owner = SimpleNamespace(camera_container=object(), settings=settings, toggle_cinema_mode=lambda: None)
    cfg = create_camera_panel(
        None,
        CameraConfig(identifier="CAM-A", name="Camera A", backend="simulation"),
        parent=owner.camera_container,
        settings=owner.settings,
        on_maximize=owner.toggle_cinema_mode,
    )
    dflt = create_camera_panel(
        None,
        CameraConfig(identifier="CAM-B", name="Camera B", backend="simulation"),
        parent=owner.camera_container,
        settings=owner.settings,
        on_maximize=owner.toggle_cinema_mode,
    )
    assert cfg.settings is settings and cfg.config.identifier == "CAM-A" and cfg.visibility is True
    assert dflt.config.identifier == "CAM-B" and dflt.visibility is False


def test_log_console_migrates_old_bottom_dock_state_to_floating_default(tmp_path):
    settings = make_settings(tmp_path / "console-migration.ini")
    settings.set_log_console_state(QByteArray(b"legacy-bottom-dock"))
    settings.set_log_console_visible(False)
    placements, dock, console = [], _make_dock(), _make_console()
    window = SimpleNamespace(
        restoreState=lambda _s: (_ for _ in ()).throw(AssertionError("Legacy dock state must be migrated")),
    )
    action = _make_action()
    visible = restore_dock_preferences(
        window,
        settings,
        dock,
        console,
        place_on_primary=lambda: placements.append("placed"),
        keep_on_screen=lambda: (_ for _ in ()).throw(AssertionError("unexpected")),
    )
    dock.setVisible(visible)
    action.setChecked(visible)
    assert dock.isFloating() and not dock.isVisible() and action.checked is False
    assert console.level == "All" and placements == ["placed"]


def test_log_console_restores_new_floating_geometry_and_layout(tmp_path):
    settings = make_settings(tmp_path / "console-layout-v2.ini")
    settings.set_log_console_layout_version(2)
    settings.set_log_console_state(QByteArray(b"floating-state"))
    settings.set_log_console_geometry(QByteArray(b"floating-geometry"))
    settings.set_log_console_visible(True)
    calls, console = [], _make_console()
    dock = _make_dock(floating=True, on_geometry=lambda geom: calls.append(("geometry", geom)))
    window = SimpleNamespace(
        restoreState=lambda state: calls.append(("state", state)),
    )
    action = _make_action()
    visible = restore_dock_preferences(
        window,
        settings,
        dock,
        console,
        place_on_primary=lambda: (_ for _ in ()).throw(AssertionError("unexpected")),
        keep_on_screen=lambda: calls.append(("screen", None)),
    )
    dock.setVisible(visible)
    action.setChecked(visible)
    assert calls == [
        ("state", QByteArray(b"floating-state")),
        ("geometry", QByteArray(b"floating-geometry")),
        ("screen", None),
    ]
    assert dock.visible is True and action.checked is True


def test_floating_console_geometry_is_recovered_when_off_screen(qtbot):
    window = QMainWindow()
    dock = QDockWidget("Log Console", window)
    window.addDockWidget(Qt.DockWidgetArea.BottomDockWidgetArea, dock)
    dock.setFloating(True)
    dock.resize(480, 300)
    dock.move(100_000, 100_000)
    dock.show()
    window.show()
    qtbot.addWidget(window)
    QApplication.processEvents()
    keep_dock_on_available_screen(dock, place_on_primary=lambda: place_dock_on_primary_screen(dock))
    assert any(screen.availableGeometry().intersects(dock.frameGeometry()) for screen in QApplication.screens())


def test_lazy_log_console_preserves_qsettings_when_hidden_and_restores_on_demand(qtbot, monkeypatch, tmp_path):
    """Gate Q7-C: hidden startup defers LogConsole without clobbering stored QSettings keys."""
    settings_path = tmp_path / "lazy-log-console.ini"
    settings = make_settings(settings_path)
    saved_state = QByteArray(b"preserved-dock-state")
    saved_geometry = QByteArray(b"preserved-floating-geometry")
    settings.set_log_console_visible(False)
    settings.set_log_console_level("ERROR+")
    settings.set_log_console_layout_version(2)
    settings.set_log_console_state(saved_state)
    settings.set_log_console_geometry(saved_geometry)
    settings.sync()

    log_path = tmp_path / "session.log"
    cfg_path = tmp_path / "config.ini"

    # 1. Hidden startup does NOT instantiate LogConsole, and closing preserves all stored keys.
    w_hidden = build_test_mainwindow(qtbot, monkeypatch, settings=settings)
    w_hidden.configure_log_paths(log_file=log_path, config_path=cfg_path)
    assert not w_hidden.has_log_console
    assert not w_hidden.log_console_action.isChecked()
    w_hidden.close()
    qtbot.waitUntil(w_hidden.is_shutdown_complete, timeout=3000)
    assert not w_hidden.has_log_console
    assert settings.log_console_visible(True) is False
    assert settings.log_console_level() == "ERROR+"
    assert settings.log_console_layout_version() == 2
    assert settings.log_console_state() == saved_state
    assert settings.log_console_geometry() == saved_geometry

    # 2. First View -> Log Console toggle lazily constructs LogConsole, applies stored paths & level.
    w_lazy = build_test_mainwindow(qtbot, monkeypatch, settings=settings)
    w_lazy.configure_log_paths(log_file=log_path, config_path=cfg_path)
    assert not w_lazy.has_log_console
    w_lazy.log_console_action.trigger()
    assert w_lazy.has_log_console
    assert w_lazy.log_console.log_file == log_path
    assert w_lazy.log_console.config_path == cfg_path
    assert w_lazy.log_console.level_filter.currentText() == "ERROR+"
    w_lazy.log_console.level_filter.setCurrentText("WARNING+")
    w_lazy.close()
    qtbot.waitUntil(w_lazy.is_shutdown_complete, timeout=3000)
    assert settings.log_console_level() == "WARNING+"

    # 3. Persisted log_console_visible=True eagerly instantiates LogConsole at startup.
    settings.set_log_console_visible(True)
    settings.sync()
    w_visible = build_test_mainwindow(qtbot, monkeypatch, settings=settings)
    assert w_visible.has_log_console
    assert w_visible.log_console_action.isChecked()
    assert w_visible.log_console.level_filter.currentText() == "WARNING+"
    w_visible.close()
    qtbot.waitUntil(w_visible.is_shutdown_complete, timeout=3000)
