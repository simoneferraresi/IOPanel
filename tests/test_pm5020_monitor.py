"""PM5020 monitor panel, worker serialization/shutdown, quarantine recovery, preferences, and trace export UI tests."""

from __future__ import annotations

import math
import threading
from contextlib import ExitStack
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import numpy as np
import pytest
from PySide6.QtCore import QCoreApplication, QLocale, QSettings, QSignalBlocker, QThread, QTimer
from PySide6.QtGui import QDoubleValidator
from PySide6.QtTest import QSignalSpy
from PySide6.QtWidgets import QMessageBox
from shiboken6 import isValid

import logic.pm5020_monitor as pm_monitor_mod
import logic.pm5020_sync_handoff as pm_handoff_mod
import ui.pm5020_panel as pm_mod
from app_settings import AppSettings
from hardware.dummy_ct400 import DummyCT400
from hardware.dummy_pm5020 import DummyPM5020
from hardware.pm5020 import TLPMXPM5020
from hardware.pm5020_types import ChannelConfig, PM5020State, PowerChannel, PowerReading
from logic.device_lease_registry import (
    DeviceBusyError,
    DeviceLeaseRegistry,
    DeviceRecoveryRequired,
    DeviceResource,
    LeaseState,
)
from logic.pm5020_monitor import ConfigurationRequest, PM5020MonitorWorker, convert_power, format_power
from logic.task_runner import TaskRunner
from tests.pure_helpers import FakeTLPMX, make_in_memory_config
from tests.qt_helpers import (
    build_test_mainwindow,
    cleanup_module_widget,
    make_settings,
    native_window_roots,
    stub_dialog_exec,
)
from ui.pm5020_panel import PM5020Panel
from ui.unsaved_prompts import suppress_unsaved_prompts

_EQ = np.testing.assert_array_equal


def _edit(field, text: str) -> None:
    field.setText(text)
    field.editingFinished.emit()


def _make_panel(qtbot=None, *, worker=None, settings=None, backend_mode="simulation", resource_name=""):
    panel = PM5020Panel(worker=worker, settings=settings, backend_mode=backend_mode, resource_name=resource_name)
    panel._configuration_timer.setInterval(0)
    if qtbot is not None:
        qtbot.addWidget(panel)
    return panel


def _worker_panel(qtbot, factory=None, **kw) -> PM5020Panel:
    w = PM5020MonitorWorker(simulator_factory=factory) if factory else PM5020MonitorWorker()
    return _make_panel(qtbot, worker=w, **kw)


def _until(qtbot, pred, ms: int = 2000) -> None:
    qtbot.waitUntil(pred, timeout=ms)


def _wait_ready(qtbot, panel: PM5020Panel, *, connect: bool = True, wait_cfg: bool = True) -> None:
    if connect:
        panel._connect()
    _until(qtbot, lambda: panel._backend_state is PM5020State.IDLE, 3000)
    if wait_cfg:
        _until(qtbot, lambda: panel._configuration_applied)


def _shutdown(qtbot, panel: PM5020Panel) -> None:
    panel.request_shutdown()
    _until(qtbot, lambda: panel.shutdown_finished, 3000)


def _reloaded(path) -> AppSettings:
    return AppSettings(QSettings(str(path), QSettings.Format.IniFormat))


def _record_offline(p: PM5020Panel, *samples: tuple[PowerChannel, float, float], finish: bool = True) -> None:
    p._on_monitoring_started(0, 1)
    for ch, watts, t_s in samples:
        p._on_reading(PowerReading.now(ch, watts), t_s)
    if finish:
        p._on_activity_state("Connected / idle")


def _reset_pm5020_panel(panel: PM5020Panel) -> None:
    panel.hide()
    panel._configuration_timer.stop()
    panel._redraw_timer.stop()
    for ch, default_wl, default_unit in ((panel.ch1, "1550.0", "mW"), (panel.ch2, "775.0", "nW")):
        with ExitStack() as stack:
            for w in (
                ch.enabled,
                ch.wavelength,
                ch.auto_range,
                ch.manual_range,
                ch.range_unit,
                ch.unit,
                ch.input_filter,
            ):
                stack.enter_context(QSignalBlocker(w))
            ch.enabled.setChecked(True)
            ch.wavelength.setText(default_wl)
            ch.auto_range.setChecked(True)
            ch.range_unit.setCurrentText("mW")
            ch._previous_range_unit = "mW"
            ch._set_range_validator("mW")
            ch.manual_range.setText("1")
            ch.manual_range.setEnabled(False)
            ch.range_unit.setEnabled(False)
            ch.unit.setCurrentText(default_unit)
            ch.input_filter.setChecked(False)
        ch.plot.setLabel("left", "Optical power", units=default_unit, siPrefixEnableRanges=())
        ch.plot.getAxis("left").enableAutoSIPrefix(False)
        ch._rendered_left_unit = default_unit
        ch.plot.getViewBox().enableAutoRange()
        ch.clear_history()

    with QSignalBlocker(panel.interval_unit), QSignalBlocker(panel.interval), QSignalBlocker(panel.history):
        panel.interval_unit.setCurrentText("s")
        panel._previous_interval_unit = "s"
        v = QDoubleValidator(0.25, 5.0, 3, panel.interval)
        v.setLocale(QLocale.c())
        panel.interval.setValidator(v)
        panel.interval.setText("1")
        panel.history.setCurrentIndex(0)

    panel.interval.setToolTip("Requested polling interval; actual acquisition rate depends on USB/instrument latency")
    panel._configuration_timer.setInterval(0)
    panel._redraw_timer.setInterval(20)
    panel._backend_state, panel._activity = PM5020State.DISCONNECTED, "Disconnected"
    panel._connection_generation = panel._next_connection_generation = 0
    panel._monitor_session_id = panel._settings_revision = 0
    panel._configuration_request_id = panel._interval_request_id = 0
    panel._pending_interval_request = None
    panel._in_flight_interval_requests.clear()
    panel._resuming_interval_ms = None
    panel._monitor_session = panel._paused = panel._configuration_applied = False
    panel._configuration_dirty = True
    panel._requested_interval_ms = panel._acknowledged_interval_ms = panel._starting_interval_ms = 1000
    panel._last_elapsed, panel._pending_configuration = 0.0, None
    panel._clear_trace_samples_buffer()
    panel._trace_configs, panel._pending_start_configs = (), ()
    panel._trace_started_at_utc = panel._trace_completed_at_utc = None
    panel._trace_recording_active = False
    panel._trace_initial_poll_ms = panel._trace_final_poll_ms = 1000
    panel._trace_session_generation = 0
    panel._saved_trace_generation = panel._export_trace_generation = None
    panel._trace_overflow_warned = False
    panel._last_save_tooltip_dropped = None
    panel.error_label.clear()
    panel.error_label.hide()
    panel._redraw_now()
    panel._redraw_pending = True
    panel._update_controls()


@pytest.fixture(scope="module")
def module_pm5020_panel(qapp, tmp_path_factory):
    previous_roots = native_window_roots(qapp)
    panel = _make_panel(settings=make_settings(tmp_path_factory.mktemp("pm5020-mod") / "settings.ini"))
    try:
        yield panel
    finally:
        cleanup_module_widget(panel, qapp, previous_roots)


@pytest.fixture
def shared_panel(module_pm5020_panel: PM5020Panel):
    original_settings = module_pm5020_panel.settings
    _reset_pm5020_panel(module_pm5020_panel)
    try:
        yield module_pm5020_panel
    finally:
        module_pm5020_panel.settings = original_settings
        _reset_pm5020_panel(module_pm5020_panel)


# =============================================================================
# 1. Power Unit Conversion & Formatting
# =============================================================================


def test_convert_power_formatting_and_invalid_units():
    for power_w, unit, expected in (
        (1.0, "W", 1.0),
        (1e-3, "mW", 1.0),
        (1e-6, "µW", 1.0),
        (1e-9, "nW", 1.0),
        (1e-3, "dBm", 0.0),
        (1e-6, "dBm", -30.0),
        (1e-15, "nW", 1e-6),
        (1e100, "mW", 1e103),
    ):
        assert convert_power(power_w, unit) == pytest.approx(expected)
    for bad in (0.0, -1.0, float("nan"), float("inf"), "invalid"):
        assert convert_power(bad, "dBm") is None and format_power(bad, "dBm") == "—"
    assert convert_power(1.0, "mW-ish") is None


# =============================================================================
# 2. Asynchronous Worker Thread, Serialization, Shutdown & Config Revisions
# =============================================================================


