"""CT400 physical connection authorization, explicit retry, captured-input disconnect, and scan recovery safety tests."""

from __future__ import annotations

from threading import Event, Thread
from types import SimpleNamespace

import numpy as np
import pytest
import shiboken6
from PySide6.QtCore import QCoreApplication, Qt

import ui.control_panel as control_panel_module
import ui.main_window as main_window_module
from config_model import AppConfig
from hardware import ct400_init_worker
from hardware.ct400_init_worker import CT400InitOutcome
from hardware.ct400_types import Enable, InstrumentError, LaserInput, ScanWaitResult
from hardware.dummy_ct400 import DummyCT400
from logic.device_lease_registry import DeviceLeaseRegistry
from logic.synchronized_owner_leases import SynchronizedOwnerLeases
from logic.task_runner import TaskRunner
from tests.qt_helpers import (
    FakeAlignmentPiezo,
    build_test_mainwindow,
    cleanup_module_widget,
    fake_physical_ct400,
    make_in_memory_config,
    make_settings,
)
from tools.qt_test_lifecycle import native_window_roots
from ui.control_panel import (
    CT400ConnectionSignals,
    CT400ConnectionWorker,
    CT400ControlPanel,
    HistogramControlPanel,
    QMessageBox,
    ScanSettings,
)
from ui.main_window import CT400OperationState, CT400Status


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
    w._ct400_error_reset_timer.stop()
    w._lazy_init_timer.stop()
    cfg = _config(backend=backend, input_port=input_port)
    w.config = cfg
    w.device_lease_registry = DeviceLeaseRegistry()
    w.synchronized_owner_leases = SynchronizedOwnerLeases(w.device_lease_registry)
    w._init_tasks.clear()
    w._ct400_disposed_candidates.clear()
    for a in ("_ct400_operation_lease", "ct400_device", "_pending_ct400_device_replacement", "ct400_task"):
        setattr(w, a, None)
    w._active_ct400_init_attempt_id = w._ct400_connected_laser_input = w._ct400_cleanup_laser_input = None
    w._ct400_pending_connect_speed = w._ct400_connected_speed_nm_s = None
    w._ct400_operation_state, w._ct400_latest_finished_attempt_id = CT400OperationState.IDLE, 0
    w.is_ct400_connected_state, w._ct400_connection_operation_token = False, 0
    w._ct400_connection_configured = w._ct400_scan_state_uncertain = w._ct400_recovery_disconnect_completed = False
    w._ct400_recovery_input_matches = True
    for p in [x for x in (w.histogram_control, w._control_panel) if x is not None]:
        p.config = cfg
        p.set_instrument(None)
        p.set_ct400_operation_state("IDLE")
        p._calibration_blocked = False
        p.load_defaults_from_config(cfg)
        p.input_port.setCurrentIndex(0)
    if w._control_panel is not None:
        w._control_panel.connected_speed_nm_s = None
        w._control_panel.scan_worker = w._control_panel.scan_thread = None
        w._control_panel.motor_speed.setReadOnly(False)
        w._control_panel.motor_speed.setToolTip("")
        w._control_panel.scan_btn.setToolTip("")
    if w._alignment_tab is not None:
        a = w._alignment_tab
        a._active_mode, a._ct400_operation_state = None, "IDLE"
        a._shutdown_requested = False
        a._shutdown_complete_emitted = False
        a._close_pending = False
        a._safety_quarantined = False
        a._last_safety_issue = None
        a.clear_hardware()
        a.input_port_combo.setCurrentIndex(0)
    w._update_ct400_visuals(CT400Status.UNKNOWN, "Initializing...")
    w._ct400_error_reset_timer.stop()
    w._update_ct400_retry_action()
    w.statusBar().clearMessage()


@pytest.fixture(scope="module")
def shared_ct400_window(qapp, tmp_path_factory):
    prev = native_window_roots(qapp)
    kw = {"config": _config(), "settings": make_settings(tmp_path_factory.mktemp("mod-ct400-conn") / "prefs.ini")}
    w = build_test_mainwindow(
        qapp, stub_histogram=True, stub_log_console=True, stub_monitor_thread=True, register_qtbot=False, **kw
    )
    _reset_ct400_window(w)
    try:
        yield w
    finally:
        cleanup_module_widget(w, qapp, prev)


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
    warnings, starts = [], []
    monkeypatch.setattr(QMessageBox, "warning", lambda *a: warnings.append(a))
    monkeypatch.setattr(
        "ui.control_panel.ScanWorker", lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("no worker"))
    )
    p.operation_started.connect(lambda: starts.append(True))
    p._start_scan()
    assert warnings == [(p, "Not Connected", "CT400 device is not connected.")]
    assert not p.scanning and p.scan_worker is None and p.scan_thread is None
    assert starts == [] and "connected flag is true" in caplog.text


