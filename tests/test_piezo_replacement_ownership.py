"""Hardware independent regression coverage for R08 piezo ownership."""

from __future__ import annotations

import threading
from pathlib import Path

import pytest
import shiboken6
from PySide6.QtCore import QThreadPool, QTimer
from PySide6.QtGui import QCloseEvent, QIcon
from PySide6.QtTest import QSignalSpy
from PySide6.QtWidgets import QWidget

from config_model import InstrumentsConfig
from hardware import piezo_init_worker
from hardware.dummy_ct400 import DummyCT400
from hardware.dummy_piezo import DummyPiezo
from hardware.interfaces import AbstractPiezo
from hardware.piezo import PiezoConnectionError, PiezoController
from hardware.piezo_connection_worker import PiezoConnectionSignals, PiezoConnectionWorker
from hardware.piezo_ports import PiezoPortInfo
from logic.ct400_state_machine import CT400OperationState, CT400Status
from logic.device_lease_registry import DeviceLeaseRegistry
from logic.shutdown_coordinator import PendingCloseFlag
from logic.synchronized_owner_leases import SynchronizedOwnerLeases
from logic.task_runner import TaskRunner
from tests.pure_helpers import FakeAlignmentPiezo
from tests.qt_helpers import (
    build_test_mainwindow,
    ensure_histogram_worker_stopped,
    make_in_memory_config,
    make_settings,
    module_widget_scope,
    qt_thread_stopped,
    stub_clipboard,
    stub_message_boxes,
)
from ui import alignment_panel as alignment_panel_module
from ui.alignment_panel import AlignmentPanel
from ui.piezo_configuration_dialog import PiezoConfigurationDialog


def _fake_piezo_dll(calls, *, list_result=2, open_fn=None):
    class FakeDLL:
        def List(self, _buf, size):
            calls.append(("List", size))
            return list_result

        def Open(self, port, baud, timeout):
            if open_fn is None:
                raise AssertionError("Open must not follow failed List")
            calls.append(("Open", port, baud, timeout))
            return open_fn(port)

        def GetId(self, handle, buffer):
            calls.append(("GetId", handle))
            buffer.value = b"THORLABS MDT693B"
            return 0

        def Close(self, handle):
            calls.append(("Close", handle))
            return 0

    return FakeDLL()


def test_explicit_piezo_connect_primes_dll_once_without_probing_other_ports(monkeypatch):
    calls = []
    dll_path = Path("unused-test-only.dll")
    monkeypatch.setattr(
        PiezoController,
        "_dll_cache",
        {dll_path.resolve(): _fake_piezo_dll(calls, open_fn=lambda p: 0 if p == b"COM3" else 1)},
    )
    monkeypatch.setattr(PiezoController, "_primed_dlls", {})
    left, right = PiezoController(dll_path), PiezoController(dll_path)
    assert calls == []
    left.connect("COM3")
    right.connect("COM4")
    assert left.is_connected() and left.hdl == 0 and right.is_connected() and right.hdl == 1
    assert left.device_id == "THORLABS MDT693B"
    assert calls == [
        ("List", 10240),
        ("Open", b"COM3", 115200, 3),
        ("GetId", 0),
        ("Open", b"COM4", 115200, 3),
        ("GetId", 1),
    ]
    left.disconnect()
    right.disconnect()
    assert calls[-2:] == [("Close", 0), ("Close", 1)] and not left.is_connected() and not right.is_connected()


@pytest.mark.parametrize(
    ("list_result", "open_result", "match", "expected_calls"),
    [
        (-5, None, "List failed before Connect with error code: -5", [("List", 10240)]),
        (2, -1, "DLL error code: -1", [("List", 10240), ("Open", b"COM3", 115200, 3)]),
    ],
    ids=["list-failure", "open-failure"],
)
def test_native_piezo_connect_failures_preserve_fail_closed_state(
    monkeypatch, list_result, open_result, match, expected_calls
):
    calls = []
    open_fn = None if open_result is None else (lambda _port: open_result)
    dll_path = Path("unused-test-only.dll")
    monkeypatch.setattr(
        PiezoController,
        "_dll_cache",
        {dll_path.resolve(): _fake_piezo_dll(calls, list_result=list_result, open_fn=open_fn)},
    )
    monkeypatch.setattr(PiezoController, "_primed_dlls", {})
    piezo = PiezoController(dll_path)
    with pytest.raises(PiezoConnectionError, match=match):
        piezo.connect("COM3")
    assert calls == expected_calls and not piezo.is_connected() and piezo.port is None


def _fake_piezo(connected: bool = False) -> FakeAlignmentPiezo:
    return FakeAlignmentPiezo("fake", connected=connected)


class FakeNativeCT400:
    def __init__(self, fail_close: bool = False) -> None:
        self.close_calls, self.laser_calls, self.handle, self.fail_close = 0, [], 73, fail_close

    def close(self) -> None:
        self.close_calls += 1
        if self.fail_close:
            raise RuntimeError("fake native close failure")

    def set_laser(self, *args, **kwargs) -> None:
        self.laser_calls.append((args, kwargs))


def _fresh_window(qtbot, monkeypatch, request):
    window = build_test_mainwindow(qtbot, monkeypatch, config=make_in_memory_config())
    request.addfinalizer(lambda: ensure_histogram_worker_stopped(window))
    return window


