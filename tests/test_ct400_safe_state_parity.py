"""Regression coverage for Wave 0 PR-03: CT400 safe-state parity, forced-stop disable,
non-simulated AbstractCT400 safety_issue capability, and Monitor detector guards.

Strictly software-only: zero physical hardware access and zero simulated cameras.
"""

from __future__ import annotations

from threading import Event, Thread
from types import SimpleNamespace
from typing import override

import numpy as np
import pytest
from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QMessageBox

import ui.control_panel as control_panel_module
import ui.main_window as main_window_module
from app_settings import AppSettings
from config_model import AppConfig
from hardware.alignment_worker import AlignmentSettings, AlignmentWorker
from hardware.ct400 import CT400, CT400CommunicationError
from hardware.ct400_types import (
    Detector,
    Enable,
    LaserInput,
    LaserSource,
    PowerData,
    ScanWaitResult,
)
from hardware.dummy_ct400 import DummyCT400
from hardware.interfaces import AbstractCT400, CT400SafetyIssue, is_non_simulated_ct400, is_simulated_ct400
from logic.device_lease_registry import DeviceResource, LeaseState
from logic.scan_settings import ScanSettings
from ui.alignment_panel import AlignmentPanel
from ui.control_panel import CT400ControlPanel, HistogramControlPanel, ScanWorker
from ui.main_window import CT400OperationState, CT400Status, MainWindow


class _NonSubclassAbstractCT400(AbstractCT400):
    """Strict AbstractCT400 test double (NOT a CT400 subclass and NOT DummyCT400)."""

    def __init__(self, *, fail_disable: bool = False, fail_disable_on_call: int | None = None):
        self.fail_disable = fail_disable
        self.fail_disable_on_call = fail_disable_on_call
        self.disable_attempts = 0
        self.cmd_laser_calls: list[tuple[LaserInput, Enable, float, float]] = []
        self.set_detector_array_calls: list[tuple[Enable, Enable, Enable, Enable]] = []
        self.set_laser_calls: list[dict[str, object]] = []
        self.stop_scan_calls = 0
        self.close_calls = 0

    @override
    def is_connected(self) -> bool:
        return True

    @override
    def set_laser(
        self,
        laser_input: LaserInput,
        enable: Enable,
        gpib_address: int,
        laser_type: LaserSource,
        min_wavelength: float,
        max_wavelength: float,
        speed: int,
    ) -> None:
        self.set_laser_calls.append(
            {
                "laser_input": laser_input,
                "enable": enable,
                "gpib_address": gpib_address,
                "laser_type": laser_type,
                "min_wavelength": min_wavelength,
                "max_wavelength": max_wavelength,
                "speed": speed,
            }
        )

    @override
    def cmd_laser(
        self,
        laser_input: LaserInput,
        enable: Enable,
        wavelength: float,
        power: float,
    ) -> None:
        self.cmd_laser_calls.append((laser_input, enable, wavelength, power))
        if enable is Enable.DISABLE:
            self.disable_attempts += 1
            if self.fail_disable_on_call is not None:
                if self.disable_attempts == self.fail_disable_on_call:
                    raise CT400CommunicationError("simulated targeted CmdLaser(DISABLE) failure")
            elif self.fail_disable:
                raise CT400CommunicationError("simulated CmdLaser(DISABLE) failure")

    @override
    def set_sampling_res(self, resolution_pm: int) -> None:
        return None

    @override
    def set_detector_array(self, det2: Enable, det3: Enable, det4: Enable, ext: Enable) -> None:
        self.set_detector_array_calls.append((det2, det3, det4, ext))

    @override
    def set_external_synchronization(self, enable: Enable) -> None:
        return None

    @override
    def set_scan(self, laser_power: float, min_wavelength: float, max_wavelength: float) -> None:
        return None

    @override
    def start_scan(self) -> None:
        return None

    @override
    def stop_scan(self) -> None:
        self.stop_scan_calls += 1

    @override
    def scan_wait_end(self) -> ScanWaitResult:
        return ScanWaitResult(0, "")

    @override
    def get_data_points(self, dets_used: list[Detector]) -> tuple[np.ndarray, np.ndarray]:
        wavelengths = np.array([1550.0, 1550.5, 1551.0])
        powers = np.full((len(dets_used), len(wavelengths)), -25.0)
        return wavelengths, powers

    @override
    def get_all_powers(self) -> PowerData:
        return PowerData(
            pout=-20.0,
            detectors={
                Detector.DE_1: -30.0,
                Detector.DE_2: -40.0,
                Detector.DE_3: -50.0,
                Detector.DE_4: -60.0,
            },
        )

    @override
    def close(self) -> None:
        self.close_calls += 1


class _SimulatedAbstractCT400(_NonSubclassAbstractCT400):
    """Custom simulated AbstractCT400 double declaring is_simulated=True."""

    @property
    @override
    def is_simulated(self) -> bool:
        return True