def test_generic_scan_operation_error_uses_neutral_message(monkeypatch):
    messages = []
    monkeypatch.setattr(QMessageBox, "critical", lambda *args: messages.append(args))
    CT400ControlPanel._handle_scan_error(
        None, InstrumentError(code=None, message="setting sampling failed", source="ScanWorker")
    )
    assert len(messages) == 1 and messages[0][1] == "CT400 Operation Error"
    assert messages[0][2] == "CT400 operation failed:\n\nsetting sampling failed"


def test_physical_actions_follow_confirmed_input_and_connection_transitions(ct400_window):
    w = ct400_window
    w._on_ct400_initialized(fake_physical_ct400())
    assert w.ct400_status_label.text() == "CT400: Ready (Disconnected)"
    _assert_ops_enabled(w, False)
    _select_inputs(w, LaserInput.LI_3)
    w._set_ct400_operation_state(CT400OperationState.CONNECTING)
    _assert_ops_enabled(w, False)
    w._set_ct400_operation_state(CT400OperationState.IDLE)
    w._handle_ct400_connection_success("Connected", LaserInput.LI_3)
    assert w.ct400_status_label.text() == "CT400: Connected"
    _assert_ops_enabled(w, True)
    _select_inputs(w, LaserInput.LI_2)
    _assert_ops_enabled(w, False)
    assert w.ct400_status_label.text() == "CT400: Connected"
    _select_inputs(w, LaserInput.LI_3)
    _assert_ops_enabled(w, True)
    w._set_ct400_operation_state(CT400OperationState.DISCONNECTING)
    _assert_ops_enabled(w, False)
    w._handle_ct400_disconnection_success("Disconnected")
    w._handle_ct400_connection_operation_finished()
    _assert_ops_enabled(w, False)
    w._handle_ct400_connection_success("Reconnected", LaserInput.LI_3)
    assert w.control_panel.scan_btn.isEnabled()
    w._handle_ct400_connection_failure("Disconnect failed")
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
        (s.connection_succeeded, ct400_window._handle_ct400_connection_success),
        (s.connection_failed, ct400_window._handle_ct400_connection_failure),
        (s.disconnection_succeeded, ct400_window._handle_ct400_disconnection_success),
        (s.disconnection_failed, ct400_window._handle_ct400_disconnection_failure),
        (s.finished, ct400_window._handle_ct400_connection_operation_finished),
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
    w._on_ct400_initialized(dev)
    token = w._ct400_connection_operation_token
    _select_inputs(w, LaserInput.LI_4)
    w._set_ct400_operation_state(CT400OperationState.CONNECTING)
    _emit_signal_batch(queued_signals, "Stale", token - 1, dev)
    assert w._ct400_connected_laser_input is None and w._ct400_operation_state is CT400OperationState.CONNECTING
    w._set_ct400_operation_state(CT400OperationState.CONNECTING)
    queued_signals.connection_succeeded.emit("Connected on LI_4", LaserInput.LI_4, token, dev)
    qtbot.waitUntil(lambda: w._ct400_connected_laser_input is LaserInput.LI_4)
    assert w._ct400_cleanup_laser_input is LaserInput.LI_4 and w._ct400_connection_configured
    assert not w.control_panel.scan_btn.isEnabled()
    queued_signals.finished.emit(token, dev)
    qtbot.waitUntil(lambda: w._ct400_operation_state is CT400OperationState.IDLE)
    _assert_ops_enabled(w, True)
    rep = fake_physical_ct400()
    w._on_ct400_initialized(rep)
    rep_token = w._ct400_connection_operation_token
    assert not w.control_panel.scan_btn.isEnabled() and w._ct400_connected_laser_input is None
    assert w._ct400_cleanup_laser_input is LaserInput.LI_4 and w.ct400_device is dev
    assert w._pending_ct400_device_replacement is rep
    w._handle_ct400_connection_success("Late old success", LaserInput.LI_4, token, dev)
    assert not w.control_panel.scan_btn.isEnabled() and w._ct400_connected_laser_input is None
    w._set_ct400_operation_state(CT400OperationState.CONNECTING)
    w._handle_ct400_connection_operation_finished(token, dev)
    assert w._ct400_operation_state is CT400OperationState.CONNECTING
    _emit_signal_batch(queued_signals, "Old device", rep_token, rep)
    assert w._ct400_connected_laser_input is None and w._ct400_operation_state is CT400OperationState.CONNECTING
    w._set_ct400_operation_state(CT400OperationState.IDLE)


