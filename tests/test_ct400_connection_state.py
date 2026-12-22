"""CT400 physical connection authorization, explicit retry, captured-input disconnect, and scan recovery safety tests."""

from __future__ import annotations

from threading import Event, Thread
from types import SimpleNamespace

import numpy as np
import pytest
import shiboken6
from PySide6.QtCore import QCoreApplication, Qt
from PySide6.QtWidgets import QMessageBox

from config_model import AppConfig
from hardware import ct400_init_worker
from hardware.ct400_init_worker import CT400InitOutcome
from hardware.ct400_types import Enable, InstrumentError, LaserInput, ScanWaitResult
from hardware.dummy_ct400 import DummyCT400
from hardware.interfaces import CT400SafetyIssue
from logic.ct400_state_machine import CT400OperationState, CT400Status
from logic.device_lease_registry import DeviceLeaseRegistry
from logic.synchronized_owner_leases import SynchronizedOwnerLeases
from logic.task_runner import TaskRunner
from tests.qt_helpers import (
    FakeAlignmentPiezo,
    build_test_mainwindow,
    fake_physical_ct400,
    make_in_memory_config,
    make_settings,
    module_widget_scope,
    stub_message_boxes,
)
from ui.control_panel import (
    CT400ConnectionSignals,
    CT400ConnectionWorker,
    CT400ControlPanel,
    HistogramControlPanel,
    ScanSettings,
)


def _config(backend: str = "simulation", input_port: int = 3) -> AppConfig:
    return make_in_memory_config(ct400_backend=backend, scan_defaults_overrides={"input_port": input_port})  # type: ignore[arg-type]


class _FakePool:
    def __init__(self) -> None:
        self.threads: list[Thread] = []

    def start(self, worker) -> None:
        t = Thread(target=worker.run)
        self.threads.append(t)
        t.start()

    def join_all(self) -> None:
        for t in self.threads:
            t.join()


def _reset_ct400_window(w, *, backend: str = "simulation", input_port: int = 3) -> None:
    w.ct400_controller.error_reset_timer.stop()
    w._lazy_init_timer.stop()
    cfg = _config(backend=backend, input_port=input_port)
    w.config = cfg
    w.device_lease_registry = DeviceLeaseRegistry()
    w.synchronized_owner_leases = SynchronizedOwnerLeases(w.device_lease_registry)
    w.services.init_tasks.clear()
    w.ct400_controller.init_tracker.disposed_candidates.clear()
    w.ct400_device = None
    w.ct400_task = None
    w.ct400_controller.init_tracker.pending_device_replacement = None
    w.ct400_controller.init_tracker.active_init_attempt_id = None
    w.ct400_controller.init_tracker.latest_finished_attempt_id = 0
    for field, val in (
        ("operation_lease", None),
        ("connected_laser_input", None),
        ("cleanup_laser_input", None),
        ("pending_connect_speed", None),
        ("connected_speed_nm_s", None),
        ("operation_state", CT400OperationState.IDLE),
        ("operation_token", 0),
        ("connection_configured", False),
        ("scan_state_uncertain", False),
        ("recovery_disconnect_completed", False),
        ("recovery_input_matches", True),
    ):
        w.ct400_controller.set_fsm_field(field, val)
    w.is_ct400_connected_state = False
    ctrl = w.initialized_panel("control_panel")
    for p in [x for x in (w.histogram_control, ctrl) if x is not None]:
        p.config = cfg
        p.set_instrument(None)
        p.set_ct400_operation_state("IDLE")
        p._calibration_blocked = False
        p.load_defaults_from_config(cfg)
        p.input_port.setCurrentIndex(0)
    if ctrl is not None:
        ctrl.connected_speed_nm_s = None
        ctrl.scan_worker = ctrl.scan_thread = None
        ctrl.motor_speed.setReadOnly(False)
        ctrl.motor_speed.setToolTip("")
        ctrl.scan_btn.setToolTip("")
    align = w.initialized_panel("alignment")
    if align is not None:
        align._active_mode, align._ct400_operation_state = None, "IDLE"
        align.reset_shutdown_state()
        align.clear_safety_quarantine()
        align.clear_hardware()
        align.input_port_combo.setCurrentIndex(0)
    w.ct400_controller.update_visuals(CT400Status.UNKNOWN, "Initializing...")
    w.ct400_controller.error_reset_timer.stop()
    w.ct400_controller.init_coordinator.update_retry_action()
    w.statusBar().clearMessage()


@pytest.fixture(scope="module")
def shared_ct400_window(qapp, tmp_path_factory):
    def _build():
        kw = {"config": _config(), "settings": make_settings(tmp_path_factory.mktemp("mod-ct400-conn") / "prefs.ini")}
        w = build_test_mainwindow(qapp, register_qtbot=False, **kw)
        _reset_ct400_window(w)
        return w

    with module_widget_scope(qapp, _build) as w:
        yield w


@pytest.fixture
def ct400_window(shared_ct400_window):
    _reset_ct400_window(shared_ct400_window)
    try:
        yield shared_ct400_window
    finally:
        _reset_ct400_window(shared_ct400_window)


@pytest.fixture
def physical_ct400_window(shared_ct400_window):
    _reset_ct400_window(shared_ct400_window, backend="physical")
    try:
        yield shared_ct400_window
    finally:
        _reset_ct400_window(shared_ct400_window)


def _select_inputs(w, laser_input: LaserInput) -> None:
    for p in (w.control_panel, w.histogram_control):
        p.input_port.setCurrentIndex(p.input_port.findData(laser_input))


def _assert_ops_enabled(w, enabled: bool) -> None:
    assert w.control_panel.scan_btn.isEnabled() is enabled
    assert w.histogram_control.monitor_btn.isEnabled() is enabled