def test_simulator_panel_reads_plots_pause_resume_and_new_session_history_clearing(qtbot):
    created_on: list[int] = []
    lvls = {PowerChannel.CH1: 0.01, PowerChannel.CH2: 8e-7}
    worker = PM5020MonitorWorker(
        simulator_factory=lambda: (created_on.append(threading.get_ident()), DummyPM5020(power_levels_w=lvls))[1]
    )
    p = _make_panel(qtbot, worker=worker)
    p.show()
    readings = QSignalSpy(worker.reading_ready)
    _wait_ready(qtbot, p)
    assert created_on and created_on[0] != threading.get_ident()
    p.interval.setText("0.25")
    p._start()
    _until(qtbot, lambda: readings.count() >= 2, 3000)
    session_id, initial_history = p._monitor_session_id, len(p.ch1._rows)
    _edit(p.interval, "0.5")
    _until(qtbot, lambda: p._acknowledged_interval_ms == 500)
    assert p._monitor_session_id == session_id and len(p.ch1._rows) >= initial_history
    assert p.worker._timer is not None and p.worker._timer.thread() == p.task.worker_thread
    latest_req = p._interval_request_id
    _edit(p.interval, "0.1")
    p.interval_unit.setCurrentText("ms")
    assert p._interval_request_id == latest_req and p._acknowledged_interval_ms == 500
    _edit(p.interval, "1500")
    _until(qtbot, lambda: p._acknowledged_interval_ms == 1500)
    assert (p.ch1.reading_label.text(), p.ch2.reading_label.text()) == ("10", "800")
    _until(qtbot, lambda: not p._redraw_pending)
    assert p.ch1.curve.getData()[1][-1] == pytest.approx(10) and p.ch2.curve.getData()[1][-1] == pytest.approx(800)
    assert p.ch1.plot.getAxis("left").labelText == "Optical power" and p.ch1.plot.getAxis("left").labelUnits == "mW"

    # Pause/resume preserves history; stop retains it; second start clears prior session.
    assert p.pause_resume_button.text() == "Pause"
    p.pause_resume_button.click()
    _until(qtbot, lambda: p._paused)
    assert p.pause_resume_button.text() == "Resume"
    retained, req_count = len(p.ch1._rows), p._interval_request_id
    _edit(p.interval, "2000")
    assert p._interval_request_id == req_count
    resume_requests = QSignalSpy(p.resume_requested)
    p.pause_resume_button.click()
    _until(qtbot, lambda: not p._paused and len(p.ch1._rows) > retained and readings.count() >= 4)
    assert resume_requests.count() == 1 and resume_requests.at(0)[0] == 2000 and p.pause_resume_button.text() == "Pause"
    p.stop_requested.emit()
    _until(qtbot, lambda: not p._monitor_session)
    assert len(p.ch1._rows) > 0
    _edit(p.interval, "250")
    p._start()
    _until(qtbot, lambda: p._monitor_session and bool(p.ch1._rows))
    assert p.ch1._rows[0][0] < 0.1
    p.stop_requested.emit()
    _until(qtbot, lambda: not p._monitor_session)
    p._clear_history()
    assert not p.ch1._rows and not p.ch2._rows and p.ch1.reading_label.text() == "—"
    p._disconnect()
    _until(qtbot, lambda: p._backend_state is PM5020State.DISCONNECTED)
    _shutdown(qtbot, p)


def test_slow_simulated_reads_are_serialized_and_gui_remains_responsive(qtbot):
    active, max_active, lock, gui_ran = 0, 0, threading.Lock(), threading.Event()

    class SlowMeter(DummyPM5020):
        def read_power(self, channel):
            nonlocal active, max_active
            with lock:
                active += 1
                max_active = max(max_active, active)
            try:
                if not gui_ran.is_set():
                    gui_ran.wait(timeout=1.0)
                return super().read_power(channel)
            finally:
                with lock:
                    active -= 1

    p = _worker_panel(qtbot, SlowMeter)
    _wait_ready(qtbot, p)
    p.interval.setText("0.25")
    p._start()
    handled: list[bool] = []
    QTimer.singleShot(0, lambda: (handled.append(True), gui_ran.set()))
    _until(qtbot, lambda: bool(handled) and bool(p.ch2._rows), 3000)
    assert max_active == 1 and len(p.ch1._rows) <= 2400 and len(p.ch2._rows) <= 2400
    _shutdown(qtbot, p)


def test_shutdown_waits_for_blocked_fake_vendor_read_without_blocking_gui(qtbot):
    entered, release_read = threading.Event(), threading.Event()

    class BlockingMeter(DummyPM5020):
        def read_power(self, channel):
            entered.set()
            release_read.wait(timeout=2)
            return super().read_power(channel)

    p = _worker_panel(qtbot, BlockingMeter)
    _wait_ready(qtbot, p)
    p._start()
    _until(qtbot, entered.is_set)
    gui_timer_ran, preserved = [], []
    p._shutdown_timer.setInterval(10)
    p.shutdown_timeout.connect(
        lambda _m: (preserved.append(p.task.worker_thread.isRunning()), QTimer.singleShot(0, release_read.set))
    )
    p.request_shutdown()
    QTimer.singleShot(0, lambda: gui_timer_ran.append(True))
    _until(qtbot, lambda: bool(gui_timer_ran) and p.shutdown_finished, 3000)
    assert entered.is_set() and gui_timer_ran and preserved == [True]


def test_panel_does_not_start_or_connect_hardware_until_user_action(shared_panel):
    p = shared_panel
    assert not p.task.worker_thread.isRunning() and p._backend_state is PM5020State.DISCONNECTED
    assert p.mode_label.text() == "Simulation — readings are simulated" and not p.start_button.isEnabled()
    assert not hasattr(p, "connect_button") and not hasattr(p, "disconnect_button")
    assert math.isclose(float(p.ch1.wavelength.text()), 1550) and math.isclose(float(p.ch2.wavelength.text()), 775)


def test_invalid_physical_configuration_restores_menu_operation_state(qtbot):
    p = _worker_panel(qtbot, backend_mode="physical", resource_name="")
    p.request_connect()
    _until(qtbot, lambda: p._activity == "Disconnected")
    assert p._backend_state is PM5020State.DISCONNECTED and not p._connection_request_pending
    assert "resource identifier" in p.error_label.text()
    _shutdown(qtbot, p)


def test_configuration_is_automatic_and_latest_revision_is_acknowledged(qtbot):
    p = _worker_panel(qtbot)
    p._configuration_timer.setInterval(10)
    _wait_ready(qtbot, p, wait_cfg=False)
    assert not p.start_button.isEnabled()
    _until(qtbot, lambda: p._configuration_applied)
    assert not hasattr(p, "apply_button") and p.start_button.isEnabled()
    for wl in ("1549", "1548"):
        _edit(p.ch1.wavelength, wl)
        assert not p._configuration_applied
        _until(qtbot, lambda: p._configuration_applied)
        assert p.start_button.isEnabled()
    p.ch1.unit.setCurrentText("W")
    assert p._configuration_applied
    p._disconnect()
    _until(qtbot, lambda: p._backend_state is PM5020State.DISCONNECTED)
    assert not p._configuration_applied
    _wait_ready(qtbot, p, wait_cfg=False)
    assert not p.start_button.isEnabled()
    _until(qtbot, lambda: p._configuration_applied)
    _shutdown(qtbot, p)


def test_thread_finished_callback_runs_on_gui_thread_and_is_idempotent(qtbot):
    class TrackingPanel(PM5020Panel):
        def __init__(self):
            self.cb_threads: list[tuple[QThread, int]] = []
            super().__init__()
            self._configuration_timer.setInterval(0)

        def _on_thread_finished(self):
            self.cb_threads.append((QThread.currentThread(), threading.get_ident()))
            super()._on_thread_finished()

    p = TrackingPanel()
    qtbot.addWidget(p)
    _wait_ready(qtbot, p, wait_cfg=False)
    p._shutdown_timer.start(2000)
    c_spy = QSignalSpy(p.shutdown_complete)
    p.request_shutdown()
    p.request_shutdown()
    _until(qtbot, lambda: p.shutdown_finished)
    assert p.cb_threads == [(QThread.currentThread(), threading.get_ident())]
    assert not p._shutdown_timer.isActive() and c_spy.count() == 1


def test_configuration_failure_and_stop_preserve_recovery_state(qtbot):
    class FailSecondChannel(DummyPM5020):
        config_calls = 0

        def configure_channel(self, channel, config):
            self.config_calls += 1
            if self.config_calls == 2:
                self._set_state(PM5020State.ERROR)
                raise RuntimeError("simulated CH2 configuration failure")
            return super().configure_channel(channel, config)

    meter = FailSecondChannel()
    p = _worker_panel(qtbot, lambda: meter)
    p._configuration_timer.setInterval(10)
    _wait_ready(qtbot, p, wait_cfg=False)
    _until(qtbot, lambda: p._backend_state is PM5020State.ERROR and p._pending_configuration is None)
    assert not p._configuration_applied and not p.start_button.isEnabled() and meter.config_calls == 2
    p.stop_requested.emit()
    _until(qtbot, lambda: p._activity == "Recovery required")
    assert p._backend_state is PM5020State.ERROR
    p.disconnect_requested.emit(p._connection_generation + 1)
    _until(qtbot, lambda: p._backend_state is PM5020State.DISCONNECTED)
    p.stop_requested.emit()
    _until(qtbot, lambda: p._activity == "Disconnected")
    _shutdown(qtbot, p)


