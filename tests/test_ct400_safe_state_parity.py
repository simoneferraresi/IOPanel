"""Regression coverage for Wave 0 PR-03 CT400 safe-state parity, forced-stop disable,
non-simulated AbstractCT400 safety_issue capability, Monitor detector guards, and monitor worker retirement.
"""

from __future__ import annotations

from threading import Event, Thread
from types import SimpleNamespace
from typing import override

import pytest
import shiboken6
from PySide6.QtCore import QMetaObject, Qt
from PySide6.QtGui import QCloseEvent
from PySide6.QtTest import QSignalSpy
from PySide6.QtWidgets import QMessageBox

import hardware.alignment_worker as alignment_worker_module
import ui.control_panel as control_panel_module
import ui.main_window as main_window_module
from config_model import AppConfig
from hardware.alignment_worker import AlignmentSettings, AlignmentWorker
from hardware.ct400 import CT400, CT400CommunicationError, CT400Error
from hardware.ct400_types import Enable, LaserInput, PowerData, ScanWaitResult
from hardware.dummy_ct400 import DummyCT400
from hardware.interfaces import CT400SafetyIssue, is_non_simulated_ct400, is_simulated_ct400
from logic.device_lease_registry import DeviceResource, LeaseState
from logic.scan_settings import ScanSettings
from tests.qt_helpers import (
    FakeAlignmentPiezo,
    NonSubclassProtocolCT400,
    build_test_mainwindow,
    cleanup_module_widget,
    make_in_memory_config,
    make_settings,
    native_window_roots,
    reset_mainwindow_for_reuse,
)
from ui.alignment_panel import AlignmentPanel
from ui.control_panel import CT400ControlPanel, HistogramControlPanel, PowerFetchWorker, ScanRequest, ScanWorker
from ui.main_window import CT400OperationState, CT400Status, MainWindow


class _PhysicalCT400Sub(NonSubclassProtocolCT400, CT400):
    """Minimal CT400 subclass sharing NonSubclassProtocolCT400's full stubbed contract."""

    def __init__(self, *, fail_disable: bool = True) -> None:
        NonSubclassProtocolCT400.__init__(self, fail_disable=fail_disable)
        self.handle = 101
        self.dll = SimpleNamespace(CT400_Close=lambda _handle: 0)

    @override
    def close(self) -> None:
        self.handle = None
        super().close()


def _parity_config():
    return make_in_memory_config(
        ct400_backend="simulation",
        scan_defaults_overrides={
            "input_port": 1,
            "min_wavelength_nm": 1530.0,
            "max_wavelength_nm": 1565.0,
            "safe_parking_wavelength": 1540.0,
            "laser_power": 1.0,
            "power_unit": "mW",
        },
    )


def _ct400_lease_snapshot(window: MainWindow):
    return next(snap for snap in window.device_lease_registry.snapshot() if snap.resource is DeviceResource.CT400)


def _make_window(qtbot, monkeypatch, tmp_path, *, stub_monitor_thread: bool = True) -> MainWindow:
    return build_test_mainwindow(
        qtbot,
        monkeypatch,
        config=_parity_config(),
        settings_path=tmp_path / "prefs.ini",
        stub_histogram=True,
        stub_log_console=True,
        stub_monitor_thread=stub_monitor_thread,
        show=True,
    )


@pytest.fixture(scope="module")
def _module_parity_window(qapp, tmp_path_factory):
    prev = native_window_roots(qapp)
    w = build_test_mainwindow(
        qapp,
        config=_parity_config(),
        settings=make_settings(tmp_path_factory.mktemp("ct400-parity") / "prefs.ini"),
        stub_histogram=True,
        stub_log_console=True,
        stub_monitor_thread=False,
        register_qtbot=False,
    )
    try:
        yield w
    finally:
        cleanup_module_widget(w, qapp, prev)


@pytest.fixture
def parity_window(_module_parity_window: MainWindow):
    reset_mainwindow_for_reuse(_module_parity_window)
    _module_parity_window.config = _parity_config()
    try:
        yield _module_parity_window
    finally:
        reset_mainwindow_for_reuse(_module_parity_window)


def _install_fake_pool(monkeypatch) -> list[Thread]:
    threads: list[Thread] = []

    class _FakePool:
        def start(self, worker):
            t = Thread(target=worker.run)
            threads.append(t)
            t.start()

    from ui.shell import ct400_controller as ct400_ctrl_module

    monkeypatch.setattr(ct400_ctrl_module, "QThreadPool", SimpleNamespace(globalInstance=lambda: _FakePool()))
    return threads


