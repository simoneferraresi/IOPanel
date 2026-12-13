"""Navigation order and menu conventions must not activate physical devices."""

from __future__ import annotations

import builtins
import threading

import pytest
import shiboken6
from PySide6.QtGui import QIcon, QKeySequence
from PySide6.QtWidgets import QMessageBox

from hardware.ct400_types import Detector
from hardware.dummy_ct400 import DummyCT400
from hardware.dummy_pm5020 import DummyPM5020
from hardware.edfa_types import EDFAState
from hardware.pm5020_types import PM5020State
from tests.qt_helpers import build_test_mainwindow, make_in_memory_config, make_settings
from ui import main_window as main_window_module


def _make_window(qtbot, monkeypatch, tmp_path, *, name="nav.ini", config=None, settings=None):
    return build_test_mainwindow(
        qtbot,
        monkeypatch,
        config=config or make_in_memory_config(),
        settings=settings,
        settings_path=None if settings is not None else tmp_path / name,
        stub_histogram=True,
        stub_log_console=True,
        stub_monitor_thread=True,
    )


def _icon_img(resource: str):
    return QIcon(resource).pixmap(18, 18).toImage()


def _pm_window(qtbot, monkeypatch, tmp_path, name):
    window = _make_window(qtbot, monkeypatch, tmp_path, name=name)
    panel = window.pm5020_panel
    panel._configuration_timer.setInterval(0)
    return window, panel, window.pm5020_connect_action


def test_fresh_window_navigation_menus_and_deferred_tabs(qtbot, monkeypatch, tmp_path):
    w = _make_window(qtbot, monkeypatch, tmp_path, name="new.ini")
    tabs = ["Power Monitor", "Wavelength Scan", "Auto Alignment", "Thorlabs PM5020", "IPG EDFA", "SHG (Simulation)"]
    assert [w.tab_widget.tabText(i) for i in range(w.tab_widget.count())] == tabs
    assert w.tab_widget.currentIndex() == 0 and w.tab_widget.widget(0) is w.second_tab
    assert all(w.tab_widget.widget(i).objectName() == f"DeferredTab{i}" for i in range(1, 6))
    deferred = (
        w._first_tab,
        w._control_panel,
        w._plot_widget,
        w._alignment_tab,
        w._pm5020_panel,
        w._edfa_panel,
        w._shg_tab,
    )
    assert all(x is None for x in deferred)

    menus = {
        "File": w.file_menu,
        "View": w.view_menu,
        "Instruments": w.instrument_menu,
        "Cameras": w.cameras_menu,
        "Help": w.help_menu,
    }
    assert [a.text().replace("&", "") for a in w.menuBar().actions()] == list(menus)
    labels = lambda name: [a.text() for a in menus[name].actions() if not a.isSeparator()]
    assert labels("File") == ["Open Scan...", "Add Scan to Plot...", "E&xit"]
    assert labels("View") == ["Application Icon…", "Log Console", "Cinema Mode"]
    assert all(x in labels("Instruments") for x in ("CT400 ETA Calibration…", "Connect PM5020", "Connect EDFA"))
    assert "CT400 ETA Calibration…" not in labels("File")
    assert labels("Cameras") == ["Discover Cameras..."] and labels("Help") == ["&About"]
    assert not menus["Cameras"].actions()[0].isSeparator() and not menus["Cameras"].actions()[-1].isSeparator()
    cal = next(a for a in menus["Instruments"].actions() if a.objectName() == "ct400EtaCalibrationAction")
    assert cal.text() == "CT400 ETA Calibration…"
    assert w.log_console_action.shortcut() == QKeySequence("F12") and w.log_console_action.isCheckable()
    assert w.cinema_mode_action.shortcut() == QKeySequence("F11")
    assert w.cinema_mode_action.isCheckable() and not w.cinema_mode_action.isChecked()

    mgr = w.matlab_engine_manager
    assert mgr.parent() is w and w.findChildren(main_window_module.MatlabEngineManager) == [mgr]
    mgr.schedule_prewarm()
    assert w._plot_widget is None and w._control_panel is None
    w.tab_widget.setCurrentIndex(1)
    assert w._plot_widget is w.plot_widget and w._control_panel is w.control_panel
    assert w.plot_widget.matlab_engine_manager is mgr and w.tab_widget.widget(1) is w.first_tab
    assert w.findChildren(main_window_module.MatlabEngineManager) == [mgr]
    scan = w.plot_widget
    w.tab_widget.setCurrentIndex(0)
    w.tab_widget.setCurrentIndex(1)
    assert w.plot_widget is scan and w.findChildren(main_window_module.MatlabEngineManager) == [mgr]
    for index, attr in ((2, "_alignment_tab"), (3, "_pm5020_panel"), (4, "_edfa_panel"), (5, "_shg_tab")):
        assert getattr(w, attr) is None
        placeholder = w.tab_widget.widget(index)
        w.tab_widget.setCurrentIndex(index)
        actual = getattr(w, attr)
        assert actual is not None and actual is w.tab_widget.widget(index) and actual is not placeholder
        if attr == "_pm5020_panel":
            actual._configuration_timer.setInterval(0)
        w.tab_widget.setCurrentIndex(0)
        w.tab_widget.setCurrentIndex(index)
        assert getattr(w, attr) is actual
    assert not w.edfa_panel.task.worker_thread.isRunning()
    w.close()