def test_connected_configuration_rejects_invalid_and_both_disabled_settings(qtbot):
    meter = DummyPM5020()
    p = _worker_panel(qtbot, lambda: meter)
    _wait_ready(qtbot, p)
    prev = dict(meter._channel_configs)
    _edit(p.ch1.wavelength, "")
    _until(qtbot, lambda: "Invalid channel settings" in p.error_label.text(), 1000)
    assert meter._channel_configs == prev
    _edit(p.ch1.wavelength, "1550")
    _until(qtbot, lambda: p._configuration_applied)
    p.ch1.enabled.setChecked(False)
    p.ch2.enabled.setChecked(False)
    _until(qtbot, lambda: "Enable at least one channel" in p.error_label.text())
    assert not p.start_button.isEnabled()
    _shutdown(qtbot, p)


def test_edit_during_inflight_configuration_applies_newest_revision(qtbot):
    entered, release = threading.Event(), threading.Event()

    class BlockingConfigMeter(DummyPM5020):
        blocked = False

        def configure_channel(self, channel, config):
            if not self.blocked:
                self.blocked = True
                entered.set()
                assert release.wait(timeout=2)
            return super().configure_channel(channel, config)

    meter = BlockingConfigMeter()
    p = _worker_panel(qtbot, lambda: meter)
    p._connect()
    _until(qtbot, entered.is_set)
    assert not p.start_button.isEnabled()
    _edit(p.ch1.wavelength, "1547")
    latest_rev = p._settings_revision
    release.set()
    _until(qtbot, lambda: p._configuration_applied, 3000)
    assert p._settings_revision == latest_rev and p.start_button.isEnabled()
    assert meter._channel_configs[PowerChannel.CH1].wavelength_nm == pytest.approx(1547)
    _shutdown(qtbot, p)


def test_real_worker_poll_interval_revert_and_double_resume_race_converge(qtbot):
    p = _worker_panel(qtbot, DummyPM5020)
    _wait_ready(qtbot, p)
    p._start()
    _until(qtbot, lambda: p._monitor_session and p._acknowledged_interval_ms == 1000, 3000)

    # 1. Rapid in-flight 1000 -> 500 -> 1000 ms revert converges worker timer & trace metadata.
    p.interval_unit.setCurrentText("ms")
    _edit(p.interval, "500")
    _edit(p.interval, "1000")
    _until(qtbot, lambda: p._pending_interval_request is None and p._acknowledged_interval_ms == 1000, 3000)
    assert p._trace_final_poll_ms == 1000 and p.worker._timer is not None and p.worker._timer.interval() == 1000

    # 2. Double-resume race disables second click and converges post-resume edit (500 -> 750 ms).
    p.pause_resume_button.click()
    _until(qtbot, lambda: p._paused)
    _edit(p.interval, "500")
    assert p._requested_interval_ms == 500
    resume_spy = QSignalSpy(p.resume_requested)
    p.resume_requested.disconnect(p.worker.resume_monitoring)
    dispatched: list[int] = []
    p.resume_requested.connect(dispatched.append)

    p.pause_resume_button.click()
    assert dispatched == [500] and p._resuming_interval_ms == 500 and not p.pause_resume_button.isEnabled()
    _edit(p.interval, "750")
    assert p._requested_interval_ms == 750 and p._resuming_interval_ms == 500 and not p.pause_resume_button.isEnabled()
    p._toggle_pause_resume()
    assert dispatched == [500] and resume_spy.count() == 1

    p.resume_requested.disconnect(dispatched.append)
    p.resume_requested.connect(p.worker.resume_monitoring)
    p.resume_requested.emit(500)
    _until(
        qtbot,
        lambda: (
            not p._paused
            and p._resuming_interval_ms is None
            and p._pending_interval_request is None
            and p._acknowledged_interval_ms == 750
        ),
        3000,
    )
    assert p._trace_final_poll_ms == 750 and p.worker._timer.interval() == 750
    assert p.pause_resume_button.isEnabled() and p.pause_resume_button.text() == "Pause"
    _shutdown(qtbot, p)


def test_non_finite_poll_reading_transitions_worker_and_panel_to_error_recovery(qtbot):
    worker = PM5020MonitorWorker(
        physical_factory=lambda: TLPMXPM5020(driver_factory=lambda: FakeTLPMX(power_reading=float("nan")))
    )
    p = _make_panel(qtbot, worker=worker, backend_mode="physical", resource_name="USB0::0x1313::0x80BB::SIM::INSTR")
    p.request_connect()
    _wait_ready(qtbot, p, connect=False)
    p._start()
    _until(qtbot, lambda: p._backend_state is PM5020State.ERROR, 3000)
    assert p._activity == "Recovery required" and not p._monitor_session
    assert "PM5020 measurement failed" in p.error_label.text() and not p.error_label.isHidden()
    _shutdown(qtbot, p)


def test_worker_direct_generation_bool_and_sync_recovery_contracts():
    # 1. Duplicate/invalid connect preserves active generation; bool channels rejected.
    worker = PM5020MonitorWorker()
    for bad_channel in (True, False, np.bool_(True), np.bool_(False)):
        with pytest.raises(TypeError):
            worker.set_channels([bad_channel])  # type: ignore[list-item]
    config_results: list[tuple[int, int, int, bool, str]] = []
    errors: list[str] = []
    worker.configuration_result.connect(lambda *args: config_results.append(args))
    worker.error_occurred.connect(errors.append)
    worker.initialize()
    worker.connect_instrument("Simulator", "", 1)
    assert worker._connection_generation == 1
    worker.connect_instrument("Simulator", "", 2)
    assert worker._connection_generation == 1 and any("Disconnect the current PM5020" in m for m in errors)
    worker.configure_channels(ConfigurationRequest(1, 1, 1, ((PowerChannel.CH1, ChannelConfig()),)))
    assert config_results == [(1, 1, 1, True, "")]
    worker.disconnect_instrument(3)
    assert worker._connection_generation == 3
    worker.connect_instrument("InvalidBackend", "", 4)
    worker.connect_instrument("Physical PM5020", "   ", 5)
    assert worker._connection_generation == 3
    worker.shutdown()

    # 2. recover_synchronized invokes TLPMX discard_after_operator_recovery & releases DLL handles.
    released: list[str] = []
    reg = DeviceLeaseRegistry()
    lease = reg.acquire("synchronized-acquisition", (DeviceResource.CT400, DeviceResource.PM5020))
    reg.mark_uncertain(lease, "PM cleanup close failed")
    backend = TLPMXPM5020(driver_factory=lambda: FakeTLPMX(fail_close=True))
    backend.connect("USB0::0x1313::0x80BB::SIM::INSTR")
    backend._dll_directory_handle = (type("H", (), {"close": lambda _s: released.append("closed")})(),)
    discard_calls: list[bool] = []
    orig_discard = backend.discard_after_operator_recovery
    backend.discard_after_operator_recovery = (  # type: ignore[method-assign]
        lambda *, operator_confirmed=False: (
            discard_calls.append(operator_confirmed),
            orig_discard(operator_confirmed=operator_confirmed),
        )[1]
    )
    sync_worker = PM5020MonitorWorker(lease_registry=reg)
    sync_worker._backend, sync_worker._sync_lease, sync_worker._sync_token, sync_worker._sync_generation = (
        backend,
        lease,
        7,
        1,
    )
    states, activities = [], []
    sync_worker.instrument_state.connect(states.append)
    sync_worker.activity_state.connect(activities.append)
    sync_worker.recover_synchronized(True)
    assert discard_calls == [True] and released == ["closed"]
    assert backend.state is PM5020State.DISCONNECTED and not backend.is_connected()
    assert sync_worker._backend is None and sync_worker._sync_lease is None and sync_worker._sync_token is None
    assert states[-1] is PM5020State.DISCONNECTED and activities[-1] == "Disconnected"
    reg.confirm_recovery(lease, operator_confirmed=True)


# =============================================================================
# 3. Offline Channel Controls, Units, Redraw Coalescing & Persistent Preferences
# =============================================================================