def _assert_alignment_buttons(panel, enabled: bool) -> None:
    assert all(b.isEnabled() is enabled for b in (panel.align_button, panel.spiral_align_button, panel.map_button))


@pytest.fixture
def captured_tasks(monkeypatch):
    tasks = []
    monkeypatch.setattr(TaskRunner, "start", lambda t: tasks.append(t))
    try:
        yield tasks
    finally:
        for t in tasks:
            shiboken6.isValid(t) and t.deleteLater()


@pytest.mark.parametrize(("use_dummy", "expected_enabled"), [(False, False), (True, True)], ids=["physical", "dummy"])
def test_ct400_controls_enabled_only_for_dummy_without_physical_connect(qtbot, use_dummy, expected_enabled):
    dev = DummyCT400() if use_dummy else fake_physical_ct400()
    scan, monitor = CT400ControlPanel(ScanSettings(), None, _config()), HistogramControlPanel(None, _config())
    qtbot.addWidget(scan)
    qtbot.addWidget(monitor)
    scan.set_instrument(dev)
    monitor.set_instrument(dev)
    assert scan.scan_btn.isEnabled() is expected_enabled and monitor.monitor_btn.isEnabled() is expected_enabled


def test_scan_start_rejects_missing_ct400_when_connected_flag_is_true(qtbot, monkeypatch, caplog):
    p = CT400ControlPanel(ScanSettings(), None, AppConfig())
    qtbot.addWidget(p)
    p.is_instrument_connected, p.ct400 = True, None
    starts = []
    boxes = stub_message_boxes(monkeypatch)
    monkeypatch.setattr(
        "ui.ct400_scan_panel.ScanWorker", lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("no worker"))
    )
    p.operation_started.connect(lambda: starts.append(True))
    p._start_scan()
    assert boxes.warnings == [(p, "Not Connected", "CT400 device is not connected.")]
    assert not p.scanning and p.scan_worker is None and p.scan_thread is None
    assert starts == [] and "connected flag is true" in caplog.text


def test_generic_scan_operation_error_uses_neutral_message(monkeypatch):
    boxes = stub_message_boxes(monkeypatch)
    CT400ControlPanel._handle_scan_error(
        None, InstrumentError(code=None, message="setting sampling failed", source="ScanWorker")
    )
    assert len(boxes.criticals) == 1 and boxes.criticals[0][1] == "CT400 Operation Error"
    assert boxes.criticals[0][2] == "CT400 operation failed:\n\nsetting sampling failed"


def test_physical_actions_follow_confirmed_input_and_connection_transitions(ct400_window):
    w = ct400_window
    w.ct400_controller.init_coordinator.on_ct400_initialized(fake_physical_ct400())
    assert w.ct400_status_label.text() == "CT400: Ready (Disconnected)"
    _assert_ops_enabled(w, False)
    _select_inputs(w, LaserInput.LI_3)
    w.ct400_controller.set_operation_state(CT400OperationState.CONNECTING)
    _assert_ops_enabled(w, False)
    w.ct400_controller.set_operation_state(CT400OperationState.IDLE)
    w.ct400_controller.handle_connection_success("Connected", LaserInput.LI_3)
    assert w.ct400_status_label.text() == "CT400: Connected"
    _assert_ops_enabled(w, True)
    _select_inputs(w, LaserInput.LI_2)
    _assert_ops_enabled(w, False)
    assert w.ct400_status_label.text() == "CT400: Connected"
    _select_inputs(w, LaserInput.LI_3)
    _assert_ops_enabled(w, True)
    w.ct400_controller.set_operation_state(CT400OperationState.DISCONNECTING)
    _assert_ops_enabled(w, False)
    w.ct400_controller.handle_disconnection_success("Disconnected")
    w.ct400_controller.handle_connection_operation_finished()
    _assert_ops_enabled(w, False)
    w.ct400_controller.handle_connection_success("Reconnected", LaserInput.LI_3)
    assert w.control_panel.scan_btn.isEnabled()
    w.ct400_controller.handle_connection_failure("Disconnect failed")
    _assert_ops_enabled(w, False)


def test_disconnect_worker_uses_the_input_captured_by_connect():
    cfg, calls = _config(input_port=1), []
    CT400ConnectionWorker(
        SimpleNamespace(cmd_laser=lambda **kw: calls.append(kw)), cfg, connect=False, laser_input=LaserInput.LI_4
    ).run()
    s = cfg.scan_defaults
    assert calls == [
        {
            "laser_input": LaserInput.LI_4,
            "enable": Enable.DISABLE,
            "wavelength": s.safe_parking_wavelength,
            "power": s.laser_power,
        }
    ]


@pytest.fixture
def queued_signals(ct400_window):
    s, conn = CT400ConnectionSignals(ct400_window), Qt.ConnectionType.QueuedConnection
    for sig, slot in (
        (s.connection_succeeded, ct400_window.ct400_controller.handle_connection_success),
        (s.connection_failed, ct400_window.ct400_controller.handle_connection_failure),
        (s.disconnection_succeeded, ct400_window.ct400_controller.handle_disconnection_success),
        (s.disconnection_failed, ct400_window.ct400_controller.handle_disconnection_failure),
        (s.finished, ct400_window.ct400_controller.handle_connection_operation_finished),
    ):
        sig.connect(slot, conn)
    try:
        yield s
    finally:
        s.deleteLater()


def _emit_signal_batch(s, label: str, token: int, device) -> None:
    s.connection_succeeded.emit(f"{label} success", LaserInput.LI_4, token, device)
    s.connection_failed.emit(f"{label} failure", token, device)
    s.disconnection_succeeded.emit(f"{label} disconnect", token, device)
    s.disconnection_failed.emit(f"{label} disconnect failure", token, device)
    s.finished.emit(token, device)
    QCoreApplication.processEvents()