def _reset_piezo_window(w) -> None:
    w.ct400_controller.error_reset_timer.stop()
    w._lazy_init_timer.stop()
    w.piezo_alignment_controller.piezo_operations_in_flight.clear()
    w.device_lease_registry = DeviceLeaseRegistry()
    w.synchronized_owner_leases = SynchronizedOwnerLeases(w.device_lease_registry)
    for a in ("piezo_task", "piezo_left", "piezo_right", "ct400_device"):
        setattr(w, a, None)
    w.ct400_controller.init_tracker.pending_device_replacement = None
    w.shutdown_coordinator.shutdown_requested = False
    w.shutdown_coordinator.set_pending(PendingCloseFlag.PIEZO_OPERATION, False)
    w.shutdown_coordinator.set_pending(PendingCloseFlag.INIT, False)
    w.piezo_alignment_controller.piezo_discovery_pending = False
    for field, val in (
        ("operation_lease", None),
        ("connected_laser_input", None),
        ("cleanup_laser_input", None),
        ("operation_state", CT400OperationState.IDLE),
        ("connection_configured", False),
        ("scan_state_uncertain", False),
    ):
        w.ct400_controller.set_fsm_field(field, val)
    w.is_ct400_connected_state = False
    align = w.initialized_panel("alignment")
    if align is not None:
        align._active_mode, align._ct400_operation_state = None, "IDLE"
        align.reset_shutdown_state()
        align.clear_safety_quarantine()
        align.clear_hardware()
    ctrl = w.initialized_panel("control_panel")
    for p in [x for x in (ctrl, w.histogram_control) if x is not None]:
        p.set_instrument(None)
        p.set_ct400_operation_state("IDLE")
    w.piezo_alignment_controller.update_piezo_action("left")
    w.piezo_alignment_controller.update_piezo_action("right")
    w.ct400_controller.update_visuals(CT400Status.UNKNOWN, "Initializing...")
    w.ct400_controller.error_reset_timer.stop()
    w.statusBar().clearMessage()


@pytest.fixture(scope="module")
def shared_piezo_window(qapp, tmp_path_factory):
    def _build():
        window = build_test_mainwindow(
            qapp,
            config=make_in_memory_config(),
            settings=make_settings(tmp_path_factory.mktemp("mod-piezo") / "prefs.ini"),
            register_qtbot=False,
        )
        _reset_piezo_window(window)
        return window

    with module_widget_scope(qapp, _build) as window:
        yield window


@pytest.fixture
def piezo_window(shared_piezo_window):
    _reset_piezo_window(shared_piezo_window)
    try:
        yield shared_piezo_window
    finally:
        _reset_piezo_window(shared_piezo_window)


@pytest.fixture(scope="module")
def shared_alignment_panel(qapp):
    def _cleanup(panel: AlignmentPanel) -> None:
        panel._active_mode = None
        panel.clear_hardware()

    with module_widget_scope(qapp, lambda: AlignmentPanel(None, None, None), before_close=_cleanup) as panel:
        yield panel


def _set_ready_hardware(window) -> None:
    window.ct400_device, window.piezo_left, window.piezo_right = DummyCT400(), _fake_piezo(True), _fake_piezo(True)


def _capture_final_cleanup(w, monkeypatch, calls):
    ra, rh, rc = (
        w.alignment_tab.cleanup,
        w.histogram_control.cleanup_worker_thread,
        w.camera_controller.cleanup_cameras,
    )
    monkeypatch.setattr(
        w.alignment_tab, "cleanup", lambda: (calls.append("alignment"), ra() if w.alignment_tab.worker_thread else None)
    )
    monkeypatch.setattr(w.histogram_control, "cleanup_worker_thread", lambda: (calls.append("histogram"), rh())[1])
    monkeypatch.setattr(w.camera_controller, "cleanup_cameras", lambda: (calls.append("cameras"), rc())[1])
    monkeypatch.setattr(w.camera_controller, "cleanup_vimbasystem", lambda: calls.append("vimba"))


def _begin_close_with_piezo_operations(w, monkeypatch, sides, ct400_device=None):
    scheduled, calls = [], []
    _capture_final_cleanup(w, monkeypatch, calls)
    stub_message_boxes(monkeypatch)
    monkeypatch.setattr(QTimer, "singleShot", lambda delay, *a: scheduled.append((delay, a[-1])))
    w.ct400_device, w.piezo_left, w.piezo_right = ct400_device, _fake_piezo(), _fake_piezo()
    w.piezo_alignment_controller.piezo_operations_in_flight = set(sides)
    w.show()
    event = QCloseEvent()
    w.closeEvent(event)
    assert (
        not event.isAccepted() and w.isVisible() and w.shutdown_coordinator.is_pending(PendingCloseFlag.PIEZO_OPERATION)
    )
    assert calls == [] and w.piezo_left.disconnect_calls == 0 and w.piezo_right.disconnect_calls == 0
    if ct400_device is not None:
        assert ct400_device.close_calls == 0
    return scheduled, calls


def test_piezo_discovery_retains_connected_replaces_disconnected_and_gates_alignment(piezo_window):
    w = piezo_window
    assert w.piezo_connect_left_action.text() == "Left Piezo (Not Found)"
    assert w.piezo_connect_right_action.text() == "Right Piezo (Not Found)"
    assert not w.piezo_connect_left_action.isEnabled() and not w.piezo_connect_right_action.isEnabled()
    w.ct400_device = DummyCT400()
    w.piezo_alignment_controller.on_piezos_initialized(_fake_piezo(), _fake_piezo())
    assert not w.alignment_tab._hardware_ready
    cand = _fake_piezo()
    w.piezo_left = _fake_piezo()
    w.piezo_alignment_controller.on_piezos_initialized(cand, None)
    assert w.piezo_left is cand
    w.piezo_alignment_controller.on_piezos_initialized(None, None)
    assert w.piezo_left is None
    cl, cr = _fake_piezo(True), _fake_piezo(True)
    w.piezo_left, w.piezo_right = cl, cr
    for args in ((_fake_piezo(), _fake_piezo()), (None, None)):
        w.piezo_alignment_controller.on_piezos_initialized(*args)
        assert w.piezo_left is cl and w.piezo_right is cr
        assert w.piezo_connect_left_action.text() == "Disconnect Left Piezo"
        assert w.piezo_connect_right_action.text() == "Disconnect Right Piezo"