def test_queued_disconnect_and_failure_revoke_authorization_but_keep_cleanup_input(qtbot, ct400_window, queued_signals):
    w, dev = ct400_window, fake_physical_ct400()
    w._on_ct400_initialized(dev)
    token = w._ct400_connection_operation_token
    _select_inputs(w, LaserInput.LI_4)
    queued_signals.connection_failed.emit("Connect failed", token, dev)
    qtbot.waitUntil(lambda: w._ct400_visual_state.name == "ERROR")
    assert (w._ct400_connected_laser_input, w._ct400_cleanup_laser_input) == (None, None)
    assert not w._ct400_connection_configured and not w.control_panel.scan_btn.isEnabled()
    token += 1
    w._ct400_connection_operation_token = token
    queued_signals.connection_succeeded.emit("Connected on LI_4", LaserInput.LI_4, token, dev)
    qtbot.waitUntil(lambda: w._ct400_connected_laser_input is LaserInput.LI_4)
    queued_signals.disconnection_failed.emit("Disconnect failed", token, dev)
    qtbot.waitUntil(lambda: w._ct400_connected_laser_input is None)
    assert w._ct400_cleanup_laser_input is LaserInput.LI_4 and w._ct400_connection_configured
    _assert_ops_enabled(w, False)
    assert w._ct400_visual_state.name == "DISCONNECT_UNCONFIRMED"
    assert w.ct400_connect_action.isChecked() and "Retry" in w.ct400_connect_action.text()
    assert w._disable_configured_ct400_input_for_shutdown()
    assert (dev.laser_calls[-1]["laser_input"], dev.laser_calls[-1]["enable"]) == (LaserInput.LI_4, Enable.DISABLE)
    w._ct400_connection_configured = False
    next_token = token + 1
    w._ct400_connection_operation_token = next_token
    queued_signals.connection_succeeded.emit("Reconnected on LI_4", LaserInput.LI_4, next_token, dev)
    qtbot.waitUntil(lambda: w._ct400_connected_laser_input is LaserInput.LI_4)
    queued_signals.disconnection_succeeded.emit("Disconnected", next_token, dev)
    qtbot.waitUntil(lambda: not w._ct400_connection_configured)
    assert (w._ct400_connected_laser_input, w._ct400_cleanup_laser_input) == (None, None)
    _assert_ops_enabled(w, False)


@pytest.fixture
def fake_pool(monkeypatch):
    pool = _FakePool()
    monkeypatch.setattr(main_window_module, "QThreadPool", SimpleNamespace(globalInstance=lambda: pool))
    try:
        yield pool
    finally:
        pool.join_all()


@pytest.mark.parametrize("retry_succeeds", [True, False])
def test_gui_disconnect_retry_stays_on_captured_input_after_failure(
    qtbot, monkeypatch, ct400_window, fake_pool, retry_succeeds
):
    w = ct400_window
    monkeypatch.setattr(main_window_module, "QMessageBox", SimpleNamespace(warning=lambda *_a: None))
    dev, calls, disconnect_count = fake_physical_ct400(), [], 0
    dev.set_laser = lambda **kw: calls.append(("connect", kw["laser_input"]))

    def cmd_laser(**kw):
        nonlocal disconnect_count
        disconnect_count += 1
        calls.append(("disconnect", kw["laser_input"]))
        if disconnect_count == 1 or not retry_succeeds:
            raise RuntimeError("mock disconnect not confirmed")

    dev.cmd_laser = cmd_laser
    w._on_ct400_initialized(dev)
    w.config.scan_defaults.input_port = 4
    _select_inputs(w, LaserInput.LI_4)
    w.ct400_connect_action.trigger()
    fake_pool.threads[-1].join()
    qtbot.waitUntil(
        lambda: w._ct400_connected_laser_input is LaserInput.LI_4 and w._ct400_operation_state.name == "IDLE"
    )
    _assert_ops_enabled(w, True)
    w.config.scan_defaults.input_port = 1
    w.ct400_connect_action.trigger()
    fake_pool.threads[-1].join()
    qtbot.waitUntil(
        lambda: w._ct400_visual_state.name == "DISCONNECT_UNCONFIRMED" and w._ct400_operation_state.name == "IDLE"
    )
    assert w._ct400_cleanup_laser_input is LaserInput.LI_4 and w._ct400_connected_laser_input is None
    assert w.ct400_connect_action.isChecked() and "Retry" in w.ct400_connect_action.text()
    _assert_ops_enabled(w, False)
    w.ct400_connect_action.trigger()
    fake_pool.threads[-1].join()
    qtbot.waitUntil(lambda: disconnect_count == 2 and w._ct400_operation_state.name == "IDLE")
    assert [p for _, p in calls] == [LaserInput.LI_4] * 3 and all(p is not LaserInput.LI_1 for _, p in calls)
    if retry_succeeds:
        assert not w._ct400_connection_configured and w._ct400_cleanup_laser_input is None
        assert w._ct400_visual_state.name == "DISCONNECTED"
    else:
        assert w._ct400_connection_configured and w._ct400_cleanup_laser_input is LaserInput.LI_4
        assert w._ct400_visual_state.name == "DISCONNECT_UNCONFIRMED"
        _assert_ops_enabled(w, False)