def test_queued_connection_signals_preserve_payload_and_reject_stale_or_replaced_callbacks(
    qtbot, ct400_window, queued_signals
):
    w, dev = ct400_window, fake_physical_ct400()
    w.ct400_controller.init_coordinator.on_ct400_initialized(dev)
    token = w.ct400_controller.fsm.operation_token
    _select_inputs(w, LaserInput.LI_4)
    w.ct400_controller.set_operation_state(CT400OperationState.CONNECTING)
    _emit_signal_batch(queued_signals, "Stale", token - 1, dev)
    snap = w.ct400_connection_snapshot()
    assert snap.connected_laser_input is None and snap.operation_state_name == "CONNECTING"
    w.ct400_controller.set_operation_state(CT400OperationState.CONNECTING)
    queued_signals.connection_succeeded.emit("Connected on LI_4", LaserInput.LI_4, token, dev)
    qtbot.waitUntil(lambda: w.ct400_connection_snapshot().connected_laser_input is LaserInput.LI_4)
    snap = w.ct400_connection_snapshot()
    assert snap.cleanup_laser_input is LaserInput.LI_4 and snap.connection_configured
    assert not w.control_panel.scan_btn.isEnabled()
    queued_signals.finished.emit(token, dev)
    qtbot.waitUntil(lambda: w.ct400_connection_snapshot().operation_state_name == "IDLE")
    _assert_ops_enabled(w, True)
    rep = fake_physical_ct400()
    w.ct400_controller.init_coordinator.on_ct400_initialized(rep)
    rep_token = w.ct400_controller.fsm.operation_token
    snap = w.ct400_connection_snapshot()
    assert not w.control_panel.scan_btn.isEnabled() and snap.connected_laser_input is None
    assert snap.cleanup_laser_input is LaserInput.LI_4 and w.ct400_device is dev
    assert w.ct400_controller.init_tracker.pending_device_replacement is rep
    w.ct400_controller.handle_connection_success("Late old success", LaserInput.LI_4, token, dev)
    assert not w.control_panel.scan_btn.isEnabled() and w.ct400_connection_snapshot().connected_laser_input is None
    w.ct400_controller.set_operation_state(CT400OperationState.CONNECTING)
    w.ct400_controller.handle_connection_operation_finished(token, dev)
    assert w.ct400_connection_snapshot().operation_state_name == "CONNECTING"
    _emit_signal_batch(queued_signals, "Old device", rep_token, rep)
    snap = w.ct400_connection_snapshot()
    assert snap.connected_laser_input is None and snap.operation_state_name == "CONNECTING"
    w.ct400_controller.set_operation_state(CT400OperationState.IDLE)


def test_queued_disconnect_and_failure_revoke_authorization_but_keep_cleanup_input(qtbot, ct400_window, queued_signals):
    w, dev = ct400_window, fake_physical_ct400()
    w.ct400_controller.init_coordinator.on_ct400_initialized(dev)
    token = w.ct400_controller.fsm.operation_token
    _select_inputs(w, LaserInput.LI_4)
    queued_signals.connection_failed.emit("Connect failed", token, dev)
    qtbot.waitUntil(lambda: w.ct400_controller.fsm.visual_state.name == "ERROR")
    snap = w.ct400_connection_snapshot()
    assert (snap.connected_laser_input, snap.cleanup_laser_input) == (None, None)
    assert not snap.connection_configured and not w.control_panel.scan_btn.isEnabled()
    token += 1
    w.ct400_controller.set_fsm_field("operation_token", token)
    queued_signals.connection_succeeded.emit("Connected on LI_4", LaserInput.LI_4, token, dev)
    qtbot.waitUntil(lambda: w.ct400_connection_snapshot().connected_laser_input is LaserInput.LI_4)
    queued_signals.disconnection_failed.emit("Disconnect failed", token, dev)
    qtbot.waitUntil(lambda: w.ct400_connection_snapshot().connected_laser_input is None)
    snap = w.ct400_connection_snapshot()
    assert snap.cleanup_laser_input is LaserInput.LI_4 and snap.connection_configured
    _assert_ops_enabled(w, False)
    assert w.ct400_controller.fsm.visual_state.name == "DISCONNECT_UNCONFIRMED"
    assert w.ct400_connect_action.isChecked() and "Retry" in w.ct400_connect_action.text()
    assert w.ct400_controller.disable_configured_input_for_shutdown()
    assert (dev.laser_calls[-1]["laser_input"], dev.laser_calls[-1]["enable"]) == (LaserInput.LI_4, Enable.DISABLE)
    w.ct400_controller.set_fsm_field("connection_configured", False)
    next_token = token + 1
    w.ct400_controller.set_fsm_field("operation_token", next_token)
    queued_signals.connection_succeeded.emit("Reconnected on LI_4", LaserInput.LI_4, next_token, dev)
    qtbot.waitUntil(lambda: w.ct400_connection_snapshot().connected_laser_input is LaserInput.LI_4)
    queued_signals.disconnection_succeeded.emit("Disconnected", next_token, dev)
    qtbot.waitUntil(lambda: not w.ct400_connection_snapshot().connection_configured)
    snap = w.ct400_connection_snapshot()
    assert (snap.connected_laser_input, snap.cleanup_laser_input) == (None, None)
    _assert_ops_enabled(w, False)


@pytest.fixture
def fake_pool(monkeypatch):
    from ui.shell import ct400_controller as ct400_ctrl_module

    pool = _FakePool()
    monkeypatch.setattr(ct400_ctrl_module, "QThreadPool", SimpleNamespace(globalInstance=lambda: pool))
    try:
        yield pool
    finally:
        pool.join_all()