def test_offline_controls_units_clear_filters_axes_and_cached_icons(qtbot, shared_panel, monkeypatch):
    p = shared_panel
    assert p.ch1.wavelength.text() == "1550.0" and p.ch2.wavelength.text() == "775.0"
    for ch, raw, txt, val in ((p.ch1, "1549", "1549.0", 1549.0), (p.ch2, "775.125", "775.125", 775.125)):
        _edit(ch.wavelength, raw)
        assert ch.wavelength.text() == txt and ch.channel_config().wavelength_nm == pytest.approx(val)

    # Display unit rescaling + independent channel clear.
    p.show()
    assert p.ch1.plot.getAxis("left").labelUnits == "mW" and p.ch2.plot.getAxis("left").labelUnits == "nW"
    p._on_reading(PowerReading.now(PowerChannel.CH1, 0.002), 0.3)
    p._on_reading(PowerReading.now(PowerChannel.CH2, 8e-9), 0.3)
    assert p.ch1.reading_label.text() == "2" and p.ch2.reading_label.text() == "8"
    _until(qtbot, lambda: not p._redraw_pending)
    assert p.ch1.curve.getData()[1][-1] == pytest.approx(2) and p.ch2.curve.getData()[1][-1] == pytest.approx(8)
    p.ch1.unit.setCurrentText("µW")
    assert p.ch1.plot.getAxis("left").labelUnits == "µW" and p.ch1.reading_label.text() == "2e+03"
    assert p.ch1.curve.getData()[1][-1] == pytest.approx(2000) and p.ch2.plot.getAxis("left").labelUnits == "nW"
    assert p.ch2.curve.getData()[1][-1] == pytest.approx(8) and p.ch1._rows[-1][1] == pytest.approx(0.002)
    p.ch1.clear_button.click()
    assert not p.ch1._rows and p.ch1.reading_label.text() == "—"
    assert len(p.ch2._rows) == 1 and p.ch2.reading_label.text() == "8"
    assert p.ch1.plot.getAxis("bottom").labelUnits == "s" and p.ch2.plot.getAxis("bottom").labelUnits == "s"
    ch1_x, ch2_x = p.ch1.plot.viewRange()[0], p.ch2.plot.viewRange()[0]
    assert ch1_x == pytest.approx(ch2_x, abs=0.05)
    assert all(lo <= 0.0 and hi >= 10.0 and (lo + hi) / 2 == pytest.approx(5.0) for lo, hi in (ch1_x, ch2_x))

    # Input filter toggles independently.
    assert not p.ch1.input_filter.isChecked() and not p.ch2.input_filter.isChecked()
    p.ch1.input_filter.click()
    assert p.ch1.channel_config().input_filter_enabled and not p.ch2.channel_config().input_filter_enabled
    p.ch1.input_filter.click()
    assert not p.ch1.channel_config().input_filter_enabled

    # Axes disable auto-SI prefix across dBm/W ranges & connect='finite'.
    for ch in (p.ch1, p.ch2):
        for unit, power_w in (("dBm", 1e-7), ("W", 5e-3), ("W", 5e-6), ("W", 5e-9)):
            ch.unit.setCurrentText(unit)
            ch._rows = [(0.001, power_w), (0.002, power_w * 2.0)]
            ch.redraw(elapsed_now=0.002, window_s=10.0)
            for axis in (ch.plot.getAxis("left"), ch.plot.getAxis("bottom")):
                assert axis.autoSIPrefix is False
                for hi in (1e-4, 1e6):
                    axis.setRange(0.0, hi)
                    axis.updateAutoSIPrefix()
                    assert axis.autoSIPrefixScale == pytest.approx(1.0) and axis.labelUnitPrefix == ""
            assert ch.curve.opts["connect"] == "finite"

    # _update_controls reuses cached QIcons without per-tick allocation.
    monkeypatch.setattr(pm_mod, "QIcon", lambda *_a, **_kw: pytest.fail("must reuse cached QIcons"))
    for step in range(6):
        p._paused = bool(step % 2)
        p._update_controls()
        p._update_controls()


def test_manual_range_all_16_unit_switches_validation_and_update_interval_range(shared_panel):
    p, ch = shared_panel, shared_panel.ch1
    ch.auto_range.setChecked(False)
    assert ch.channel_config().power_range_w == pytest.approx(0.001)
    ch.range_unit.setCurrentText("µW")
    assert float(ch.manual_range.text()) == pytest.approx(1000) and ch.channel_config().power_range_w == pytest.approx(
        0.001
    )

    cases = (
        ("0.3", "nW", "µW"),
        ("0.6", "nW", "µW"),
        ("0.7", "nW", "µW"),
        ("1.1", "nW", "µW"),
        ("1.2", "nW", "µW"),
        ("2.3", "nW", "µW"),
        ("3", "nW", "µW"),
        ("6", "nW", "µW"),
        ("7", "nW", "µW"),
        ("12", "nW", "µW"),
        ("30", "nW", "mW"),
        ("300", "nW", "mW"),
        ("0.3", "µW", "mW"),
        ("0.07", "µW", "mW"),
        ("0.3", "mW", "W"),
        ("0.03", "mW", "W"),
    )
    for text, src_unit, dst_unit in cases:
        ch.range_unit.setCurrentText(src_unit)
        ch.manual_range.setText(text)
        assert ch.manual_range.hasAcceptableInput()
        before_w = ch._manual_range_w()
        ch.range_unit.setCurrentText(dst_unit)
        assert ch.manual_range.hasAcceptableInput() and ch.channel_config().power_range_w == pytest.approx(
            before_w, rel=1e-12
        )
        ch.range_unit.setCurrentText(src_unit)
        assert ch.manual_range.hasAcceptableInput() and ch._manual_range_w() == pytest.approx(before_w, rel=1e-12)

    ch.range_unit.setCurrentText("W")
    ch.manual_range.setText("1e-15")
    assert ch.manual_range.hasAcceptableInput()
    ch.range_unit.setCurrentText("nW")
    assert ch.manual_range.hasAcceptableInput() and ch._manual_range_w() == pytest.approx(1e-15, rel=1e-12)

    ch.manual_range.setText("0")
    assert not ch.manual_range.hasAcceptableInput()
    with pytest.raises(ValueError, match="valid manual power range"):
        ch.channel_config()
    ch.manual_range.setText("5")
    ch.wavelength.setText("")
    with pytest.raises(ValueError, match="valid wavelength"):
        ch.channel_config()
    ch.wavelength.setText("775")
    assert ch.channel_config().wavelength_nm == pytest.approx(775)

    # Update interval 250..5000 ms conversion & validation.
    assert p._interval_ms() == 1000
    p.interval_unit.setCurrentText("ms")
    assert (
        float(p.interval.text()) == pytest.approx(1000) and p._interval_ms() == 1000 and p.interval.hasAcceptableInput()
    )
    p.interval.setText("200")
    assert not p.interval.hasAcceptableInput() and not p.start_button.isEnabled()
    for txt, ms, back_val in (("250", 250, 0.25), ("5000", 5000, 5.0)):
        p.interval_unit.setCurrentText("ms")
        p.interval.setText(txt)
        assert p.interval.hasAcceptableInput() and p._interval_ms() == ms
        p.interval_unit.setCurrentText("s")
        assert float(p.interval.text()) == pytest.approx(back_val) and p._interval_ms() == ms


def test_d9_validators_reject_group_separators_and_preserve_scientific_notation(shared_panel):
    p, ch = shared_panel, shared_panel.ch1
    ch.auto_range.setChecked(False)

    # Wavelength validator: rejects thousands group separators while keeping scientific notation.
    wl_val = ch.wavelength.validator()
    assert isinstance(wl_val, QDoubleValidator)
    assert wl_val.notation() is QDoubleValidator.Notation.ScientificNotation
    assert bool(wl_val.locale().numberOptions() & QLocale.NumberOption.RejectGroupSeparator)
    ch.wavelength.setText("1,550.0")
    assert not ch.wavelength.hasAcceptableInput()
    ch.wavelength.setText("1.55e3")
    assert ch.wavelength.hasAcceptableInput()

    # Manual range validator across unit changes: preserves 1e-15..1e3 W scientific notation, rejects "1,000".
    for unit in ("W", "mW", "µW", "nW"):
        ch.range_unit.setCurrentText(unit)
        mr_val = ch.manual_range.validator()
        assert isinstance(mr_val, QDoubleValidator)
        assert mr_val.notation() is QDoubleValidator.Notation.ScientificNotation
        assert bool(mr_val.locale().numberOptions() & QLocale.NumberOption.RejectGroupSeparator)
        ch.manual_range.setText("1,000")
        assert not ch.manual_range.hasAcceptableInput()
    ch.range_unit.setCurrentText("W")
    ch.manual_range.setText("1e-15")
    assert ch.manual_range.hasAcceptableInput() and ch.manual_range_w() == pytest.approx(1e-15, rel=1e-12)
    ch.manual_range.setText("1e-4")
    assert ch.manual_range.hasAcceptableInput() and ch.manual_range_w() == pytest.approx(1e-4, rel=1e-12)

    # Interval validator across s / ms switches: rejects "1,000", accepts scientific notation within bounds.
    for unit, valid_sci in (("ms", "1e3"), ("s", "5e-1")):
        p.interval_unit.setCurrentText(unit)
        iv_val = p.interval.validator()
        assert isinstance(iv_val, QDoubleValidator)
        assert iv_val.notation() is QDoubleValidator.Notation.ScientificNotation
        assert bool(iv_val.locale().numberOptions() & QLocale.NumberOption.RejectGroupSeparator)
        p.interval.setText("1,000")
        assert not p.interval.hasAcceptableInput()
        p.interval.setText(valid_sci)
        assert p.interval.hasAcceptableInput()


