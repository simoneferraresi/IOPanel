"""Camera-free MainWindow CT400 ownership, alignment lockout, connection shutdown, and SHG lifecycle tests."""

from __future__ import annotations

import json
import threading
import time
from contextlib import contextmanager, suppress
from types import SimpleNamespace

import numpy as np
import pytest
import shiboken6
from PySide6.QtCore import QMetaObject, QObject, Qt, QThread, QTimer, Slot
from PySide6.QtTest import QSignalSpy

from hardware.ct400 import CT400
from hardware.ct400_types import Detector, Enable, LaserInput
from hardware.dummy_pm5020 import DummyPM5020
from hardware.pm5020_types import PM5020State
from logic.device_lease_registry import DeviceBusyError, DeviceResource, LeaseState
from logic.pm5020_capture_audit import audit_pm5020_burst_run
from logic.shutdown_coordinator import PendingCloseFlag
from logic.simulated_synchronized_acquisition import SimulatedSyncSettings
from tests import qt_helpers as qth
from ui import shg_synchronized_panel as shg_module


def _prepare_alignment_panel(w, device=None):
    p = w.alignment_tab
    p.set_hardware(device or w.ct400_device, qth.FakeAlignmentPiezo("fake-left"), qth.FakeAlignmentPiezo("fake-right"))
    return p


def _arm_blocking_alignment(p, release, started, events, fail_read: bool = False):
    w = p.alignment_worker
    w.engine.prepare_laser = lambda s: (
        events.append(("laser-enable", s.input_port)),
        started.set(),
        assert_wait(release, "align"),
    )
    w.engine.read_power = lambda _s: (
        events.append(("get-all-powers",)),
        (_ for _ in ()).throw(RuntimeError("err")) if fail_read else -20.0,
    )[1]
    w.engine.shutdown_laser = lambda s: events.append(("laser-disable", s.input_port))
    record_idle = lambda: events.append(("ownership-idle", p.window().ct400_connection_snapshot().operation_state_name))
    w.operation_finished.connect(
        lambda: events.append(("cleanup-complete", any(e[0] == "laser-disable" for e in events))),
        Qt.ConnectionType.DirectConnection,
    )
    p.operation_finished.connect(record_idle, Qt.ConnectionType.DirectConnection)
    return record_idle


def assert_wait(ev: threading.Event, label: str) -> None:
    if not ev.wait(5):
        raise TimeoutError(f"test did not release {label}")


@contextmanager
def _armed_shared_alignment(qtbot, w, events, *, fail_read: bool = False):
    _reset_lifecycle_window(w).set()
    align = _prepare_alignment_panel(w)
    wt, rel, started = align.worker_thread, threading.Event(), threading.Event()
    idle_slot = _arm_blocking_alignment(align, rel, started, events, fail_read=fail_read)
    try:
        yield align, rel, started
    finally:
        rel.set()
        with suppress(RuntimeError, TypeError):
            align.operation_finished.disconnect(idle_slot)
        qtbot.waitUntil(lambda: w.ct400_connection_snapshot().operation_state_name == "IDLE", timeout=3000)
        align.clear_hardware()
        qtbot.waitUntil(lambda: qth.qt_thread_stopped(wt), timeout=3000)
        _reset_lifecycle_window(w).set()


def _fake_blocking_connection_ct400(events, release, op_started, active, failure):
    dev, laser_count = CT400.__new__(CT400), 0
    dev.handle = 73

    def block(name, kw):
        nonlocal laser_count
        laser_count += name == "laser"
        n = laser_count
        events.append((f"{name}_started", n, kw))
        active.set(), op_started.set()
        try:
            assert_wait(release, "fake CT400 operation")
            if (failure == "connect" and name == "connect") or (failure == "disconnect" and name == "laser" and n == 1):
                raise RuntimeError(f"fake {name} operation failed")
            events.append((f"{name}_completed", n, kw))
        finally:
            active.clear()

    dev.set_laser = lambda *a, **kw: block("connect", kw)
    dev.cmd_laser = lambda *a, **kw: block("laser", kw)
    dev.dll = SimpleNamespace(CT400_Close=lambda h: events.append(("close", h, active.is_set())) or 0)
    return dev


def _laser_call(call):
    args, kw = call
    return kw.get("laser_input", args[0] if args else None), kw.get("enable", args[1] if len(args) > 1 else None)


def _configure_scan_panel(w) -> None:
    for attr, val in (("initial_wl", "1550.0"), ("final_wl", "1550.004"), ("resolution", "1")):
        getattr(w.control_panel, attr).setText(val)


def _reset_lifecycle_window(w) -> threading.Event:
    qth.reset_mainwindow_for_reuse(w)
    for cb in w.histogram_control.detector_cbs:
        cb.setChecked(False)
    pm = w.initialized_pm5020_panel()
    if pm is not None:
        pm.configuration_timer.setInterval(0)
        pm.backend_mode = "simulation"
        pm.worker.set_backend_factories(simulator_factory=DummyPM5020)
    shg = w.initialized_panel("shg")
    if shg is not None:
        shg._timer.stop()
        shg._token = None
        shg._request = None
        shg._update_recovery_controls()
    gate = threading.Event()
    w.ct400_controller.init_coordinator.on_ct400_initialized(qth.GatedDummyCT400(gate))
    _configure_scan_panel(w)
    for p in (w.histogram_control, w.control_panel):
        p.set_ct400_operation_state("IDLE")
    w.statusBar().clearMessage()
    return gate


@pytest.fixture(autouse=True)
def _silence_message_boxes(monkeypatch):
    qth.stub_message_boxes(monkeypatch)


@pytest.fixture(scope="module")
def shared_lifecycle_window(qapp, tmp_path_factory):
    def _build():
        cfg = qth.make_in_memory_config(app_name="CT400 SHG lifecycle test")
        s = qth.make_settings(tmp_path_factory.mktemp("mod-ct400-shg") / "prefs.ini")
        w = qth.build_test_mainwindow(qapp, config=cfg, settings=s, register_qtbot=False)
        _reset_lifecycle_window(w).set()
        return w

    with qth.module_widget_scope(qapp, _build) as w:
        yield w