def _close_window(qtbot, window: MainWindow) -> None:
    window._ct400_error_reset_timer.stop()
    window.close()
    qtbot.waitUntil(lambda: window._shutdown_complete, timeout=5000)


def _close_histogram_panel(qtbot, panel: HistogramControlPanel) -> None:
    panel.cleanup_worker_thread()
    qtbot.waitUntil(lambda: panel.shutdown_finished, timeout=3000)


def _wire_connected_physical(window: MainWindow, device) -> None:
    window.piezo_left = FakeAlignmentPiezo("LEFT")
    window.piezo_right = FakeAlignmentPiezo("RIGHT")
    window._on_ct400_initialized(device)
    for panel in (window.control_panel, window.histogram_control):
        panel.input_port.setCurrentIndex(panel.input_port.findData(LaserInput.LI_1))
    window.alignment_tab.input_port_combo.setCurrentIndex(window.alignment_tab.input_port_combo.findData(1))
    window._handle_ct400_connection_success("Connected", LaserInput.LI_1)


def _assert_quarantined_and_recover(qtbot, monkeypatch, window: MainWindow, device, expected_owner: str) -> None:
    snap = _ct400_lease_snapshot(window)
    assert snap.state is LeaseState.UNCERTAIN and snap.owner == expected_owner
    assert window._ct400_scan_state_uncertain is True and window._ct400_visual_state is CT400Status.SCAN_STATE_UNCERTAIN
    assert window._ct400_operation_state is CT400OperationState.IDLE and window._ct400_connected_laser_input is None
    assert (
        window._ct400_cleanup_laser_input is LaserInput.LI_1 and not window._ct400_lease_available_for_new_operation()
    )
    assert not window.control_panel.scan_btn.isEnabled() and not window.histogram_control.monitor_btn.isEnabled()
    assert (
        not window.alignment_tab.align_button.isEnabled()
        and not window.alignment_tab.spiral_align_button.isEnabled()
        and not window.alignment_tab.map_button.isEnabled()
    )
    assert window.ct400_connect_action.isEnabled() and "Recovery" in window.ct400_connect_action.text()

    calls_before = len(device.cmd_laser_calls)
    window.control_panel._start_scan()
    window.histogram_control._start_monitoring()
    window.alignment_tab.toggle_alignment(True)
    assert (
        len(device.cmd_laser_calls) == calls_before
        and not window.control_panel.scanning
        and not window.histogram_control.monitoring
        and window.alignment_tab._active_mode is None
    )

    device.fail_disable = False
    threads = _install_fake_pool(monkeypatch)
    try:
        window.ct400_connect_action.trigger()
        qtbot.waitUntil(
            lambda: (
                window._ct400_recovery_disconnect_completed
                and window._ct400_operation_state is CT400OperationState.IDLE
            ),
            timeout=3000,
        )
        for t in threads:
            t.join(timeout=3)
        assert (
            _ct400_lease_snapshot(window).state is LeaseState.UNCERTAIN
            and window._ct400_visual_state is CT400Status.RECOVERY_CONFIRMATION_REQUIRED
        )

        monkeypatch.setattr(
            main_window_module.QMessageBox, "question", lambda *_a, **_k: QMessageBox.StandardButton.Yes
        )
        window.ct400_connect_action.trigger()
        assert (
            not window._ct400_scan_state_uncertain
            and not window._ct400_recovery_disconnect_completed
            and window._ct400_operation_lease is None
        )
        clean_snap = _ct400_lease_snapshot(window)
        assert (
            clean_snap.owner is None
            and clean_snap.state is None
            and window._ct400_visual_state is CT400Status.DISCONNECTED
        )
        assert window._ct400_lease_available_for_new_operation()

        window._handle_ct400_connection_success("Reconnected", LaserInput.LI_1)
        assert (
            window.control_panel.scan_btn.isEnabled()
            and window.histogram_control.monitor_btn.isEnabled()
            and window.alignment_tab.align_button.isEnabled()
        )
    finally:
        for t in threads:
            t.join(timeout=3)


# =============================================================================
# 1. Monitor, Alignment & Scan Safe-State Quarantine Parity (IOP-002 / IOP-046)
# =============================================================================


