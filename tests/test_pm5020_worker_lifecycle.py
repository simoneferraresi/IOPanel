"""PM5020 asynchronous monitor worker lifecycle, serialization, shutdown, config revisions, and error-recovery tests."""

from __future__ import annotations

import threading

import numpy as np
import pytest
from PySide6.QtCore import QCoreApplication, QThread, QTimer
from PySide6.QtTest import QSignalSpy
from shiboken6 import isValid

import logic.pm5020_monitor as pm_monitor_mod
import logic.pm5020_sync_handoff as pm_handoff_mod
from hardware.dummy_pm5020 import DummyPM5020
from hardware.pm5020 import TLPMXPM5020
from hardware.pm5020_types import ChannelConfig, PM5020State, PowerChannel, PowerReading
from logic.device_lease_registry import DeviceLeaseRegistry, DeviceResource
from logic.pm5020_monitor import ConfigurationRequest, PM5020MonitorWorker
from logic.task_runner import TaskRunner
from tests.pure_helpers import FakeTLPMX
from ui.pm5020_panel import PM5020Panel


def _edit(field, text: str) -> None:
    field.setText(text)
    field.editingFinished.emit()


def _make_panel(qtbot=None, *, worker=None, settings=None, backend_mode="simulation", resource_name=""):
    panel = PM5020Panel(worker=worker, settings=settings, backend_mode=backend_mode, resource_name=resource_name)
    panel.configuration_timer.setInterval(0)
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
        panel.request_connect()
    _until(qtbot, lambda: panel.session.backend_state is PM5020State.IDLE, 3000)
    if wait_cfg:
        _until(qtbot, lambda: panel.session.configuration_applied)


def _shutdown(qtbot, panel: PM5020Panel) -> None:
    panel.request_shutdown()
    _until(qtbot, lambda: panel.shutdown_finished, 3000)


# =============================================================================
# 1. Asynchronous Worker Thread, Serialization, Shutdown & Config Revisions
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
    p.start_button.click()
    _until(qtbot, lambda: readings.count() >= 2, 3000)
    session_id, initial_history = p.session.monitor_session_id, len(p.ch1.trace_view.rows_snapshot())
    _edit(p.interval, "0.5")
    _until(qtbot, lambda: p.session.acknowledged_interval_ms == 500)
    assert p.session.monitor_session_id == session_id and len(p.ch1.trace_view.rows_snapshot()) >= initial_history
    assert p.worker.poll_timer is not None and p.worker.poll_timer.thread() == p.task.worker_thread
    latest_req = p.session.interval_request_id
    _edit(p.interval, "0.1")
    p.interval_unit.setCurrentText("ms")
    assert p.session.interval_request_id == latest_req and p.session.acknowledged_interval_ms == 500
    _edit(p.interval, "1500")
    _until(qtbot, lambda: p.session.acknowledged_interval_ms == 1500)
    assert (p.ch1.reading_label.text(), p.ch2.reading_label.text()) == ("10", "800")
    _until(qtbot, lambda: not p.traces.redraw_pending)
    assert p.ch1.curve.getData()[1][-1] == pytest.approx(10) and p.ch2.curve.getData()[1][-1] == pytest.approx(800)
    assert p.ch1.plot.getAxis("left").labelText == "Optical power" and p.ch1.plot.getAxis("left").labelUnits == "mW"

    # Pause/resume preserves history; stop retains it; second start clears prior session.
    assert p.pause_resume_button.text() == "Pause"
    p.pause_resume_button.click()
    _until(qtbot, lambda: p.session.paused)
    assert p.pause_resume_button.text() == "Resume"
    retained, req_count = len(p.ch1.trace_view.rows_snapshot()), p.session.interval_request_id
    _edit(p.interval, "2000")
    assert p.session.interval_request_id == req_count
    resume_requests = QSignalSpy(p.resume_requested)
    p.pause_resume_button.click()
    _until(
        qtbot,
        lambda: not p.session.paused and len(p.ch1.trace_view.rows_snapshot()) > retained and readings.count() >= 4,
    )
    assert resume_requests.count() == 1 and resume_requests.at(0)[0] == 2000 and p.pause_resume_button.text() == "Pause"
    p.stop_requested.emit()
    _until(qtbot, lambda: not p.session.monitor_session)
    assert len(p.ch1.trace_view.rows_snapshot()) > 0
    _edit(p.interval, "250")
    p.start_button.click()
    _until(qtbot, lambda: p.session.monitor_session and bool(p.ch1.trace_view.rows_snapshot()))
    assert p.ch1.trace_view.rows_snapshot()[0][0] < 0.1
    p.stop_requested.emit()
    _until(qtbot, lambda: not p.session.monitor_session)
    p.clear_history()
    assert (
        not p.ch1.trace_view.rows_snapshot()
        and not p.ch2.trace_view.rows_snapshot()
        and p.ch1.reading_label.text() == "—"
    )
    p.request_disconnect()
    _until(qtbot, lambda: p.session.backend_state is PM5020State.DISCONNECTED)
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
    p.start_button.click()
    handled: list[bool] = []
    QTimer.singleShot(0, lambda: (handled.append(True), gui_ran.set()))
    _until(qtbot, lambda: bool(handled) and bool(p.ch2.trace_view.rows_snapshot()), 3000)
    assert (
        max_active == 1
        and len(p.ch1.trace_view.rows_snapshot()) <= 2400
        and len(p.ch2.trace_view.rows_snapshot()) <= 2400
    )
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
    p.start_button.click()
    _until(qtbot, entered.is_set)
    gui_timer_ran, preserved = [], []
    p.service_controller.shutdown_timer.setInterval(10)
    p.shutdown_timeout.connect(
        lambda _m: (preserved.append(p.task.worker_thread.isRunning()), QTimer.singleShot(0, release_read.set))
    )
    p.request_shutdown()
    QTimer.singleShot(0, lambda: gui_timer_ran.append(True))
    _until(qtbot, lambda: bool(gui_timer_ran) and p.shutdown_finished, 3000)
    assert entered.is_set() and gui_timer_ran and preserved == [True]