@pytest.fixture
def lifecycle_window(shared_lifecycle_window):
    gate = _reset_lifecycle_window(shared_lifecycle_window)
    try:
        yield shared_lifecycle_window, gate
    finally:
        gate.set()
        _reset_lifecycle_window(shared_lifecycle_window).set()


@pytest.fixture
def shg_lifecycle_window(qtbot, lifecycle_window):
    w, gate = lifecycle_window
    w.pm5020_panel.configuration_timer.setInterval(0)
    try:
        yield w, gate, w.shg_tab
    finally:
        gate.set()
        qtbot.waitUntil(lambda: not w.shg_tab.active and not w.pm5020_panel.session.sync_active, timeout=3000)


def _fresh_window(qtbot, monkeypatch, tmp_path, **opts):
    cfg = qth.make_in_memory_config(app_name="CT400 SHG lifecycle test")
    kw = {}
    if opts.get("show", False):
        kw["show"] = True
    if not opts.get("stub_monitor_thread", True):
        kw["stub_monitor_thread"] = False
    w = qth.build_test_mainwindow(qtbot, monkeypatch, config=cfg, settings_path=tmp_path / "ui.ini", **kw)
    gate = threading.Event()
    if opts.get("inject_dummy", True):
        w.ct400_controller.init_coordinator.on_ct400_initialized(qth.GatedDummyCT400(gate))
    if opts.get("configure_scan", False):
        _configure_scan_panel(w)
    if opts.get("init_pm5020", False):
        w.pm5020_panel.configuration_timer.setInterval(0)
    return w, gate


def _assert_alignment_blocked(alignment, spy) -> None:
    assert all(not b.isEnabled() for b in (alignment.align_button, alignment.spiral_align_button, alignment.map_button))
    alignment.toggle_alignment(True)
    alignment.toggle_spiral_alignment()
    alignment.toggle_mapping(True)
    assert spy.count() == 0


def _start_scan(qtbot, w) -> None:
    c, d = w.control_panel, w.ct400_device
    qtbot.mouseClick(c.scan_btn, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: c.scanning and c.scan_thread and c.scan_thread.isRunning() and d.is_scanning, timeout=2500)
    assert c.scan_btn.property("scanning") is True


def test_atomic_sync_reservation_blocks_ordinary_ct400_starts_before_driver_access(monkeypatch, lifecycle_window):
    w, _g = lifecycle_window
    p, cmds = w.synchronized_owner_leases, []
    req = p.reserve(ct400_generation=0, pm5020_generation=0)
    monkeypatch.setattr(w.ct400_device, "set_scan", lambda *a: cmds.append("scan"))
    monkeypatch.setattr(w.ct400_device, "cmd_laser", lambda *a, **kw: cmds.append("laser"))
    try:
        assert w.device_lease_registry.snapshot()[0].owner == "synchronized-acquisition"
        w.control_panel.start_scan()
        w.histogram_control.start_monitoring()
        assert not w.control_panel.scanning and not w.histogram_control.monitoring and not cmds
    finally:
        for fn in (p.acknowledge_ct400_complete, p.acknowledge_pm_complete):
            fn(req, generation=0)
        p.release_after_cleanup(req)


def test_scan_owns_ct400_and_blocks_monitor_alignment_import_and_detector_writes(qtbot, monkeypatch, lifecycle_window):
    w, gate = lifecycle_window
    s, m, a = w.control_panel, w.histogram_control, _prepare_alignment_panel(w)
    align_starts, det_writes = QSignalSpy(a.operation_started), []
    monkeypatch.setattr(w.ct400_device, "set_detector_array", lambda *args: det_writes.append(args))
    try:
        w.ct400_connect_action.setEnabled(True)
        _start_scan(qtbot, w)
        assert w.ct400_connection_snapshot().operation_state_name == "SCANNING"
        assert w.device_lease_registry.snapshot()[0].owner == "ct400-scanning"
        with pytest.raises(DeviceBusyError):
            w.synchronized_owner_leases.reserve(ct400_generation=1, pm5020_generation=1)
        fmenu = next(act.menu() for act in w.menuBar().actions() if act.text() == "&File")
        open_act = next(act for act in fmenu.actions() if act.objectName() == "openScanAction")
        assert not open_act.isEnabled() and not w.plot_widget.load_btn.isEnabled()
        from PySide6.QtWidgets import QFileDialog

        dc = []
        monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *_a, **_kw: dc.append(1) or ("", ""))
        w.scan_io_controller.open_scan_file()
        assert dc == [] and not m.monitor_btn.isEnabled() and not w.ct400_connect_action.isEnabled()
        assert s.scan_btn.isEnabled() and s.scan_btn.text() == "Stop Scan"
        _assert_alignment_blocked(a, align_starts)
        m.detector_cbs[0].setChecked(not m.detector_cbs[0].isChecked())
        assert det_writes == [(Enable.DISABLE, Enable.DISABLE, Enable.DISABLE, Enable.DISABLE)]
        scan_thread = s.scan_thread
        gate.set()
        qtbot.waitUntil(
            lambda: not s.scanning and w.ct400_connection_snapshot().operation_state_name == "IDLE",
            timeout=2500,
        )
        assert w.device_lease_registry.snapshot()[0].owner is None
        qtbot.waitUntil(lambda: qth.qt_thread_stopped(scan_thread), timeout=1500)
        assert open_act.isEnabled() and w.plot_widget.load_btn.isEnabled() and m.monitor_btn.isEnabled()
    finally:
        gate.set()
        qtbot.waitUntil(lambda: qth.qt_thread_stopped(s.scan_thread), timeout=2000)