def test_power_monitor_failed_disable_quarantines_ct400_and_recovers(qtbot, monkeypatch, parity_window):
    monkeypatch.setattr(control_panel_module.QMessageBox, "warning", lambda *_a, **_kw: QMessageBox.StandardButton.Ok)
    device = _PhysicalCT400Sub(fail_disable=True)
    _wire_connected_physical(parity_window, device)
    panel = parity_window.histogram_control
    panel.wavelength_input.setText("1550")
    panel.laser_power.setText("1")
    panel._start_monitoring()
    assert (
        panel.monitoring
        and parity_window._ct400_operation_state is CT400OperationState.MONITORING
        and _ct400_lease_snapshot(parity_window).state is LeaseState.RESERVED
    )
    panel._stop_monitoring()
    qtbot.waitUntil(lambda: parity_window._ct400_operation_state is CT400OperationState.IDLE, timeout=5000)
    assert any(c[1] is Enable.DISABLE for c in device.cmd_laser_calls)
    _assert_quarantined_and_recover(qtbot, monkeypatch, parity_window, device, expected_owner="ct400-monitoring")


def test_alignment_failed_disable_quarantines_ct400_and_recovers(qtbot, monkeypatch, parity_window):
    monkeypatch.setattr(alignment_worker_module.QThread, "msleep", lambda _ms: None)
    for attr in ("information", "warning", "critical"):
        monkeypatch.setattr(QMessageBox, attr, lambda *_a, **_kw: QMessageBox.StandardButton.Ok)
    device = _PhysicalCT400Sub(fail_disable=True)
    _wire_connected_physical(parity_window, device)
    align = parity_window.alignment_tab
    align.wavelength_input.setText("1550")
    align.power_input.setText("1")
    align.iterations_spin.setValue(1)
    align.avg_spin.setValue(1)
    align.top_coupling_cb.setChecked(True)
    finished = Event()
    align.operation_finished.connect(finished.set)
    orig_settings = align._alignment_settings
    monkeypatch.setattr(
        align, "_alignment_settings", lambda: (s := orig_settings(), setattr(s, "settling_time_ms", 0), s)[2]
    )
    try:
        align.align_button.setChecked(True)
        align.toggle_alignment(True)
        assert (
            parity_window._ct400_operation_state is CT400OperationState.ALIGNMENT
            and _ct400_lease_snapshot(parity_window).state is LeaseState.RESERVED
        )
        qtbot.waitUntil(
            lambda: finished.is_set() and parity_window._ct400_operation_state is CT400OperationState.IDLE, timeout=5000
        )
        assert (
            any(c[1] is Enable.DISABLE for c in device.cmd_laser_calls)
            and align.safety_issue() is not None
            and align.safety_issue().source == "alignment"
        )
        _assert_quarantined_and_recover(qtbot, monkeypatch, parity_window, device, expected_owner="ct400-alignment")
        assert (
            align.safety_issue() is None
            and align.alignment_worker is not None
            and not align.alignment_worker.recovery_required
        )
        align.operation_finished.emit()
        assert (
            not parity_window._ct400_scan_state_uncertain
            and _ct400_lease_snapshot(parity_window).state is None
            and align.align_button.isEnabled()
        )
    finally:
        align.operation_finished.disconnect(finished.set)