def test_replacement_waits_for_confirmed_disconnect_before_closing_old_device(ct400_window):
    w, old, rep, closed = ct400_window, fake_physical_ct400(), fake_physical_ct400(), []
    old.close = lambda: closed.append("close")
    old.set_laser = old.cmd_laser = lambda **_kw: None
    w._on_ct400_initialized(old)
    w._handle_ct400_connection_success("Connected", LaserInput.LI_4)
    w._on_ct400_initialized(rep)
    assert w.ct400_device is old and w._pending_ct400_device_replacement is rep
    assert closed == [] and w._ct400_cleanup_laser_input is LaserInput.LI_4 and not w.control_panel.scan_btn.isEnabled()
    for method, msg, exp in (
        (w._handle_ct400_disconnection_failure, "no", old),
        (w._handle_ct400_disconnection_success, "ok", rep),
    ):
        tok = w._ct400_connection_operation_token + 1
        w._ct400_connection_operation_token = tok
        w._set_ct400_operation_state(CT400OperationState.DISCONNECTING)
        method(msg, tok, old)
        w._handle_ct400_connection_operation_finished(tok, old)
        assert w.ct400_device is exp
    assert w._ct400_cleanup_laser_input is None and closed == ["close"]


def test_unknown_configured_input_blocks_reconnect_and_shutdown_guess(monkeypatch, ct400_window):
    w, dev = ct400_window, fake_physical_ct400()
    monkeypatch.setattr(main_window_module, "QMessageBox", SimpleNamespace(warning=lambda *_a: None))
    w._on_ct400_initialized(dev)
    w._ct400_connection_configured = True
    w._handle_ct400_disconnection_failure("disconnect state unknown")
    assert w._ct400_visual_state.name == "DISCONNECT_UNCONFIRMED" and not w.ct400_connect_action.isEnabled()
    _assert_ops_enabled(w, False)
    w._handle_ct400_connect_action_triggered(True)
    assert dev.laser_calls == [] and not w._disable_configured_ct400_input_for_shutdown() and dev.laser_calls == []


def _wire_scan_dev(dev, events, start_scan, scan_wait_end=None):
    dev.set_scan = dev.set_sampling_res = dev.set_detector_array = lambda *_a, **_kw: None
    dev.start_scan, dev.stop_scan = start_scan, lambda: events.append(("stop",))
    if scan_wait_end is not None:
        dev.scan_wait_end = scan_wait_end
    dev.get_data_points = lambda _d: (np.array([1500.0, 1501.0]), np.array([[1.0, 2.0]]))
    dev.get_all_powers = lambda: SimpleNamespace(pout=-20.0)