def test_piezo_menu_icons_and_checkmarks_track_independent_real_connection_state(piezo_window):
    w = piezo_window
    left, right = w.piezo_connect_left_action, w.piezo_connect_right_action
    img = lambda path: QIcon(path).pixmap(18, 18).toImage()
    c_icon, d_icon, s_icon = img("icons:connect.svg"), img("icons:disconnect.svg"), img("icons:spinner.svg")
    assert c_icon != d_icon and left.isCheckable() and right.isCheckable()
    assert left.objectName() == "connectLeftPiezoAction" and right.objectName() == "connectRightPiezoAction"
    assert not left.isChecked() and not right.isChecked()
    w.piezo_alignment_controller.piezo_discovery_pending = True
    w.piezo_alignment_controller.update_piezo_action("left")
    w.piezo_alignment_controller.update_piezo_action("right")
    assert left.text() == "Finding Left Piezo..." and right.text() == "Finding Right Piezo..."
    assert left.icon().pixmap(18, 18).toImage() == s_icon and not left.isEnabled() and not right.isEnabled()
    w.piezo_alignment_controller.on_piezos_initialized(_fake_piezo(), _fake_piezo())
    assert left.text() == "Connect Left Piezo" and right.text() == "Connect Right Piezo"
    assert left.icon().pixmap(18, 18).toImage() == c_icon and right.icon().pixmap(18, 18).toImage() == c_icon
    assert left.isEnabled() and right.isEnabled()
    w.piezo_left.connected = True
    w.piezo_alignment_controller.update_piezo_action("left")
    assert left.text() == "Disconnect Left Piezo" and left.isChecked() and not right.isChecked()
    assert left.icon().pixmap(18, 18).toImage() == d_icon
    w.piezo_alignment_controller.piezo_operations_in_flight.add("left")
    w.piezo_alignment_controller.update_piezo_action("left")
    assert left.text() == "Disconnecting Left..." and not left.isEnabled() and left.isChecked()
    assert left.icon().pixmap(18, 18).toImage() == s_icon
    w.piezo_alignment_controller.piezo_operations_in_flight.clear()
    w.piezo_left.connected = False
    w.piezo_alignment_controller.update_piezo_action("left")
    assert left.text() == "Connect Left Piezo" and not left.isChecked()


def test_both_connected_current_controllers_make_alignment_ready(piezo_window):
    w = piezo_window
    _set_ready_hardware(w)
    w.piezo_alignment_controller.sync_alignment_hardware()
    aw = w.alignment_tab.alignment_worker
    assert w.alignment_tab._hardware_ready and aw.piezo_left is w.piezo_left and aw.piezo_right is w.piezo_right


def test_alignment_worker_rebinds_to_changed_hardware(shared_alignment_panel):
    panel = shared_alignment_panel
    panel.clear_hardware()
    old, new = (
        (DummyCT400(), _fake_piezo(True), _fake_piezo(True)),
        (DummyCT400(), _fake_piezo(True), _fake_piezo(True)),
    )
    panel.set_hardware(*old)
    first_worker, first_thread = panel.alignment_worker, panel.worker_thread
    panel.set_hardware(*new)
    assert panel.alignment_worker is not first_worker and panel.worker_thread is not first_thread
    assert (panel.alignment_worker.ct400, panel.alignment_worker.piezo_left, panel.alignment_worker.piezo_right) == new
    panel.clear_hardware()


def test_alignment_same_hardware_does_not_duplicate_worker(shared_alignment_panel):
    panel = shared_alignment_panel
    panel.clear_hardware()
    hardware = (DummyCT400(), _fake_piezo(True), _fake_piezo(True))
    panel.set_hardware(*hardware)
    worker, thread = panel.alignment_worker, panel.worker_thread
    panel.set_hardware(*hardware)
    assert panel.alignment_worker is worker and panel.worker_thread is thread
    panel.clear_hardware()


def test_clear_hardware_detaches_worker_and_is_repeatable(shared_alignment_panel):
    panel = shared_alignment_panel
    panel.set_hardware(DummyCT400(), _fake_piezo(True), _fake_piezo(True))
    panel.clear_hardware()
    panel.clear_hardware()
    assert panel.ct400 is panel.piezo_left is panel.piezo_right is panel.alignment_worker is panel.worker_thread is None
    assert not panel._hardware_ready and panel.active_mode is None


def test_disconnect_start_disables_alignment_before_worker_starts(monkeypatch, piezo_window):
    window = piezo_window
    _set_ready_hardware(window)
    window.piezo_alignment_controller.sync_alignment_hardware()
    started = []
    monkeypatch.setattr(QThreadPool.globalInstance(), "start", lambda w: started.append(w))
    window.connect_piezo("left")
    assert (
        not window.alignment_tab._hardware_ready
        and started
        and "left" in window.piezo_alignment_controller.piezo_operations_in_flight
    )
    assert not window.piezo_connect_left_action.isEnabled()
    assert window.piezo_connect_left_action.text() == "Disconnecting Left..."
    started[0].run()
    assert not window.piezo_alignment_controller.piezo_operations_in_flight