class _ReadyAlignmentPiezo:
    VOLTS_PER_NM = 0.0037

    def __init__(self, port: str):
        self.port = port
        self._v = {"x": 37.5, "y": 37.5, "z": 37.5}

    def is_connected(self) -> bool:
        return True

    def disconnect(self) -> None:
        return None

    def get_min_voltage(self, _axis: str) -> float:
        return 0.0

    def get_max_voltage(self, _axis: str) -> float:
        return 75.0

    def get_voltage(self, axis: str) -> float:
        return self._v[axis]

    def set_voltage(self, axis: str, voltage: float) -> None:
        self._v[axis] = max(0.0, min(75.0, float(voltage)))

    def move_nm(self, axis: str, distance_nm: float) -> None:
        self.set_voltage(axis, self.get_voltage(axis) + distance_nm * self.VOLTS_PER_NM)


def _ct400_lease_snapshot(window: MainWindow):
    return next(snap for snap in window.device_lease_registry.snapshot() if snap.resource is DeviceResource.CT400)


def _make_window(qtbot, monkeypatch, tmp_path) -> MainWindow:
    monkeypatch.setattr(MainWindow, "_begin_lazy_init", lambda _self: None)
    config = AppConfig.from_ini_dict({"Instruments": {"ct400_backend": "simulation"}})
    config.scan_defaults.input_port = 1
    config.scan_defaults.min_wavelength_nm = 1530.0
    config.scan_defaults.max_wavelength_nm = 1565.0
    config.scan_defaults.safe_parking_wavelength = 1540.0
    config.scan_defaults.laser_power = 1.0
    config.scan_defaults.power_unit = "mW"
    window = MainWindow(
        config,
        settings=AppSettings(QSettings(str(tmp_path / "prefs.ini"), QSettings.Format.IniFormat)),
    )
    qtbot.addWidget(window)
    window.show()
    return window


def _make_physical_ct400_double(*, fail_disable: bool = True) -> CT400:
    """Create a no-DLL CT400 subclass instance with configurable DISABLE failure."""

    class _FakePhysicalCT400(CT400):
        def __init__(self):
            self.handle = 101
            self.dll = SimpleNamespace(CT400_Close=lambda _handle: 0)
            self.fail_disable = fail_disable
            self.cmd_laser_calls: list[tuple[LaserInput, Enable, float, float]] = []
            self.set_laser_calls: list[dict[str, object]] = []

        @override
        def is_connected(self) -> bool:
            return True

        @override
        def set_laser(
            self,
            laser_input: LaserInput,
            enable: Enable,
            gpib_address: int,
            laser_type: LaserSource,
            min_wavelength: float,
            max_wavelength: float,
            speed: int,
        ) -> None:
            self.set_laser_calls.append({"laser_input": laser_input, "enable": enable})

        @override
        def cmd_laser(
            self,
            laser_input: LaserInput,
            enable: Enable,
            wavelength: float,
            power: float,
        ) -> None:
            self.cmd_laser_calls.append((laser_input, enable, wavelength, power))
            if enable is Enable.DISABLE and self.fail_disable:
                raise CT400CommunicationError("simulated CT400_CmdLaser(DISABLE) -1")

        @override
        def set_detector_array(self, det2: Enable, det3: Enable, det4: Enable, ext: Enable) -> None:
            return None

        @override
        def set_scan(self, laser_power: float, min_wavelength: float, max_wavelength: float) -> None:
            return None

        @override
        def set_sampling_res(self, resolution_pm: int) -> None:
            return None

        @override
        def start_scan(self) -> None:
            return None

        @override
        def stop_scan(self) -> None:
            return None

        @override
        def scan_wait_end(self) -> ScanWaitResult:
            return ScanWaitResult(0, "")

        @override
        def get_data_points(self, dets_used: list[Detector]) -> tuple[np.ndarray, np.ndarray]:
            return np.array([1550.0, 1551.0]), np.full((len(dets_used), 2), -25.0)

        @override
        def get_output_power_resampled(self, num_points: int) -> np.ndarray:
            return np.zeros(num_points)

        @override
        def get_all_powers(self) -> PowerData:
            return PowerData(
                pout=-20.0,
                detectors={
                    Detector.DE_1: -30.0,
                    Detector.DE_2: -40.0,
                    Detector.DE_3: -50.0,
                    Detector.DE_4: -60.0,
                },
            )

        @override
        def close(self) -> None:
            self.handle = None

    return _FakePhysicalCT400()


def _install_fake_pool(monkeypatch) -> list[Thread]:
    threads: list[Thread] = []

    class _FakePool:
        def start(self, worker):
            thread = Thread(target=worker.run)
            threads.append(thread)
            thread.start()

    monkeypatch.setattr(main_window_module, "QThreadPool", SimpleNamespace(globalInstance=lambda: _FakePool()))
    return threads


def _close_window(qtbot, window: MainWindow) -> None:
    window._ct400_error_reset_timer.stop()
    window.close()
    qtbot.waitUntil(lambda: window._shutdown_complete, timeout=5000)