def _prep_physical_ops(w, monkeypatch, dev, li: LaserInput) -> None:
    monkeypatch.setattr(control_panel_module.QMessageBox, "critical", lambda *_a: None)
    monkeypatch.setattr(main_window_module.QMessageBox, "warning", lambda *_a: None)
    w._on_ct400_initialized(dev)
    _select_inputs(w, li)
    w._handle_ct400_connection_success("Connected", li)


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
        qtbot.waitUntil(lambda: w._ct400_operation_state.name == "IDLE" and w.control_panel.scan_thread is None)
        assert events.count(("stop",)) == expected_stop_calls and not w._ct400_scan_state_uncertain
        assert (w._ct400_connected_laser_input, w._ct400_cleanup_laser_input) == (LaserInput.LI_3, LaserInput.LI_3)
        assert w._ct400_connection_configured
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
        assert w._ct400_operation_state is CT400OperationState.SCANNING
        assert cp.scan_worker is not None and not cp.scan_worker._started
        cp.scan_btn.click()
        assert not any(e[0] == "stop" for e in events) and "CT400_ScanStart entry" in caplog.text
        assert "Cancellation requested while CT400_ScanStart is in progress" in caplog.text
        release_start.set()
        qtbot.waitUntil(lambda: w._ct400_operation_state.name == "IDLE" and cp.scan_thread is None)
        assert "CT400_ScanStart exit" in caplog.text
        assert "Unexpected exception at stage start_scan_seconds (OSError)" in caplog.text
        assert not any(e[0] == "stop" for e in events)
        assert [e[1] for e in events if e[0] == "laser"] == [LaserInput.LI_4, LaserInput.LI_4]
        assert w._ct400_scan_state_uncertain and w._ct400_visual_state.name == "SCAN_STATE_UNCERTAIN"
        assert w._ct400_connected_laser_input is None and w._ct400_cleanup_laser_input is LaserInput.LI_4
        assert w._ct400_connection_configured and w.ct400_connect_action.isEnabled()
        assert "Recovery" in w.ct400_connect_action.text()
        _assert_ops_enabled(w, False)
        rep = fake_physical_ct400()
        w._on_ct400_initialized(rep)
        assert w.ct400_device is dev and w._pending_ct400_device_replacement is rep
        w._handle_ct400_connect_action_triggered(True)
        assert w._ct400_scan_state_uncertain and set_laser_calls == [] and disconnect_count == 2
        w.ct400_connect_action.trigger()
        fake_pool.threads[-1].join()
        qtbot.waitUntil(lambda: disconnect_count == 3 and w._ct400_operation_state is CT400OperationState.IDLE)
        assert events[-1] == ("laser", LaserInput.LI_4, Enable.DISABLE) and set_laser_calls == []
        if recovery_disconnect_succeeds:
            assert w._ct400_scan_state_uncertain and w._ct400_recovery_disconnect_completed
            assert w._ct400_visual_state.name == "RECOVERY_CONFIRMATION_REQUIRED"
            assert "does not independently confirm" in w.statusBar().currentMessage()
            if operator_confirms_safe_state:
                mb, yes = main_window_module.QMessageBox, QMessageBox.StandardButton.Yes
                monkeypatch.setattr(mb, "question", lambda *_a: yes)
                w.ct400_connect_action.trigger()
                assert w.ct400_device is rep and not w._ct400_scan_state_uncertain
                assert not w._ct400_recovery_disconnect_completed and w._ct400_connected_laser_input is None
                assert not w._ct400_connection_configured
                _assert_ops_enabled(w, False)
                return
        assert w.ct400_device is dev and w._pending_ct400_device_replacement is rep
        assert w._ct400_scan_state_uncertain and w._ct400_cleanup_laser_input is LaserInput.LI_4
        assert w._ct400_recovery_disconnect_completed is recovery_disconnect_succeeds
        _assert_ops_enabled(w, False)
    finally:
        release_start.set()
        fake_pool.join_all()
        qtbot.waitUntil(lambda: cp.scan_thread is None)


def _issue(device):
    return control_panel_module.ScanSafetyIssue(
        device=device,
        laser_input=LaserInput.LI_4,
        reason="OSError at start_scan_seconds.",
        failed_stages=("start_scan_seconds",),
        cleanup_failed=False,
    )


def test_scan_failure_with_unknown_captured_input_blocks_recovery_command(monkeypatch, ct400_window):
    w, dev = ct400_window, fake_physical_ct400()
    monkeypatch.setattr(main_window_module.QMessageBox, "warning", lambda *_a: None)
    w._on_ct400_initialized(dev)
    w._ct400_connection_configured = True
    w._handle_ct400_scan_safety_uncertain(_issue(dev))
    assert w._ct400_visual_state.name == "SCAN_STATE_UNCERTAIN" and not w.ct400_connect_action.isEnabled()
    _assert_ops_enabled(w, False)
    w._handle_ct400_connect_action_triggered(False)
    assert dev.laser_calls == [] and w._ct400_scan_state_uncertain


class _ReadyAlignmentPiezo(FakeAlignmentPiezo):
    def is_connected(self) -> bool:
        return True


def _install_mock_alignment_hardware(p, dev) -> None:
    p.ct400, p.piezo_left, p.piezo_right = dev, _ReadyAlignmentPiezo("left"), _ReadyAlignmentPiezo("right")
    p.set_hardware_ready(True)