def test_invalid_physical_configuration_restores_menu_operation_state(qtbot):
    p = _worker_panel(qtbot, backend_mode="physical", resource_name="")
    p.request_connect()
    _until(qtbot, lambda: p.session.activity == "Disconnected")
    assert p.session.backend_state is PM5020State.DISCONNECTED and not p.session.connection_request_pending
    assert "resource identifier" in p.error_label.text()
    _shutdown(qtbot, p)


def test_configuration_is_automatic_and_latest_revision_is_acknowledged(qtbot):
    p = _worker_panel(qtbot)
    p.configuration_timer.setInterval(10)
    _wait_ready(qtbot, p, wait_cfg=False)
    assert not p.start_button.isEnabled()
    _until(qtbot, lambda: p.session.configuration_applied)
    assert not hasattr(p, "apply_button") and p.start_button.isEnabled()
    for wl in ("1549", "1548"):
        _edit(p.ch1.wavelength, wl)
        assert not p.session.configuration_applied
        _until(qtbot, lambda: p.session.configuration_applied)
        assert p.start_button.isEnabled()
    p.ch1.unit.setCurrentText("W")
    assert p.session.configuration_applied
    p.request_disconnect()
    _until(qtbot, lambda: p.session.backend_state is PM5020State.DISCONNECTED)
    assert not p.session.configuration_applied
    _wait_ready(qtbot, p, wait_cfg=False)
    assert not p.start_button.isEnabled()
    _until(qtbot, lambda: p.session.configuration_applied)
    _shutdown(qtbot, p)


def test_thread_finished_callback_runs_on_gui_thread_and_is_idempotent(qtbot):
    class TrackingPanel(PM5020Panel):
        def __init__(self):
            self.cb_threads: list[tuple[QThread, int]] = []
            super().__init__()
            self.configuration_timer.setInterval(0)

        def _on_thread_finished(self):
            self.cb_threads.append((QThread.currentThread(), threading.get_ident()))
            super()._on_thread_finished()

    p = TrackingPanel()
    qtbot.addWidget(p)
    _wait_ready(qtbot, p, wait_cfg=False)
    p.service_controller.shutdown_timer.start(2000)
    c_spy = QSignalSpy(p.shutdown_complete)
    p.request_shutdown()
    p.request_shutdown()
    _until(qtbot, lambda: p.shutdown_finished)
    assert p.cb_threads == [(QThread.currentThread(), threading.get_ident())]
    assert not p.service_controller.shutdown_timer.isActive() and c_spy.count() == 1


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
    p.configuration_timer.setInterval(10)
    _wait_ready(qtbot, p, wait_cfg=False)
    _until(qtbot, lambda: p.session.backend_state is PM5020State.ERROR and p.session.pending_configuration is None)
    assert not p.session.configuration_applied and not p.start_button.isEnabled() and meter.config_calls == 2
    p.stop_requested.emit()
    _until(qtbot, lambda: p.session.activity == "Recovery required")
    assert p.session.backend_state is PM5020State.ERROR
    p.disconnect_requested.emit(p.session.connection_generation + 1)
    _until(qtbot, lambda: p.session.backend_state is PM5020State.DISCONNECTED)
    p.stop_requested.emit()
    _until(qtbot, lambda: p.session.activity == "Disconnected")
    _shutdown(qtbot, p)


def test_connected_configuration_rejects_invalid_and_both_disabled_settings(qtbot):
    meter = DummyPM5020()
    p = _worker_panel(qtbot, lambda: meter)
    _wait_ready(qtbot, p)
    prev = dict(meter.channel_configs)
    _edit(p.ch1.wavelength, "")
    _until(qtbot, lambda: "Invalid channel settings" in p.error_label.text(), 1000)
    assert meter.channel_configs == prev
    _edit(p.ch1.wavelength, "1550")
    _until(qtbot, lambda: p.session.configuration_applied)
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
    p.request_connect()
    _until(qtbot, entered.is_set)
    assert not p.start_button.isEnabled()
    _edit(p.ch1.wavelength, "1547")
    latest_rev = p.session.settings_revision
    release.set()
    _until(qtbot, lambda: p.session.configuration_applied, 3000)
    assert p.session.settings_revision == latest_rev and p.start_button.isEnabled()
    assert meter.channel_configs[PowerChannel.CH1].wavelength_nm == pytest.approx(1547)
    _shutdown(qtbot, p)