def test_alignment_worker_and_standalone_panel_quarantine_and_skip_dummy(qtbot, monkeypatch):
    monkeypatch.setattr(alignment_worker_module.QThread, "msleep", lambda _ms: None)
    for attr in ("information", "warning", "critical"):
        monkeypatch.setattr(QMessageBox, attr, lambda *_a, **_kw: QMessageBox.StandardButton.Ok)

    dev = NonSubclassProtocolCT400(fail_disable=True)
    left, right = FakeAlignmentPiezo("LEFT"), FakeAlignmentPiezo("RIGHT")
    worker = AlignmentWorker(dev, left, right)
    events: list[str] = []
    issues: list[CT400SafetyIssue] = []
    worker.safety_uncertain.connect(lambda iss: (events.append("safety_uncertain"), issues.append(iss)))
    worker.error_occurred.connect(lambda _m: events.append("error_occurred"))
    worker.operation_finished.connect(lambda: events.append("operation_finished"))
    settings = AlignmentSettings(1550.0, 1.0, "mW", 1, 1, 100.0, 1, "top", 0)
    worker.begin_operation()
    worker.run_alignment(settings)
    assert (
        worker.recovery_required
        and len(issues) == 1
        and issues[0].device is dev
        and issues[0].laser_input is LaserInput.LI_1
        and issues[0].cleanup_failed
        and issues[0].source == "alignment"
    )
    assert events.index("safety_uncertain") < events.index("operation_finished")
    worker.clear_safety_issue()
    assert not worker.recovery_required and worker.safety_issue() is None

    # DummyCT400 remains simulated and does not trigger quarantine.
    dummy = DummyCT400(scan_duration=0.0)
    dummy.cmd_laser = lambda _i, en, _w, _p: (
        (_ for _ in ()).throw(CT400CommunicationError("sim")) if en is Enable.DISABLE else None
    )  # type: ignore[method-assign]
    sim_w = AlignmentWorker(dummy, left, right)
    sim_issues: list[object] = []
    sim_w.safety_uncertain.connect(sim_issues.append)
    sim_w.begin_operation()
    sim_w.run_alignment(settings)
    assert not sim_w.recovery_required and sim_w.safety_issue() is None and sim_issues == []

    # Standalone AlignmentPanel quarantines on disable failure.
    panel = AlignmentPanel(None, None, None)
    qtbot.addWidget(panel)
    panel.set_hardware(
        NonSubclassProtocolCT400(fail_disable=True), FakeAlignmentPiezo("LEFT"), FakeAlignmentPiezo("RIGHT")
    )
    panel.wavelength_input.setText("1550")
    panel.power_input.setText("1")
    panel.iterations_spin.setValue(1)
    panel.avg_spin.setValue(1)
    panel.top_coupling_cb.setChecked(True)
    panel.operation_started.connect(lambda: panel.set_ct400_operation_state("ALIGNMENT"))
    fin, p_issues = Event(), []
    panel.alignment_safety_uncertain.connect(p_issues.append)
    panel.operation_finished.connect(lambda: (panel.set_ct400_operation_state("IDLE"), fin.set()))
    orig_s = panel._alignment_settings
    monkeypatch.setattr(panel, "_alignment_settings", lambda: (s := orig_s(), setattr(s, "settling_time_ms", 0), s)[2])
    try:
        panel.align_button.setChecked(True)
        panel.toggle_alignment(True)
        qtbot.waitUntil(fin.is_set, timeout=5000)
        assert (
            len(p_issues) == 1
            and panel._safety_quarantined
            and not panel.align_button.isEnabled()
            and not panel.spiral_align_button.isEnabled()
            and not panel.map_button.isEnabled()
        )
    finally:
        panel.cleanup()


def test_scan_worker_safety_issue_uses_non_simulated_capability_not_ct400_subclass(qtbot, monkeypatch, parity_window):
    monkeypatch.setattr(ScanWorker, "_LASER_COMMAND_DELAY_MS", 0)
    monkeypatch.setattr(control_panel_module.QMessageBox, "critical", lambda *_a, **_kw: QMessageBox.StandardButton.Ok)
    monkeypatch.setattr(main_window_module.QMessageBox, "warning", lambda *_a, **_kw: QMessageBox.StandardButton.Ok)

    non_ct400 = NonSubclassProtocolCT400(fail_disable_on_call=2)
    assert (
        not isinstance(non_ct400, (CT400, DummyCT400))
        and is_non_simulated_ct400(non_ct400)
        and not is_simulated_ct400(non_ct400)
    )
    w = ScanWorker(non_ct400, ScanRequest(1550.0, 1551.0, 10, 1.0, LaserInput.LI_1))
    w.do_scan()
    iss = w.safety_issue()
    assert (
        w.recovery_required
        and iss is not None
        and iss.device is non_ct400
        and iss.cleanup_failed
        and iss.source == "scan"
    )

    sim_double = NonSubclassProtocolCT400(fail_disable_on_call=2, simulated=True)
    assert (
        is_simulated_ct400(sim_double)
        and not is_non_simulated_ct400(sim_double)
        and is_simulated_ct400(DummyCT400(scan_duration=0.0))
    )
    sim_w = ScanWorker(sim_double, ScanRequest(1550.0, 1551.0, 10, 1.0, LaserInput.LI_1))
    sim_w.do_scan()
    assert sim_w.recovery_required and sim_w.safety_issue() is None

    win_dev = NonSubclassProtocolCT400(fail_disable_on_call=2)
    _wire_connected_physical(parity_window, win_dev)
    cp = parity_window.control_panel
    cp.initial_wl.setText("1550")
    cp.final_wl.setText("1551")
    cp.resolution.setText("10")
    cp.laser_power.setText("1")
    cp.scan_data_ready.disconnect(parity_window._handle_scan_data)
    try:
        cp._start_scan()
        qtbot.waitUntil(
            lambda: parity_window._ct400_operation_state is CT400OperationState.IDLE and cp.scan_thread is None,
            timeout=5000,
        )
        win_dev.fail_disable_on_call = None
        _assert_quarantined_and_recover(qtbot, monkeypatch, parity_window, win_dev, expected_owner="ct400-scanning")
    finally:
        cp.scan_data_ready.connect(parity_window._handle_scan_data)


