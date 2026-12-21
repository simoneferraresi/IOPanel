"""Navigation order and menu conventions must not activate physical devices."""

from __future__ import annotations

import builtins
import threading

import pytest
import shiboken6
from PySide6.QtCore import Qt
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


def test_fresh_window_navigation_menus_qss_defaults_error_cinema_and_deferred_tabs(qtbot, monkeypatch, tmp_path):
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

    # Menus & shortcuts.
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
    assert labels("Cameras") == ["Discover Cameras..."] and labels("Help") == ["&Third-Party Notices…", "&About"]
    assert not menus["Cameras"].actions()[0].isSeparator() and not menus["Cameras"].actions()[-1].isSeparator()
    assert (
        next(a for a in menus["Instruments"].actions() if a.objectName() == "ct400EtaCalibrationAction").text()
        == "CT400 ETA Calibration…"
    )
    assert w.log_console_action.shortcut() == QKeySequence("F12") and w.log_console_action.isCheckable()
    assert (
        w.cinema_mode_action.shortcut() == QKeySequence("F11")
        and w.cinema_mode_action.isCheckable()
        and not w.cinema_mode_action.isChecked()
    )

    # Global status bar QSS covers all semantic states and indicator labels inherit it cleanly.
    status_bar_qss = w.statusBar().styleSheet()
    for state in (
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
        assert f'[status="{state}"]' in status_bar_qss
    indicators = (w.ct400_status_label, w.cameras_status_label, w.matlab_status_label, w.activity_status_label)
    assert all(not label.styleSheet() and label.property("status") for label in indicators)

    # Defaults-load error surfaces via Qt status bar.
    with monkeypatch.context() as mp:
        mp.setattr(
            w,
            "config",
            type(
                "InvalidDefaults",
                (),
                {"scan_defaults": property(lambda _s: (_ for _ in ()).throw(RuntimeError("fail")))},
            )(),
        )
        w._load_defaults_from_config()
    assert w.statusBar().currentMessage() == "Error loading defaults from config"

    # Cinema mode via menu, banner button, and Escape shortcut (disabled when inactive).
    w.resize(1280, 720)
    w.show()
    qtbot.waitExposed(w)
    assert not w._cinema_mode and w.cinema_mode_banner.isHidden() and not w._cinema_mode_escape_shortcut.isEnabled()
    w.cinema_mode_action.trigger()
    assert w._cinema_mode and w.cinema_mode_action.isChecked() and not w.cinema_mode_banner.isHidden()
    assert w.control_container.isHidden() and w.statusBar().isHidden() and w._cinema_mode_escape_shortcut.isEnabled()
    w.exit_cinema_mode_btn.click()
    assert not w._cinema_mode and not w.cinema_mode_action.isChecked() and w.cinema_mode_banner.isHidden()
    assert (
        not w.control_container.isHidden()
        and not w.statusBar().isHidden()
        and not w._cinema_mode_escape_shortcut.isEnabled()
    )
    w.toggle_cinema_mode()
    assert w._cinema_mode and w.control_container.isHidden() and w._cinema_mode_escape_shortcut.isEnabled()
    qtbot.keyClick(w, Qt.Key.Key_Escape)
    qtbot.waitUntil(lambda: not w._cinema_mode, timeout=1000)
    assert (
        not w.cinema_mode_action.isChecked()
        and w.cinema_mode_banner.isHidden()
        and not w._cinema_mode_escape_shortcut.isEnabled()
    )

    # Deferred tab construction & MatlabEngineManager singleton sharing.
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


def test_saved_legacy_tab_never_overrides_startup_and_late_scan_replays_state(qtbot, monkeypatch, tmp_path):
    settings = make_settings(tmp_path / "previous.ini")
    settings._settings.setValue("MainWindow/active_tab", 2)
    settings._settings.setValue("MainWindow/active_tab_id", "auto_alignment")
    settings.set_scan_detectors([1, 3])
    w = _make_window(qtbot, monkeypatch, tmp_path, settings=settings)
    assert (
        w.tab_widget.currentIndex() == 0
        and w._alignment_tab is None
        and w._plot_widget is None
        and w._control_panel is None
    )
    mgr = w.matlab_engine_manager
    mgr._set_state(main_window_module.MatlabEngineState.READY)
    dummy = DummyCT400(scan_duration=0)
    w._on_ct400_initialized(dummy)

    w.tab_widget.setCurrentIndex(1)
    assert w.plot_widget.matlab_engine_manager is mgr and w.plot_widget.matlab_status_label.text() == "MATLAB Ready"
    panel = w.control_panel
    assert panel.ct400 is dummy and panel.is_simulated and panel.is_instrument_connected
    assert {d for d, cb in panel.scan_detector_cbs.items() if cb.isChecked()} == {Detector.DE_1, Detector.DE_3}
    w.close()
    settings.sync()
    assert settings._settings.value("MainWindow/active_tab") == 2
    assert settings._settings.value("MainWindow/active_tab_id") == "auto_alignment"


def test_shg_lazily_brings_up_only_pm5020_and_late_views_replay_sync_reservation(qtbot, monkeypatch, tmp_path):
    w = _make_window(qtbot, monkeypatch, tmp_path, name="shg-dependency.ini")
    assert w._pm5020_panel is None and w._shg_tab is None
    w.tab_widget.setCurrentIndex(5)
    assert w._shg_tab is w.tab_widget.widget(5) and w._pm5020_panel is w.tab_widget.widget(3)
    w._pm5020_panel._configuration_timer.setInterval(0)
    assert w._control_panel is None and w._alignment_tab is None and w._edfa_panel is None
    assert not w._pm5020_panel.task.worker_thread.isRunning()

    protocol = w.synchronized_owner_leases
    req = protocol.reserve(ct400_generation=1, pm5020_generation=1)
    w._shg_tab._request = req
    try:
        w.tab_widget.setCurrentIndex(1)
        assert w.control_panel.ct400_operation_state == "SYNCHRONIZED"
        w.tab_widget.setCurrentIndex(2)
        assert w.alignment_tab._ct400_operation_state == "SYNCHRONIZED"
    finally:
        protocol.acknowledge_ct400_complete(req, generation=req.ct400_generation)
        protocol.acknowledge_pm_complete(req, generation=req.pm5020_generation)
        protocol.release_after_cleanup(req)
        w._shg_tab._request = None
        w.close()


def test_deferred_panel_import_failure_can_retry(qtbot, monkeypatch, tmp_path):
    w = _make_window(qtbot, monkeypatch, tmp_path, name="retry.ini")
    orig_import = builtins.__import__
    for index, module_name, attribute in (
        (2, "ui.alignment_panel", "_alignment_tab"),
        (3, "ui.pm5020_panel", "_pm5020_panel"),
        (4, "ui.edfa_panel", "_edfa_panel"),
        (5, "ui.shg_synchronized_panel", "_shg_tab"),
    ):
        placeholder = w.tab_widget.widget(index)

        def fake_import(n, *a, _mod=module_name, **kw):
            if n == _mod:
                raise ImportError("injected deferred import failure")
            return orig_import(n, *a, **kw)

        with monkeypatch.context() as mp:
            mp.setattr(builtins, "__import__", fake_import)
            with pytest.raises(ImportError, match="injected deferred import failure"):
                w._ensure_lazy_tab(index)
        assert (
            w.tab_widget.widget(index) is placeholder and getattr(w, attribute) is None and not w._constructing_lazy_tab
        )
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
    assert all(
        getattr(w, a) is None
        for a in (
            "_first_tab",
            "_plot_widget",
            "_control_panel",
            "_alignment_tab",
            "_pm5020_panel",
            "_edfa_panel",
            "_shg_tab",
        )
    )


def test_failed_scan_construction_retires_partial_widget_graph(qtbot, monkeypatch, tmp_path):
    from ui import ct400_scan_panel as scan_panel_module
    from ui.plots import scan_plot_widget as scan_plot_module

    w = _make_window(qtbot, monkeypatch, tmp_path, name="failed-scan-construction.ini")
    real_ctrl, real_plot, real_sync = (
        scan_panel_module.CT400ControlPanel,
        scan_plot_module.PlotWidget,
        w._synchronize_new_scan_panel,
    )
    created_controls, created_plots = [], []
    manager, placeholder = w.matlab_engine_manager, w.tab_widget.widget(1)

    monkeypatch.setattr(
        scan_panel_module,
        "CT400ControlPanel",
        lambda *a, **kw: (created_controls.append(real_ctrl(*a, **kw)), created_controls[-1])[1],
    )
    try:
        for failure_stage in ("plot", "state_replay"):

            def fail_plot_widget(*args, _stage=failure_stage, **kwargs):
                plot = real_plot(*args, **kwargs)
                created_plots.append(plot)
                if _stage == "plot":
                    raise RuntimeError("injected deferred Scan construction failure")
                return plot

            with monkeypatch.context() as mp:
                mp.setattr(scan_plot_module, "PlotWidget", fail_plot_widget)
                if failure_stage == "state_replay":
                    mp.setattr(
                        w,
                        "_synchronize_new_scan_panel",
                        lambda: (
                            real_sync(),
                            (_ for _ in ()).throw(RuntimeError("injected deferred Scan construction failure")),
                        ),
                    )
                with pytest.raises(RuntimeError, match="injected deferred Scan construction failure"):
                    w._ensure_lazy_tab(1)
            partial_control, partial_plot = created_controls[-1], created_plots[-1]
            partial_container = partial_control.parent()
            assert partial_container is not None and partial_plot.parent() is partial_container
            qtbot.waitUntil(
                lambda c=partial_control, p=partial_plot: not shiboken6.isValid(c) and not shiboken6.isValid(p),
                timeout=1500,
            )
            assert not shiboken6.isValid(partial_container)
            assert w._control_panel is w._plot_widget is w._first_tab is None
            assert 1 in w._lazy_tab_placeholders and w.tab_widget.widget(1) is placeholder
            assert w.findChildren(main_window_module.MatlabEngineManager) == [manager]
            assert not manager.shutdown_finished and all(i.owner is None for i in w.device_lease_registry.snapshot())

        w._ensure_lazy_tab(1)
        assert w._control_panel is created_controls[-1] and w._plot_widget is not None
        assert w._first_tab is w.tab_widget.widget(1) and w._plot_widget.matlab_engine_manager is manager
        assert w.findChildren(main_window_module.MatlabEngineManager) == [manager]
    finally:
        for obj in (*created_controls, *created_plots):
            if shiboken6.isValid(obj) and obj.parent() is None:
                obj.deleteLater()
        w.close()


def test_pm5020_and_edfa_menu_lifecycles_failure_recovery_and_deferred_close(qtbot, monkeypatch, tmp_path):
    w = _make_window(qtbot, monkeypatch, tmp_path, name="pm-edfa-lifecycle.ini")
    panel, action, indicator = w.pm5020_panel, w.pm5020_connect_action, w.pm5020_status_label
    panel._configuration_timer.setInterval(0)
    connect_icon, disconnect_icon = _icon_img("icons:connect.svg"), _icon_img("icons:disconnect.svg")
    assert not connect_icon.isNull() and not disconnect_icon.isNull() and connect_icon != disconnect_icon

    # 1) PM5020 normal connect -> monitor -> disconnect -> pending duplicate-trigger dedup -> connect failure -> worker error recovery.
    assert action.text() == "Connect PM5020" and action.isCheckable() and not action.isChecked()
    assert action.icon().pixmap(18, 18).toImage() == connect_icon
    assert not hasattr(panel, "connect_button") and not hasattr(panel, "disconnect_button")
    assert panel.backend_mode == "simulation" and panel.mode_label.text() == "Simulation — readings are simulated"
    assert (
        indicator.objectName() == "pm5020StatusLabel"
        and "Sim (Off)" in indicator.text()
        and "Simulator" in indicator.toolTip()
    )

    entered, release, instances = threading.Event(), threading.Event(), []

    class PendingMeter(DummyPM5020):
        def connect(self, resource_name=None):
            entered.set()
            assert release.wait(timeout=2)
            super().connect(resource_name)

    panel.worker._simulator_factory = lambda: instances.append(PendingMeter()) or instances[-1]
    action.trigger()
    qtbot.waitUntil(entered.is_set, timeout=2000)
    assert action.text() == "Connecting PM5020…" and not action.isEnabled()
    w._handle_pm5020_connect_action_triggered()
    assert len(instances) == 1
    release.set()
    qtbot.waitUntil(lambda: panel._backend_state is PM5020State.IDLE and panel._configuration_applied, timeout=2000)
    assert action.text() == "Disconnect PM5020" and action.isChecked() and indicator.text() == "PM5020: SIMULATED"
    assert action.icon().pixmap(18, 18).toImage() == disconnect_icon
    backend = panel.worker._backend
    panel._start()
    qtbot.waitUntil(lambda: panel._monitor_session, timeout=2000)
    action.trigger()
    assert action.text() == "Disconnecting PM5020…" and not action.isEnabled()
    qtbot.waitUntil(lambda: panel._backend_state is PM5020State.DISCONNECTED, timeout=2000)
    assert action.text() == "Connect PM5020" and not action.isChecked() and panel.worker._backend is backend
    assert action.icon().pixmap(18, 18).toImage() == connect_icon and "Sim (Off)" in indicator.text()

    class FailedMeter(DummyPM5020):
        def connect(self, resource_name=None):
            raise RuntimeError("simulated connection failure")

    panel.worker._backend = None
    panel.worker._simulator_factory = FailedMeter
    action.trigger()
    qtbot.waitUntil(lambda: "connection failed" in panel.error_label.text().lower(), timeout=2000)
    assert panel._backend_state is PM5020State.DISCONNECTED and action.text() == "Connect PM5020" and action.isEnabled()

    panel.worker._backend = None
    panel.worker._simulator_factory = lambda: DummyPM5020(fail_operations={"read_power"})
    action.trigger()
    qtbot.waitUntil(lambda: panel._backend_state is PM5020State.IDLE and panel._configuration_applied, timeout=2000)
    err_backend = panel.worker._backend
    panel._start()
    qtbot.waitUntil(lambda: panel._backend_state is PM5020State.ERROR, timeout=2000)
    assert action.text() == "Disconnect PM5020 (Recovery)" and action.isChecked() and action.isEnabled()
    action.trigger()
    qtbot.waitUntil(lambda: panel._backend_state is PM5020State.DISCONNECTED, timeout=2000)
    assert action.text() == "Connect PM5020" and panel.worker._backend is err_backend

    # 2) EDFA menu lifecycle & status bar ownership on the same window.
    e_action, e_panel, obs = w.edfa_connect_action, w.edfa_panel, w.edfa_observations_status_label
    assert e_action.objectName() == "edfaConnectAction" and e_action.isCheckable() and not e_action.isChecked()
    assert e_action.text() == "Connect EDFA" and e_action.icon().pixmap(18, 18).toImage() == connect_icon
    assert not hasattr(e_panel, "connect_button") and not hasattr(e_panel, "disconnect_button")
    assert (
        obs.parentWidget() is w.statusBar()
        and obs.text() == "EDFA [SIM]: Disconnected"
        and obs.toolTip().startswith(obs.text())
    )
    e_action.trigger()
    assert e_action.text() == "Connecting EDFA…" and not e_action.isEnabled()
    qtbot.waitUntil(lambda: e_panel._backend_state is EDFAState.IDLE, timeout=3000)
    assert e_action.text() == "Disconnect EDFA" and obs.text() == "EDFA [SIM]: Connected — awaiting telemetry"
    assert "SIM" in obs.text() and "SIMULATED" in obs.toolTip() and e_action.isChecked() and e_action.isEnabled()
    assert e_action.icon().pixmap(18, 18).toImage() == disconnect_icon
    e_panel.request_read()
    qtbot.waitUntil(lambda: "Disconnected" not in obs.text(), timeout=3000)
    w.statusBar().showMessage("CT400 operation", 1000)
    assert obs.text().startswith("EDFA [SIM]:")
    e_action.trigger()
    assert e_action.text() == "Disconnecting EDFA…"
    qtbot.waitUntil(lambda: e_panel._backend_state is EDFAState.DISCONNECTED, timeout=3000)
    assert e_action.text() == "Connect EDFA" and not e_action.isChecked() and obs.text() == "EDFA [SIM]: Disconnected"

    # 3) Retire EDFA worker, reconnect PM5020, and verify deferred close waits for PM5020 shutdown.
    e_panel.request_shutdown()
    qtbot.waitUntil(lambda: e_panel.shutdown_finished, timeout=2000)
    panel.worker._backend = None
    panel.worker._simulator_factory = DummyPM5020
    action.trigger()
    qtbot.waitUntil(lambda: panel._backend_state is PM5020State.IDLE, timeout=2000)
    assert not w.close() and w._pending_pm5020_close
    qtbot.waitUntil(lambda: panel.shutdown_finished and not w._pending_pm5020_close, timeout=2000)


def test_physical_pm5020_and_edfa_never_autoconnect_or_fallback_to_simulation(qtbot, monkeypatch, tmp_path):
    config = make_in_memory_config(
        instruments_overrides={
            "pm5020_backend": "physical",
            "pm5020_resource_name": "USB0::TEST::INSTR",
            "edfa_backend": "physical",
            "edfa_gpib_resource_name": "GPIB0::12::INSTR",
        }
    )
    w = _make_window(qtbot, monkeypatch, tmp_path, name="pm-edfa-physical.ini", config=config)
    pm = w.pm5020_panel
    pm._configuration_timer.setInterval(0)
    assert not pm.task.worker_thread.isRunning() and pm._backend_state is PM5020State.DISCONNECTED
    assert pm.mode_label.text() == "Physical PM5020" and w.pm5020_connect_action.text() == "Connect PM5020"
    w.pm5020_connect_action.trigger()
    qtbot.waitUntil(lambda: "pm5020_wrapper_path" in pm.error_label.text(), timeout=2000)
    assert pm._backend_state is PM5020State.DISCONNECTED and not isinstance(pm.worker._backend, DummyPM5020)
    assert w.pm5020_connect_action.text() == "Connect PM5020"

    monkeypatch.setattr(QMessageBox, "question", lambda *_a, **_kw: QMessageBox.StandardButton.No)
    w.edfa_connect_action.trigger()
    assert (
        w.edfa_connect_action.isEnabled()
        and not w.edfa_connect_action.isChecked()
        and w.edfa_connect_action.text() == "Connect EDFA"
    )
    assert not w.edfa_panel.task.worker_thread.isRunning()
    w.close()