@pytest.mark.parametrize("mode", ["fine", "spiral", "mapping"])
def test_alignment_modes_fail_closed_during_scan_recovery_even_if_controls_are_reenabled(ct400_window, mode):
    w, dev, native_commands = ct400_window, fake_physical_ct400(), []
    p = w.alignment_tab
    dev.cmd_laser = lambda **kw: native_commands.append(kw)
    w._on_ct400_initialized(dev)
    _install_mock_alignment_hardware(p, dev)
    p.input_port_combo.setCurrentIndex(p.input_port_combo.findData(4))
    w._handle_ct400_connection_success("Connected", LaserInput.LI_4)
    w._handle_ct400_scan_safety_uncertain(_issue(dev))
    w._set_ct400_operation_state(CT400OperationState.IDLE)
    assert p._hardware_ready
    _assert_alignment_buttons(p, False)
    p.align_group.setEnabled(True)
    p.map_group.setEnabled(True)
    {
        "fine": lambda: p.toggle_alignment(True),
        "spiral": p.toggle_spiral_alignment,
        "mapping": lambda: p.toggle_mapping(True),
    }[mode]()
    assert native_commands == [] and p._active_mode is None and p.alignment_worker is None
    assert w._ct400_operation_state is CT400OperationState.IDLE and w._ct400_scan_state_uncertain
    p.operation_started.emit()
    assert w._ct400_operation_state is CT400OperationState.IDLE


def test_physical_alignment_requires_explicit_connect_matching_input_and_keeps_picker_usable(ct400_window):
    w, dev = ct400_window, fake_physical_ct400()
    p = w.alignment_tab
    w._on_ct400_initialized(dev)
    _install_mock_alignment_hardware(p, dev)
    p.input_port_combo.setCurrentIndex(p.input_port_combo.findData(4))
    assert p.input_port_combo.isEnabled() and not w._is_alignment_operation_authorized()
    _assert_alignment_buttons(p, False)
    w._handle_ct400_connection_success("Connected", LaserInput.LI_3)
    assert p.input_port_combo.isEnabled() and not w._is_alignment_operation_authorized()
    assert not p.align_button.isEnabled()
    p.input_port_combo.setCurrentIndex(p.input_port_combo.findData(3))
    assert w._is_alignment_operation_authorized()
    _assert_alignment_buttons(p, True)
    p.input_port_combo.setCurrentIndex(p.input_port_combo.findData(2))
    assert p.input_port_combo.isEnabled() and not w._is_alignment_operation_authorized()
    _assert_alignment_buttons(p, False)
    p.input_port_combo.setCurrentIndex(p.input_port_combo.findData(3))
    assert w._is_alignment_operation_authorized() and p.align_button.isEnabled()
    w._ct400_scan_state_uncertain = True
    p._update_control_availability()
    assert not w._is_alignment_operation_authorized() and not p.align_button.isEnabled()
    w._ct400_scan_state_uncertain = False
    w._handle_ct400_disconnection_success("Disconnected")
    assert p.input_port_combo.isEnabled()
    _assert_alignment_buttons(p, False)
    w._set_ct400_operation_state(CT400OperationState.SCANNING)
    assert not p.input_port_combo.isEnabled()
    w._set_ct400_operation_state(CT400OperationState.IDLE)


@pytest.mark.parametrize(
    "answer",
    [main_window_module.QMessageBox.StandardButton.No, main_window_module.QMessageBox.StandardButton.Cancel],
    ids=["reject", "close-dialog"],
)
def test_safe_state_confirmation_rejection_preserves_uncertainty(monkeypatch, ct400_window, answer):
    w, prompts = ct400_window, []
    w._on_ct400_initialized(fake_physical_ct400())
    w._ct400_scan_state_uncertain = w._ct400_recovery_disconnect_completed = w._ct400_connection_configured = True
    w._ct400_cleanup_laser_input, w._ct400_connected_laser_input = LaserInput.LI_4, None
    monkeypatch.setattr(main_window_module.QMessageBox, "question", lambda *a: (prompts.append(a), answer)[1])
    w.ct400_connect_action.trigger()
    assert len(prompts) == 1 and "independently verifying" in prompts[0][2]
    assert w._ct400_scan_state_uncertain and w._ct400_recovery_disconnect_completed and w._ct400_connection_configured
    assert w._ct400_cleanup_laser_input is LaserInput.LI_4 and not w._is_alignment_operation_authorized()
    assert w._ct400_visual_state.name == "RECOVERY_CONFIRMATION_REQUIRED"