# =============================================================================
# 2. Forced-Stop Ordering, Detector Guards & Stop-Pending Locking (PR-03)
# =============================================================================


@pytest.fixture(scope="module")
def _module_hist_panel(qapp):
    prev = native_window_roots(qapp)
    cfg = AppConfig.from_ini_dict(
        {
            "Instruments": {"ct400_backend": "simulation"},
            "ScanDefaults": {"safe_parking_wavelength": "1535.0", "laser_power": "2.0", "power_unit": "mW"},
        }
    )
    panel = HistogramControlPanel(DummyCT400(scan_duration=0), cfg)
    try:
        yield panel
    finally:
        panel.cleanup_worker_thread()
        cleanup_module_widget(panel, qapp, prev)


@pytest.mark.parametrize(
    "trigger",
    [
        "on_instrument_connected_false",
        "set_connected_laser_input_none",
        "set_instrument_simulated",
        "set_connected_laser_input_other",
    ],
)
def test_monitor_forced_stop_executes_cmd_laser_disable_before_clearing_state(qtbot, _module_hist_panel, trigger):
    panel = _module_hist_panel
    panel.clear_safety_quarantine()
    panel.set_calibration_blocked(False)
    panel.set_ct400_operation_state("IDLE")
    panel.set_lease_start_authorizer(None)
    device = NonSubclassProtocolCT400(fail_disable=False)
    initial_input = (
        LaserInput.LI_2
        if trigger in {"on_instrument_connected_false", "set_connected_laser_input_none"}
        else LaserInput.LI_1
    )
    panel.set_instrument(device, simulated=False)
    panel.set_connected_laser_input(initial_input)
    panel.input_port.setCurrentIndex(panel.input_port.findData(initial_input))
    panel.wavelength_input.setText("1550")
    panel.laser_power.setText("1")

    finished: list[bool] = []
    panel.operation_finished.connect(lambda: finished.append(True))
    try:
        panel._start_monitoring()
        assert panel.monitoring
        if trigger == "on_instrument_connected_false":
            panel.on_instrument_connected(False)
        elif trigger == "set_connected_laser_input_none":
            panel.set_connected_laser_input(None)
        elif trigger == "set_instrument_simulated":
            panel.set_instrument(DummyCT400(scan_duration=0), simulated=True)
        else:
            panel.set_connected_laser_input(LaserInput.LI_2)

        qtbot.waitUntil(lambda: finished == [True], timeout=5000)
        disables = [c for c in device.cmd_laser_calls if c[1] is Enable.DISABLE]
        assert len(disables) == 1 and disables[0] == (initial_input, Enable.DISABLE, 1535.0, pytest.approx(2.0))
        assert not panel.monitoring and not panel._monitor_stop_pending and not panel.is_busy()
        if trigger in {"on_instrument_connected_false", "set_connected_laser_input_none"}:
            assert not panel.is_instrument_connected
    finally:
        panel.operation_finished.disconnect()