def test_preferences_save_restore_extremes_and_disabled_recovery(qtbot, shared_panel, tmp_path):
    # 1. Constructor restores saved preferences without starting worker thread or acknowledging.
    s = make_settings(path := tmp_path / "panel-prefs.ini")
    s.set_pm5020_channel_preferences(
        1,
        {
            "enabled": False,
            "wavelength_nm": 1549.123456789,
            "auto_range": False,
            "power_range_w": 2.5e-6,
            "range_unit": "µW",
            "display_unit": "dBm",
            "input_filter_enabled": True,
        },
    )
    s.set_pm5020_channel_preferences(2, {"enabled": True, "wavelength_nm": 777.456789012})
    s.set_pm5020_preferences(monitor_interval_ms=2500, interval_unit="ms", history_seconds=300)
    s.sync()
    p = _make_panel(qtbot, settings=_reloaded(path))
    assert (p.ch1.wavelength.text(), p.ch2.wavelength.text()) == ("1549.123456789", "777.456789012")
    assert p.ch1._manual_range_w() == pytest.approx(2.5e-6) and p.ch1.range_unit.currentText() == "µW"
    assert p.ch1.unit.currentText() == "dBm" and p.ch1.input_filter.isChecked()
    assert not p.ch1.enabled.isChecked() and p.ch2.enabled.isChecked()
    assert (p._requested_interval_ms, p.interval_unit.currentText(), p.interval.text()) == (2500, "ms", "2500")
    assert p.history.currentData() == 300 and not p._configuration_applied and p._pending_configuration is None
    assert not p.task.worker_thread.isRunning() and not p._thread_started and not p.start_button.isEnabled()
    p.close()

    # 2. Canonical save, invalid-interval preservation, all-disabled recovery, and binary-float/extreme restore on shared_panel.
    sp = shared_panel
    save_s = make_settings(save_path := tmp_path / "panel-save.ini")
    sp.settings = save_s
    sp.ch1.auto_range.setChecked(False)
    sp.ch1.range_unit.setCurrentText("µW")
    sp.ch1.manual_range.setText("2.5")
    sp.ch1.wavelength.setText("1550.123456789")
    sp.interval_unit.setCurrentText("ms")
    sp.interval.setText("2500")
    sp.history.setCurrentIndex(sp.history.findData(600))
    sp.save_preferences()
    save_s.sync()
    rel = _reloaded(save_path)
    ch1 = rel.pm5020_channel_preferences(1)
    assert ch1["power_range_w"] == pytest.approx(2.5e-6) and ch1["range_unit"] == "µW"
    assert ch1["wavelength_nm"] == pytest.approx(1550.123456789)
    assert rel.pm5020_preferences() == {"monitor_interval_ms": 2500, "interval_unit": "ms", "history_seconds": 600}

    inv_s = make_settings(inv_path := tmp_path / "invalid-interval.ini")
    inv_s.set_pm5020_preferences(monitor_interval_ms=1000, interval_unit="s", history_seconds=10)
    sp.settings = inv_s
    sp.interval_unit.setCurrentText("ms")
    sp.interval.setText("")
    sp.history.setCurrentIndex(sp.history.findData(600))
    sp.save_preferences()
    inv_s.sync()
    assert _reloaded(inv_path).pm5020_preferences() == {
        "monitor_interval_ms": 1000,
        "interval_unit": "ms",
        "history_seconds": 600,
    }

    dis_s = make_settings(tmp_path / "disabled.ini")
    dis_s.set_pm5020_channel_preferences(1, {"enabled": False})
    dis_s.set_pm5020_channel_preferences(2, {"enabled": False})
    sp._restore_preferences(dis_s)
    assert sp.ch1.enabled.isChecked() and not sp.ch2.enabled.isChecked()
    assert not sp._configuration_applied and sp._pending_configuration is None

    for range_w, unit, expected_txt in ((1e-15, "W", None), (1e3, "W", None), (3.0 * 1e-9, "µW", "0.003")):
        ext_s = make_settings(tmp_path / f"range-{range_w}.ini")
        ext_s.set_pm5020_channel_preferences(1, {"auto_range": False, "power_range_w": range_w, "range_unit": unit})
        sp._restore_preferences(ext_s)
        assert sp.ch1.manual_range.hasAcceptableInput() and sp.ch1._manual_range_w() == pytest.approx(
            range_w, rel=1e-12
        )
        if expected_txt is not None:
            assert sp.ch1.manual_range.text() == expected_txt


def test_inflight_poll_interval_revert_and_pause_edit_converge_trace_metadata(shared_panel):
    p = shared_panel
    p.interval_update_requested.disconnect(p.worker.update_monitor_interval)
    emitted: list[tuple[int, int, int, int]] = []
    cb = lambda g, s, r, ms: emitted.append((g, s, r, ms))
    p.interval_update_requested.connect(cb)
    try:
        p._backend_state, p._connection_generation = PM5020State.IDLE, 1
        p._starting_interval_ms = p._requested_interval_ms = 1000
        p._on_monitoring_started(1, 1)
        assert p._acknowledged_interval_ms == 1000 and p._trace_final_poll_ms == 1000

        # 1000 -> 500 -> 1000 ms BEFORE ack must NOT suppress the revert request.
        p.interval_unit.setCurrentText("ms")
        _edit(p.interval, "500")
        _edit(p.interval, "1000")
        assert emitted == [(1, 1, 1, 500), (1, 1, 2, 1000)]
        p._on_monitor_interval_result(1, 1, 1, True, "")
        assert p._acknowledged_interval_ms == 500 and p._trace_final_poll_ms == 500
        p._on_monitor_interval_result(1, 1, 2, True, "")
        assert p._acknowledged_interval_ms == 1000 and p._trace_final_poll_ms == 1000
        assert "confirmed at 1000 ms" in p.interval.toolTip()

        # Edit 1000 -> 500 (req 3), pause, edit to 250; req 3 ack records 500, resume converges to 250.
        _edit(p.interval, "500")
        assert emitted[-1] == (1, 1, 3, 500)
        p._paused = True
        _edit(p.interval, "250")
        assert len(emitted) == 3
        p._on_monitor_interval_result(1, 1, 3, True, "")
        assert p._acknowledged_interval_ms == 500 and p._trace_final_poll_ms == 500
        assert "confirmed at 500 ms" in p.interval.toolTip()
        p._resuming_interval_ms = 250
        p._on_activity_state("Monitoring")
        assert p._acknowledged_interval_ms == 250 and p._trace_final_poll_ms == 250
    finally:
        p.interval_update_requested.disconnect(cb)
        p.interval_update_requested.connect(p.worker.update_monitor_interval)


def test_pm5020_skips_hidden_redraws_flushes_on_show_and_coalesces_multichannel_updates(
    qtbot, shared_panel, monkeypatch
):
    p = shared_panel
    p._redraw_timer.setInterval(5)
    p.show()
    _until(qtbot, lambda: not p._redraw_pending)
    counts = {"ch1": 0, "ch2": 0}
    orig_ch1, orig_ch2 = p.ch1.redraw, p.ch2.redraw
    monkeypatch.setattr(
        p.ch1, "redraw", lambda *a, **kw: (counts.__setitem__("ch1", counts["ch1"] + 1), orig_ch1(*a, **kw))[1]
    )
    monkeypatch.setattr(
        p.ch2, "redraw", lambda *a, **kw: (counts.__setitem__("ch2", counts["ch2"] + 1), orig_ch2(*a, **kw))[1]
    )

    # 1. Hidden panel skips redraws and flushes once when shown.
    p.hide()
    for i in range(5):
        t_s = (i + 1) * 0.25
        p._on_reading(PowerReading.now(PowerChannel.CH1, 0.003 + i * 1e-4), t_s)
        p._on_reading(PowerReading.now(PowerChannel.CH2, 5e-9 + i * 1e-10), t_s + 0.01)
        p._on_activity_state("Monitoring")
    assert not p._redraw_timer.isActive()
    flushed: list[bool] = []
    QTimer.singleShot(0, lambda: flushed.append(True))
    _until(qtbot, lambda: bool(flushed))
    assert counts == {"ch1": 0, "ch2": 0} and p._redraw_pending is True
    p.show()
    assert counts == {"ch1": 1, "ch2": 1} and p._redraw_pending is False
    assert p.ch1.curve.getData()[1][-1] == pytest.approx(3.4) and p.ch2.curve.getData()[1][-1] == pytest.approx(5.4)

    # 2. Visible multichannel cycle flushes once on "Monitoring" and once via timer coalescing.
    p._on_reading(PowerReading.now(PowerChannel.CH1, 0.004), 2.0)
    p._on_reading(PowerReading.now(PowerChannel.CH2, 7e-9), 2.01)
    assert counts == {"ch1": 1, "ch2": 1}
    p._on_activity_state("Monitoring")
    assert counts == {"ch1": 2, "ch2": 2}
    p._on_reading(PowerReading.now(PowerChannel.CH1, 0.005), 2.25)
    p._on_reading(PowerReading.now(PowerChannel.CH2, 8e-9), 2.26)
    assert counts == {"ch1": 2, "ch2": 2}
    _until(qtbot, lambda: not p._redraw_pending)
    assert counts == {"ch1": 3, "ch2": 3}