def test_monitor_owns_ct400_blocks_alignment_and_disables_selected_input_on_stop_or_close(qtbot, monkeypatch, tmp_path):
    w, _g = _fresh_window(qtbot, monkeypatch, tmp_path, stub_monitor_thread=False, show=True, configure_scan=True)
    m, s, a = w.histogram_control, w.control_panel, _prepare_alignment_panel(w)
    align_spy, dev = QSignalSpy(a.operation_started), w.ct400_device
    m.on_instrument_connected(True)
    m.input_port.setCurrentIndex(m.input_port.findData(LaserInput.LI_4))
    dis_states, orig_cmd = [], dev.cmd_laser
    dev.cmd_laser = lambda *args, **kw: (
        dis_states.append(w.ct400_connection_snapshot().operation_state_name)
        if _laser_call((args, kw))[1] is Enable.DISABLE
        else None,
        orig_cmd(*args, **kw),
    )[1]
    try:
        w.ct400_connect_action.setEnabled(True)
        m.start_monitoring()
        assert w.ct400_connection_snapshot().operation_state_name == "MONITORING"
        assert _laser_call(dev.cmd_laser_calls[-1]) == (LaserInput.LI_4, Enable.ENABLE)
        assert not s.scan_btn.isEnabled() and not w.ct400_connect_action.isEnabled()
        assert m.monitor_btn.isEnabled() and "Stop" in m.monitor_btn.text()
        _assert_alignment_blocked(a, align_spy)
        m.stop_monitoring()
        qtbot.waitUntil(lambda: w.ct400_connection_snapshot().operation_state_name == "IDLE", timeout=1500)
        assert dis_states == ["MONITORING"] and s.scan_btn.isEnabled()
        assert _laser_call(dev.cmd_laser_calls[-1]) == (LaserInput.LI_4, Enable.DISABLE)
        orig_det = dev.set_detector_array
        dev.set_detector_array = lambda *_a: (_ for _ in ()).throw(RuntimeError("fake setup failure"))
        m.start_monitoring()
        assert (
            w.ct400_connection_snapshot().operation_state_name == "IDLE" and not m.monitoring and s.scan_btn.isEnabled()
        )
        dev.set_detector_array = orig_det
        m.start_monitoring()
        assert w.ct400_connection_snapshot().operation_state_name == "MONITORING"
        w.close()
        assert w.isVisible()
        qtbot.waitUntil(lambda: not w.isVisible() and w.is_shutdown_complete(), timeout=2500)
        assert _laser_call(dev.cmd_laser_calls[-1]) == (LaserInput.LI_4, Enable.DISABLE)
    finally:
        if w.isVisible():
            m.cleanup_worker_thread()
            w.close()


def _assert_cleanup_order(events, a: str, b: str, c: str = "ownership-idle") -> None:
    names = [e[0] for e in events]
    assert names.index(a) < names.index(b) < names.index(c)
    assert [e for e in events if e[0] == "cleanup-complete"] == [("cleanup-complete", True)]


@pytest.mark.parametrize("mode", ["fine", "spiral", "mapping"])
def test_alignment_modes_own_ct400_until_post_cleanup(qtbot, monkeypatch, shared_lifecycle_window, mode):
    w, events, det_writes = shared_lifecycle_window, [], []
    with _armed_shared_alignment(qtbot, w, events) as (a, release, started):
        op_spy, req_spy = QSignalSpy(a.operation_started), QSignalSpy(a.start_alignment_requested)
        mon = w.histogram_control
        monkeypatch.setattr(mon.ct400, "set_detector_array", lambda *args: det_writes.append(args))
        w.ct400_connect_action.setEnabled(True)
        btn = {"fine": a.align_button, "spiral": a.spiral_align_button, "mapping": a.map_button}[mode]
        qtbot.mouseClick(btn, Qt.MouseButton.LeftButton)
        qtbot.waitUntil(started.is_set, timeout=1500)
        assert op_spy.count() == 1
        if mode == "fine":
            assert req_spy.count() == 1 and a.active_mode == "fine alignment" and a.align_button.isChecked()
        assert [e for e in events if e[0] == "laser-enable"] == [("laser-enable", a.input_port_combo.currentData())]
        assert w.ct400_connection_snapshot().operation_state_name == "ALIGNMENT" and a.stop_operation_button.isEnabled()
        assert not w.control_panel.scan_btn.isEnabled() and not mon.monitor_btn.isEnabled()
        assert not w.ct400_connect_action.isEnabled()
        assert all(not b.isEnabled() for b in (a.align_button, a.spiral_align_button, a.map_button))
        mon.detector_cbs[0].setChecked(not mon.detector_cbs[0].isChecked())
        assert det_writes == []
        a.request_stop()
        assert w.ct400_connection_snapshot().operation_state_name == "ALIGNMENT" and not any(
            e[0] == "laser-disable" for e in events
        )
        release.set()
        qtbot.waitUntil(
            lambda: (
                w.ct400_connection_snapshot().operation_state_name == "IDLE"
                and any(e[0] == "cleanup-complete" for e in list(events))
            ),
            timeout=3000,
        )
        assert not a.stop_operation_button.isEnabled()
        _assert_cleanup_order(events, "laser-enable", "laser-disable")
        assert [e for e in events if e[0] == "ownership-idle"] == [("ownership-idle", "IDLE")]


def test_alignment_error_disables_selected_input_before_releasing_owner(qtbot, shared_lifecycle_window):
    w, events = shared_lifecycle_window, []
    with _armed_shared_alignment(qtbot, w, events, fail_read=True) as (a, release, started):
        qtbot.mouseClick(a.align_button, Qt.MouseButton.LeftButton)
        qtbot.waitUntil(started.is_set, timeout=1500)
        release.set()
        qtbot.waitUntil(
            lambda: (
                w.ct400_connection_snapshot().operation_state_name == "IDLE"
                and any(e[0] == "cleanup-complete" for e in list(events))
            ),
            timeout=3000,
        )
        assert "get-all-powers" in [e[0] for e in events]
        _assert_cleanup_order(events, "get-all-powers", "laser-disable")