def test_monitor_forced_stop_failed_disable_detector_guards_and_stop_pending(qtbot, monkeypatch):
    monkeypatch.setattr(control_panel_module.QMessageBox, "warning", lambda *_a, **_kw: QMessageBox.StandardButton.Ok)

    # 1. Forced-stop failed disable still emits safety_uncertain & quarantines.
    dev_fail = NonSubclassProtocolCT400(fail_disable=True)
    panel = HistogramControlPanel(dev_fail, AppConfig())
    qtbot.addWidget(panel)
    panel.set_instrument(dev_fail, simulated=False)
    panel.set_connected_laser_input(LaserInput.LI_1)
    panel.input_port.setCurrentIndex(panel.input_port.findData(LaserInput.LI_1))
    panel.wavelength_input.setText("1550")
    panel.laser_power.setText("1")
    issues, finished = [], []
    panel.monitor_safety_uncertain.connect(issues.append)
    panel.operation_finished.connect(lambda: finished.append(True))
    try:
        panel._start_monitoring()
        panel.on_instrument_connected(False)
        qtbot.waitUntil(lambda: finished == [True], timeout=5000)
        assert (
            len(issues) == 1
            and issues[0].source == "monitor"
            and issues[0].laser_input is LaserInput.LI_1
            and panel._safety_quarantined
            and not panel.monitor_btn.isEnabled()
        )

        # 2. All 5 _detector_selection_changed() guards + _monitor_stop_pending lock on the same panel.
        panel.clear_safety_quarantine()
        fetch_entered, release_fetch = Event(), Event()

        class _BlockingFetchCT400(NonSubclassProtocolCT400):
            @override
            def get_all_powers(self) -> PowerData:
                fetch_entered.set()
                assert release_fetch.wait(timeout=4.0)
                return super().get_all_powers()

        dev_ok = _BlockingFetchCT400(fail_disable=False)
        panel.set_instrument(dev_ok, simulated=False)
        panel.set_connected_laser_input(LaserInput.LI_1)
        panel.input_port.setCurrentIndex(panel.input_port.findData(LaserInput.LI_1))
        lease_allowed = True
        panel.set_lease_start_authorizer(lambda: lease_allowed)

        dev_ok.set_detector_array_calls.clear()
        panel.detector_cbs[1].setChecked(False)
        assert len(dev_ok.set_detector_array_calls) == 1

        # Guard 1: calibration_blocked
        dev_ok.set_detector_array_calls.clear()
        panel.set_calibration_blocked(True)
        assert all(not cb.isEnabled() for cb in panel.detector_cbs)
        panel._detector_selection_changed()
        assert dev_ok.set_detector_array_calls == []
        panel.set_calibration_blocked(False)

        # Guard 2: lease disallowed; Guard 3: unauthorized input; Guard 4: non-IDLE state.
        lease_allowed = False
        panel._detector_selection_changed()
        assert dev_ok.set_detector_array_calls == []
        lease_allowed = True
        panel.input_port.setCurrentIndex(panel.input_port.findData(LaserInput.LI_2))
        panel._detector_selection_changed()
        assert dev_ok.set_detector_array_calls == []
        panel.input_port.setCurrentIndex(panel.input_port.findData(LaserInput.LI_1))
        panel.set_ct400_operation_state("SCANNING")
        assert all(not cb.isEnabled() for cb in panel.detector_cbs)
        panel._detector_selection_changed()
        assert dev_ok.set_detector_array_calls == []
        panel.set_ct400_operation_state("IDLE")

        # Stop-pending locks controls & blocks detector writes while PowerFetchWorker is blocked.
        finished.clear()
        panel._start_monitoring()
        panel._request_power_fetch_from_worker()
        qtbot.waitUntil(fetch_entered.is_set, timeout=5000)
        panel._stop_monitoring()
        assert not panel.monitoring and panel._monitor_stop_pending and panel.is_busy()
        panel.on_instrument_connected(True)
        assert not panel.monitor_btn.isEnabled() and all(not cb.isEnabled() for cb in panel.detector_cbs)
        dev_ok.set_detector_array_calls.clear()
        panel._detector_selection_changed()
        assert dev_ok.set_detector_array_calls == []
        release_fetch.set()
        qtbot.waitUntil(lambda: finished == [True], timeout=5000)
        assert not panel._monitor_stop_pending and not panel.is_busy() and panel.monitor_btn.isEnabled()

        # Guard 5: _worker_shutdown_requested blocks writes.
        dev_ok.set_detector_array_calls.clear()
        panel.cleanup_worker_thread()
        qtbot.waitUntil(lambda: panel.shutdown_finished, timeout=3000)
        assert all(not cb.isEnabled() for cb in panel.detector_cbs)
        panel._detector_selection_changed()
        assert dev_ok.set_detector_array_calls == []
    finally:
        if "release_fetch" in locals():
            release_fetch.set()
        _close_histogram_panel(qtbot, panel)