@pytest.mark.parametrize("retry_succeeds", [True, False])
def test_gui_disconnect_retry_stays_on_captured_input_after_failure(
    qtbot, monkeypatch, ct400_window, fake_pool, retry_succeeds
):
    w = ct400_window
    stub_message_boxes(monkeypatch)
    dev, calls, disconnect_count = fake_physical_ct400(), [], 0
    dev.set_laser = lambda **kw: calls.append(("connect", kw["laser_input"]))

    def cmd_laser(**kw):
        nonlocal disconnect_count
        disconnect_count += 1
        calls.append(("disconnect", kw["laser_input"]))
        if disconnect_count == 1 or not retry_succeeds:
            raise RuntimeError("mock disconnect not confirmed")

    dev.cmd_laser = cmd_laser
    w.ct400_controller.init_coordinator.on_ct400_initialized(dev)
    w.config.scan_defaults.input_port = 4
    _select_inputs(w, LaserInput.LI_4)
    w.ct400_connect_action.trigger()
    fake_pool.threads[-1].join()
    qtbot.waitUntil(
        lambda: (
            w.ct400_connection_snapshot().connected_laser_input is LaserInput.LI_4
            and w.ct400_connection_snapshot().operation_state_name == "IDLE"
        )
    )
    _assert_ops_enabled(w, True)
    w.config.scan_defaults.input_port = 1
    w.ct400_connect_action.trigger()
    fake_pool.threads[-1].join()
    qtbot.waitUntil(
        lambda: (
            w.ct400_controller.fsm.visual_state.name == "DISCONNECT_UNCONFIRMED"
            and w.ct400_connection_snapshot().operation_state_name == "IDLE"
        )
    )
    snap = w.ct400_connection_snapshot()
    assert snap.cleanup_laser_input is LaserInput.LI_4 and snap.connected_laser_input is None
    assert w.ct400_connect_action.isChecked() and "Retry" in w.ct400_connect_action.text()
    _assert_ops_enabled(w, False)
    w.ct400_connect_action.trigger()
    fake_pool.threads[-1].join()
    qtbot.waitUntil(lambda: disconnect_count == 2 and w.ct400_connection_snapshot().operation_state_name == "IDLE")
    assert [p for _, p in calls] == [LaserInput.LI_4] * 3 and all(p is not LaserInput.LI_1 for _, p in calls)
    snap = w.ct400_connection_snapshot()
    if retry_succeeds:
        assert not snap.connection_configured and snap.cleanup_laser_input is None
        assert w.ct400_controller.fsm.visual_state.name == "DISCONNECTED"
    else:
        assert snap.connection_configured and snap.cleanup_laser_input is LaserInput.LI_4
        assert w.ct400_controller.fsm.visual_state.name == "DISCONNECT_UNCONFIRMED"
        _assert_ops_enabled(w, False)


def test_replacement_waits_for_confirmed_disconnect_before_closing_old_device(ct400_window):
    w, old, rep, closed = ct400_window, fake_physical_ct400(), fake_physical_ct400(), []
    old.close = lambda: closed.append("close")
    old.set_laser = old.cmd_laser = lambda **_kw: None
    w.ct400_controller.init_coordinator.on_ct400_initialized(old)
    w.ct400_controller.handle_connection_success("Connected", LaserInput.LI_4)
    w.ct400_controller.init_coordinator.on_ct400_initialized(rep)
    assert w.ct400_device is old and w.ct400_controller.init_tracker.pending_device_replacement is rep
    assert (
        closed == []
        and w.ct400_connection_snapshot().cleanup_laser_input is LaserInput.LI_4
        and not w.control_panel.scan_btn.isEnabled()
    )
    for method, msg, exp in (
        (w.ct400_controller.handle_disconnection_failure, "no", old),
        (w.ct400_controller.handle_disconnection_success, "ok", rep),
    ):
        tok = w.ct400_controller.fsm.operation_token + 1
        w.ct400_controller.set_fsm_field("operation_token", tok)
        w.ct400_controller.set_operation_state(CT400OperationState.DISCONNECTING)
        method(msg, tok, old)
        w.ct400_controller.handle_connection_operation_finished(tok, old)
        assert w.ct400_device is exp
    assert w.ct400_connection_snapshot().cleanup_laser_input is None and closed == ["close"]


def test_unknown_configured_input_blocks_reconnect_and_shutdown_guess(monkeypatch, ct400_window):
    w, dev = ct400_window, fake_physical_ct400()
    stub_message_boxes(monkeypatch)
    w.ct400_controller.init_coordinator.on_ct400_initialized(dev)
    w.ct400_controller.set_fsm_field("connection_configured", True)
    w.ct400_controller.handle_disconnection_failure("disconnect state unknown")
    assert (
        w.ct400_controller.fsm.visual_state.name == "DISCONNECT_UNCONFIRMED" and not w.ct400_connect_action.isEnabled()
    )
    _assert_ops_enabled(w, False)
    w.ct400_controller.handle_connect_action_triggered(True)
    assert (
        dev.laser_calls == []
        and not w.ct400_controller.disable_configured_input_for_shutdown()
        and dev.laser_calls == []
    )


def _wire_scan_dev(dev, events, start_scan, scan_wait_end=None):
    dev.set_scan = dev.set_sampling_res = dev.set_detector_array = lambda *_a, **_kw: None
    dev.start_scan, dev.stop_scan = start_scan, lambda: events.append(("stop",))
    if scan_wait_end is not None:
        dev.scan_wait_end = scan_wait_end
    dev.get_data_points = lambda _d: (np.array([1500.0, 1501.0]), np.array([[1.0, 2.0]]))
    dev.get_all_powers = lambda: SimpleNamespace(pout=-20.0)


def _prep_physical_ops(w, monkeypatch, dev, li: LaserInput) -> None:
    stub_message_boxes(monkeypatch)
    w.ct400_controller.init_coordinator.on_ct400_initialized(dev)
    _select_inputs(w, li)
    w.ct400_controller.handle_connection_success("Connected", li)