def test_close_during_alignment_waits_for_cleanup_before_ct400_close(qtbot, monkeypatch, tmp_path):
    w, _g = _fresh_window(qtbot, monkeypatch, tmp_path, show=True, inject_dummy=False)
    events, release, started = [], threading.Event(), threading.Event()
    w.ct400_device = dev = qth.fake_physical_ct400(events)
    a = _prepare_alignment_panel(w, dev)
    w.ct400_controller.handle_connection_success("Connected", LaserInput.LI_3)
    _arm_blocking_alignment(a, release, started, events)
    a.input_port_combo.setCurrentIndex(a.input_port_combo.findData(3))
    terms, ot = [], QThread.terminate
    monkeypatch.setattr(QThread, "terminate", lambda t: (terms.append(1) if t is a.worker_thread else None, ot(t))[1])
    try:
        qtbot.mouseClick(a.align_button, Qt.MouseButton.LeftButton)
        qtbot.waitUntil(started.is_set, timeout=1500)
        wt = a.worker_thread
        assert wt is not None
        spy = QSignalSpy(wt.finished)
        w.close()
        assert w.isVisible() and w.shutdown_coordinator.is_pending(PendingCloseFlag.CT400_OPERATION)
        assert w.ct400_connection_snapshot().operation_state_name == "ALIGNMENT" and not any(
            e[0] == "close" for e in events
        )
        a.request_stop()
        release.set()
        qtbot.waitUntil(lambda: not w.isVisible() and w.is_shutdown_complete(), timeout=3500)
        _assert_cleanup_order(events, "laser-disable", "ownership-idle", "close")
        assert ("laser-disable", 3) in events and events[-1] == ("close", 73) and terms == []
        qtbot.waitUntil(lambda: spy.count() == 1, timeout=1500)
        assert a.worker_thread is None and a.alignment_worker is None
    finally:
        release.set()
        if w.isVisible():
            w.close()


@pytest.mark.parametrize("connected", [True, False, None], ids=["connected", "disconnected", "absent"])
def test_shutdown_releases_initialized_ct400_and_only_disables_when_connected(qtbot, monkeypatch, tmp_path, connected):
    w, _g = _fresh_window(qtbot, monkeypatch, tmp_path, inject_dummy=False)
    if connected is None:
        w.ct400_device = None
        w.close()
        qtbot.waitUntil(w.is_shutdown_complete)
        return
    events = []
    dev = qth.fake_physical_ct400(events)
    w.ct400_device, w.is_ct400_connected_state = dev, connected
    d = w.config.scan_defaults
    d.input_port, d.safe_parking_wavelength, d.laser_power = 3, 1532.5, 0.75
    if connected:
        w.ct400_controller.handle_disconnection_success("CT400 Disconnected")
        assert not w.ct400_connection_snapshot().connection_configured
        w.ct400_controller.handle_connection_success("CT400 Connected")
        assert w.ct400_connection_snapshot().connection_configured
    else:
        w.ct400_controller.set_fsm_field("connection_configured", True)
        dev.cmd_laser(laser_input=LaserInput.LI_3, enable=Enable.DISABLE, wavelength=1532.5, power=0.75)
        w.ct400_controller.handle_disconnection_success("CT400 Disconnected")
    w.close()
    qtbot.waitUntil(w.is_shutdown_complete)
    exp = ("cmd_laser", {"laser_input": LaserInput.LI_3, "enable": Enable.DISABLE, "wavelength": 1532.5, "power": 0.75})
    assert events == [exp, ("close", 73)] and dev.handle is None


def test_failed_disconnect_is_not_treated_as_confirmed_and_shutdown_retries_disable(qtbot, monkeypatch, tmp_path):
    events = []
    w, _g = _fresh_window(qtbot, monkeypatch, tmp_path, inject_dummy=False)
    boxes = qth.stub_message_boxes(monkeypatch)
    dev = qth.fake_physical_ct400(events)
    dev.cmd_laser = lambda **kw: (events.append(("disable_failed", kw)), (_ for _ in ()).throw(RuntimeError("fail")))
    w.ct400_device = dev
    w.ct400_controller.set_fsm_field("connection_configured", True)
    w.is_ct400_connected_state = False
    w.ct400_controller.set_fsm_field("cleanup_laser_input", LaserInput(w.config.scan_defaults.input_port))
    w.ct400_controller.handle_disconnection_failure("GUI Disconnect failed")
    assert w.ct400_connection_snapshot().connection_configured
    w.close()
    qtbot.waitUntil(w.is_shutdown_complete)
    assert events[0][0] == "disable_failed" and events[1] == ("close", 73) and dev.handle is None
    assert len(boxes.warnings) == 1 and boxes.warnings[0][1] == "Laser Disable Not Confirmed"
    assert "CT400 native resource close is a separate operation" in boxes.warnings[0][2]


def _start_blocking_conn(qtbot, w, rel, failure, connect):
    ev, st, act = [], threading.Event(), threading.Event()
    dev = _fake_blocking_connection_ct400(ev, rel, st, act, failure)
    w.ct400_device = dev
    w.control_panel.set_instrument(dev)
    w.histogram_control.set_instrument(dev)
    (w.ct400_controller.handle_disconnection_success if connect else w.ct400_controller.handle_connection_success)(
        "CT400"
    )
    w.ct400_controller.handle_connect_action_triggered(connect)
    qtbot.waitUntil(st.is_set, timeout=1500)
    return ev, dev, act