def test_refresh_and_direct_discovery_block_during_piezo_operation(monkeypatch, piezo_window):
    window = piezo_window
    window.piezo_alignment_controller.piezo_operations_in_flight.add("right")
    calls = []
    monkeypatch.setattr(window.ct400_controller.init_coordinator, "init_ct400_lazy", lambda: calls.append("ct400"))
    window._on_refresh_instruments_triggered()
    assert window.piezo_task is None
    window.piezo_alignment_controller.init_piezos_lazy()
    assert calls == ["ct400"] and window.piezo_task is None


def test_successful_disconnect_clears_alignment_worker_ownership(piezo_window):
    window = piezo_window
    _set_ready_hardware(window)
    window.piezo_alignment_controller.sync_alignment_hardware()
    old_worker = window.alignment_tab.alignment_worker
    window.piezo_left.connected = False
    window.piezo_alignment_controller.on_piezo_disconnection_success("left")
    assert not window.alignment_tab._hardware_ready
    assert window.alignment_tab.alignment_worker is None and window.alignment_tab.worker_thread is None
    assert old_worker.piezo_left is not window.alignment_tab.piezo_left


def test_failed_disconnect_restores_readiness_from_actual_state(monkeypatch, piezo_window):
    window = piezo_window
    _set_ready_hardware(window)
    window.piezo_alignment_controller.sync_alignment_hardware()
    stub_message_boxes(monkeypatch)
    window.piezo_alignment_controller.piezo_operations_in_flight.add("left")
    window.alignment_tab.clear_hardware()
    window.piezo_alignment_controller.on_piezo_connection_failed("left", "fake disconnect failure")
    assert window.alignment_tab._hardware_ready and window.piezo_connect_left_action.isEnabled()
    assert window.piezo_connect_left_action.text() == "Disconnect Left Piezo"


def test_active_alignment_blocks_panel_replacement(shared_alignment_panel):
    panel = shared_alignment_panel
    panel.clear_hardware()
    old, new = (
        (DummyCT400(), _fake_piezo(True), _fake_piezo(True)),
        (DummyCT400(), _fake_piezo(True), _fake_piezo(True)),
    )
    panel.set_hardware(*old)
    worker = panel.alignment_worker
    panel._active_mode = "mapping"
    try:
        panel.set_hardware(*new)
        assert panel.alignment_worker is worker and panel.ct400 is old[0]
    finally:
        panel._active_mode = None
        panel.clear_hardware()


def test_refresh_and_connection_are_blocked_during_active_alignment(monkeypatch, piezo_window):
    window = piezo_window
    _set_ready_hardware(window)
    window.ct400_controller.set_fsm_field("operation_state", CT400OperationState.ALIGNMENT)
    calls = []
    monkeypatch.setattr(window.ct400_controller.init_coordinator, "init_ct400_lazy", lambda: calls.append("ct400"))
    window._on_refresh_instruments_triggered()
    window.piezo_alignment_controller.init_piezos_lazy()
    window.connect_piezo("left")
    assert calls == [] and window.piezo_alignment_controller.piezo_operations_in_flight == set()


def test_ct400_replacement_rebinds_alignment_worker(piezo_window):
    window = piezo_window
    _set_ready_hardware(window)
    window.ct400_controller.init_coordinator.on_ct400_initialized(window.ct400_device)
    old_worker, replacement = window.alignment_tab.alignment_worker, DummyCT400()
    window.ct400_controller.init_coordinator.on_ct400_initialized(replacement)
    assert window.alignment_tab.alignment_worker is not old_worker
    assert window.alignment_tab.alignment_worker.ct400 is replacement


@pytest.mark.parametrize("fail_close", [False, True], ids=["clean-close", "close-failure-logged"])
def test_rejected_ct400_initialization_keeps_current_ownership(caplog, piezo_window, fail_close):
    w = piezo_window
    old, rep = FakeNativeCT400(), FakeNativeCT400(fail_close=fail_close)
    _set_ready_hardware(w)
    w.ct400_device = old
    w.control_panel.set_instrument(old)
    w.histogram_control.set_instrument(old)
    w.alignment_tab.set_hardware(old, w.piezo_left, w.piezo_right)
    w.ct400_controller.set_fsm_field("operation_state", CT400OperationState.ALIGNMENT)
    w.ct400_controller.init_coordinator.on_ct400_initialized(rep)
    assert w.ct400_device is old and rep.close_calls == 1 and rep.laser_calls == []
    assert w.control_panel.ct400 is old and w.histogram_control.ct400 is old
    assert w.alignment_tab.ct400 is old and w.alignment_tab.alignment_worker.ct400 is old
    if fail_close:
        assert "Could not release rejected CT400 resources" in caplog.text


def _finish_deferred_close(qtbot, w, scheduled, calls) -> None:
    scheduled[0][1]()
    qtbot.waitUntil(lambda: w.histogram_control.shutdown_finished)
    scheduled[-1][1]()
    assert calls == ["alignment", "histogram", "cameras", "vimba"]
    assert not w.shutdown_coordinator.is_pending(PendingCloseFlag.PIEZO_OPERATION)
    assert not w.isVisible() and qt_thread_stopped(w.histogram_control.power_fetch_thread)


def test_close_waits_for_single_piezo_operation_then_runs_normal_cleanup(qtbot, monkeypatch, request):
    w = _fresh_window(qtbot, monkeypatch, request)
    physical_ct400 = FakeNativeCT400()
    scheduled, calls = _begin_close_with_piezo_operations(w, monkeypatch, {"left"}, physical_ct400)
    w.piezo_left.connected = True
    w.piezo_alignment_controller.on_piezo_connection_success("left")
    assert (
        w.shutdown_coordinator.is_pending(PendingCloseFlag.PIEZO_OPERATION)
        and len(scheduled) == 1
        and scheduled[0][0] == 0
    )
    assert scheduled[0][1].__self__ is w and w.alignment_tab.alignment_worker is None
    _finish_deferred_close(qtbot, w, scheduled, calls)
    assert w.piezo_left.disconnect_calls == 1 and w.piezo_right.disconnect_calls == 0
    assert physical_ct400.close_calls == 1