def test_saved_legacy_tab_never_overrides_monitor_startup(qtbot, monkeypatch, tmp_path):
    settings = make_settings(tmp_path / "previous.ini")
    settings._settings.setValue("MainWindow/active_tab", 2)
    settings._settings.setValue("MainWindow/active_tab_id", "auto_alignment")
    window = _make_window(qtbot, monkeypatch, tmp_path, settings=settings)
    assert window.tab_widget.currentIndex() == 0 and window._alignment_tab is None
    window.close()
    settings.sync()
    assert settings._settings.value("MainWindow/active_tab") == 2
    assert settings._settings.value("MainWindow/active_tab_id") == "auto_alignment"


def test_shg_lazily_brings_up_only_its_pm5020_dependency(qtbot, monkeypatch, tmp_path):
    window = _make_window(qtbot, monkeypatch, tmp_path, name="shg-dependency.ini")
    assert window._pm5020_panel is None and window._shg_tab is None
    window.tab_widget.setCurrentIndex(5)
    assert window._shg_tab is window.tab_widget.widget(5) and window._pm5020_panel is window.tab_widget.widget(3)
    window._pm5020_panel._configuration_timer.setInterval(0)
    assert window._alignment_tab is None and window._edfa_panel is None
    assert not window._pm5020_panel.task.worker_thread.isRunning()
    window.close()