@pytest.mark.parametrize(
    ("connect", "failure", "configured", "controls_enabled"),
    [
        (True, None, True, True),
        (True, "connect", False, False),
        (False, None, False, False),
        (False, "disconnect", True, False),
    ],
    ids=["connect-success", "connect-failure", "disconnect-success", "disconnect-failure"],
)
def test_ct400_connection_operation_restores_controls_and_defers_close(
    qtbot, monkeypatch, tmp_path, connect, failure, configured, controls_enabled
):
    w, _g = _fresh_window(qtbot, monkeypatch, tmp_path, inject_dummy=False)
    assert w.cameras == [] and w.camera_panels == {}
    rel1, rel2, cp, hc = threading.Event(), threading.Event(), w.control_panel, w.histogram_control
    d = w.config.scan_defaults
    d.input_port = w.config.histogram_defaults.input_port = 3
    d.safe_parking_wavelength, d.laser_power = 1532.5, 0.75
    cp.load_defaults_from_config(w.config)
    hc.load_defaults_from_config(w.config)
    align = _prepare_alignment_panel(w, qth.fake_physical_ct400())
    align_starts = QSignalSpy(align.operation_started)
    try:
        _ev1, _dev1, act1 = _start_blocking_conn(qtbot, w, rel1, failure, connect)
        assert w.ct400_connection_snapshot().operation_state_name == ("CONNECTING" if connect else "DISCONNECTING")
        assert not cp.scan_btn.isEnabled() and not hc.monitor_btn.isEnabled() and not align.align_button.isEnabled()
        align.toggle_spiral_alignment()
        assert align_starts.count() == 0 and act1.is_set()
        rel1.set()
        qtbot.waitUntil(lambda: w.ct400_connection_snapshot().operation_state_name == "IDLE", timeout=2500)
        assert w.ct400_connection_snapshot().connection_configured is configured and w.ct400_connect_action.isEnabled()
        assert cp.scan_btn.isEnabled() is controls_enabled and hc.monitor_btn.isEnabled() is controls_enabled
        ev2, dev2, _act2 = _start_blocking_conn(qtbot, w, rel2, failure, connect)
        assert w.close() is False
        assert (
            not w.is_shutdown_complete()
            and w.shutdown_coordinator.is_pending(PendingCloseFlag.CT400_OPERATION)
            and dev2.handle == 73
        )
        assert "Waiting for CT400 connection operation" in w.statusBar().currentMessage()
        assert not any(e[0] == "close" for e in ev2) and sum(e[0] == "laser_started" for e in ev2) == (
            0 if connect else 1
        )
        rel2.set()
        qtbot.waitUntil(w.is_shutdown_complete, timeout=4000)
        assert w.ct400_connection_snapshot().operation_state_name == "IDLE" and not w.shutdown_coordinator.is_pending(
            PendingCloseFlag.CT400_OPERATION
        )
        assert ev2[-1] == ("close", 73, False) and sum(e[0] == "close" for e in ev2) == 1
        ls = [e for e in ev2 if e[0] == "laser_started"]
        exp_count = 0 if (connect and failure == "connect") else (2 if failure == "disconnect" else 1)
        exp_kw = {"laser_input": LaserInput.LI_3, "enable": Enable.DISABLE, "wavelength": 1532.5, "power": 0.75}
        assert (
            w.ct400_connection_snapshot().connection_configured is configured
            and len(ls) == exp_count
            and all(e[2] == exp_kw for e in ls)
        )
    finally:
        rel1.set()
        rel2.set()
        if not w.is_shutdown_complete():
            w.close()


def test_shg_simulated_queued_owner_handoff_archives_and_releases(qtbot, tmp_path, shg_lifecycle_window):
    w, gate, shg = shg_lifecycle_window
    p, spy = w.pm5020_panel, QSignalSpy(shg.finished)
    p.request_connect()
    qtbot.waitUntil(
        lambda: p.session.backend_state is PM5020State.IDLE and p.session.configuration_applied, timeout=3500
    )
    p.start_button.click()
    qtbot.waitUntil(lambda: p.session.monitor_session, timeout=2000)
    p.pause_requested.emit()
    qtbot.waitUntil(lambda: p.session.paused, timeout=2000)
    shg.start_capture(destination_root=tmp_path / "shg")
    qtbot.waitUntil(lambda: shg.sync_state_snapshot().ct_worker_active, timeout=4000)
    assert shg.active and p.session.sync_active
    assert all(e.owner == "synchronized-acquisition" for e in w.device_lease_registry.snapshot()[:2])
    assert (
        not w.control_panel.scan_btn.isEnabled()
        and not w.piezo_alignment_controller.is_alignment_operation_authorized()
    )
    with pytest.raises(DeviceBusyError):
        w.device_lease_registry.acquire("calibration", (DeviceResource.CT400,))
    ext = w.ct400_device.external_synchronization_calls
    qtbot.waitUntil(lambda: bool(ext) and ext[-1] is Enable.ENABLE, timeout=2000)
    gate.set()
    qtbot.waitUntil(lambda: spy.count() == 1, timeout=6000)
    assert spy.at(0)[0] is True and not shg.active and not p.session.sync_active
    assert all(e.owner is None for e in w.device_lease_registry.snapshot())
    target = next((tmp_path / "shg").iterdir())
    meta = json.loads((target / "acquisition_metadata.json").read_text(encoding="utf-8"))
    assert meta["timing_qualified"] is False and meta["index_base"] == 0 and meta["ct400_scan_result_code"] == 0
    assert set(meta["files"]) == {"pm5020_raw_burst", "ct400_sync", "ct400_processed"}
    assert meta["pm5020_channel_calibration"]["ch2"]["expected_signal_wavelength_relation"] == "lambda_fundamental / 2"
    assert meta["pm5020_channel_calibration"]["ch2"]["calibration_wavelength_nm"] == 775.0
    assert meta["trigger_sync_provenance"]["median_tick_step"] == 1000.0
    assert _laser_call(w.ct400_device.cmd_laser_calls[0])[1] is Enable.DISABLE
    assert _laser_call(w.ct400_device.cmd_laser_calls[-1])[1] is Enable.DISABLE
    audit = audit_pm5020_burst_run(target)
    # Default 1545..1555 nm @ 50 pm -> 201 sweep pulses; 14 pre + 201 sweep + 3 post = 218 PM samples.
    assert audit.pm5020_samples == 218 and audit.ct400_pulses == 201 and ext[-1] is Enable.DISABLE


def test_shg_rejects_physical_profile_and_stale_pm_callbacks(qtbot, tmp_path, shg_lifecycle_window):
    w, gate, shg = shg_lifecycle_window
    spy = QSignalSpy(shg.finished)
    w.pm5020_panel.backend_mode = "physical"
    shg.start_capture(destination_root=tmp_path / "forbidden")
    assert not shg.active and all(i.owner is None for i in w.device_lease_registry.snapshot())
    w.pm5020_panel.backend_mode = "simulation"
    shg.start_capture(destination_root=tmp_path / "valid")
    qtbot.waitUntil(lambda: shg.active, timeout=1000)
    w.pm5020_panel.worker.synchronized_armed.emit(999, 999, True, "")
    assert not shg.sync_state_snapshot().ct_worker_active
    qtbot.waitUntil(lambda: shg.sync_state_snapshot().ct_worker_active, timeout=4000)
    gate.set()
    qtbot.waitUntil(lambda: spy.count() == 1, timeout=6000)
    assert spy.at(0)[0] is True