def test_close_waits_for_all_piezo_operations_and_ignores_stale_completion(qtbot, monkeypatch, request):
    w = _fresh_window(qtbot, monkeypatch, request)
    scheduled, calls = _begin_close_with_piezo_operations(w, monkeypatch, {"left", "right"})
    w.piezo_left.connected = True
    w.piezo_alignment_controller.on_piezo_connection_success("left")
    assert w.shutdown_coordinator.is_pending(
        PendingCloseFlag.PIEZO_OPERATION
    ) and w.piezo_alignment_controller.piezo_operations_in_flight == {"right"}
    assert scheduled == [] and calls == [] and w.alignment_tab.alignment_worker is None
    w.piezo_alignment_controller.on_piezo_connection_success("left")
    assert scheduled == []
    w.piezo_right.connected = False
    w.piezo_alignment_controller.on_piezo_disconnection_success("right")
    assert (
        w.piezo_alignment_controller.piezo_operations_in_flight == set()
        and len(scheduled) == 1
        and scheduled[0][0] == 0
    )
    assert w.alignment_tab.alignment_worker is None
    w.piezo_alignment_controller.on_piezo_disconnection_success("right")
    assert len(scheduled) == 1
    _finish_deferred_close(qtbot, w, scheduled, calls)


def test_pending_piezo_close_blocks_new_piezo_work(monkeypatch, piezo_window):
    w, starts = piezo_window, []
    w.shutdown_coordinator.set_pending(PendingCloseFlag.PIEZO_OPERATION, True)
    monkeypatch.setattr(TaskRunner, "start", lambda _t: starts.append("init"))
    monkeypatch.setattr(QThreadPool.globalInstance(), "start", lambda _w: starts.append("worker"))
    w.piezo_left = _fake_piezo()
    w.connect_piezo("left")
    w._on_refresh_instruments_triggered()
    w.piezo_alignment_controller.init_piezos_lazy()
    assert starts == [] and w.piezo_alignment_controller.piezo_operations_in_flight == set() and w.piezo_task is None


@pytest.mark.parametrize("terminal", ["connect", "disconnect", "failure"])
def test_piezo_terminal_during_pending_close_does_not_rebuild_alignment(monkeypatch, piezo_window, terminal):
    w, scheduled = piezo_window, []
    _set_ready_hardware(w)
    w.piezo_alignment_controller.sync_alignment_hardware()
    assert w.alignment_tab.alignment_worker is not None and w.alignment_tab.worker_thread is not None
    w.piezo_alignment_controller.piezo_operations_in_flight.add("left")
    w.shutdown_coordinator.set_pending(PendingCloseFlag.PIEZO_OPERATION, True)
    monkeypatch.setattr(QTimer, "singleShot", lambda delay, *a: scheduled.append((delay, a[-1])))
    stub_message_boxes(monkeypatch)
    w.alignment_tab.cleanup()
    assert w.alignment_tab.alignment_worker is None
    if terminal == "failure":
        w.piezo_alignment_controller.on_piezo_connection_failed("left", "fake operation failure")
    else:
        w.piezo_left.connected = terminal == "connect"
        getattr(
            w.piezo_alignment_controller,
            f"on_piezo_{'connection' if terminal == 'connect' else 'disconnection'}_success",
        )("left")
    assert w.alignment_tab.alignment_worker is None and w.alignment_tab.worker_thread is None
    assert not w.alignment_tab._hardware_ready and len(scheduled) == 1


@pytest.mark.parametrize(("failing_side", "failure_stage"), [("left", "is_connected"), ("right", "disconnect")])
def test_shutdown_disconnects_other_piezo_after_failure(
    qtbot, monkeypatch, request, caplog, failing_side, failure_stage
):
    w = _fresh_window(qtbot, monkeypatch, request)
    native, left, right, cleanup = FakeNativeCT400(), _fake_piezo(True), _fake_piezo(True), []
    w.ct400_device, w.piezo_left, w.piezo_right = native, left, right
    failing = left if failing_side == "left" else right
    _capture_final_cleanup(w, monkeypatch, cleanup)
    if failure_stage == "is_connected":
        monkeypatch.setattr(failing, "is_connected", lambda: (_ for _ in ()).throw(RuntimeError("simulated status")))
    else:
        bad = lambda: (
            setattr(failing, "disconnect_calls", failing.disconnect_calls + 1),
            (_ for _ in ()).throw(RuntimeError("fail")),
        )
        monkeypatch.setattr(failing, "disconnect", bad)
    w.show()
    w.close()
    qtbot.waitUntil(w.is_shutdown_complete)
    assert not w.isVisible() and (left if failing_side == "right" else right).disconnect_calls == 1
    assert failing.disconnect_calls == (0 if failure_stage == "is_connected" else 1) and native.close_calls == 1
    assert cleanup == ["alignment", "histogram", "cameras", "vimba"]
    assert f"Error disconnecting {failing_side} piezo hardware during shutdown" in caplog.text
    assert qt_thread_stopped(w.histogram_control.power_fetch_thread)