@pytest.mark.parametrize(
    ("result_code", "request_stop", "expected_stop_calls"),
    [(0, False, 0), (1, True, 1), (100, False, 0)],
    ids=["success", "documented-cancellation", "documented-warning"],
)
def test_normal_physical_scan_outcomes_preserve_authorization(
    qtbot, monkeypatch, ct400_window, result_code, request_stop, expected_stop_calls
):
    w, dev, events = ct400_window, fake_physical_ct400(), []
    start_entered, wait_entered, release_wait = Event(), Event(), Event()
    if not request_stop:
        release_wait.set()
    dev.cmd_laser = lambda **kw: events.append(("laser", kw["laser_input"], kw["enable"]))
    wait_fn = lambda: (
        wait_entered.set(),
        assert_event(release_wait, "scan wait"),
        ScanWaitResult(result_code, "doc" if result_code else ""),
    )[2]
    _wire_scan_dev(dev, events, lambda: (start_entered.set(), None)[1], wait_fn)
    _prep_physical_ops(w, monkeypatch, dev, LaserInput.LI_3)
    try:
        w.control_panel.scan_btn.click()
        qtbot.waitUntil(start_entered.is_set)
        qtbot.waitUntil(wait_entered.is_set)
        if request_stop:
            w.control_panel.scan_btn.click()
            assert events.count(("stop",)) == 1
            release_wait.set()
        qtbot.waitUntil(
            lambda: w.ct400_connection_snapshot().operation_state_name == "IDLE" and w.control_panel.scan_thread is None
        )
        snap = w.ct400_connection_snapshot()
        assert events.count(("stop",)) == expected_stop_calls and not snap.scan_state_uncertain
        assert (snap.connected_laser_input, snap.cleanup_laser_input) == (LaserInput.LI_3, LaserInput.LI_3)
        assert snap.connection_configured
        _assert_ops_enabled(w, True)
    finally:
        release_wait.set()
        qtbot.waitUntil(lambda: w.control_panel.scan_thread is None)


def assert_event(ev: Event, label: str) -> None:
    if not ev.wait(5):
        raise TimeoutError(f"test did not release {label}")


@pytest.mark.parametrize(
    ("cleanup_fails", "recovery_disconnect_succeeds", "operator_confirms_safe_state"),
    [(False, True, True), (False, False, False), (True, True, True), (False, True, False)],
    ids=["start-fail-confirm", "start-fail-disc-fail", "cleanup-fail-confirm", "start-fail-no-confirm"],
)
def test_scanstart_exception_revokes_authorization_and_requires_explicit_recovery(
    qtbot,
    monkeypatch,
    caplog,
    ct400_window,
    fake_pool,
    cleanup_fails,
    recovery_disconnect_succeeds,
    operator_confirms_safe_state,
):
    caplog.set_level("INFO", logger="LabApp.control_panel")
    w, cp, dev, events, set_laser_calls = ct400_window, ct400_window.control_panel, fake_physical_ct400(), [], []
    start_entered, release_start, disconnect_count = Event(), Event(), 0

    def cmd_laser(**kw):
        nonlocal disconnect_count
        disconnect_count += 1
        events.append(("laser", kw["laser_input"], kw["enable"]))
        if (cleanup_fails and disconnect_count == 2) or (disconnect_count >= 3 and not recovery_disconnect_succeeds):
            raise RuntimeError("mock disconnect failure")

    def start_scan():
        start_entered.set()
        assert_event(release_start, "ScanStart")
        raise OSError(0xEEDFADE, "mock ScanStart failure")

    dev.cmd_laser, dev.set_laser = cmd_laser, lambda **kw: set_laser_calls.append(kw)
    _wire_scan_dev(dev, events, start_scan)
    _prep_physical_ops(w, monkeypatch, dev, LaserInput.LI_4)
    try:
        cp.scan_btn.click()
        qtbot.waitUntil(start_entered.is_set)
        assert w.ct400_connection_snapshot().operation_state_name == "SCANNING"
        assert cp.scan_worker is not None and not cp.scan_worker._started
        cp.scan_btn.click()
        assert not any(e[0] == "stop" for e in events) and "CT400_ScanStart entry" in caplog.text
        assert "Cancellation requested while CT400_ScanStart is in progress" in caplog.text
        release_start.set()
        qtbot.waitUntil(lambda: w.ct400_connection_snapshot().operation_state_name == "IDLE" and cp.scan_thread is None)
        assert "CT400_ScanStart exit" in caplog.text
        assert "Unexpected exception at stage start_scan_seconds (OSError)" in caplog.text
        assert not any(e[0] == "stop" for e in events)
        assert [e[1] for e in events if e[0] == "laser"] == [LaserInput.LI_4, LaserInput.LI_4]
        snap = w.ct400_connection_snapshot()
        assert snap.scan_state_uncertain and w.ct400_controller.fsm.visual_state.name == "SCAN_STATE_UNCERTAIN"
        assert snap.connected_laser_input is None and snap.cleanup_laser_input is LaserInput.LI_4
        assert snap.connection_configured and w.ct400_connect_action.isEnabled()
        assert "Recovery" in w.ct400_connect_action.text()
        _assert_ops_enabled(w, False)
        rep = fake_physical_ct400()
        w.ct400_controller.init_coordinator.on_ct400_initialized(rep)
        assert w.ct400_device is dev and w.ct400_controller.init_tracker.pending_device_replacement is rep
        w.ct400_controller.handle_connect_action_triggered(True)
        assert w.ct400_connection_snapshot().scan_state_uncertain and set_laser_calls == [] and disconnect_count == 2
        w.ct400_connect_action.trigger()
        fake_pool.threads[-1].join()
        qtbot.waitUntil(lambda: disconnect_count == 3 and w.ct400_connection_snapshot().operation_state_name == "IDLE")
        assert events[-1] == ("laser", LaserInput.LI_4, Enable.DISABLE) and set_laser_calls == []
        if recovery_disconnect_succeeds:
            snap = w.ct400_connection_snapshot()
            assert snap.scan_state_uncertain and snap.recovery_disconnect_completed
            assert w.ct400_controller.fsm.visual_state.name == "RECOVERY_CONFIRMATION_REQUIRED"
            assert "does not independently confirm" in w.statusBar().currentMessage()
            if operator_confirms_safe_state:
                stub_message_boxes(monkeypatch, question_result=QMessageBox.StandardButton.Yes)
                w.ct400_connect_action.trigger()
                snap = w.ct400_connection_snapshot()
                assert w.ct400_device is rep and not snap.scan_state_uncertain
                assert not snap.recovery_disconnect_completed and snap.connected_laser_input is None
                assert not snap.connection_configured
                _assert_ops_enabled(w, False)
                return
        snap = w.ct400_connection_snapshot()
        assert w.ct400_device is dev and w.ct400_controller.init_tracker.pending_device_replacement is rep
        assert snap.scan_state_uncertain and snap.cleanup_laser_input is LaserInput.LI_4
        assert snap.recovery_disconnect_completed is recovery_disconnect_succeeds
        _assert_ops_enabled(w, False)
    finally:
        release_start.set()
        fake_pool.join_all()
        qtbot.waitUntil(lambda: cp.scan_thread is None)