def _close_histogram_panel(qtbot, panel: HistogramControlPanel) -> None:
    panel.cleanup_worker_thread()
    qtbot.waitUntil(lambda: panel.shutdown_finished, timeout=3000)


def _assert_quarantined_and_recover(qtbot, monkeypatch, window: MainWindow, device, expected_owner: str) -> None:
    """Assert full CT400 quarantine invariants, blocked starts, and clean operator recovery."""
    snap = _ct400_lease_snapshot(window)
    assert snap.state is LeaseState.UNCERTAIN
    assert snap.owner == expected_owner
    assert window._ct400_scan_state_uncertain is True
    assert window._ct400_visual_state is CT400Status.SCAN_STATE_UNCERTAIN
    assert window._ct400_operation_state is CT400OperationState.IDLE
    assert window._ct400_connected_laser_input is None
    assert window._ct400_cleanup_laser_input is LaserInput.LI_1
    assert not window._ct400_lease_available_for_new_operation()
    assert not window.control_panel.scan_btn.isEnabled()
    assert not window.histogram_control.monitor_btn.isEnabled()
    assert not window.alignment_tab.align_button.isEnabled()
    assert not window.alignment_tab.spiral_align_button.isEnabled()
    assert not window.alignment_tab.map_button.isEnabled()
    assert window.ct400_connect_action.isEnabled()
    assert "Recovery" in window.ct400_connect_action.text()

    # Programmatic start attempts across all three owners must remain blocked.
    calls_before = len(device.cmd_laser_calls)
    window.control_panel._start_scan()
    window.histogram_control._start_monitoring()
    window.alignment_tab.toggle_alignment(True)
    assert len(device.cmd_laser_calls) == calls_before
    assert not window.control_panel.scanning
    assert not window.histogram_control.monitoring
    assert window.alignment_tab._active_mode is None

    # Operator recovery step 1: recovery disconnect succeeds -> RECOVERY_CONFIRMATION_REQUIRED.
    device.fail_disable = False
    threads = _install_fake_pool(monkeypatch)
    try:
        window.ct400_connect_action.trigger()
        qtbot.waitUntil(lambda: window._ct400_recovery_disconnect_completed, timeout=3000)
        qtbot.waitUntil(lambda: window._ct400_operation_state is CT400OperationState.IDLE, timeout=3000)
        for thread in threads:
            thread.join(timeout=3)
        assert _ct400_lease_snapshot(window).state is LeaseState.UNCERTAIN
        assert window._ct400_visual_state is CT400Status.RECOVERY_CONFIRMATION_REQUIRED

        # Operator recovery step 2: explicit safe-state confirmation clears quarantine and lease.
        monkeypatch.setattr(
            main_window_module.QMessageBox,
            "question",
            lambda *_args, **_kwargs: main_window_module.QMessageBox.StandardButton.Yes,
        )
        window.ct400_connect_action.trigger()
        assert not window._ct400_scan_state_uncertain
        assert not window._ct400_recovery_disconnect_completed
        assert window._ct400_operation_lease is None
        clean_snap = _ct400_lease_snapshot(window)
        assert clean_snap.owner is None
        assert clean_snap.state is None
        assert window._ct400_visual_state is CT400Status.DISCONNECTED
        assert window._ct400_lease_available_for_new_operation()

        # Reconnecting after recovery restores Scan, Monitor, and Alignment availability.
        window._handle_ct400_connection_success("Reconnected", LaserInput.LI_1)
        assert window.control_panel.scan_btn.isEnabled()
        assert window.histogram_control.monitor_btn.isEnabled()
        assert window.alignment_tab.align_button.isEnabled()
    finally:
        for thread in threads:
            thread.join(timeout=3)


# ---------------------------------------------------------------------------
# 1. Power Monitor & Auto-Alignment safe-state quarantine parity (IOP-002)
# ---------------------------------------------------------------------------


def test_power_monitor_failed_disable_quarantines_ct400_and_recovers(qtbot, monkeypatch, tmp_path):
    window = _make_window(qtbot, monkeypatch, tmp_path)
    monkeypatch.setattr(control_panel_module.QMessageBox, "warning", lambda *_a, **_kw: QMessageBox.StandardButton.Ok)
    device = _make_physical_ct400_double(fail_disable=True)
    window.piezo_left = _ReadyAlignmentPiezo("LEFT")
    window.piezo_right = _ReadyAlignmentPiezo("RIGHT")
    window._on_ct400_initialized(device)
    for panel in (window.control_panel, window.histogram_control):
        panel.input_port.setCurrentIndex(panel.input_port.findData(LaserInput.LI_1))
    window.alignment_tab.input_port_combo.setCurrentIndex(window.alignment_tab.input_port_combo.findData(1))
    window._handle_ct400_connection_success("Connected", LaserInput.LI_1)

    panel = window.histogram_control
    panel.wavelength_input.setText("1550")
    panel.laser_power.setText("1")
    try:
        panel._start_monitoring()
        assert panel.monitoring is True
        assert window._ct400_operation_state is CT400OperationState.MONITORING
        assert _ct400_lease_snapshot(window).state is LeaseState.RESERVED

        panel._stop_monitoring()
        qtbot.waitUntil(lambda: window._ct400_operation_state is CT400OperationState.IDLE, timeout=5000)

        assert any(call[1] is Enable.DISABLE for call in device.cmd_laser_calls)
        _assert_quarantined_and_recover(qtbot, monkeypatch, window, device, expected_owner="ct400-monitoring")
    finally:
        _close_window(qtbot, window)