@pytest.mark.parametrize("fail_op", ["start_burst", "retrieve_burst"])
def test_shg_pm_failure_aborts_cleanly_without_archive(qtbot, tmp_path, shg_lifecycle_window, fail_op):
    w, gate, shg = shg_lifecycle_window
    dest = tmp_path / f"failed-{fail_op}"
    w.pm5020_panel.worker.set_backend_factories(simulator_factory=lambda: DummyPM5020(fail_operations={fail_op}))
    spy = QSignalSpy(shg.finished)
    try:
        shg.start_capture(destination_root=dest)
        if fail_op == "retrieve_burst":
            qtbot.waitUntil(lambda: w.ct400_device.is_scanning, timeout=4000)
            gate.set()
        qtbot.waitUntil(lambda: spy.count() == 1, timeout=7000)
        assert spy.at(0)[0] is False and not shg.active and not shg.sync_state_snapshot().ct_worker_active
        assert all(i.owner is None for i in w.device_lease_registry.snapshot()) and not dest.exists()
    finally:
        w.pm5020_panel.worker.set_backend_factories(simulator_factory=DummyPM5020)


def test_shg_timeout_quarantines_both_resources_without_untrusted_release(qtbot, tmp_path, shg_lifecycle_window):
    w, gate, shg = shg_lifecycle_window
    finished, d = QSignalSpy(shg.finished), tmp_path / "timed-out"
    snaps = w.device_lease_registry.snapshot
    try:
        shg.start_capture(destination_root=d)
        qtbot.waitUntil(lambda: w.ct400_device.is_scanning, timeout=4000)
        shg._on_timeout()
        assert all(e.state is LeaseState.UNCERTAIN for e in snaps())
        gate.set()
        qtbot.waitUntil(lambda: finished.count() == 1, timeout=6000)
        assert finished.at(0)[0] is False and all(e.state is LeaseState.UNCERTAIN for e in snaps())
        with pytest.raises(DeviceBusyError):
            w.device_lease_registry.acquire("ordinary", (DeviceResource.CT400,))
        assert not d.exists()
    finally:
        gate.set()
        if shg.quarantined:
            shg.confirm_operator_recovery(operator_confirmed=True)
            qtbot.waitUntil(lambda: w.pm5020_panel.worker.sync_handoff.token is None, timeout=3000)


class _PendingCallback(QObject):
    def __init__(self, events, parent=None):
        super().__init__(parent)
        self.events = events

    @Slot()
    def late_callback(self):
        self.events.append(("late-callback", threading.get_ident()))


def _install_observed_sync_worker(monkeypatch, events):
    orig = shg_module.SimulatedCT400SyncWorker
    orig_retire = shg_module.retire_worker_on_thread_finish
    runs: list[tuple[QThread, object]] = []

    def observed(*args):
        wk = orig(*args)
        wk.child_timer = QTimer(wk)
        wk.child_timer.start(60000)
        wk.pending_probe = _PendingCallback(events, wk)
        cb = lambda: QMetaObject.invokeMethod(wk.pending_probe, "late_callback", Qt.ConnectionType.QueuedConnection)
        wk.completed.connect(cb, Qt.ConnectionType.DirectConnection)
        wk.destroyed.connect(lambda: events.append(("worker-destroyed", threading.get_ident())))
        wk.child_timer.destroyed.connect(lambda: events.append(("child-destroyed", threading.get_ident())))
        return wk

    def observe_retire(thread, worker):
        runs.append((thread, worker))
        return orig_retire(thread, worker)

    monkeypatch.setattr(shg_module, "SimulatedCT400SyncWorker", observed)
    monkeypatch.setattr(shg_module, "retire_worker_on_thread_finish", observe_retire)
    return runs


@pytest.mark.parametrize("outcome", ["success", "cancel", "shutdown", "scan-error"])
def test_shg_worker_returns_tree_discards_callbacks_and_destroys_on_gui(
    qapp, qtbot, monkeypatch, tmp_path, shared_lifecycle_window, outcome
):
    gui_ident, events, eq = threading.get_ident(), [], qapp.thread
    runs = _install_observed_sync_worker(monkeypatch, events)
    is_sd = outcome == "shutdown"
    w, gate = (
        _fresh_window(qtbot, monkeypatch, tmp_path, init_pm5020=True)
        if is_sd
        else (shared_lifecycle_window, _reset_lifecycle_window(shared_lifecycle_window))
    )
    w.pm5020_panel.configuration_timer.setInterval(0)
    shg, finished, dest = w.shg_tab, QSignalSpy(w.shg_tab.finished), tmp_path / f"retirement-{outcome}"
    leases = w.device_lease_registry.snapshot
    if outcome == "scan-error":
        monkeypatch.setattr(w.ct400_device, "get_data_points", lambda *_a: (_ for _ in ()).throw(RuntimeError("fail")))
    try:
        shg.start_capture(destination_root=dest)
        qtbot.waitUntil(lambda: w.ct400_device.is_scanning, timeout=4000)
        nt, wk = runs[-1]
        child = wk.child_timer
        on_ret = lambda: events.append(("returned", wk.thread() == eq(), child.thread() == eq(), child.isActive()))
        nt.finished.connect(on_ret, Qt.ConnectionType.DirectConnection)
        nt.destroyed.connect(lambda: events.append(("thread-destroyed", threading.get_ident())))
        assert wk.thread() == nt and all(i.owner == "synchronized-acquisition" for i in leases())
        if outcome == "cancel":
            shg.cancel()
            shg.cancel()
        elif is_sd:
            assert (
                not w.close()
                and not w.close()
                and w.is_shutdown_requested()
                and shg.active
                and not w.is_shutdown_complete()
            )
        gate.set()
        qtbot.waitUntil(lambda: finished.count() == 1, timeout=7000)
        qtbot.waitUntil(lambda: not shiboken6.isValid(wk) and not shiboken6.isValid(nt), timeout=3000)
        assert ("returned", True, True, False) in events and not any(e[0] == "late-callback" for e in events)
        assert not shiboken6.isValid(child)
        assert all((k, gui_ident) in events for k in ("worker-destroyed", "child-destroyed", "thread-destroyed"))
        assert finished.at(0)[0] is (outcome == "success") and all(i.owner is None for i in leases())
        assert w.ct400_device.external_synchronization_calls[-1] is Enable.DISABLE
        if outcome in ("cancel", "shutdown"):
            assert not list(dest.glob("sim_m4e2b_*"))
        if is_sd:
            qtbot.waitUntil(w.is_shutdown_complete, timeout=7000)
            assert not dest.exists() and w.close()
    finally:
        gate.set()
        if is_sd:
            w.close()
        else:
            qtbot.waitUntil(lambda: not shg.active and not w.pm5020_panel.session.sync_active, timeout=3000)
            _reset_lifecycle_window(w).set()