def _issue(device):
    return CT400SafetyIssue(
        device=device,
        laser_input=LaserInput.LI_4,
        reason="OSError at start_scan_seconds.",
        failed_stages=("start_scan_seconds",),
        cleanup_failed=False,
    )


def test_scan_failure_with_unknown_captured_input_blocks_recovery_command(monkeypatch, ct400_window):
    w, dev = ct400_window, fake_physical_ct400()
    stub_message_boxes(monkeypatch)
    w.ct400_controller.init_coordinator.on_ct400_initialized(dev)
    w.ct400_controller.set_fsm_field("connection_configured", True)
    w.ct400_controller.handle_scan_safety_uncertain(_issue(dev))
    assert w.ct400_controller.fsm.visual_state.name == "SCAN_STATE_UNCERTAIN" and not w.ct400_connect_action.isEnabled()
    _assert_ops_enabled(w, False)
    w.ct400_controller.handle_connect_action_triggered(False)
    assert dev.laser_calls == [] and w.ct400_connection_snapshot().scan_state_uncertain


def _install_mock_alignment_hardware(p, dev) -> None:
    p.ct400, p.piezo_left, p.piezo_right = dev, FakeAlignmentPiezo("left"), FakeAlignmentPiezo("right")
    p.set_hardware_ready(True)


@pytest.mark.parametrize("mode", ["fine", "spiral", "mapping"])
def test_alignment_modes_fail_closed_during_scan_recovery_even_if_controls_are_reenabled(ct400_window, mode):
    w, dev, native_commands = ct400_window, fake_physical_ct400(), []
    p = w.alignment_tab
    dev.cmd_laser = lambda **kw: native_commands.append(kw)
    w.ct400_controller.init_coordinator.on_ct400_initialized(dev)
    _install_mock_alignment_hardware(p, dev)
    p.input_port_combo.setCurrentIndex(p.input_port_combo.findData(4))
    w.ct400_controller.handle_connection_success("Connected", LaserInput.LI_4)
    w.ct400_controller.handle_scan_safety_uncertain(_issue(dev))
    w.ct400_controller.set_operation_state(CT400OperationState.IDLE)
    assert p._hardware_ready
    _assert_alignment_buttons(p, False)
    p.align_group.setEnabled(True)
    p.map_group.setEnabled(True)
    {
        "fine": lambda: p.toggle_alignment(True),
        "spiral": p.toggle_spiral_alignment,
        "mapping": lambda: p.toggle_mapping(True),
    }[mode]()
    snap = w.ct400_connection_snapshot()
    assert native_commands == [] and p.active_mode is None and p.alignment_worker is None
    assert snap.operation_state_name == "IDLE" and snap.scan_state_uncertain
    p.operation_started.emit()
    assert w.ct400_connection_snapshot().operation_state_name == "IDLE"


def test_physical_alignment_requires_explicit_connect_matching_input_and_keeps_picker_usable(ct400_window):
    w, dev = ct400_window, fake_physical_ct400()
    p = w.alignment_tab
    w.ct400_controller.init_coordinator.on_ct400_initialized(dev)
    _install_mock_alignment_hardware(p, dev)
    p.input_port_combo.setCurrentIndex(p.input_port_combo.findData(4))
    assert p.input_port_combo.isEnabled() and not w.piezo_alignment_controller.is_alignment_operation_authorized()
    _assert_alignment_buttons(p, False)
    w.ct400_controller.handle_connection_success("Connected", LaserInput.LI_3)
    assert p.input_port_combo.isEnabled() and not w.piezo_alignment_controller.is_alignment_operation_authorized()
    assert not p.align_button.isEnabled()
    p.input_port_combo.setCurrentIndex(p.input_port_combo.findData(3))
    assert w.piezo_alignment_controller.is_alignment_operation_authorized()
    _assert_alignment_buttons(p, True)
    p.input_port_combo.setCurrentIndex(p.input_port_combo.findData(2))
    assert p.input_port_combo.isEnabled() and not w.piezo_alignment_controller.is_alignment_operation_authorized()
    _assert_alignment_buttons(p, False)
    p.input_port_combo.setCurrentIndex(p.input_port_combo.findData(3))
    assert w.piezo_alignment_controller.is_alignment_operation_authorized() and p.align_button.isEnabled()
    w.ct400_controller.set_fsm_field("scan_state_uncertain", True)
    p.refresh_control_availability()
    assert not w.piezo_alignment_controller.is_alignment_operation_authorized() and not p.align_button.isEnabled()
    w.ct400_controller.set_fsm_field("scan_state_uncertain", False)
    w.ct400_controller.handle_disconnection_success("Disconnected")
    assert p.input_port_combo.isEnabled()
    _assert_alignment_buttons(p, False)
    w.ct400_controller.set_operation_state(CT400OperationState.SCANNING)
    assert not p.input_port_combo.isEnabled()
    w.ct400_controller.set_operation_state(CT400OperationState.IDLE)