def test_shutdown_phases_preserve_ui_workers_camera_piezos_ct400_vimba_order(qtbot, monkeypatch, request):
    window = _fresh_window(qtbot, monkeypatch, request)
    events, native = [], FakeNativeCT400()
    orig_close = native.close
    monkeypatch.setattr(native, "close", lambda: (events.append("ct400"), orig_close())[1])
    window.ct400_device = native

    def make_ordered(side):
        return FakeAlignmentPiezo(side, connected=True, on_disconnect=lambda: events.append(side))

    window.piezo_left, window.piezo_right = make_ordered("left"), make_ordered("right")
    monkeypatch.setattr(window.chrome_controller, "save_ui_preferences", lambda: events.append("preferences"))
    for target, attr, label in (
        (window.shutdown_orchestrator, "cleanup_shutdown_panel_workers", "workers"),
        (window.camera_controller, "cleanup_cameras", "cameras"),
        (window.shutdown_orchestrator, "finish_shutdown_ui", "ui-finished"),
    ):
        orig = getattr(target, attr)
        monkeypatch.setattr(target, attr, lambda orig=orig, label=label: (events.append(label), orig())[1])
    monkeypatch.setattr(window.camera_controller, "cleanup_vimbasystem", lambda: events.append("vimba"))
    window.show()
    window.close()
    qtbot.waitUntil(window.is_shutdown_complete)
    assert events == ["preferences", "workers", "cameras", "left", "right", "ct400", "vimba", "ui-finished"]
    assert (
        not window.isVisible()
        and native.close_calls == 1
        and qt_thread_stopped(window.histogram_control.power_fetch_thread)
    )


def test_mainwindow_close_waits_for_alignment_thread_retirement_before_piezo_disconnect(qtbot, monkeypatch, request):
    """F-01: MainWindow waits for AlignmentPanel worker QThread retirement before piezo disconnect."""
    window = _fresh_window(qtbot, monkeypatch, request)
    entered, release = threading.Event(), threading.Event()
    observed_at_piezo_disconnect: list[dict[str, object]] = []
    shutdown_complete_events: list[dict[str, object]] = []

    class GatedCT400(DummyCT400):
        def get_all_powers(self):
            entered.set()
            release.wait(timeout=3.0)
            return super().get_all_powers()

    class InspectingPiezo(FakeAlignmentPiezo):
        VOLTS_PER_NM = 0.0037

        def __init__(self, port: str):
            super().__init__(port, min_voltage=0.0, max_voltage=75.0, initial_voltage=20.0)

        def disconnect(self):
            observed_at_piezo_disconnect.append(
                {
                    "port": self.port,
                    "thread_running": shiboken6.isValid(align_thread) and align_thread.isRunning(),
                    "thread_in_live_set": align_thread in alignment_panel_module._LIVE_ALIGNMENT_THREADS,
                    "panel_shutdown_finished": window.alignment_tab.shutdown_finished,
                }
            )
            super().disconnect()

    window.ct400_controller.init_coordinator.on_ct400_initialized(GatedCT400(scan_duration=0.0))
    window.piezo_left, window.piezo_right = InspectingPiezo("LEFT"), InspectingPiezo("RIGHT")
    window.piezo_alignment_controller.sync_alignment_hardware()
    panel = window.alignment_tab
    align_thread = panel.worker_thread
    assert (
        align_thread is not None
        and align_thread.isRunning()
        and align_thread in alignment_panel_module._LIVE_ALIGNMENT_THREADS
    )
    panel.shutdown_complete.connect(
        lambda: shutdown_complete_events.append(
            {
                "thread_in_live_set": align_thread in alignment_panel_module._LIVE_ALIGNMENT_THREADS,
                "panel_shutdown_finished": panel.shutdown_finished,
            }
        )
    )
    panel.align_button.setChecked(True)
    panel.toggle_alignment(True)
    assert entered.wait(timeout=3.0)
    window.show()
    assert window.close() is False and not window.is_shutdown_complete() and observed_at_piezo_disconnect == []
    release.set()
    qtbot.waitUntil(window.is_shutdown_complete, timeout=5000)

    assert len(observed_at_piezo_disconnect) == 2
    for snap in observed_at_piezo_disconnect:
        assert not snap["thread_running"] and not snap["thread_in_live_set"] and snap["panel_shutdown_finished"]
    assert shutdown_complete_events == [{"thread_in_live_set": False, "panel_shutdown_finished": True}]
    assert panel.shutdown_finished and align_thread not in alignment_panel_module._LIVE_ALIGNMENT_THREADS


def test_alignment_panel_retirement_slot_and_queued_idle_shutdown_complete(qtbot, monkeypatch):
    """F-01: shutdown_finished stays False until retirement slot runs & late IDLE emits shutdown_complete once."""
    panel = AlignmentPanel(None, None, None)
    qtbot.addWidget(panel)
    panel.set_hardware(DummyCT400(scan_duration=0.0), _fake_piezo(True), _fake_piezo(True))
    thread = panel.worker_thread
    assert thread is not None

    monkeypatch.setattr(thread, "isRunning", lambda: False)
    assert panel._has_live_worker_threads() and not panel.shutdown_finished
    monkeypatch.undo()

    emitted: list[bool] = []
    panel.shutdown_complete.connect(lambda: emitted.append(True))
    panel.set_ct400_operation_state("ALIGNMENT")
    panel.prepare_shutdown()
    panel._teardown_worker()
    qtbot.waitUntil(lambda: not panel._has_live_worker_threads(), timeout=5000)
    assert not panel.shutdown_finished and emitted == []

    panel.set_ct400_operation_state("IDLE")
    assert panel.shutdown_finished and emitted == [True]
    panel.set_ct400_operation_state("IDLE")
    assert emitted == [True] and qt_thread_stopped(thread)