def test_alignment_failed_disable_quarantines_ct400_and_recovers(qtbot, monkeypatch, tmp_path):
    window = _make_window(qtbot, monkeypatch, tmp_path)
    monkeypatch.setattr(QMessageBox, "information", lambda *_a, **_kw: QMessageBox.StandardButton.Ok)
    monkeypatch.setattr(QMessageBox, "warning", lambda *_a, **_kw: QMessageBox.StandardButton.Ok)
    monkeypatch.setattr(QMessageBox, "critical", lambda *_a, **_kw: QMessageBox.StandardButton.Ok)

    device = _make_physical_ct400_double(fail_disable=True)
    window.piezo_left = _ReadyAlignmentPiezo("LEFT")
    window.piezo_right = _ReadyAlignmentPiezo("RIGHT")
    window._on_ct400_initialized(device)
    for panel in (window.control_panel, window.histogram_control):
        panel.input_port.setCurrentIndex(panel.input_port.findData(LaserInput.LI_1))
    align = window.alignment_tab
    align.input_port_combo.setCurrentIndex(align.input_port_combo.findData(1))
    align.wavelength_input.setText("1550")
    align.power_input.setText("1")
    align.iterations_spin.setValue(1)
    align.avg_spin.setValue(1)
    align.top_coupling_cb.setChecked(True)
    window._handle_ct400_connection_success("Connected", LaserInput.LI_1)

    finished = Event()
    align.operation_finished.connect(finished.set)
    # Zero settling time keeps the real worker thread deterministic and fast.
    orig_settings = align._alignment_settings

    def fast_settings():
        settings = orig_settings()
        settings.settling_time_ms = 0
        return settings

    monkeypatch.setattr(align, "_alignment_settings", fast_settings)
    try:
        assert align.align_button.isEnabled()
        align.align_button.setChecked(True)
        align.toggle_alignment(True)
        assert window._ct400_operation_state is CT400OperationState.ALIGNMENT
        assert _ct400_lease_snapshot(window).state is LeaseState.RESERVED

        qtbot.waitUntil(finished.is_set, timeout=5000)
        qtbot.waitUntil(lambda: window._ct400_operation_state is CT400OperationState.IDLE, timeout=5000)

        assert any(call[1] is Enable.DISABLE for call in device.cmd_laser_calls)
        assert align.safety_issue() is not None
        assert align.safety_issue().source == "alignment"
        _assert_quarantined_and_recover(qtbot, monkeypatch, window, device, expected_owner="ct400-alignment")

        # Post-recovery (before any new begin_operation()): worker & panel safety state
        # must be completely cleared so an operation_finished signal cannot re-quarantine CT400.
        assert align.safety_issue() is None
        assert align.alignment_worker is not None
        assert align.alignment_worker.recovery_required is False
        assert align.alignment_worker.safety_issue() is None
        align.operation_finished.emit()
        assert window._ct400_scan_state_uncertain is False
        assert _ct400_lease_snapshot(window).state is None
        assert align.align_button.isEnabled()
    finally:
        _close_window(qtbot, window)


def test_alignment_worker_emits_safety_uncertain_before_operation_finished_and_skips_dummy():
    dev = _NonSubclassAbstractCT400(fail_disable=True)
    left, right = _ReadyAlignmentPiezo("LEFT"), _ReadyAlignmentPiezo("RIGHT")
    worker = AlignmentWorker(dev, left, right)
    events: list[str] = []
    issues: list[CT400SafetyIssue] = []
    worker.safety_uncertain.connect(lambda issue: (events.append("safety_uncertain"), issues.append(issue)))
    worker.error_occurred.connect(lambda _msg: events.append("error_occurred"))
    worker.operation_finished.connect(lambda: events.append("operation_finished"))

    settings = AlignmentSettings(
        laser_wavelength_nm=1550.0,
        laser_power=1.0,
        power_unit="mW",
        input_port=1,
        iterations=1,
        step_nm=100.0,
        samples_per_point=1,
        coupling_type="top",
        settling_time_ms=0,
    )
    worker.begin_operation()
    worker.run_alignment(settings)

    assert worker.recovery_required is True
    assert worker.safety_issue() is not None
    assert len(issues) == 1
    assert issues[0].device is dev
    assert issues[0].laser_input is LaserInput.LI_1
    assert issues[0].cleanup_failed is True
    assert issues[0].source == "alignment"
    assert events.index("safety_uncertain") < events.index("operation_finished")

    worker.clear_safety_issue()
    assert worker.recovery_required is False
    assert worker.safety_issue() is None

    # DummyCT400 remains simulated and does not trigger physical quarantine.
    dummy = DummyCT400(scan_duration=0.0)

    def fail_dummy_disable(laser_input, enable, wavelength, power):
        if enable is Enable.DISABLE:
            raise CT400CommunicationError("simulated dummy disable error")

    dummy.cmd_laser = fail_dummy_disable  # type: ignore[method-assign]
    sim_worker = AlignmentWorker(dummy, left, right)
    sim_issues: list[object] = []
    sim_worker.safety_uncertain.connect(sim_issues.append)
    sim_worker.begin_operation()
    sim_worker.run_alignment(settings)
    assert sim_worker.recovery_required is False
    assert sim_worker.safety_issue() is None
    assert sim_issues == []