@pytest.mark.parametrize(
    "answer",
    [QMessageBox.StandardButton.No, QMessageBox.StandardButton.Cancel],
    ids=["reject", "close-dialog"],
)
def test_safe_state_confirmation_rejection_preserves_uncertainty(monkeypatch, ct400_window, answer):
    w = ct400_window
    w.ct400_controller.init_coordinator.on_ct400_initialized(fake_physical_ct400())
    w.ct400_controller.set_fsm_field("scan_state_uncertain", True)
    w.ct400_controller.set_fsm_field("recovery_disconnect_completed", True)
    w.ct400_controller.set_fsm_field("connection_configured", True)
    w.ct400_controller.set_fsm_field("cleanup_laser_input", LaserInput.LI_4)
    w.ct400_controller.set_fsm_field("connected_laser_input", None)
    boxes = stub_message_boxes(monkeypatch, question_result=answer)
    w.ct400_connect_action.trigger()
    snap = w.ct400_connection_snapshot()
    assert len(boxes.questions) == 1 and "independently verifying" in boxes.questions[0][2]
    assert snap.scan_state_uncertain and snap.recovery_disconnect_completed and snap.connection_configured
    assert (
        snap.cleanup_laser_input is LaserInput.LI_4
        and not w.piezo_alignment_controller.is_alignment_operation_authorized()
    )
    assert w.ct400_controller.fsm.visual_state.name == "RECOVERY_CONFIRMATION_REQUIRED"


class _RetryFakeCT400:
    close_calls, handle = 0, None

    def close(self) -> None:
        self.close_calls += 1


def test_explicit_retry_starts_only_ct400_and_suppresses_reentry(monkeypatch, physical_ct400_window, captured_tasks):
    w, piezo_calls, camera_calls = physical_ct400_window, [], []
    monkeypatch.setattr(w.piezo_alignment_controller, "init_piezos_lazy", lambda: piezo_calls.append(True))
    monkeypatch.setattr(w.camera_controller, "init_cameras_lazy", lambda: camera_calls.append(True))
    w.ct400_retry_action.trigger()
    first = w.ct400_task
    w.ct400_retry_action.trigger()
    assert len(captured_tasks) == 1 and first is captured_tasks[0] and not piezo_calls and not camera_calls
    assert not w.ct400_retry_action.isEnabled()
    first.worker.initialization_completed.emit(CT400InitOutcome(DummyCT400(), "UNAVAILABLE", "Mock failure."))
    first.worker_thread.finished.emit()
    assert (
        w.ct400_controller.init_tracker.active_init_attempt_id is None
        and w.ct400_status_label.text() == "CT400: Unavailable"
    )


def test_retry_rejected_while_old_ct400_state_is_unresolved(monkeypatch, physical_ct400_window):
    w, started = physical_ct400_window, []
    monkeypatch.setattr(w.ct400_controller.init_coordinator, "init_ct400_lazy", lambda: started.append(True))
    w.ct400_controller.set_fsm_field("cleanup_laser_input", object())
    w.ct400_controller.init_coordinator.retry_initialization()
    assert started == []


def test_stale_ct400_attempt_status_and_result_are_ignored(physical_ct400_window):
    w, prev = physical_ct400_window, DummyCT400()
    w.ct400_controller.init_tracker.active_init_attempt_id, w.ct400_device = 2, prev
    old_text = w.ct400_status_label.text()
    w.ct400_controller.init_coordinator.on_attempt_status_updated(1, "UNAVAILABLE", "stale failure")
    w.ct400_controller.init_coordinator.on_init_task_finished(
        1, object(), CT400InitOutcome(DummyCT400(), "UNAVAILABLE", "stale")
    )
    assert w.ct400_device is prev and w.ct400_status_label.text() == old_text


def test_cancelled_initialization_without_device_releases_retry(monkeypatch, physical_ct400_window):
    w, tasks = physical_ct400_window, []
    monkeypatch.setattr(TaskRunner, "start", lambda t: (t.worker.stop(), t.worker.run(), tasks.append(t))[2])
    try:
        w.ct400_controller.init_coordinator.retry_initialization()
        t = tasks[0]
        assert t.worker.terminal_outcome is not None and t.worker.terminal_outcome.cancelled
        assert t.worker.terminal_outcome.device is None and w.ct400_device is None
        t.worker_thread.finished.emit()
        assert (
            w.ct400_controller.init_tracker.active_init_attempt_id is None
            and w.ct400_status_label.text() == "CT400: Unavailable"
        )
        assert w.ct400_retry_action.isEnabled()
    finally:
        for t in tasks:
            t.deleteLater()


def test_ct400_terminal_outcome_is_transferred_at_thread_boundary(physical_ct400_window, captured_tasks):
    w = physical_ct400_window
    w.ct400_controller.init_coordinator.retry_initialization()
    task, attempt_id = captured_tasks[0], w.ct400_controller.init_tracker.active_init_attempt_id
    outcome = CT400InitOutcome(DummyCT400(), "UNAVAILABLE", "mock terminal failure")
    task.worker.initialization_completed.emit(outcome)
    assert w.ct400_device is None and w.ct400_controller.init_tracker.active_init_attempt_id == attempt_id
    task.worker_thread.finished.emit()
    assert w.ct400_device is outcome.device and w.ct400_controller.init_tracker.active_init_attempt_id is None
    assert w.ct400_status_label.text() == "CT400: Unavailable"