def test_shg_dispatch_setup_failure_keeps_unstarted_worker_gui_owned(
    qapp, qtbot, monkeypatch, tmp_path, shg_lifecycle_window
):
    w, _gate, shg = shg_lifecycle_window
    finished, obs, leases = QSignalSpy(shg.finished), [], w.device_lease_registry.snapshot

    def fail_retire(t, wk):
        obs.append((wk, t, wk.thread() == qapp.thread(), wk.parent() is t))
        raise RuntimeError("fail")

    monkeypatch.setattr(shg_module, "retire_worker_on_thread_finish", fail_retire)
    shg.start_capture(destination_root=tmp_path / "not-started")
    qtbot.waitUntil(lambda: finished.count() == 1, timeout=7000)
    wk, nt, gui_owned, parented = obs[0]
    assert finished.at(0)[0] is False and gui_owned and parented
    qtbot.waitUntil(lambda: not shiboken6.isValid(wk) and not shiboken6.isValid(nt), timeout=3000)
    snap = shg.sync_state_snapshot()
    assert not snap.ct_worker_active and not snap.ct_thread_active
    assert all(i.owner is None for i in leases()) and not w.ct400_device.external_synchronization_calls


def test_shg_panel_dynamic_coupling_and_laser_disable_cleanup_quarantine(
    qtbot, monkeypatch, tmp_path, shg_lifecycle_window
):
    w, gate, shg = shg_lifecycle_window
    spy = QSignalSpy(shg.finished)
    configured_channels: list[tuple[int, float | None]] = []

    class _TrackingPM(DummyPM5020):
        def configure_channel(self, channel, config):
            super().configure_channel(channel, config)
            configured_channels.append((channel.value, config.wavelength_nm))

    w.pm5020_panel.worker.set_backend_factories(simulator_factory=_TrackingPM)
    custom = SimulatedSyncSettings(
        start_nm=1548.0,
        stop_nm=1550.0,
        speed_nm_s=45,
        resolution_pm=20,
        detectors=(Detector.DE_1, Detector.DE_2),
    )
    orig_cmd = w.ct400_device.cmd_laser
    try:
        shg.start_capture(settings=custom, destination_root=tmp_path / "dynamic")
        qtbot.waitUntil(lambda: w.ct400_device.is_scanning, timeout=4000)
        gate.set()
        qtbot.waitUntil(lambda: spy.count() == 1, timeout=6000)
        assert spy.at(0)[0] is True
        assert w.ct400_device.scan_speed_nm_s == 45
        # PM5020 owner thread actually applied CH1/CH2 calibration configs before arming (Defect #5).
        assert (1, 1550.0) in configured_channels and (2, 775.0) in configured_channels
        target = next((tmp_path / "dynamic").iterdir())
        audit = audit_pm5020_burst_run(target)
        assert audit.ct400_pulses == 101 and audit.pm5020_samples == 118

        # Invalid default settings must be refused BEFORE PM5020 handoff without wedging (Defect #1).
        orig_parking = w.config.scan_defaults.safe_parking_wavelength
        w.config.scan_defaults.safe_parking_wavelength = -5.0
        try:
            shg.start_capture(destination_root=tmp_path / "invalid-defaults")
            assert not shg.active and not w.pm5020_panel.session.sync_active
            assert "invalid synchronized settings" in shg.status_label.text().lower()
            assert all(e.owner is None for e in w.device_lease_registry.snapshot())
        finally:
            w.config.scan_defaults.safe_parking_wavelength = orig_parking

        # Inject final laser-disable failure -> dual quarantine + operator recovery button releases both leases.
        gate.clear()
        disable_calls = 0

        def fail_final_disable(*args, **kwargs):
            nonlocal disable_calls
            if kwargs.get("enable") is Enable.DISABLE or (len(args) > 1 and args[1] is Enable.DISABLE):
                disable_calls += 1
                if disable_calls >= 2:
                    raise RuntimeError("simulated CT400 final laser disable loss")
            return orig_cmd(*args, **kwargs)

        monkeypatch.setattr(w.ct400_device, "cmd_laser", fail_final_disable)
        shg.start_capture(destination_root=tmp_path / "quarantine-laser")
        qtbot.waitUntil(lambda: w.ct400_device.is_scanning, timeout=4000)
        gate.set()
        qtbot.waitUntil(lambda: spy.count() == 2, timeout=6000)
        assert spy.at(1)[0] is False
        assert shg.quarantined and shg.recover_button.isEnabled()
        assert all(e.state is LeaseState.UNCERTAIN for e in w.device_lease_registry.snapshot())
        assert not (tmp_path / "quarantine-laser").exists()

        # Operator confirms recovery -> dual quarantine clears and subsequent capture succeeds.
        monkeypatch.setattr(w.ct400_device, "cmd_laser", orig_cmd)
        assert shg.confirm_operator_recovery(operator_confirmed=True) is True
        qtbot.waitUntil(lambda: w.pm5020_panel.worker.sync_handoff.token is None, timeout=3000)
        assert not shg.quarantined and all(e.owner is None for e in w.device_lease_registry.snapshot())
        gate.clear()
        shg.start_capture(destination_root=tmp_path / "after-recovery")
        qtbot.waitUntil(lambda: w.ct400_device.is_scanning, timeout=4000)
        gate.set()
        qtbot.waitUntil(lambda: spy.count() == 3, timeout=6000)
        assert spy.at(2)[0] is True
    finally:
        gate.set()
        monkeypatch.setattr(w.ct400_device, "cmd_laser", orig_cmd)
        w.pm5020_panel.worker.set_backend_factories(simulator_factory=DummyPM5020)
        if shg.quarantined:
            shg.confirm_operator_recovery(operator_confirmed=True)
            qtbot.waitUntil(lambda: w.pm5020_panel.worker.sync_handoff.token is None, timeout=3000)