def test_standalone_alignment_panel_quarantines_after_disable_failure(qtbot, monkeypatch):
    monkeypatch.setattr(QMessageBox, "information", lambda *_a, **_kw: QMessageBox.StandardButton.Ok)
    monkeypatch.setattr(QMessageBox, "warning", lambda *_a, **_kw: QMessageBox.StandardButton.Ok)
    monkeypatch.setattr(QMessageBox, "critical", lambda *_a, **_kw: QMessageBox.StandardButton.Ok)
    dev = _NonSubclassAbstractCT400(fail_disable=True)
    panel = AlignmentPanel(None, None, None)
    qtbot.addWidget(panel)
    panel.set_hardware(dev, _ReadyAlignmentPiezo("LEFT"), _ReadyAlignmentPiezo("RIGHT"))
    panel.wavelength_input.setText("1550")
    panel.power_input.setText("1")
    panel.iterations_spin.setValue(1)
    panel.avg_spin.setValue(1)
    panel.top_coupling_cb.setChecked(True)

    # Simulate standalone owner state transitions.
    panel.operation_started.connect(lambda: panel.set_ct400_operation_state("ALIGNMENT"))
    finished = Event()
    issues: list[CT400SafetyIssue] = []
    panel.alignment_safety_uncertain.connect(issues.append)
    panel.operation_finished.connect(lambda: (panel.set_ct400_operation_state("IDLE"), finished.set()))
    orig_settings = panel._alignment_settings

    def fast_settings():
        settings = orig_settings()
        settings.settling_time_ms = 0
        return settings

    monkeypatch.setattr(panel, "_alignment_settings", fast_settings)
    try:
        panel.align_button.setChecked(True)
        panel.toggle_alignment(True)
        qtbot.waitUntil(finished.is_set, timeout=5000)

        assert len(issues) == 1
        assert panel._safety_quarantined is True
        assert not panel.align_button.isEnabled()
        assert not panel.spiral_align_button.isEnabled()
        assert not panel.map_button.isEnabled()
    finally:
        panel.cleanup()


# ---------------------------------------------------------------------------
# 2. Non-CT400-subclass AbstractCT400 capability gate (IOP-046)
# ---------------------------------------------------------------------------


def test_scan_worker_safety_issue_uses_non_simulated_capability_not_ct400_subclass(qtbot, monkeypatch, tmp_path):
    monkeypatch.setattr(ScanWorker, "_LASER_COMMAND_DELAY_MS", 0)
    monkeypatch.setattr(control_panel_module.QMessageBox, "critical", lambda *_a, **_kw: QMessageBox.StandardButton.Ok)
    monkeypatch.setattr(main_window_module.QMessageBox, "warning", lambda *_a, **_kw: QMessageBox.StandardButton.Ok)

    # Strict AbstractCT400 double (not isinstance(..., CT400)) must trigger quarantine.
    non_ct400 = _NonSubclassAbstractCT400(fail_disable_on_call=2)
    assert not isinstance(non_ct400, CT400)
    assert not isinstance(non_ct400, DummyCT400)
    assert is_non_simulated_ct400(non_ct400) is True
    assert is_simulated_ct400(non_ct400) is False

    worker = ScanWorker(non_ct400, 1550.0, 1551.0, 10, 1.0, LaserInput.LI_1)
    worker.do_scan()
    issue = worker.safety_issue()
    assert worker.recovery_required is True
    assert issue is not None
    assert issue.device is non_ct400
    assert issue.cleanup_failed is True
    assert issue.source == "scan"

    # Simulated AbstractCT400 double & DummyCT400 must NOT trigger quarantine.
    sim_double = _SimulatedAbstractCT400(fail_disable_on_call=2)
    assert is_simulated_ct400(sim_double) is True
    assert is_non_simulated_ct400(sim_double) is False
    sim_worker = ScanWorker(sim_double, 1550.0, 1551.0, 10, 1.0, LaserInput.LI_1)
    sim_worker.do_scan()
    assert sim_worker.recovery_required is True
    assert sim_worker.safety_issue() is None

    dummy = DummyCT400(scan_duration=0.0)
    assert is_simulated_ct400(dummy) is True
    assert is_non_simulated_ct400(dummy) is False

    # End-to-end MainWindow quarantine & recovery using the non-CT400 AbstractCT400 double.
    window = _make_window(qtbot, monkeypatch, tmp_path)
    window_double = _NonSubclassAbstractCT400(fail_disable_on_call=2)
    window.piezo_left = _ReadyAlignmentPiezo("LEFT")
    window.piezo_right = _ReadyAlignmentPiezo("RIGHT")
    window._on_ct400_initialized(window_double)
    for panel in (window.control_panel, window.histogram_control):
        panel.input_port.setCurrentIndex(panel.input_port.findData(LaserInput.LI_1))
    window.alignment_tab.input_port_combo.setCurrentIndex(window.alignment_tab.input_port_combo.findData(1))
    window._handle_ct400_connection_success("Connected", LaserInput.LI_1)
    window.control_panel.initial_wl.setText("1550")
    window.control_panel.final_wl.setText("1551")
    window.control_panel.resolution.setText("10")
    window.control_panel.laser_power.setText("1")
    window.control_panel.scan_data_ready.disconnect(window._handle_scan_data)
    try:
        window.control_panel._start_scan()
        qtbot.waitUntil(lambda: window._ct400_operation_state is CT400OperationState.IDLE, timeout=5000)
        qtbot.waitUntil(lambda: window.control_panel.scan_thread is None, timeout=5000)

        window_double.fail_disable_on_call = None
        _assert_quarantined_and_recover(qtbot, monkeypatch, window, window_double, expected_owner="ct400-scanning")
    finally:
        _close_window(qtbot, window)