def test_real_worker_poll_interval_revert_and_double_resume_race_converge(qtbot):
    p = _worker_panel(qtbot, DummyPM5020)
    _wait_ready(qtbot, p)
    p.start_button.click()
    _until(qtbot, lambda: p.session.monitor_session and p.session.acknowledged_interval_ms == 1000, 3000)

    # 1. Rapid in-flight 1000 -> 500 -> 1000 ms revert converges worker timer & trace metadata.
    p.interval_unit.setCurrentText("ms")
    _edit(p.interval, "500")
    _edit(p.interval, "1000")
    _until(
        qtbot, lambda: p.session.pending_interval_request is None and p.session.acknowledged_interval_ms == 1000, 3000
    )
    assert p.traces.final_poll_ms == 1000 and p.worker.poll_timer is not None and p.worker.poll_timer.interval() == 1000

    # 2. Double-resume race disables second click and converges post-resume edit (500 -> 750 ms).
    p.pause_resume_button.click()
    _until(qtbot, lambda: p.session.paused)
    _edit(p.interval, "500")
    assert p.session.requested_interval_ms == 500
    resume_spy = QSignalSpy(p.resume_requested)
    p.resume_requested.disconnect(p.worker.resume_monitoring)
    dispatched: list[int] = []
    p.resume_requested.connect(dispatched.append)

    p.pause_resume_button.click()
    assert dispatched == [500] and p.session.resuming_interval_ms == 500 and not p.pause_resume_button.isEnabled()
    _edit(p.interval, "750")
    assert (
        p.session.requested_interval_ms == 750
        and p.session.resuming_interval_ms == 500
        and not p.pause_resume_button.isEnabled()
    )
    p.action_coordinator.toggle_pause_resume()
    assert dispatched == [500] and resume_spy.count() == 1

    p.resume_requested.disconnect(dispatched.append)
    p.resume_requested.connect(p.worker.resume_monitoring)
    p.resume_requested.emit(500)
    _until(
        qtbot,
        lambda: (
            not p.session.paused
            and p.session.resuming_interval_ms is None
            and p.session.pending_interval_request is None
            and p.session.acknowledged_interval_ms == 750
        ),
        3000,
    )
    assert p.traces.final_poll_ms == 750 and p.worker.poll_timer is not None and p.worker.poll_timer.interval() == 750
    assert p.pause_resume_button.isEnabled() and p.pause_resume_button.text() == "Pause"
    _shutdown(qtbot, p)


def test_non_finite_poll_reading_transitions_worker_and_panel_to_error_recovery(qtbot):
    worker = PM5020MonitorWorker(
        physical_factory=lambda: TLPMXPM5020(driver_factory=lambda: FakeTLPMX(power_reading=float("nan")))
    )
    p = _make_panel(qtbot, worker=worker, backend_mode="physical", resource_name="USB0::0x1313::0x80BB::SIM::INSTR")
    p.request_connect()
    _wait_ready(qtbot, p, connect=False)
    p.start_button.click()
    _until(qtbot, lambda: p.session.backend_state is PM5020State.ERROR, 3000)
    assert p.session.activity == "Recovery required" and not p.session.monitor_session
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
    assert worker.connection_generation == 1
    worker.connect_instrument("Simulator", "", 2)
    assert worker.connection_generation == 1 and any("Disconnect the current PM5020" in m for m in errors)
    worker.configure_channels(ConfigurationRequest(1, 1, 1, ((PowerChannel.CH1, ChannelConfig()),)))
    assert config_results == [(1, 1, 1, True, "")]
    worker.disconnect_instrument(3)
    assert worker.connection_generation == 3
    worker.connect_instrument("InvalidBackend", "", 4)
    worker.connect_instrument("Physical PM5020", "   ", 5)
    assert worker.connection_generation == 3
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
    sync_worker._backend = backend
    sync_worker.sync_handoff.lease = lease
    sync_worker.sync_handoff.token = 7
    sync_worker.sync_handoff.generation = 1
    states, activities = [], []
    sync_worker.instrument_state.connect(states.append)
    sync_worker.activity_state.connect(activities.append)
    sync_worker.recover_synchronized(True)
    assert discard_calls == [True] and released == ["closed"]
    assert backend.state is PM5020State.DISCONNECTED and not backend.is_connected()
    assert (
        sync_worker.backend is None
        and sync_worker.sync_handoff.lease is None
        and sync_worker.sync_handoff.token is None
    )
    assert states[-1] is PM5020State.DISCONNECTED and activities[-1] == "Disconnected"
    reg.confirm_recovery(lease, operator_confirmed=True)


# =============================================================================
# 2. Unstarted Panel Lifetime, D16 Docstring/Handshake & Empty-Message Failures
# =============================================================================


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
    _until(qtbot, lambda: started_panel.session.backend_state is PM5020State.IDLE, 5000)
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