@pytest.mark.parametrize("trigger", ["set_instrument_simulated", "set_connected_laser_input_other"])
def test_scan_panel_forced_stop_on_simulated_swap_and_input_switch(qtbot, monkeypatch, trigger):
    monkeypatch.setattr(ScanWorker, "_LASER_COMMAND_DELAY_MS", 0)
    entered, release = Event(), Event()

    class _BlockingScanCT400(NonSubclassProtocolCT400):
        @override
        def stop_scan(self) -> None:
            super().stop_scan()
            release.set()

        @override
        def scan_wait_end(self) -> ScanWaitResult:
            entered.set()
            assert release.wait(timeout=4.0)
            return ScanWaitResult(1, "User stopped scan") if self.stop_scan_calls else ScanWaitResult(0, "")

    device = _BlockingScanCT400(fail_disable=False)
    panel = CT400ControlPanel(ScanSettings(), device, AppConfig())
    qtbot.addWidget(panel)
    panel.set_instrument(device, simulated=False)
    panel.set_connected_laser_input(LaserInput.LI_1)
    panel.input_port.setCurrentIndex(panel.input_port.findData(LaserInput.LI_1))
    panel.initial_wl.setText("1550")
    panel.final_wl.setText("1551")
    panel.resolution.setText("10")
    panel.laser_power.setText("1")
    finished: list[bool] = []
    panel.operation_finished.connect(lambda: finished.append(True))
    try:
        panel._start_scan()
        qtbot.waitUntil(entered.is_set, timeout=5000)
        if trigger == "set_instrument_simulated":
            panel.set_instrument(DummyCT400(), simulated=True)
        else:
            panel.set_connected_laser_input(LaserInput.LI_2)
        assert panel._scan_stopping and not panel.scan_btn.isEnabled()
        qtbot.waitUntil(lambda: finished == [True] and not panel.scanning and panel.scan_thread is None, timeout=5000)
        assert device.stop_scan_calls == 1 and any(
            c[0] is LaserInput.LI_1 and c[1] is Enable.DISABLE for c in device.cmd_laser_calls
        )
        if trigger == "set_instrument_simulated":
            assert panel.scan_btn.isEnabled()
        else:
            assert not panel.scan_btn.isEnabled()
            panel.input_port.setCurrentIndex(panel.input_port.findData(LaserInput.LI_2))
            assert panel.scan_btn.isEnabled()
    finally:
        release.set()
        qtbot.waitUntil(lambda: not panel.scanning and panel.scan_thread is None, timeout=5000)


def test_mainwindow_shutdown_disables_and_closes_non_subclass_abstract_ct400(qtbot, monkeypatch, tmp_path):
    window = _make_window(qtbot, monkeypatch, tmp_path)
    device = NonSubclassProtocolCT400(fail_disable=False)
    assert not isinstance(device, CT400) and not hasattr(device, "handle")
    window._on_ct400_initialized(device)
    window._handle_ct400_connection_success("Connected", LaserInput.LI_2)
    _close_window(qtbot, window)
    assert any(
        c[0] is LaserInput.LI_2 and c[1] is Enable.DISABLE and c[2] == pytest.approx(1540.0)
        for c in device.cmd_laser_calls
    )
    assert device.close_calls == 1


# =============================================================================
# 3. CT400 PowerFetchWorker Retirement & Blocked Native Read Shutdown
# =============================================================================