def _port_info(name: str, serial: str = "") -> PiezoPortInfo:
    return PiezoPortInfo(
        name, "Thorlabs MDT693B", "Thorlabs", "MDT693B", serial, 0x1313, 0x1003, f"USB VID:PID=1313:1003 SER={serial}"
    )


def test_stable_binding_worker_usb_recheck_and_passive_config_dialog(qtbot, monkeypatch, tmp_path):
    """Passive USB identity-bound discovery, pre-open recheck, and duplicate-claim prevention."""
    fake_dll = tmp_path / "fake.dll"
    fake_dll.touch()
    calls: list[str] = []

    class StubPiezo:
        def __init__(self, _dll):
            calls.append("wrapper created")

        def is_connected(self):
            return False

    monkeypatch.setattr(piezo_init_worker, "PiezoController", StubPiezo)
    monkeypatch.setattr(
        piezo_init_worker, "enumerate_piezo_ports", lambda: (_port_info("COM3", "LEFT"), _port_info("COM4", "RIGHT"))
    )
    cfg = InstrumentsConfig(
        piezo_dll_path=str(fake_dll),
        piezo_left_serial="COM5",
        piezo_right_serial="COM6",
        piezo_left_usb_serial="LEFT",
        piezo_right_usb_serial="RIGHT",
    )
    observed: list[tuple] = []
    w = piezo_init_worker.PiezoInitWorker(cfg)
    w.piezos_initialized.connect(lambda left, right: observed.append((left, right)))
    w.run()
    assert (
        len(observed) == 1
        and observed[0][0].discovered_port == "COM3"
        and observed[0][1].discovered_port == "COM4"
        and calls == ["wrapper created", "wrapper created"]
    )

    observed.clear()
    w_dup = piezo_init_worker.PiezoInitWorker(cfg.model_copy(update={"piezo_right_usb_serial": "LEFT"}))
    w_dup.piezos_initialized.connect(lambda left, right: observed.append((left, right)))
    w_dup.run()
    assert observed == [(None, None)]

    # Pre-open USB identity recheck in PiezoConnectionWorker.
    for ports, exp_calls, ok in (
        ((_port_info("COM9", "LEFT"), _port_info("COM3", "OTHER")), [], False),
        ((_port_info("COM3", "LEFT"),), ["COM3"], True),
    ):
        connect_calls: list[str] = []
        monkeypatch.setattr("hardware.piezo_ports.enumerate_piezo_ports", lambda p=ports: p)
        cw = PiezoConnectionWorker(
            type("P", (), {"connect": lambda _s, sel, c=connect_calls: c.append(sel)})(),
            "left",
            "COM3",
            True,
            usb_serial="LEFT",
        )
        fails, succs = QSignalSpy(cw.signals.connection_failed), QSignalSpy(cw.signals.connection_succeeded)
        cw.run()
        assert connect_calls == exp_calls and (
            succs.count() == 1 if ok else (fails.count() == 1 and "identity changed" in fails.at(0)[1])
        )

    # Passive configuration dialog refuses duplicate/padded/unverified bindings, warns cleanly on invalid serials, & copies verified config.
    clip = stub_clipboard(monkeypatch)
    boxes = stub_message_boxes(monkeypatch)
    monkeypatch.setattr(
        "ui.piezo_configuration_dialog.enumerate_piezo_ports",
        lambda: (
            _port_info("COM3", "ONE"),
            _port_info("COM4", "TWO"),
            _port_info("COM5", "TWO"),
            _port_info("COM6", "  one  "),
            _port_info("COM7", "FT%01"),
        ),
    )
    dialog = PiezoConfigurationDialog(InstrumentsConfig(piezo_left_serial="COM3", piezo_right_serial="COM4"))
    qtbot.addWidget(dialog)
    assert dialog.port_table.rowCount() == 5 and dialog.left_combo.count() == 4 and not dialog.copy_button.isEnabled()
    dialog.left_combo.setCurrentIndex(1)
    assert not dialog.copy_button.isEnabled()
    dialog.verified.setChecked(True)
    assert dialog.copy_button.isEnabled()
    dialog.copy_button.click()
    assert "piezo_left_usb_serial = ONE" in clip.text() and "piezo_right_usb_serial = " in clip.text()

    # Padded case-insensitive duplicate disables copy button.
    dialog.right_combo.setCurrentIndex(2)
    assert not dialog.copy_button.isEnabled()

    # Invalid '%' serial warns cleanly without raising or mutating clipboard.
    prev_clip = clip.text()
    dialog.right_combo.setCurrentIndex(3)
    assert dialog.copy_button.isEnabled()
    dialog.copy_button.click()
    assert clip.text() == prev_clip and len(boxes.warnings) == 1 and "%" in boxes.warnings[0][2]
    dialog.close()


def test_dummy_piezo_integrates_with_mainwindow_alignment_and_connection_worker(piezo_window) -> None:
    """IOP-057: DummyPiezo satisfies AbstractPiezo across MainWindow, PiezoConnectionWorker, and AlignmentPanel."""
    w = piezo_window
    left, right = DummyPiezo(initial_voltage=15.0), DummyPiezo(initial_voltage=25.0)
    assert isinstance(left, AbstractPiezo) and left.is_simulated is True

    # PiezoConnectionWorker connects and disconnects DummyPiezo without DLLs.
    cw_conn = PiezoConnectionWorker(left, "left", "SIM_L", True)
    succ_spy = QSignalSpy(cw_conn.signals.connection_succeeded)
    cw_conn.run()
    assert succ_spy.count() == 1 and left.is_connected() and left.port == "SIM_L"

    right.connect("SIM_R")
    w.ct400_device = DummyCT400(scan_duration=0)
    w.piezo_left, w.piezo_right = left, right
    w.piezo_alignment_controller.sync_alignment_hardware()
    assert w.alignment_tab._hardware_ready
    assert w.alignment_tab.alignment_worker is not None
    assert w.alignment_tab.alignment_worker.piezo_left is left
    assert w.alignment_tab.alignment_worker.piezo_right is right

    cw_disc = PiezoConnectionWorker(left, "left", "SIM_L", False)
    disc_spy = QSignalSpy(cw_disc.signals.disconnection_succeeded)
    cw_disc.run()
    assert disc_spy.count() == 1 and not left.is_connected()
    right.close()
    assert not right.is_connected()