# =============================================================================
# 4. Quarantine / Operator Recovery, Generation Sync & Trace Export UI
# =============================================================================


def test_failed_physical_close_quarantines_lease_and_recovers_via_panel_and_menu(qtbot, monkeypatch, tmp_path):
    window = build_test_mainwindow(
        qtbot,
        monkeypatch,
        config=make_in_memory_config(
            instruments_overrides={
                "pm5020_backend": "physical",
                "pm5020_resource_name": "USB0::0x1313::0x80BB::SIM::INSTR",
            }
        ),
        settings_path=tmp_path / "mw-pm-recovery.ini",
        stub_histogram=True,
        stub_log_console=True,
        stub_monitor_thread=True,
    )
    panel, action, reg = window.pm5020_panel, window.pm5020_connect_action, window.device_lease_registry
    drivers = [FakeTLPMX(fail_close=True), FakeTLPMX(fail_close=True)]
    panel.worker._physical_factory = lambda: TLPMXPM5020(driver_factory=lambda: drivers.pop(0))

    assert not panel.task.worker_thread.isRunning() and action.text() == "Connect PM5020"
    action.trigger()
    _until(qtbot, lambda: panel._backend_state is PM5020State.IDLE, 3000)
    assert action.text() == "Disconnect PM5020"

    # Failed close enters ERROR quarantine, blocks SHG sync lease acquisition, and surfaces menu/panel recovery.
    action.trigger()
    _until(qtbot, lambda: panel._backend_state is PM5020State.ERROR and panel.is_quarantined, 3000)
    _until(qtbot, lambda: not panel._connection_request_pending and action.text() == "Confirm PM5020 Recovery")
    snap = next(item for item in reg.snapshot() if item.resource is DeviceResource.PM5020)
    assert snap.state is LeaseState.UNCERTAIN
    with pytest.raises(DeviceBusyError):
        reg.acquire("shg", (DeviceResource.CT400, DeviceResource.PM5020))
    assert (
        panel._activity == "Recovery required" and panel.error_label.text() != "" and not panel.error_label.isHidden()
    )
    assert (
        panel.can_confirm_recovery
        and not panel.confirm_recovery_button.isHidden()
        and panel.confirm_recovery_button.isEnabled()
    )

    # Spurious "Disconnected" or reconnect while quarantined must never clear error_label.
    saved_error = panel.error_label.text()
    for op in (lambda: panel._on_activity_state("Disconnected"), panel.request_connect):
        op()
        assert panel._activity == "Recovery required" and panel.error_label.text() == saved_error
        assert not panel.error_label.isHidden()

    with pytest.raises(DeviceRecoveryRequired):
        panel.confirm_recovery(operator_confirmed=False)
    monkeypatch.setattr(QMessageBox, "question", staticmethod(lambda *_a, **_k: QMessageBox.StandardButton.No))
    assert panel.prompt_operator_recovery() is False and panel.is_quarantined and not panel.error_label.isHidden()

    # Confirming recovery clears UNCERTAIN lease and allows deliberate reconnect.
    monkeypatch.setattr(QMessageBox, "question", staticmethod(lambda *_a, **_k: QMessageBox.StandardButton.Yes))
    action.trigger()
    _until(qtbot, lambda: not panel.is_quarantined and panel._backend_state is PM5020State.DISCONNECTED, 3000)
    _until(qtbot, lambda: action.text() == "Connect PM5020")
    assert panel._activity == "Disconnected" and panel.confirm_recovery_button.isHidden()
    snap_after = next(item for item in reg.snapshot() if item.resource is DeviceResource.PM5020)
    assert snap_after.state is None and snap_after.owner is None

    # Reconnect, quarantine again, and verify unconfirmed shutdown preserves UNCERTAIN lease quarantine.
    action.trigger()
    _until(qtbot, lambda: panel._backend_state is PM5020State.IDLE, 3000)
    action.trigger()
    _until(qtbot, lambda: panel._backend_state is PM5020State.ERROR and panel.is_quarantined, 3000)
    window.close()
    _until(qtbot, lambda: window._shutdown_complete, 5000)
    snap_closed = next(item for item in reg.snapshot() if item.resource is DeviceResource.PM5020)
    assert snap_closed.state is LeaseState.UNCERTAIN
    with pytest.raises(DeviceBusyError):
        reg.acquire("shg", (DeviceResource.CT400, DeviceResource.PM5020))


def test_connection_generation_stays_synced_across_failed_connect_sync_reject_and_failed_recovery(
    qtbot, monkeypatch, tmp_path
):
    window = build_test_mainwindow(
        qtbot,
        monkeypatch,
        config=make_in_memory_config(
            instruments_overrides={"pm5020_backend": "simulation", "edfa_backend": "simulation"}
        ),
        settings_path=tmp_path / "shg-pm-r206.ini",
        stub_histogram=True,
        stub_log_console=True,
        stub_monitor_thread=True,
    )
    window._on_ct400_initialized(DummyCT400(scan_duration=0.0))
    shg, pm_panel = window.shg_tab, window.pm5020_panel
    finished_spy = QSignalSpy(shg.finished)

    # (a) Failed connect must not drift panel._connection_generation ahead of worker.
    fail_connect = {"once": True}
    pm_panel.worker._simulator_factory = lambda: (
        (fail_connect.__setitem__("once", False), DummyPM5020(fail_operations={"connect"}))[1]
        if fail_connect["once"]
        else DummyPM5020()
    )
    pm_panel.request_connect()
    _until(
        qtbot,
        lambda: not pm_panel._connection_request_pending and "connection failed" in pm_panel.error_label.text().lower(),
        3000,
    )
    assert pm_panel._backend_state is PM5020State.DISCONNECTED
    assert pm_panel._connection_generation == pm_panel.worker._connection_generation == 0
    assert pm_panel._next_connection_generation == 1
    shg.start_capture(destination_root=tmp_path / "run_after_failed_connect")
    _until(qtbot, lambda: finished_spy.count() == 1, 5000)
    assert finished_spy.at(0)[0] is True

    # (b) F-05 connect rejected while _sync_token is held must not drift generation.
    gen_before = pm_panel.worker._connection_generation
    pm_panel.worker._sync_token = 777
    pm_panel.request_connect()
    _until(
        qtbot,
        lambda: (
            not pm_panel._connection_request_pending
            and "reserved for synchronized acquisition" in pm_panel.error_label.text().lower()
        ),
        3000,
    )
    assert pm_panel._connection_generation == pm_panel.worker._connection_generation == gen_before
    pm_panel.worker._sync_token = None

    # (c) Failed confirm_recovery keeps generations aligned, and subsequent recovery + SHG capture succeed.
    class FailCloseOnceDummyPM(DummyPM5020):
        fail_next_close = True

        def close(self) -> None:
            if self.fail_next_close:
                self.fail_next_close = False
                self._set_state(PM5020State.ERROR)
                raise OSError("simulated disconnect close failure")
            super().close()

    use_fail_close = {"once": True}
    pm_panel.worker._simulator_factory = lambda: (
        (use_fail_close.__setitem__("once", False), FailCloseOnceDummyPM())[1]
        if use_fail_close["once"]
        else DummyPM5020()
    )
    pm_panel.request_connect()
    _until(qtbot, lambda: pm_panel._backend_state is PM5020State.IDLE, 3000)
    assert pm_panel._connection_generation == pm_panel.worker._connection_generation
    pm_panel.request_disconnect()
    _until(qtbot, lambda: pm_panel.is_quarantined and not pm_panel._connection_request_pending, 3000)
    gen_after_q = pm_panel.worker._connection_generation
    assert pm_panel._connection_generation == gen_after_q

    real_confirm = window.device_lease_registry.confirm_recovery
    monkeypatch.setattr(
        window.device_lease_registry,
        "confirm_recovery",
        lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("simulated recovery failure")),
    )
    assert pm_panel.confirm_recovery(operator_confirmed=True) is True
    _until(
        qtbot,
        lambda: not pm_panel._connection_request_pending and "recovery failed" in pm_panel.error_label.text().lower(),
        3000,
    )
    assert (
        pm_panel.is_quarantined
        and pm_panel._connection_generation == pm_panel.worker._connection_generation == gen_after_q
    )

    monkeypatch.setattr(window.device_lease_registry, "confirm_recovery", real_confirm)
    assert pm_panel.confirm_recovery(operator_confirmed=True) is True
    _until(
        qtbot,
        lambda: (
            not pm_panel.is_quarantined
            and not pm_panel._connection_request_pending
            and pm_panel._backend_state is PM5020State.DISCONNECTED
        ),
        3000,
    )
    assert pm_panel._connection_generation == pm_panel.worker._connection_generation > gen_after_q
    shg.start_capture(destination_root=tmp_path / "run_after_recovery")
    _until(qtbot, lambda: finished_spy.count() == 2, 5000)
    assert finished_spy.at(1)[0] is True
    window.close()
    _until(qtbot, lambda: window._shutdown_complete, 5000)