# ---------------------------------------------------------------------------
# 3. Forced-stop CmdLaser(DISABLE) ordering on disconnect & auth revocation (IOP-002)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("trigger", ["on_instrument_connected_false", "set_connected_laser_input_none"])
def test_monitor_forced_stop_executes_cmd_laser_disable_before_clearing_state(qtbot, trigger):
    cfg = AppConfig.from_ini_dict(
        {
            "Instruments": {"ct400_backend": "simulation"},
            "ScanDefaults": {
                "safe_parking_wavelength": "1535.0",
                "laser_power": "2.0",
                "power_unit": "mW",
            },
        }
    )
    device = _NonSubclassAbstractCT400(fail_disable=False)
    panel = HistogramControlPanel(device, cfg)
    qtbot.addWidget(panel)
    panel.set_instrument(device, simulated=False)
    panel.set_connected_laser_input(LaserInput.LI_2)
    panel.input_port.setCurrentIndex(panel.input_port.findData(LaserInput.LI_2))
    panel.wavelength_input.setText("1550")
    panel.laser_power.setText("1")

    finished: list[bool] = []
    panel.operation_finished.connect(lambda: finished.append(True))
    try:
        panel._start_monitoring()
        assert panel.monitoring is True

        if trigger == "on_instrument_connected_false":
            panel.on_instrument_connected(False)
        else:
            panel.set_connected_laser_input(None)

        qtbot.waitUntil(lambda: finished == [True], timeout=5000)
        enables = [call for call in device.cmd_laser_calls if call[1] is Enable.ENABLE]
        disables = [call for call in device.cmd_laser_calls if call[1] is Enable.DISABLE]
        assert len(enables) == 1
        assert len(disables) == 1
        assert disables[0] == (LaserInput.LI_2, Enable.DISABLE, 1535.0, pytest.approx(2.0))
        assert panel.is_instrument_connected is False
    finally:
        _close_histogram_panel(qtbot, panel)


def test_monitor_forced_stop_failed_disable_still_emits_safety_uncertain(qtbot, monkeypatch):
    monkeypatch.setattr(control_panel_module.QMessageBox, "warning", lambda *_a, **_kw: QMessageBox.StandardButton.Ok)
    device = _NonSubclassAbstractCT400(fail_disable=True)
    panel = HistogramControlPanel(device, AppConfig())
    qtbot.addWidget(panel)
    panel.set_instrument(device, simulated=False)
    panel.set_connected_laser_input(LaserInput.LI_1)
    panel.input_port.setCurrentIndex(panel.input_port.findData(LaserInput.LI_1))
    panel.wavelength_input.setText("1550")
    panel.laser_power.setText("1")

    issues: list[CT400SafetyIssue] = []
    finished: list[bool] = []
    panel.monitor_safety_uncertain.connect(issues.append)
    panel.operation_finished.connect(lambda: finished.append(True))
    try:
        panel._start_monitoring()
        panel.on_instrument_connected(False)
        qtbot.waitUntil(lambda: finished == [True], timeout=5000)
        assert len(issues) == 1
        assert issues[0].source == "monitor"
        assert issues[0].laser_input is LaserInput.LI_1
        assert panel._safety_quarantined is True
        assert not panel.monitor_btn.isEnabled()
    finally:
        _close_histogram_panel(qtbot, panel)


# ---------------------------------------------------------------------------
# 4. HistogramControlPanel._detector_selection_changed() guards (IOP-038C)
# ---------------------------------------------------------------------------