class _RetryFakeCT400:
    close_calls, handle = 0, None

    def close(self) -> None:
        self.close_calls += 1


def test_explicit_retry_starts_only_ct400_and_suppresses_reentry(monkeypatch, physical_ct400_window, captured_tasks):
    w, piezo_calls, camera_calls = physical_ct400_window, [], []
    monkeypatch.setattr(w, "_init_piezos_lazy", lambda: piezo_calls.append(True))
    monkeypatch.setattr(w, "_init_cameras_lazy", lambda: camera_calls.append(True))
    w.ct400_retry_action.trigger()
    first = w.ct400_task
    w.ct400_retry_action.trigger()
    assert len(captured_tasks) == 1 and first is captured_tasks[0] and not piezo_calls and not camera_calls
    assert not w.ct400_retry_action.isEnabled()
    first.worker.initialization_completed.emit(CT400InitOutcome(DummyCT400(), "UNAVAILABLE", "Mock failure."))
    first.worker_thread.finished.emit()
    assert w._active_ct400_init_attempt_id is None and w.ct400_status_label.text() == "CT400: Unavailable"


def test_retry_rejected_while_old_ct400_state_is_unresolved(monkeypatch, physical_ct400_window):
    w, started = physical_ct400_window, []
    monkeypatch.setattr(w, "_init_ct400_lazy", lambda: started.append(True))
    w._ct400_cleanup_laser_input = object()
    w._retry_ct400_initialization()
    assert started == []


def test_stale_ct400_attempt_status_and_result_are_ignored(physical_ct400_window):
    w, prev = physical_ct400_window, DummyCT400()
    w._active_ct400_init_attempt_id, w.ct400_device = 2, prev
    old_text = w.ct400_status_label.text()
    w._on_ct400_attempt_status_updated(1, "UNAVAILABLE", "stale failure")
    w._on_ct400_init_task_finished(1, object(), CT400InitOutcome(DummyCT400(), "UNAVAILABLE", "stale"))
    assert w.ct400_device is prev and w.ct400_status_label.text() == old_text


def test_cancelled_initialization_without_device_releases_retry(monkeypatch, physical_ct400_window):
    w, tasks = physical_ct400_window, []
    monkeypatch.setattr(TaskRunner, "start", lambda t: (t.worker.stop(), t.worker.run(), tasks.append(t))[2])
    try:
        w._retry_ct400_initialization()
        t = tasks[0]
        assert t.worker.terminal_outcome is not None and t.worker.terminal_outcome.cancelled
        assert t.worker.terminal_outcome.device is None and w.ct400_device is None
        t.worker_thread.finished.emit()
        assert w._active_ct400_init_attempt_id is None and w.ct400_status_label.text() == "CT400: Unavailable"
        assert w.ct400_retry_action.isEnabled()
    finally:
        for t in tasks:
            t.deleteLater()


def test_ct400_terminal_outcome_is_transferred_at_thread_boundary(physical_ct400_window, captured_tasks):
    w = physical_ct400_window
    w._retry_ct400_initialization()
    task, attempt_id = captured_tasks[0], w._active_ct400_init_attempt_id
    outcome = CT400InitOutcome(DummyCT400(), "UNAVAILABLE", "mock terminal failure")
    task.worker.initialization_completed.emit(outcome)
    assert w.ct400_device is None and w._active_ct400_init_attempt_id == attempt_id
    task.worker_thread.finished.emit()
    assert w.ct400_device is outcome.device and w._active_ct400_init_attempt_id is None
    assert w.ct400_status_label.text() == "CT400: Unavailable"


def test_stale_physical_candidate_is_closed_once_but_current_device_is_retained(monkeypatch, physical_ct400_window):
    w = physical_ct400_window
    monkeypatch.setattr(main_window_module, "CT400", _RetryFakeCT400)
    w._active_ct400_init_attempt_id = 2
    cur, stale = _RetryFakeCT400(), _RetryFakeCT400()
    w.ct400_device = cur
    for dev, msg in ((cur, "stale"), (stale, "stale"), (stale, "duplicate")):
        w._on_ct400_init_task_finished(1, object(), CT400InitOutcome(dev, "DISCONNECTED", msg))
    assert cur.close_calls == 0 and stale.close_calls == 1 and w.ct400_device is cur