def test_trace_clearing_single_channel_and_unsaved_overwrite_prompts(shared_panel, monkeypatch):
    p = shared_panel
    _record_offline(p, (PowerChannel.CH1, 1e-3, 0.12), (PowerChannel.CH2, 1e-9, 0.13), finish=False)
    assert all(not ch.save_traces_button.isEnabled() for ch in (p.ch1, p.ch2)) and len(p._trace_samples) == 2
    assert p._clear_channel(p.ch1) is True and not p.ch1._rows and len(p.ch2._rows) == 1
    assert len(p._trace_samples) == 1 and next(iter(p._trace_samples))[0].channel is PowerChannel.CH2
    assert p._clear_history() is True and not p.ch1._rows and not p.ch2._rows and len(p._trace_samples) == 0
    p._on_reading(PowerReading.now(PowerChannel.CH1, 2e-3), 0.25)
    assert len(p._trace_samples) == 1
    p._on_activity_state("Connected / idle")
    assert p._trace_completed_at_utc is not None and all(ch.save_traces_button.isEnabled() for ch in (p.ch1, p.ch2))
    p._on_monitoring_started(0, 2)
    assert p._trace_recording_active and len(p._trace_samples) == 0
    assert all(not ch.save_traces_button.isEnabled() for ch in (p.ch1, p.ch2))
    p._on_activity_state("Connected / idle")

    # Single-channel session records only selected channel.
    p.ch2.enabled.setChecked(False)
    _record_offline(p, (PowerChannel.CH1, 0.0, 0.5))
    assert tuple(ch for ch, _ in p._trace_configs) == (PowerChannel.CH1,) and len(p._trace_samples) == 1
    assert all(ch.save_traces_button.isEnabled() for ch in (p.ch1, p.ch2))

    # Unsaved trace confirmation prompts for _start(), clear_trace_recording(), and channel clear buttons.
    p.ch2.enabled.setChecked(True)
    p._backend_state, p._configuration_applied = PM5020State.IDLE, True
    _record_offline(p, (PowerChannel.CH1, 1e-3, 0.1), (PowerChannel.CH2, 2e-9, 0.2))
    assert p.has_unsaved_acquisition() and "captured CH1 trace samples" in p.ch1.clear_button.toolTip()
    start_reqs: list[object] = []
    p.start_requested.connect(start_reqs.append)
    prompts: list[str] = []
    answers = [
        QMessageBox.StandardButton.No,  # _start() cancel
        QMessageBox.StandardButton.No,  # clear_trace_recording() cancel
        QMessageBox.StandardButton.No,  # ch1 clear cancel
        QMessageBox.StandardButton.Yes,  # ch1 clear confirm
        QMessageBox.StandardButton.Yes,  # ch2 clear confirm (clears last channel)
    ]
    monkeypatch.setattr(QMessageBox, "question", lambda _pr, title, _msg, *_a: prompts.append(title) or answers.pop(0))
    try:
        with suppress_unsaved_prompts(False):
            p._start()
            assert start_reqs == [] and len(p._trace_samples) == 2
            assert p.clear_trace_recording() is False and len(p._trace_samples) == 2
            p.ch1.clear_button.click()
            assert len(p.ch1._rows) == 1 and len(p._trace_samples) == 2
            p.ch1.clear_button.click()
            assert len(p.ch1._rows) == 0 and len(p._trace_samples) == 1 and p.has_unsaved_acquisition()
            p.ch2.clear_button.click()
            assert len(p.ch2._rows) == 0 and len(p._trace_samples) == 0 and not p.has_unsaved_acquisition()
            assert not p.ch1.save_traces_button.isEnabled()
            p._start()
            assert len(start_reqs) == 1 and len(prompts) == 5
    finally:
        p.start_requested.disconnect(start_reqs.append)


def test_save_traces_csv_mat_and_backward_ntp_step(qtbot, shared_panel, tmp_path, monkeypatch):
    p = shared_panel
    seen_titles: list[str] = []
    monkeypatch.setattr(QMessageBox, "information", lambda *_args: QMessageBox.StandardButton.Ok)
    warnings: list[object] = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: warnings.append(args))

    # 1. Cancel then accept background CSV+MAT export.
    _record_offline(p, (PowerChannel.CH1, 1e-3, 0.25), (PowerChannel.CH2, 2e-9, 0.27))
    stub_dialog_exec(
        monkeypatch, pm_mod, "PowerMonitorExportDialog", accepted=False, on_exec=lambda: seen_titles.append("rejected")
    )
    p.ch2.save_traces_button.click()
    assert seen_titles == ["rejected"] and not p._trace_export_lifecycle.busy

    req = SimpleNamespace(directory=tmp_path, base_name="session", csv=True, mat=True, comment="test export")
    stub_dialog_exec(
        monkeypatch,
        pm_mod,
        "PowerMonitorExportDialog",
        request_factory=lambda *_a, title="", **_kw: (seen_titles.append(title), req)[1],
    )
    p.ch1.save_traces_button.click()
    csv_path, mat_path = tmp_path / "session.csv", tmp_path / "session.mat"
    _until(qtbot, lambda: csv_path.is_file() and mat_path.is_file() and not p._trace_export_lifecycle.busy, 10000)
    assert seen_titles == ["rejected", "Save PM5020 Channel Traces"]
    data = np.loadtxt(csv_path, delimiter=",")
    assert data.shape == (2, 4) and data[0, 2] == 1e-3 and np.isnan(data[0, 3])
    assert np.isnan(data[1, 2]) and data[1, 3] == 2e-9 and "test export" in csv_path.read_text(encoding="utf-8")
    from scipy.io import loadmat

    _EQ(loadmat(mat_path)["sample_channel_id"].ravel(), (1, 2))

    # 2. Backward NTP wall-clock step saves cleanly with warning metadata and marks saved.
    t0 = datetime(2026, 12, 5, 12, 0, 10, 500000, tzinfo=UTC)
    p._trace_session_generation = 2
    p._trace_samples = [
        (PowerReading(PowerChannel.CH1, 0.005, t0), 0.0),
        (PowerReading(PowerChannel.CH1, 0.0051, t0 + timedelta(seconds=1)), 1.0),
    ]
    p._trace_configs = ((PowerChannel.CH1, ChannelConfig(wavelength_nm=1550.0)),)
    p._trace_started_at_utc, p._trace_completed_at_utc = t0, t0 - timedelta(seconds=2)
    p._trace_recording_active = p._monitor_session = False
    p._update_controls()
    assert p.has_unsaved_acquisition() is True
    ntp_req = SimpleNamespace(directory=tmp_path, base_name="ntp_session", csv=True, mat=True, comment="ntp test")
    stub_dialog_exec(monkeypatch, pm_mod, "PowerMonitorExportDialog", request_factory=lambda *_a, **_kw: ntp_req)
    p._save_traces()
    _until(qtbot, lambda: (tmp_path / "ntp_session.csv").is_file() and not p._trace_export_lifecycle.busy, 10000)
    assert warnings == [] and "# WallClockStepDetected: True" in (tmp_path / "ntp_session.csv").read_text(
        encoding="utf-8"
    )
    assert p.has_unsaved_acquisition() is False


def test_pm5020_trace_buffer_is_bounded_and_exports_off_gui_thread_with_shutdown_deferral(qtbot, tmp_path, monkeypatch):
    req = SimpleNamespace(directory=tmp_path, base_name="bounded_async", csv=True, mat=True, comment="async test")
    stub_dialog_exec(monkeypatch, pm_mod, "PowerMonitorExportDialog", request_factory=lambda *_a, **_kw: req)
    builder_threads: list[int] = []
    entered, release = threading.Event(), threading.Event()
    orig_builder = pm_mod.build_pm5020_trace_export_from_columns

    def _blocked_builder(*args, **kwargs):
        builder_threads.append(threading.get_ident())
        entered.set()
        assert release.wait(timeout=5.0)
        return orig_builder(*args, **kwargs)

    info_calls: list[object] = []
    monkeypatch.setattr(pm_mod, "build_pm5020_trace_export_from_columns", _blocked_builder)
    monkeypatch.setattr(QMessageBox, "information", lambda *args: info_calls.append(args))

    gui_tid = threading.get_ident()
    panel = PM5020Panel(max_trace_samples=6)
    qtbot.addWidget(panel)
    panel._on_monitoring_started(0, 1)
    for i in range(10):
        ch = PowerChannel.CH1 if i % 2 == 0 else PowerChannel.CH2
        panel._on_reading(PowerReading.now(ch, (i + 1) * 1e-3), i * 0.25)
    panel._on_activity_state("Connected / idle")

    assert len(panel._trace_samples) == 6 and panel._trace_dropped_count() == 4
    tip = panel.ch1.save_traces_button.toolTip()
    assert "CH1 and CH2" in tip and "4 older samples dropped" in tip

    panel.ch1.save_traces_button.click()
    _until(qtbot, entered.is_set, 5000)
    assert len(builder_threads) == 1 and builder_threads[0] != gui_tid and panel._trace_export_lifecycle.busy
    assert (
        panel.close() is False
        and panel._shutdown_requested
        and not panel.shutdown_finished
        and not panel._shutdown_complete
    )

    release.set()
    _until(qtbot, lambda: panel.shutdown_finished and panel._shutdown_complete, 10000)
    assert not panel._trace_export_lifecycle.busy and info_calls == []
    csv_text = (tmp_path / "bounded_async.csv").read_text(encoding="utf-8")
    assert "# SampleCount: 6" in csv_text and "# DroppedSampleCount: 4" in csv_text
    assert (tmp_path / "bounded_async.mat").is_file()