def test_detector_selection_changed_blocks_hardware_writes_across_all_guards(qtbot):
    device = _NonSubclassAbstractCT400(fail_disable=False)
    panel = HistogramControlPanel(device, AppConfig())
    qtbot.addWidget(panel)
    panel.set_instrument(device, simulated=False)
    panel.set_connected_laser_input(LaserInput.LI_1)
    panel.input_port.setCurrentIndex(panel.input_port.findData(LaserInput.LI_1))
    lease_allowed = True
    panel.set_lease_start_authorizer(lambda: lease_allowed)
    try:
        # Authorized idle state: checkboxes enabled and writes reach CT400.
        assert all(cb.isEnabled() for cb in panel.detector_cbs)
        device.set_detector_array_calls.clear()
        panel.detector_cbs[1].setChecked(False)
        assert len(device.set_detector_array_calls) == 1

        # 1. _calibration_blocked disables checkboxes and blocks programmatic calls.
        device.set_detector_array_calls.clear()
        panel.set_calibration_blocked(True)
        assert all(not cb.isEnabled() for cb in panel.detector_cbs)
        panel.detector_cbs[1].setChecked(True)
        panel._detector_selection_changed()
        assert device.set_detector_array_calls == []

        # Clearing calibration block restores checkbox enabled state.
        panel.set_calibration_blocked(False)
        assert all(cb.isEnabled() for cb in panel.detector_cbs)

        # 2. Disallowed lease blocks set_detector_array().
        device.set_detector_array_calls.clear()
        lease_allowed = False
        panel._detector_selection_changed()
        assert device.set_detector_array_calls == []
        lease_allowed = True

        # 3. Unauthorized input port blocks set_detector_array().
        device.set_detector_array_calls.clear()
        panel.input_port.setCurrentIndex(panel.input_port.findData(LaserInput.LI_2))
        panel._detector_selection_changed()
        assert device.set_detector_array_calls == []
        panel.input_port.setCurrentIndex(panel.input_port.findData(LaserInput.LI_1))

        # 4. Non-IDLE CT400 operation state disables checkboxes and blocks writes.
        device.set_detector_array_calls.clear()
        panel.set_ct400_operation_state("SCANNING")
        assert all(not cb.isEnabled() for cb in panel.detector_cbs)
        panel._detector_selection_changed()
        assert device.set_detector_array_calls == []
        panel.set_ct400_operation_state("IDLE")

        # 5. _worker_shutdown_requested disables checkboxes and blocks writes.
        device.set_detector_array_calls.clear()
        panel.cleanup_worker_thread()
        qtbot.waitUntil(lambda: panel.shutdown_finished, timeout=3000)
        assert all(not cb.isEnabled() for cb in panel.detector_cbs)
        panel._detector_selection_changed()
        assert device.set_detector_array_calls == []
    finally:
        _close_histogram_panel(qtbot, panel)


# ---------------------------------------------------------------------------
# 5. DeepInvestigator PR-03 edge-case regressions (2.2, 2.7, 2.9)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("trigger", ["set_instrument_simulated", "set_connected_laser_input_other"])
def test_monitor_forced_stop_on_simulated_swap_and_input_switch(qtbot, trigger):
    """2.2: Swapping a busy physical monitor to simulated or another input must disable the old laser."""
    cfg = AppConfig.from_ini_dict(
        {
            "Instruments": {"ct400_backend": "simulation"},
            "ScanDefaults": {
                "safe_parking_wavelength": "1535.0",
                "laser_power": "2.0",
                "power_unit": "mW",
            },
        }
    )
    device = _NonSubclassAbstractCT400(fail_disable=False)
    panel = HistogramControlPanel(device, cfg)
    qtbot.addWidget(panel)
    panel.set_instrument(device, simulated=False)
    panel.set_connected_laser_input(LaserInput.LI_1)
    panel.input_port.setCurrentIndex(panel.input_port.findData(LaserInput.LI_1))
    panel.wavelength_input.setText("1550")
    panel.laser_power.setText("1")

    finished: list[bool] = []
    panel.operation_finished.connect(lambda: finished.append(True))
    try:
        panel._start_monitoring()
        assert panel.monitoring is True

        if trigger == "set_instrument_simulated":
            panel.set_instrument(DummyCT400(), simulated=True)
        else:
            panel.set_connected_laser_input(LaserInput.LI_2)

        qtbot.waitUntil(lambda: finished == [True], timeout=5000)
        disables = [call for call in device.cmd_laser_calls if call[1] is Enable.DISABLE]
        assert len(disables) == 1
        assert disables[0] == (LaserInput.LI_1, Enable.DISABLE, 1535.0, pytest.approx(2.0))
        assert panel.monitoring is False
        assert panel._monitor_stop_pending is False
        assert panel.is_busy() is False
    finally:
        _close_histogram_panel(qtbot, panel)