def test_shg_mid_archive_failure_and_stop_scan_error_during_close(qtbot, monkeypatch, tmp_path):
    # (a) Archive failure while MainWindow.close() is deferred still finishes cleanly with zero modal freeze.
    w1, gate1 = _fresh_window(qtbot, monkeypatch, tmp_path / "w1", init_pm5020=True)
    shg1 = w1.shg_tab
    arch_started, arch_release = threading.Event(), threading.Event()

    def failing_archive(*_args, **_kwargs):
        arch_started.set()
        assert_wait(arch_release, "failing archive")
        raise OSError("simulated disk full during background archive")

    monkeypatch.setattr(shg_module, "archive_simulated_synchronized_capture", failing_archive)
    spy1 = QSignalSpy(shg1.finished)
    try:
        shg1.start_capture(destination_root=tmp_path / "fail-bg-archive")
        qtbot.waitUntil(lambda: w1.ct400_device.is_scanning, timeout=4000)
        gate1.set()
        qtbot.waitUntil(arch_started.is_set, timeout=6000)
        assert not w1.close()
        assert "background archive" in w1.statusBar().currentMessage().lower()
        arch_release.set()
        qtbot.waitUntil(lambda: spy1.count() == 1, timeout=6000)
        assert spy1.at(0)[0] is False and "disk full" in spy1.at(0)[1].lower()
        qtbot.waitUntil(w1.is_shutdown_complete, timeout=7000)
        assert w1.close()
    finally:
        gate1.set()
        arch_release.set()
        if not w1.is_shutdown_complete():
            w1.close()
            qtbot.waitUntil(w1.is_shutdown_complete, timeout=5000)

    # (b) stop_scan() raising during MainWindow.closeEvent() must not raise on GUI thread and must quarantine.
    w2, gate2 = _fresh_window(qtbot, monkeypatch, tmp_path / "w2", init_pm5020=True)
    shg2 = w2.shg_tab
    monkeypatch.setattr(
        w2.ct400_device,
        "stop_scan",
        lambda: (_ for _ in ()).throw(RuntimeError("simulated stop_scan failure")),
    )
    spy2 = QSignalSpy(shg2.finished)
    try:
        shg2.start_capture(destination_root=tmp_path / "stop-err")
        qtbot.waitUntil(lambda: w2.ct400_device.is_scanning, timeout=4000)
        assert not w2.close()
        gate2.set()
        qtbot.waitUntil(lambda: spy2.count() == 1, timeout=6000)
        assert spy2.at(0)[0] is False and shg2.quarantined
        assert all(e.state is LeaseState.UNCERTAIN for e in w2.device_lease_registry.snapshot())
        qtbot.waitUntil(w2.is_shutdown_complete, timeout=7000)
        assert w2.close()
    finally:
        gate2.set()
        if not w2.is_shutdown_complete():
            w2.close()
            qtbot.waitUntil(w2.is_shutdown_complete, timeout=5000)


def test_shg_background_archive_off_gui_thread_and_mid_archive_close_deferral(qtbot, monkeypatch, tmp_path):
    w, gate = _fresh_window(qtbot, monkeypatch, tmp_path, init_pm5020=True)
    shg = w.shg_tab
    gui_ident = threading.get_ident()
    archive_started = threading.Event()
    archive_release = threading.Event()
    observed: dict[str, object] = {}
    orig_archive = shg_module.archive_simulated_synchronized_capture

    def gated_archive(capture, destination_root, *, milestone="M4-E1", include_mat=False):
        observed["thread_ident"] = threading.get_ident()
        observed["wl_is_ndarray"] = isinstance(capture.ct400_wavelengths_nm, np.ndarray)
        observed["det_is_ndarray"] = isinstance(capture.ct400_detector_data, np.ndarray)
        archive_started.set()
        assert_wait(archive_release, "shg background archive")
        return orig_archive(capture, destination_root, milestone=milestone, include_mat=include_mat)

    monkeypatch.setattr(shg_module, "archive_simulated_synchronized_capture", gated_archive)
    finished = QSignalSpy(shg.finished)
    dest = tmp_path / "bg-archive-close"
    settings = SimulatedSyncSettings(
        start_nm=1545.0,
        stop_nm=1549.0,
        resolution_pm=1,
        detectors=(Detector.DE_1, Detector.DE_2, Detector.DE_3, Detector.DE_4),
    )
    try:
        shg.start_capture(settings=settings, destination_root=dest)
        qtbot.waitUntil(lambda: w.ct400_device.is_scanning, timeout=4000)
        gate.set()
        qtbot.waitUntil(archive_started.is_set, timeout=6000)
        assert observed["thread_ident"] != gui_ident
        assert observed["wl_is_ndarray"] is True and observed["det_is_ndarray"] is True
        assert shg.archiving and shg.active and shg.sync_state_snapshot().token is None
        # Hardware leases are already released while background archival runs.
        assert all(e.owner is None for e in w.device_lease_registry.snapshot())

        # GUI thread remains responsive while the archive worker is blocked off-thread.
        t0 = time.perf_counter()
        assert not w.close()
        gui_close_ms = (time.perf_counter() - t0) * 1000.0
        assert gui_close_ms < 250.0
        assert w.is_shutdown_requested() and not w.is_shutdown_complete() and shg.archiving

        archive_release.set()
        qtbot.waitUntil(lambda: finished.count() == 1, timeout=8000)
        assert finished.at(0)[0] is True and not shg.archiving and not shg.active
        qtbot.waitUntil(w.is_shutdown_complete, timeout=7000)
        archive_dir = next(dest.iterdir())
        audit = audit_pm5020_burst_run(archive_dir)
        assert audit.ct400_pulses == 4001 and audit.pm5020_samples == 4018
        assert w.close()
    finally:
        gate.set()
        archive_release.set()
        if not w.is_shutdown_complete():
            w.close()
            qtbot.waitUntil(w.is_shutdown_complete, timeout=5000)