def test_mainwindow_defers_close_for_active_pm5020_async_export(qtbot, monkeypatch, tmp_path):
    req = SimpleNamespace(directory=tmp_path, base_name="mw_deferred", csv=True, mat=False, comment="mw close test")
    stub_dialog_exec(monkeypatch, pm_mod, "PowerMonitorExportDialog", request_factory=lambda *_a, **_kw: req)
    entered, release = threading.Event(), threading.Event()
    orig_builder = pm_mod.build_pm5020_trace_export_from_columns
    monkeypatch.setattr(
        pm_mod,
        "build_pm5020_trace_export_from_columns",
        lambda *a, **kw: (entered.set(), release.wait(timeout=5.0), orig_builder(*a, **kw))[2],
    )
    monkeypatch.setattr(QMessageBox, "information", lambda *_args: QMessageBox.StandardButton.Ok)

    window = build_test_mainwindow(
        qtbot,
        monkeypatch,
        config=make_in_memory_config(instruments_overrides={"pm5020_backend": "simulation"}),
        settings_path=tmp_path / "mw-pm-export.ini",
        stub_histogram=True,
        stub_log_console=True,
        stub_monitor_thread=True,
    )
    panel = window.pm5020_panel
    _record_offline(panel, (PowerChannel.CH1, 1e-3, 0.1))
    panel._save_traces()
    _until(qtbot, entered.is_set, 5000)
    assert not panel.shutdown_finished and window.close() is False
    assert window._pending_pm5020_close and not window._shutdown_complete
    release.set()
    _until(qtbot, lambda: window._shutdown_complete, 10000)
    assert panel.shutdown_finished and (tmp_path / "mw_deferred.csv").is_file()


def test_unstarted_pm5020_panel_does_not_leak_task_runner_on_delete(qtbot) -> None:
    """Closing/deleting an unstarted PM5020Panel must not leak TaskRunner under QCoreApplication (QT-010)."""
    core_app = QCoreApplication.instance()
    assert core_app is not None
    panel = PM5020Panel(backend_mode="simulation")
    runner = panel.task
    assert runner.parent() is panel and runner not in core_app.children()
    panel.request_shutdown()
    assert panel.shutdown_finished and isValid(runner) and not runner.worker_thread.isRunning()
    panel.close()
    panel.deleteLater()
    _until(qtbot, lambda: not isValid(runner), 3000)
    assert runner not in core_app.children()

    started_panel = PM5020Panel(backend_mode="simulation")
    qtbot.addWidget(started_panel)
    started_runner = started_panel.task
    assert started_runner.parent() is started_panel
    started_panel.request_connect()
    _until(qtbot, lambda: started_panel._backend_state is PM5020State.IDLE, 5000)
    assert started_runner.parent() is core_app and isinstance(started_runner, TaskRunner)
    started_panel.request_shutdown()
    _until(qtbot, lambda: started_panel.shutdown_finished and not isValid(started_runner), 5000)
    assert started_runner not in core_app.children()


def test_pm5020_worker_d16_docstring_lazy_import_and_reject_handshake() -> None:
    """D16 + lazy TLPMXPM5020 import + mandatory Connecting->Disconnected rejection handshake (0 new pokes)."""
    assert PM5020MonitorWorker.update_monitor_interval.__doc__ is not None
    assert "timer" in PM5020MonitorWorker.update_monitor_interval.__doc__.lower()
    assert not hasattr(pm_monitor_mod, "TLPMXPM5020")

    worker = PM5020MonitorWorker()
    worker.initialize()
    activity_spy = QSignalSpy(worker.activity_state)
    error_spy = QSignalSpy(worker.error_occurred)

    worker.connect_instrument("InvalidMode", "", 1)
    assert [activity_spy.at(i)[0] for i in range(activity_spy.count())] == ["Connecting", "Disconnected"]
    assert error_spy.count() == 1 and "Select Simulator or Physical PM5020" in error_spy.at(0)[0]

    prev_act = activity_spy.count()
    worker.connect_instrument("Physical PM5020", "   ", 2)
    assert [activity_spy.at(i)[0] for i in range(prev_act, activity_spy.count())] == ["Connecting", "Disconnected"]
    assert "resource identifier" in error_spy.at(error_spy.count() - 1)[0]

    # Already-connected rejection must NOT announce "Connecting" before restoring "Connected / idle".
    worker.connect_instrument("Simulator", "", 3)
    prev_act = activity_spy.count()
    worker.connect_instrument("Simulator", "", 4)
    assert [activity_spy.at(i)[0] for i in range(prev_act, activity_spy.count())] == ["Connected / idle"]
    assert "Disconnect the current PM5020" in error_spy.at(error_spy.count() - 1)[0]
    worker.shutdown()


def test_pm5020_worker_empty_message_exceptions_fail_closed_in_configure_and_poll(monkeypatch) -> None:
    """Empty-message exceptions (e.g., TimeoutError()) and empty helper errors must never be treated as success."""

    class _EmptyTimeoutDummyPM(DummyPM5020):
        def configure_channel(self, channel: PowerChannel, config: ChannelConfig) -> None:
            raise TimeoutError()

        def read_power(self, channel: PowerChannel) -> PowerReading:
            raise TimeoutError()

    worker = PM5020MonitorWorker(simulator_factory=_EmptyTimeoutDummyPM)
    worker.initialize()
    cfg_spy = QSignalSpy(worker.configuration_result)
    activity_spy = QSignalSpy(worker.activity_state)
    error_spy = QSignalSpy(worker.error_occurred)
    interval_spy = QSignalSpy(worker.monitor_interval_result)

    worker.connect_instrument("Simulator", "", 1)

    # 1. Empty-message TimeoutError() in configure_channels -> explicit failure, no false-success Connected / idle.
    prev_act = activity_spy.count()
    worker.configure_channels(
        ConfigurationRequest(
            generation=1,
            request_id=7,
            settings_revision=2,
            channel_configs=((PowerChannel.CH1, ChannelConfig()),),
        )
    )
    assert cfg_spy.count() == 1
    assert [cfg_spy.at(0)[i] for i in range(5)] == [1, 7, 2, False, "TimeoutError"]
    assert error_spy.count() == 1 and error_spy.at(0)[0] == "Channel configuration failed: TimeoutError"
    assert [activity_spy.at(i)[0] for i in range(prev_act, activity_spy.count())] == []

    # 2. Empty-message TimeoutError() during _poll (via start_monitoring) stops monitoring and emits error.
    prev_act = activity_spy.count()
    worker.start_monitoring(250)
    assert error_spy.count() == 2 and error_spy.at(1)[0] == "PM5020 measurement failed: TimeoutError"
    poll_activities = [activity_spy.at(i)[0] for i in range(prev_act, activity_spy.count())]
    assert poll_activities[-1] == "Connected / idle"
    worker.update_monitor_interval(1, 1, 9, 500)
    assert interval_spy.count() == 1 and interval_spy.at(0)[3] is False

    # 3. Defensive is-not-None check even if a helper directly returns an empty error string "".
    monkeypatch.setattr(pm_handoff_mod, "apply_monitor_channel_configs", lambda *_a, **_kw: "")
    monkeypatch.setattr(pm_handoff_mod, "poll_monitor_channels", lambda *_a, **_kw: "")

    worker.configure_channels(
        ConfigurationRequest(
            generation=1,
            request_id=8,
            settings_revision=3,
            channel_configs=((PowerChannel.CH1, ChannelConfig()),),
        )
    )
    assert cfg_spy.count() == 2 and [cfg_spy.at(1)[i] for i in range(5)] == [1, 8, 3, False, ""]
    assert error_spy.count() == 3 and error_spy.at(2)[0] == "Channel configuration failed: "

    prev_act = activity_spy.count()
    worker.start_monitoring(250)
    assert error_spy.count() == 4 and error_spy.at(3)[0] == "PM5020 measurement failed: "
    assert [activity_spy.at(i)[0] for i in range(prev_act, activity_spy.count())][-1] == "Connected / idle"
    worker.update_monitor_interval(1, 2, 10, 500)
    assert interval_spy.count() == 2 and interval_spy.at(1)[3] is False
    worker.shutdown()