@pytest.mark.parametrize("trigger", ["set_instrument_simulated", "set_connected_laser_input_other"])
def test_scan_panel_forced_stop_on_simulated_swap_and_input_switch(qtbot, monkeypatch, trigger):
    """2.2: Swapping a busy physical scan panel to simulated or another input must stop the active scan."""
    monkeypatch.setattr(ScanWorker, "_LASER_COMMAND_DELAY_MS", 0)
    entered = Event()
    release = Event()

    class _BlockingScanCT400(_NonSubclassAbstractCT400):
        @override
        def stop_scan(self) -> None:
            super().stop_scan()
            release.set()

        @override
        def scan_wait_end(self) -> ScanWaitResult:
            entered.set()
            assert release.wait(timeout=4.0)
            if self.stop_scan_calls:
                return ScanWaitResult(1, "User stopped scan")
            return ScanWaitResult(0, "")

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
        assert panel.scanning is True

        if trigger == "set_instrument_simulated":
            panel.set_instrument(DummyCT400(), simulated=True)
        else:
            panel.set_connected_laser_input(LaserInput.LI_2)

        assert panel._scan_stopping is True
        assert not panel.scan_btn.isEnabled()
        qtbot.waitUntil(lambda: finished == [True], timeout=5000)
        qtbot.waitUntil(lambda: not panel.scanning and panel.scan_thread is None, timeout=5000)
        assert device.stop_scan_calls == 1
        assert any(call[0] is LaserInput.LI_1 and call[1] is Enable.DISABLE for call in device.cmd_laser_calls)
        if trigger == "set_instrument_simulated":
            assert panel.scan_btn.isEnabled()
        else:
            assert not panel.scan_btn.isEnabled()
            panel.input_port.setCurrentIndex(panel.input_port.findData(LaserInput.LI_2))
            assert panel.scan_btn.isEnabled()
    finally:
        release.set()
        qtbot.waitUntil(lambda: not panel.scanning and panel.scan_thread is None, timeout=5000)


def test_monitor_stop_pending_keeps_panel_busy_and_blocks_controls_and_detector_writes(qtbot):
    """2.7: While PowerFetchWorker is blocked in driver during stop, is_busy() stays True and controls stay locked."""
    fetch_entered = Event()
    release_fetch = Event()

    class _BlockingFetchCT400(_NonSubclassAbstractCT400):
        @override
        def get_all_powers(self) -> PowerData:
            fetch_entered.set()
            assert release_fetch.wait(timeout=4.0)
            return super().get_all_powers()

    device = _BlockingFetchCT400(fail_disable=False)
    panel = HistogramControlPanel(device, AppConfig())
    qtbot.addWidget(panel)
    panel.set_instrument(device, simulated=False)
    panel.set_connected_laser_input(LaserInput.LI_1)
    panel.input_port.setCurrentIndex(panel.input_port.findData(LaserInput.LI_1))
    panel.wavelength_input.setText("1550")
    panel.laser_power.setText("1")

    finished: list[bool] = []
    panel.operation_finished.connect(lambda: finished.append(True))
    try:
        panel._start_monitoring()
        panel._request_power_fetch_from_worker()
        qtbot.waitUntil(fetch_entered.is_set, timeout=5000)

        panel._stop_monitoring()
        assert panel.monitoring is False
        assert panel._monitor_stop_pending is True
        assert panel.is_busy() is True

        # Re-running on_instrument_connected(True) while stop is pending must not re-enable controls.
        panel.on_instrument_connected(True)
        assert not panel.monitor_btn.isEnabled()
        assert all(not widget.isEnabled() for widget in panel._get_configurable_widgets())
        assert all(not cb.isEnabled() for cb in panel.detector_cbs)

        # Programmatic detector toggle during _monitor_stop_pending must emit zero hardware writes.
        device.set_detector_array_calls.clear()
        panel.detector_cbs[1].setChecked(False)
        panel._detector_selection_changed()
        assert device.set_detector_array_calls == []

        release_fetch.set()
        qtbot.waitUntil(lambda: finished == [True], timeout=5000)
        assert panel._monitor_stop_pending is False
        assert panel.is_busy() is False
        assert panel.monitor_btn.isEnabled()
        assert all(cb.isEnabled() for cb in panel.detector_cbs)
        assert any(call[1] is Enable.DISABLE for call in device.cmd_laser_calls)
    finally:
        release_fetch.set()
        _close_histogram_panel(qtbot, panel)


def test_mainwindow_shutdown_disables_and_closes_non_subclass_abstract_ct400(qtbot, monkeypatch, tmp_path):
    """2.9: MainWindow._release_ct400_for_shutdown must disable and close non-CT400-subclass AbstractCT400 doubles."""
    window = _make_window(qtbot, monkeypatch, tmp_path)
    device = _NonSubclassAbstractCT400(fail_disable=False)
    assert not isinstance(device, CT400)
    assert not hasattr(device, "handle")
    window._on_ct400_initialized(device)
    window._handle_ct400_connection_success("Connected", LaserInput.LI_2)

    _close_window(qtbot, window)

    assert any(
        call[0] is LaserInput.LI_2 and call[1] is Enable.DISABLE and call[2] == pytest.approx(1540.0)
        for call in device.cmd_laser_calls
    )
    assert device.close_calls == 1
