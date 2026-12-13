"""CT400 power monitor worker retirement, blocked native read shutdown, and PowerFetchWorker tests."""

from __future__ import annotations

from threading import Event
from types import SimpleNamespace

import pytest
import shiboken6
from PySide6.QtCore import QMetaObject, Qt
from PySide6.QtGui import QCloseEvent
from PySide6.QtTest import QSignalSpy

from hardware.ct400 import CT400Error
from hardware.ct400_types import Enable, LaserInput, PowerData
from hardware.dummy_ct400 import DummyCT400
from tests.qt_helpers import build_test_mainwindow, make_in_memory_config
from ui.control_panel import HistogramControlPanel, PowerFetchWorker, QMessageBox


def _wait(ev: Event) -> None:
    assert ev.wait(5), "test did not release fake native read"


def _make_panel(qtbot) -> HistogramControlPanel:
    p = HistogramControlPanel(DummyCT400(scan_duration=0), make_in_memory_config())
    qtbot.addWidget(p)
    p.wavelength_input.setText("1550")
    p.laser_power.setText("1")
    return p


def test_missing_ct400_does_not_suppress_later_power_fetch():
    w = PowerFetchWorker(None)
    errors, data_ready = QSignalSpy(w.error_occurred), QSignalSpy(w.data_ready)
    w.fetch_power()
    assert errors.count() == 1 and errors.at(0)[0] == "CT400 device is not available in worker."
    exp, calls = PowerData(pout=1.25, detectors={}), []
    w.ct400 = SimpleNamespace(get_all_powers=lambda: (calls.append(1), exp)[1])
    w.fetch_power()
    assert len(calls) == 1 and data_ready.count() == 1 and data_ready.at(0)[0] == exp


def test_stop_is_visible_during_blocked_read_and_discards_queued_fetch(qtbot, monkeypatch):
    entered, release, calls, delivered, finished = Event(), Event(), [], [], []
    p = _make_panel(qtbot)

    def blocked_read():
        calls.append("read")
        entered.set()
        _wait(release)
        calls.append("returned")
        return PowerData(1.0, {})

    def checked_cmd(_p, en, *_a):
        if en == Enable.DISABLE:
            assert release.is_set()
            calls.append("disable")

    monkeypatch.setattr(p.ct400, "get_all_powers", blocked_read)
    monkeypatch.setattr(p.ct400, "cmd_laser", checked_cmd)
    p.power_data_ready.connect(delivered.append)
    p.operation_finished.connect(lambda: finished.append(True))
    p._start_monitoring()
    p.timer.stop()
    p._request_power_fetch_from_worker()
    qtbot.waitUntil(entered.is_set)
    QMetaObject.invokeMethod(p.power_fetch_worker, "fetch_power", Qt.ConnectionType.QueuedConnection)
    try:
        p._stop_monitoring()
        p._stop_monitoring()
        assert not p.power_fetch_worker.is_worker_running() and calls == ["read"] and finished == []
        p._start_monitoring()
        assert not p.monitoring
    finally:
        release.set()
        qtbot.waitUntil(lambda: not p._monitor_stop_pending)
    assert calls == ["read", "returned", "disable"] and delivered == [] and finished == [True]
    p._start_monitoring()
    assert p.monitoring
    p._stop_monitoring()
    qtbot.waitUntil(lambda: not p._monitor_stop_pending)


@pytest.mark.parametrize("active", [False, True])
def test_panel_close_waits_for_native_retirement(qtbot, active):
    panel = _make_panel(qtbot)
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
    kw = {"settings_path": tmp_path / "m.ini", "stub_histogram": True, "stub_log_console": True, "show": True}
    w = build_test_mainwindow(qtbot, monkeypatch, **kw)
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
        dev, "get_all_powers", lambda: (entered.set(), _wait(release), evs.append("r"), PowerData(1, {}))[3]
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


@pytest.mark.parametrize("error", [CT400Error("disconnected"), RuntimeError("read failed")])
def test_read_error_releases_monitor_ownership_once(qtbot, monkeypatch, error):
    p = _make_panel(qtbot)
    finished, messages = [], []
    p.operation_finished.connect(lambda: finished.append(True))
    monkeypatch.setattr(QMessageBox, "critical", lambda *_args: messages.append(_args))
    monkeypatch.setattr(p.ct400, "get_all_powers", lambda: (_ for _ in ()).throw(error))
    p._start_monitoring()
    p.timer.stop()
    p._request_power_fetch_from_worker()
    qtbot.waitUntil(lambda: finished == [True])
    assert len(messages) == 1 and not p.monitoring
    p._stop_monitoring()
    assert finished == [True]