def test_stale_physical_candidate_is_closed_once_but_current_device_is_retained(physical_ct400_window):
    w = physical_ct400_window
    w.ct400_controller.init_tracker.active_init_attempt_id = 2
    cur, stale = _RetryFakeCT400(), _RetryFakeCT400()
    w.ct400_device = cur
    for dev, msg in ((cur, "stale"), (stale, "stale"), (stale, "duplicate")):
        w.ct400_controller.init_coordinator.on_init_task_finished(
            1, object(), CT400InitOutcome(dev, "DISCONNECTED", msg)
        )
    assert cur.close_calls == 0 and stale.close_calls == 1 and w.ct400_device is cur


def test_physical_failure_dummy_stays_unavailable_and_cannot_enable_operations(physical_ct400_window):
    w = physical_ct400_window
    w.ct400_controller.init_coordinator.on_status_updated("UNAVAILABLE", "DLL architecture mismatch")
    w.ct400_controller.init_coordinator.on_ct400_initialized(DummyCT400())
    assert w.ct400_status_label.text() == "CT400: Unavailable" and w.ct400_retry_action.isEnabled()
    assert not w.control_panel.is_simulated and not w.histogram_control.is_simulated
    assert not w.control_panel.is_instrument_connected and not w.histogram_control.is_instrument_connected


def test_failed_initialization_can_be_retried_to_disconnected_ready(qtbot, monkeypatch, tmp_path):
    w = build_test_mainwindow(qtbot, monkeypatch, config=_config("physical"), settings_path=tmp_path / "retry.ini")
    dll_path = tmp_path / "mock-ct400.dll"
    dll_path.touch()
    attempts, calls = iter((None, dll_path)), []
    monkeypatch.setattr(ct400_init_worker.CT400InitWorker, "_find_dll", lambda _w: next(attempts))
    d = {"handle": 1, "__init__": lambda _s, _p: calls.append("initialize"), "close": lambda _s: calls.append("close")}
    fake_cls = type("FakeCT400", (), d)
    monkeypatch.setattr(ct400_init_worker, "CT400", fake_cls)
    w.ct400_controller.init_coordinator.retry_initialization()
    qtbot.waitUntil(lambda: w.ct400_task is None and w.ct400_status_label.text() == "CT400: Unavailable")
    assert isinstance(w.ct400_device, DummyCT400) and w.ct400_retry_action.isEnabled()
    w.ct400_retry_action.trigger()
    qtbot.waitUntil(lambda: w.ct400_task is None and w.ct400_status_label.text() == "CT400: Ready (Disconnected)")
    assert calls == ["initialize"] and not w.is_ct400_connected_state
    assert not w.control_panel.is_instrument_connected and not w.histogram_control.is_instrument_connected
    w.close()
    qtbot.waitUntil(w.is_shutdown_complete)
    assert calls == ["initialize", "close"]


def test_motor_speed_is_locked_while_physical_ct400_connected_and_synced(ct400_window):
    window = ct400_window
    device = fake_physical_ct400()
    window.ct400_controller.init_coordinator.on_ct400_initialized(device)
    panel = window.control_panel
    panel.input_port.setCurrentIndex(panel.input_port.findData(LaserInput.LI_3))
    assert not panel.motor_speed.isReadOnly()
    assert panel.scan_btn.toolTip() != ""
    assert window.histogram_control.monitor_btn.toolTip() != ""

    token = window.ct400_controller.fsm.operation_token
    window.ct400_controller.set_fsm_field("pending_connect_speed", (token, 20))
    window.ct400_controller.handle_connection_success("Connected", LaserInput.LI_3, token=token, device=device)

    assert panel.motor_speed.text() == "20"
    assert panel.motor_speed.isReadOnly()
    assert "20 nm/s" in panel.motor_speed.toolTip()
    assert panel.scan_btn.isEnabled()
    assert panel.scan_btn.toolTip() == ""

    # Port mismatch disables scan_btn and exposes a clear tooltip reason.
    panel.input_port.setCurrentIndex(panel.input_port.findData(LaserInput.LI_1))
    assert not panel.scan_btn.isEnabled()
    assert "LI_3" in panel.scan_btn.toolTip()

    window.ct400_controller.handle_disconnection_success("Disconnected")
    assert not panel.motor_speed.isReadOnly()


def test_control_panel_rejects_invalid_or_nonpositive_motor_speed_before_scan(monkeypatch, ct400_window):
    panel = ct400_window.control_panel
    panel.set_instrument(DummyCT400(scan_duration=0), simulated=True)
    boxes = stub_message_boxes(monkeypatch)

    for bad_speed in ("", "0", "-5", "abc"):
        boxes.criticals.clear()
        panel.motor_speed.setText(bad_speed)
        panel._start_scan()
        assert not panel.scanning and panel.scan_worker is None
        assert len(boxes.criticals) == 1 and "speed" in boxes.criticals[0][2].lower()


def test_unavailable_ct400_connect_action_remains_disabled(ct400_window):
    window = ct400_window
    window.ct400_device = None
    # Force-enable action to simulate a stale trigger before UNAVAILABLE transition.
    window.ct400_connect_action.setEnabled(True)
    window.ct400_connect_action.trigger()

    assert window.ct400_controller.fsm.visual_state.name == "UNAVAILABLE"
    assert not window.ct400_connect_action.isEnabled()
    assert not window.ct400_connect_action.isChecked()