@pytest.mark.parametrize(
    ("index", "module_name", "attribute"),
    [
        (2, "ui.alignment_panel", "_alignment_tab"),
        (3, "ui.pm5020_panel", "_pm5020_panel"),
        (4, "ui.edfa_panel", "_edfa_panel"),
        (5, "ui.shg_synchronized_panel", "_shg_tab"),
    ],
)
def test_deferred_panel_import_failure_can_retry(qtbot, monkeypatch, tmp_path, index, module_name, attribute):
    w = _make_window(qtbot, monkeypatch, tmp_path, name="retry.ini")
    placeholder, orig_import = w.tab_widget.widget(index), builtins.__import__

    def fake_import(n, *a, **kw):
        if n == module_name:
            raise ImportError("injected deferred import failure")
        return orig_import(n, *a, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(builtins, "__import__", fake_import)
        with pytest.raises(ImportError, match="injected deferred import failure"):
            w._ensure_lazy_tab(index)
    assert w.tab_widget.widget(index) is placeholder and getattr(w, attribute) is None
    assert not w._constructing_lazy_tab
    w._ensure_lazy_tab(index)
    panel = getattr(w, attribute)
    assert panel is not None and panel is w.tab_widget.widget(index)
    if w._pm5020_panel is not None:
        w._pm5020_panel._configuration_timer.setInterval(0)
    w._ensure_lazy_tab(index)
    assert getattr(w, attribute) is panel
    w.close()


def test_shutdown_does_not_import_or_construct_unvisited_tabs(qtbot, monkeypatch, tmp_path):
    w = _make_window(qtbot, monkeypatch, tmp_path, name="closed.ini")
    w.matlab_engine_manager.schedule_prewarm()
    assert w._plot_widget is None
    w.close()
    assert w._shutdown_requested and w._plot_widget is None and w._control_panel is None

    orig_import = builtins.__import__
    blocked = {"ui.alignment_panel", "ui.pm5020_panel", "ui.edfa_panel", "ui.shg_synchronized_panel"}

    def forbid_import(n, *a, **kw):
        if n in blocked:
            pytest.fail(f"Panel imported during shutdown: {n}")
        return orig_import(n, *a, **kw)

    monkeypatch.setattr(builtins, "__import__", forbid_import)
    for index in range(1, 6):
        w._ensure_lazy_tab(index)
    tabs = (
        w._first_tab,
        w._plot_widget,
        w._control_panel,
        w._alignment_tab,
        w._pm5020_panel,
        w._edfa_panel,
        w._shg_tab,
    )
    assert all(x is None for x in tabs)


def test_late_scan_view_replays_matlab_ct400_and_detector_state(qtbot, monkeypatch, tmp_path):
    settings = make_settings(tmp_path / "late-scan.ini")
    settings.set_scan_detectors([1, 3])
    window = _make_window(qtbot, monkeypatch, tmp_path, settings=settings)
    manager = window.matlab_engine_manager
    manager._set_state(main_window_module.MatlabEngineState.READY)
    dummy = DummyCT400(scan_duration=0)
    window._on_ct400_initialized(dummy)
    assert window._plot_widget is None and window._control_panel is None and window.tab_widget.currentIndex() == 0

    window.tab_widget.setCurrentIndex(1)
    assert window.plot_widget.matlab_engine_manager is manager
    assert window.plot_widget.matlab_status_label.text() == "MATLAB Ready"
    panel = window.control_panel
    assert panel.ct400 is dummy and panel.is_simulated and panel.is_instrument_connected
    assert {d for d, cb in panel.scan_detector_cbs.items() if cb.isChecked()} == {Detector.DE_1, Detector.DE_3}
    window.close()


def test_new_scan_and_alignment_views_replay_active_synchronized_reservation(qtbot, monkeypatch, tmp_path):
    window = _make_window(qtbot, monkeypatch, tmp_path, name="sync-state-replay.ini")
    window.tab_widget.setCurrentIndex(5)
    window._pm5020_panel._configuration_timer.setInterval(0)
    shg = window._shg_tab
    assert shg is not None and window._control_panel is None and window._alignment_tab is None
    protocol = window.synchronized_owner_leases
    request = protocol.reserve(ct400_generation=1, pm5020_generation=1)
    shg._request = request
    try:
        window.tab_widget.setCurrentIndex(1)
        assert window.control_panel.ct400_operation_state == "SYNCHRONIZED"
        window.tab_widget.setCurrentIndex(2)
        assert window.alignment_tab._ct400_operation_state == "SYNCHRONIZED"
    finally:
        protocol.acknowledge_ct400_complete(request, generation=request.ct400_generation)
        protocol.acknowledge_pm_complete(request, generation=request.pm5020_generation)
        protocol.release_after_cleanup(request)
        shg._request = None
        window.close()


@pytest.mark.parametrize("failure_stage", ["plot", "state_replay"])
def test_failed_scan_construction_retires_partial_widget_graph(qtbot, monkeypatch, tmp_path, failure_stage):
    window = _make_window(qtbot, monkeypatch, tmp_path, name="failed-scan-construction.ini")
    real_ctrl, real_plot, real_sync = (
        main_window_module.CT400ControlPanel,
        main_window_module.PlotWidget,
        window._synchronize_new_scan_panel,
    )
    created_controls, created_plots = [], []
    manager, placeholder = window.matlab_engine_manager, window.tab_widget.widget(1)

    def fail_plot_widget(*args, **kwargs):
        plot = real_plot(*args, **kwargs)
        created_plots.append(plot)
        if failure_stage == "plot":
            raise RuntimeError("injected deferred Scan construction failure")
        return plot

    monkeypatch.setattr(
        main_window_module,
        "CT400ControlPanel",
        lambda *a, **kw: (created_controls.append(real_ctrl(*a, **kw)), created_controls[-1])[1],
    )
    monkeypatch.setattr(main_window_module, "PlotWidget", fail_plot_widget)
    if failure_stage == "state_replay":
        monkeypatch.setattr(
            window,
            "_synchronize_new_scan_panel",
            lambda: (real_sync(), (_ for _ in ()).throw(RuntimeError("injected deferred Scan construction failure"))),
        )
    try:
        with pytest.raises(RuntimeError, match="injected deferred Scan construction failure"):
            window._ensure_lazy_tab(1)
        partial_control, partial_plot = created_controls[0], created_plots[0]
        partial_container = partial_control.parent()
        assert partial_container is not None and partial_plot.parent() is partial_container
        qtbot.waitUntil(
            lambda: not shiboken6.isValid(partial_control) and not shiboken6.isValid(partial_plot), timeout=1500
        )
        assert not shiboken6.isValid(partial_container)
        assert window._control_panel is window._plot_widget is window._first_tab is None
        assert 1 in window._lazy_tab_placeholders and window.tab_widget.widget(1) is placeholder
        assert window.findChildren(main_window_module.MatlabEngineManager) == [manager]
        assert not manager.shutdown_finished and all(i.owner is None for i in window.device_lease_registry.snapshot())

        monkeypatch.setattr(main_window_module, "PlotWidget", real_plot)
        monkeypatch.setattr(window, "_synchronize_new_scan_panel", real_sync)
        window._ensure_lazy_tab(1)
        assert window._control_panel is created_controls[-1] and window._plot_widget is not None
        assert window._first_tab is window.tab_widget.widget(1) and window._plot_widget.matlab_engine_manager is manager
        assert window.findChildren(main_window_module.MatlabEngineManager) == [manager]
    finally:
        for w in (*created_controls, *created_plots):
            if shiboken6.isValid(w) and w.parent() is None:
                w.deleteLater()
        window.close()


def test_pm5020_menu_status_and_deferred_close_lifecycle(qtbot, monkeypatch, tmp_path):
    window, panel, action = _pm_window(qtbot, monkeypatch, tmp_path, "pm-lifecycle.ini")
    indicator = window.pm5020_status_label
    connect_icon, disconnect_icon = _icon_img(":/icons/connect.svg"), _icon_img(":/icons/disconnect.svg")
    assert not connect_icon.isNull() and not disconnect_icon.isNull() and connect_icon != disconnect_icon
    assert action.text() == "Connect PM5020" and action.isCheckable() and not action.isChecked()
    assert action.icon().pixmap(18, 18).toImage() == connect_icon
    assert not hasattr(panel, "connect_button") and not hasattr(panel, "disconnect_button")
    assert panel.backend_mode == "simulation" and panel.mode_label.text() == "Simulation — readings are simulated"
    assert indicator.objectName() == "pm5020StatusLabel"
    assert "Sim (Off)" in indicator.text() and "Simulator" in indicator.toolTip()

    action.trigger()
    assert action.text() == "Connecting PM5020…" and not action.isEnabled()
    qtbot.waitUntil(lambda: panel._backend_state is PM5020State.IDLE, timeout=2000)
    assert action.text() == "Disconnect PM5020" and action.isChecked()
    assert action.icon().pixmap(18, 18).toImage() == disconnect_icon and indicator.text() == "PM5020: SIMULATED"
    backend = panel.worker._backend
    assert isinstance(backend, DummyPM5020)

    qtbot.waitUntil(lambda: panel._configuration_applied, timeout=2000)
    panel._start()
    qtbot.waitUntil(lambda: panel._monitor_session, timeout=2000)
    assert "SIMULATED" in indicator.text()

    action.trigger()
    assert action.text() == "Disconnecting PM5020…" and not action.isEnabled()
    qtbot.waitUntil(lambda: panel._backend_state is PM5020State.DISCONNECTED, timeout=2000)
    assert action.text() == "Connect PM5020" and not action.isChecked()
    assert action.icon().pixmap(18, 18).toImage() == connect_icon
    assert panel.worker._backend is backend and "Sim (Off)" in indicator.text()

    action.trigger()
    qtbot.waitUntil(lambda: panel._backend_state is PM5020State.IDLE, timeout=2000)
    assert not window.close() and window._pending_pm5020_close
    qtbot.waitUntil(lambda: panel.shutdown_finished and not window._pending_pm5020_close, timeout=2000)


def test_pm5020_menu_recovers_after_connection_failure_and_repeated_action(qtbot, monkeypatch, tmp_path):
    entered, release, instances = threading.Event(), threading.Event(), []

    class PendingMeter(DummyPM5020):
        def connect(self, resource_name=None):
            entered.set()
            assert release.wait(timeout=2)
            super().connect(resource_name)

    window, panel, action = _pm_window(qtbot, monkeypatch, tmp_path, "pm-pending.ini")
    panel.worker._simulator_factory = lambda: instances.append(PendingMeter()) or instances[-1]
    action.trigger()
    qtbot.waitUntil(entered.is_set, timeout=2000)
    assert action.text() == "Connecting PM5020…"
    window._handle_pm5020_connect_action_triggered()
    assert len(instances) == 1
    release.set()
    qtbot.waitUntil(lambda: panel._backend_state is PM5020State.IDLE, timeout=2000)
    assert action.text() == "Disconnect PM5020"
    action.trigger()
    qtbot.waitUntil(lambda: panel._backend_state is PM5020State.DISCONNECTED, timeout=2000)

    class FailedMeter(DummyPM5020):
        def connect(self, resource_name=None):
            raise RuntimeError("simulated connection failure")

    panel.worker._simulator_factory = FailedMeter
    action.trigger()
    qtbot.waitUntil(lambda: "connection failed" in panel.error_label.text().lower(), timeout=2000)
    assert panel._backend_state is PM5020State.DISCONNECTED and action.text() == "Connect PM5020" and action.isEnabled()
    window.close()


def test_pm5020_menu_shows_recovery_state_from_worker_backend(qtbot, monkeypatch, tmp_path):
    window, panel, action = _pm_window(qtbot, monkeypatch, tmp_path, "pm-recovery.ini")
    panel.worker._simulator_factory = lambda: DummyPM5020(fail_operations={"read_power"})
    action.trigger()
    qtbot.waitUntil(lambda: panel._backend_state is PM5020State.IDLE and panel._configuration_applied, timeout=2000)
    backend = panel.worker._backend
    panel._start()
    qtbot.waitUntil(lambda: panel._backend_state is PM5020State.ERROR, timeout=2000)
    assert action.text() == "Disconnect PM5020 (Recovery)" and action.isChecked() and not action.icon().isNull()
    assert action.isEnabled()
    action.trigger()
    qtbot.waitUntil(lambda: panel._backend_state is PM5020State.DISCONNECTED, timeout=2000)
    assert action.text() == "Connect PM5020" and panel.worker._backend is backend
    window.close()


def test_physical_pm5020_is_never_connected_automatically_or_replaced_by_simulation(qtbot, monkeypatch, tmp_path):
    config = make_in_memory_config(
        instruments_overrides={"pm5020_backend": "physical", "pm5020_resource_name": "USB0::TEST::INSTR"}
    )
    window = _make_window(qtbot, monkeypatch, tmp_path, name="pm-physical.ini", config=config)
    panel = window.pm5020_panel
    panel._configuration_timer.setInterval(0)
    assert not panel.task.worker_thread.isRunning() and panel._backend_state is PM5020State.DISCONNECTED
    assert panel.mode_label.text() == "Physical PM5020" and window.pm5020_connect_action.text() == "Connect PM5020"

    window.pm5020_connect_action.trigger()
    qtbot.waitUntil(lambda: "pm5020_wrapper_path" in panel.error_label.text(), timeout=2000)
    assert panel._backend_state is PM5020State.DISCONNECTED and not isinstance(panel.worker._backend, DummyPM5020)
    assert window.pm5020_connect_action.text() == "Connect PM5020"
    window.close()


def test_edfa_menu_owns_connection_state_and_status_bar(qtbot, monkeypatch, tmp_path):
    window = _make_window(qtbot, monkeypatch, tmp_path, name="edfa-menu.ini")
    action, panel, observation = window.edfa_connect_action, window.edfa_panel, window.edfa_observations_status_label
    connect_icon, disconnect_icon = _icon_img(":/icons/connect.svg"), _icon_img(":/icons/disconnect.svg")
    assert action.objectName() == "edfaConnectAction" and action.isCheckable() and not action.isChecked()
    assert action.text() == "Connect EDFA" and action.icon().pixmap(18, 18).toImage() == connect_icon
    assert not hasattr(panel, "connect_button") and not hasattr(panel, "disconnect_button")
    assert observation.parentWidget() is window.statusBar() and observation.text() == "EDFA [SIM]: Disconnected"
    assert observation.toolTip().startswith(observation.text())

    action.trigger()
    assert action.text() == "Connecting EDFA…" and not action.isEnabled()
    qtbot.waitUntil(lambda: panel._backend_state is EDFAState.IDLE, timeout=3000)
    assert action.text() == "Disconnect EDFA" and observation.text() == "EDFA [SIM]: Connected — awaiting telemetry"
    assert "SIM" in observation.text() and "SIMULATED" in observation.toolTip()
    assert action.isChecked() and action.isEnabled() and action.icon().pixmap(18, 18).toImage() == disconnect_icon

    panel.request_read()
    qtbot.waitUntil(lambda: "Disconnected" not in observation.text(), timeout=3000)
    assert observation.text().startswith("EDFA [SIM]:") and observation.toolTip().startswith(observation.text())
    window.statusBar().showMessage("CT400 operation", 1000)
    assert observation.text().startswith("EDFA [SIM]:")
    action.trigger()
    assert action.text() == "Disconnecting EDFA…"
    qtbot.waitUntil(lambda: panel._backend_state is EDFAState.DISCONNECTED, timeout=3000)
    assert action.text() == "Connect EDFA" and not action.isChecked()
    assert action.icon().pixmap(18, 18).toImage() == connect_icon and observation.text() == "EDFA [SIM]: Disconnected"
    window.close()


def test_edfa_menu_cancelled_physical_confirmation_restores_state(qtbot, monkeypatch, tmp_path):
    config = make_in_memory_config(
        instruments_overrides={"edfa_backend": "physical", "edfa_gpib_resource_name": "GPIB0::12::INSTR"}
    )
    window = _make_window(qtbot, monkeypatch, tmp_path, name="edfa-decline.ini", config=config)
    monkeypatch.setattr(QMessageBox, "question", lambda *args, **kwargs: QMessageBox.StandardButton.No)
    action = window.edfa_connect_action
    action.trigger()
    assert action.isEnabled() and not action.isChecked() and action.text() == "Connect EDFA"
    assert not window.edfa_panel.task.worker_thread.isRunning()
    window.close()


def test_loading_defaults_error_uses_qt_status_bar(qtbot, monkeypatch, tmp_path):
    window = _make_window(qtbot, monkeypatch, tmp_path, name="error.ini")
    monkeypatch.setattr(
        window,
        "config",
        type(
            "InvalidDefaults", (), {"scan_defaults": property(lambda _s: (_ for _ in ()).throw(RuntimeError("fail")))}
        )(),
    )
    window._load_defaults_from_config()
    assert window.statusBar().currentMessage() == "Error loading defaults from config"
    window.close()


def test_global_status_bar_provides_qss_for_all_semantic_status_values(qtbot, monkeypatch, tmp_path):
    window = _make_window(qtbot, monkeypatch, tmp_path, name="status-qss.ini")

    status_bar_qss = window.statusBar().styleSheet()
    for semantic_state in (
        "error",
        "warning",
        "mixed",
        "connected",
        "ready",
        "busy",
        "initializing",
        "simulated",
        "disconnected",
        "unavailable",
        "disabled",
        "idle",
    ):
        assert f'[status="{semantic_state}"]' in status_bar_qss

    indicators = (
        window.ct400_status_label,
        window.cameras_status_label,
        window.matlab_status_label,
        window.activity_status_label,
    )
    assert all(not label.styleSheet() for label in indicators)
    assert all(label.property("status") for label in indicators)
    window.close()


def test_cinema_mode_supports_menu_banner_and_escape_exit_without_hiding_escape_when_inactive(
    qtbot, monkeypatch, tmp_path
):
    from PySide6.QtCore import Qt

    window = _make_window(qtbot, monkeypatch, tmp_path, name="cinema-mode.ini")
    window.resize(1280, 720)
    window.show()
    qtbot.waitExposed(window)

    assert not window._cinema_mode
    assert not window.cinema_mode_action.isChecked()
    assert window.cinema_mode_banner.isHidden()
    assert not window._cinema_mode_escape_shortcut.isEnabled()

    # Enter via View -> Cinema Mode action.
    window.cinema_mode_action.trigger()
    assert window._cinema_mode
    assert window.cinema_mode_action.isChecked()
    assert not window.cinema_mode_banner.isHidden()
    assert window.control_container.isHidden()
    assert window.statusBar().isHidden()
    assert window._cinema_mode_escape_shortcut.isEnabled()

    # Exit via restore banner button.
    window.exit_cinema_mode_btn.click()
    assert not window._cinema_mode
    assert not window.cinema_mode_action.isChecked()
    assert window.cinema_mode_banner.isHidden()
    assert not window.control_container.isHidden()
    assert not window.statusBar().isHidden()
    assert not window._cinema_mode_escape_shortcut.isEnabled()

    # Re-enter via double-click toggle and exit via Esc shortcut.
    window.toggle_cinema_mode()
    assert window._cinema_mode
    assert window.control_container.isHidden()
    assert window._cinema_mode_escape_shortcut.isEnabled()
    qtbot.keyClick(window, Qt.Key.Key_Escape)
    qtbot.waitUntil(lambda: not window._cinema_mode, timeout=1000)
    assert not window.cinema_mode_action.isChecked()
    assert window.cinema_mode_banner.isHidden()
    assert not window.control_container.isHidden()
    assert not window.statusBar().isHidden()
    assert not window._cinema_mode_escape_shortcut.isEnabled()
    window.close()