def test_piezo_connection_worker_canonical_module_usb_checks_and_threadpool_lifetime(qtbot, monkeypatch) -> None:
    """R-11: Canonical Layer 2B worker, error paths, USB rechecks, and QThreadPool lifetime."""
    assert PiezoConnectionWorker.__module__ == "hardware.piezo_connection_worker"
    assert PiezoConnectionSignals.__module__ == "hardware.piezo_connection_worker"

    # 1. Connect and disconnect failure paths emit connection_failed without letting exceptions escape run().
    fail_conn = DummyPiezo(fail_operations={"connect"})
    cw_fail_conn = PiezoConnectionWorker(fail_conn, "left", "SIM_FAIL", True)
    fail_spy = QSignalSpy(cw_fail_conn.signals.connection_failed)
    succ_spy = QSignalSpy(cw_fail_conn.signals.connection_succeeded)
    cw_fail_conn.run()
    assert succ_spy.count() == 0 and fail_spy.count() == 1
    assert fail_spy.at(0)[0] == "left" and "Simulated Piezo connect failure" in fail_spy.at(0)[1]
    assert not fail_conn.is_connected()

    fail_disc = DummyPiezo(connected=True, port="SIM_DISC", fail_operations={"disconnect"})
    cw_fail_disc = PiezoConnectionWorker(fail_disc, "right", "SIM_DISC", False)
    disc_fail_spy = QSignalSpy(cw_fail_disc.signals.connection_failed)
    disc_succ_spy = QSignalSpy(cw_fail_disc.signals.disconnection_succeeded)
    cw_fail_disc.run()
    assert disc_succ_spy.count() == 0 and disc_fail_spy.count() == 1
    assert disc_fail_spy.at(0)[0] == "right" and "Simulated Piezo close failure" in disc_fail_spy.at(0)[1]

    # 2. Case-insensitive USB identity recheck accepts matching port and rejects moved/missing/duplicate bindings.
    monkeypatch.setattr("hardware.piezo_ports.enumerate_piezo_ports", lambda: (_port_info("COM7", "ABC123"),))
    piezo_ci = DummyPiezo()
    cw_ci = PiezoConnectionWorker(piezo_ci, "left", "com7", True, usb_serial="abc123")
    ci_succ = QSignalSpy(cw_ci.signals.connection_succeeded)
    ci_fail = QSignalSpy(cw_ci.signals.connection_failed)
    cw_ci.run()
    assert ci_succ.count() == 1 and ci_fail.count() == 0 and piezo_ci.is_connected() and piezo_ci.port == "com7"
    piezo_ci.disconnect()

    for bad_ports in (
        (),
        (_port_info("COM8", "ABC123"),),
        (_port_info("COM7", "ABC123"), _port_info("COM8", "abc123")),
    ):
        monkeypatch.setattr("hardware.piezo_ports.enumerate_piezo_ports", lambda p=bad_ports: p)
        piezo_bad = DummyPiezo()
        cw_bad = PiezoConnectionWorker(piezo_bad, "right", "COM7", True, usb_serial="ABC123")
        bad_fail = QSignalSpy(cw_bad.signals.connection_failed)
        bad_succ = QSignalSpy(cw_bad.signals.connection_succeeded)
        cw_bad.run()
        assert bad_succ.count() == 0 and bad_fail.count() == 1
        assert bad_fail.at(0)[0] == "right" and "Right piezo USB identity changed" in bad_fail.at(0)[1]
        assert not piezo_bad.is_connected()

    # 3. Real QThreadPool dispatch with GUI-parented signals + handler-before-deleteLater lifetime contract.
    host = QWidget()
    qtbot.addWidget(host)
    pool = QThreadPool.globalInstance()
    pool_piezo = DummyPiezo()

    for do_connect, expected_event in ((True, ("connected", "left")), (False, ("disconnected", "left"))):
        events: list[tuple[str, str]] = []
        worker = PiezoConnectionWorker(pool_piezo, "left", "SIM_POOL", do_connect)
        signals = worker.signals
        signals.setParent(host)
        signals.connection_succeeded.connect(lambda side, ev=events: ev.append(("connected", side)))
        signals.disconnection_succeeded.connect(lambda side, ev=events: ev.append(("disconnected", side)))
        signals.connection_failed.connect(lambda side, msg, ev=events: ev.append(("failed", f"{side}:{msg}")))
        signals.connection_succeeded.connect(signals.deleteLater)
        signals.disconnection_succeeded.connect(signals.deleteLater)
        signals.connection_failed.connect(signals.deleteLater)

        pool.start(worker)
        qtbot.waitUntil(lambda ev=events: len(ev) == 1, timeout=3000)
        assert events == [expected_event]
        qtbot.waitUntil(lambda s=signals: not shiboken6.isValid(s), timeout=3000)
        assert pool.waitForDone(3000)
        assert pool_piezo.is_connected() is do_connect