def test_physical_failure_dummy_stays_unavailable_and_cannot_enable_operations(physical_ct400_window):
    w = physical_ct400_window
    w._on_ct400_status_updated("UNAVAILABLE", "DLL architecture mismatch")
    w._on_ct400_initialized(DummyCT400())
    assert w.ct400_status_label.text() == "CT400: Unavailable" and w.ct400_retry_action.isEnabled()
    assert not w.control_panel.is_simulated and not w.histogram_control.is_simulated
    assert not w.control_panel.is_instrument_connected and not w.histogram_control.is_instrument_connected


def test_failed_initialization_can_be_retried_to_disconnected_ready(qtbot, monkeypatch, tmp_path):
    kw = {"config": _config("physical"), "settings_path": tmp_path / "retry.ini", "stub_histogram": True}
    w = build_test_mainwindow(qtbot, monkeypatch, stub_log_console=True, stub_monitor_thread=True, **kw)
    dll_path = tmp_path / "mock-ct400.dll"
    dll_path.touch()
    attempts, calls = iter((None, dll_path)), []
    monkeypatch.setattr(ct400_init_worker.CT400InitWorker, "_find_dll", lambda _w: next(attempts))
    d = {"handle": 1, "__init__": lambda _s, _p: calls.append("initialize"), "close": lambda _s: calls.append("close")}
    fake_cls = type("FakeCT400", (), d)
    monkeypatch.setattr(ct400_init_worker, "CT400", fake_cls)
    monkeypatch.setattr(main_window_module, "CT400", fake_cls)
    w._retry_ct400_initialization()
    qtbot.waitUntil(lambda: w.ct400_task is None and w.ct400_status_label.text() == "CT400: Unavailable")
    assert isinstance(w.ct400_device, DummyCT400) and w.ct400_retry_action.isEnabled()
    w.ct400_retry_action.trigger()
    qtbot.waitUntil(lambda: w.ct400_task is None and w.ct400_status_label.text() == "CT400: Ready (Disconnected)")
    assert calls == ["initialize"] and not w.is_ct400_connected_state
    assert not w.control_panel.is_instrument_connected and not w.histogram_control.is_instrument_connected
    w.close()
    qtbot.waitUntil(lambda: w._shutdown_complete)
    assert calls == ["initialize", "close"]


def test_motor_speed_is_locked_while_physical_ct400_connected_and_synced(ct400_window):
    window = ct400_window
    device = fake_physical_ct400()
    window._on_ct400_initialized(device)
    panel = window.control_panel
    panel.input_port.setCurrentIndex(panel.input_port.findData(LaserInput.LI_3))
    assert not panel.motor_speed.isReadOnly()
    assert panel.scan_btn.toolTip() != ""
    assert window.histogram_control.monitor_btn.toolTip() != ""

    token = window._ct400_connection_operation_token
    window._ct400_pending_connect_speed = (token, 20)
    window._handle_ct400_connection_success("Connected", LaserInput.LI_3, token=token, device=device)

    assert panel.motor_speed.text() == "20"
    assert panel.motor_speed.isReadOnly()
    assert "20 nm/s" in panel.motor_speed.toolTip()
    assert panel.scan_btn.isEnabled()
    assert panel.scan_btn.toolTip() == ""

    # Port mismatch disables scan_btn and exposes a clear tooltip reason.
    panel.input_port.setCurrentIndex(panel.input_port.findData(LaserInput.LI_1))
    assert not panel.scan_btn.isEnabled()
    assert "LI_3" in panel.scan_btn.toolTip()

    window._handle_ct400_disconnection_success("Disconnected")
    assert not panel.motor_speed.isReadOnly()


def test_control_panel_rejects_invalid_or_nonpositive_motor_speed_before_scan(monkeypatch, ct400_window):
    panel = ct400_window.control_panel
    panel.set_instrument(DummyCT400(scan_duration=0), simulated=True)
    criticals: list[str] = []
    monkeypatch.setattr(control_panel_module.QMessageBox, "critical", lambda *args: criticals.append(args[-1]))

    for bad_speed in ("", "0", "-5", "abc"):
        criticals.clear()
        panel.motor_speed.setText(bad_speed)
        panel._start_scan()
        assert not panel.scanning and panel.scan_worker is None
        assert len(criticals) == 1 and "speed" in criticals[0].lower()


def test_unavailable_ct400_connect_action_remains_disabled(ct400_window):
    window = ct400_window
    window.ct400_device = None
    # Force-enable action to simulate a stale trigger before UNAVAILABLE transition.
    window.ct400_connect_action.setEnabled(True)
    window.ct400_connect_action.trigger()

    assert window._ct400_visual_state.name == "UNAVAILABLE"
    assert not window.ct400_connect_action.isEnabled()
    assert not window.ct400_connect_action.isChecked()