def test_power_fetch_worker_missing_ct400_blocked_stop_and_read_error(qtbot, monkeypatch, _module_hist_panel):
    # Missing CT400 does not suppress later power fetch.
    w = PowerFetchWorker(None)
    errs, ready = QSignalSpy(w.error_occurred), QSignalSpy(w.data_ready)
    w.fetch_power()
    assert errs.count() == 1 and errs.at(0)[0] == "CT400 device is not available in worker."
    exp, calls = PowerData(pout=1.25, detectors={}), []
    w.ct400 = SimpleNamespace(get_all_powers=lambda: (calls.append(1), exp)[1])
    w.fetch_power()
    assert len(calls) == 1 and ready.count() == 1 and ready.at(0)[0] == exp

    # Stop visible during blocked read & discards queued fetch.
    p = _module_hist_panel
    p.set_instrument(DummyCT400(scan_duration=0), simulated=True)
    p.wavelength_input.setText("1550")
    p.laser_power.setText("1")
    entered, release, evs, delivered, finished = Event(), Event(), [], [], []

    def blocked_read():
        evs.append("read")
        entered.set()
        assert release.wait(5)
        evs.append("returned")
        return PowerData(1.0, {})

    def checked_cmd(_port, en, *_a):
        if en == Enable.DISABLE:
            assert release.is_set()
            evs.append("disable")

    monkeypatch.setattr(p.ct400, "get_all_powers", blocked_read)
    monkeypatch.setattr(p.ct400, "cmd_laser", checked_cmd)
    p.power_data_ready.connect(delivered.append)
    p.operation_finished.connect(lambda: finished.append(True))
    try:
        p._start_monitoring()
        p.timer.stop()
        p._request_power_fetch_from_worker()
        qtbot.waitUntil(entered.is_set)
        QMetaObject.invokeMethod(p.power_fetch_worker, "fetch_power", Qt.ConnectionType.QueuedConnection)
        try:
            p._stop_monitoring()
            p._stop_monitoring()
            assert not p.power_fetch_worker.is_worker_running() and evs == ["read"] and finished == []
            p._start_monitoring()
            assert not p.monitoring
        finally:
            release.set()
            qtbot.waitUntil(lambda: not p._monitor_stop_pending)
        assert evs == ["read", "returned", "disable"] and delivered == [] and finished == [True]

        # Read error (CT400Error & RuntimeError) releases monitor ownership once.
        messages = []
        monkeypatch.setattr(control_panel_module.QMessageBox, "critical", lambda *_a: messages.append(_a))
        for error in (CT400Error("disconnected"), RuntimeError("read failed")):
            finished.clear()
            messages.clear()
            monkeypatch.setattr(p.ct400, "get_all_powers", lambda e=error: (_ for _ in ()).throw(e))
            p._start_monitoring()
            p.timer.stop()
            p._request_power_fetch_from_worker()
            qtbot.waitUntil(lambda: finished == [True])
            assert len(messages) == 1 and not p.monitoring
            p._stop_monitoring()
            assert finished == [True]
    finally:
        p.power_data_ready.disconnect()
        p.operation_finished.disconnect()


@pytest.mark.parametrize("active", [False, True])
def test_monitor_panel_close_waits_for_native_retirement(qtbot, active):
    panel = HistogramControlPanel(DummyCT400(scan_duration=0), make_in_memory_config())
    qtbot.addWidget(panel)
    panel.wavelength_input.setText("1550")
    panel.laser_power.setText("1")
    if active:
        panel._start_monitoring()
    event = QCloseEvent()
    panel.closeEvent(event)
    assert not event.isAccepted()
    panel.cleanup_worker_thread()
    qtbot.waitUntil(lambda: panel.shutdown_finished)
    assert not shiboken6.isValid(panel.power_fetch_thread) or not panel.power_fetch_thread.isRunning()
    panel.closeEvent(event)
    assert event.isAccepted()


def test_mainwindow_close_retains_device_until_blocked_read_retires(qtbot, monkeypatch, tmp_path):
    w = build_test_mainwindow(
        qtbot,
        monkeypatch,
        settings_path=tmp_path / "m.ini",
        stub_monitor_thread=False,
        show=True,
    )
    dev = DummyCT400(scan_duration=0)
    w._on_ct400_initialized(dev)
    w.is_ct400_connected_state = True
    p = w.histogram_control
    p.wavelength_input.setText("1550")
    p.laser_power.setText("1")
    p.input_port.setCurrentIndex(p.input_port.findData(LaserInput.LI_4))
    entered, release, evs = Event(), Event(), []

    def on_cmd(port, en, *_a):
        if en == Enable.DISABLE:
            assert evs == ["r"] and port == LaserInput.LI_4
            evs.append("d")

    monkeypatch.setattr(
        dev, "get_all_powers", lambda: (entered.set(), release.wait(5), evs.append("r"), PowerData(1, {}))[3]
    )
    monkeypatch.setattr(dev, "cmd_laser", on_cmd)
    monkeypatch.setattr(dev, "close", lambda: evs.append("c") if p.shutdown_finished else pytest.fail("not finished"))
    p._start_monitoring()
    p.timer.stop()
    p._request_power_fetch_from_worker()
    qtbot.waitUntil(entered.is_set)
    try:
        assert not w.close() and not w.close() and w.isVisible() and not w._shutdown_complete
        assert evs == [] and p.power_fetch_thread.isRunning()
    finally:
        release.set()
        qtbot.waitUntil(lambda: w._shutdown_complete)
    assert evs == ["r", "d", "c"] and not w.isVisible()
