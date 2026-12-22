"""Simulated Qt ownership assertions for shared CT400/PM5020 leases.

No physical driver, laser, camera or proprietary DLL is loaded by these tests.
"""

from __future__ import annotations

import threading
from types import SimpleNamespace

import pytest
import shiboken6
from PySide6.QtTest import QSignalSpy

from hardware.dummy_ct400 import DummyCT400
from hardware.dummy_pm5020 import DummyPM5020
from hardware.edfa_types import EDFAState
from hardware.pm5020_types import PM5020State
from logic.device_lease_registry import DeviceBusyError, DeviceLeaseRegistry, DeviceResource
from logic.pm5020_monitor import PM5020MonitorWorker
from tests.qt_helpers import build_test_mainwindow, make_in_memory_config
from ui import main_window as main_window_module
from ui.plots import matlab_fig_export
from ui.pm5020_panel import PM5020Panel


def _owner(registry: DeviceLeaseRegistry, resource: DeviceResource) -> str | None:
    return next(item.owner for item in registry.snapshot() if item.resource is resource)


def _pm_panel(qtbot, simulator_factory, registry: DeviceLeaseRegistry) -> PM5020Panel:
    panel = PM5020Panel(worker=PM5020MonitorWorker(simulator_factory=simulator_factory), lease_registry=registry)
    panel.configuration_timer.setInterval(0)
    qtbot.addWidget(panel)
    return panel


def _until(qtbot, pred, ms: int = 3500) -> None:
    qtbot.waitUntil(pred, timeout=ms)


def _shutdown(qtbot, panel: PM5020Panel) -> None:
    panel.request_shutdown()
    _until(qtbot, lambda: panel.shutdown_finished, 5000)


def test_pm_owner_keeps_lease_during_monitor_pause_and_disconnect(qtbot):
    registry, thread_ids = DeviceLeaseRegistry(), []
    p = _pm_panel(qtbot, lambda: (thread_ids.append(threading.get_ident()), DummyPM5020())[1], registry)
    try:
        p.request_connect()
        _until(qtbot, lambda: p.session.backend_state is PM5020State.IDLE and p.session.configuration_applied)
        assert thread_ids and thread_ids[0] != threading.get_ident()
        assert _owner(registry, DeviceResource.PM5020) == "pm5020-owner-worker"
        with pytest.raises(DeviceBusyError):
            registry.acquire("shg", (DeviceResource.CT400, DeviceResource.PM5020))
        p.start_button.click()
        _until(qtbot, lambda: p.session.monitor_session, 2000)
        assert _owner(registry, DeviceResource.PM5020) == "pm5020-owner-worker"
        p.pause_resume_button.click()
        _until(qtbot, lambda: p.session.paused, 2000)
        assert _owner(registry, DeviceResource.PM5020) == "pm5020-owner-worker"
        with pytest.raises(DeviceBusyError):
            registry.acquire("shg", (DeviceResource.CT400, DeviceResource.PM5020))
        p.stop_requested.emit()
        _until(qtbot, lambda: not p.session.monitor_session, 3000)
        p.request_disconnect()
        _until(
            qtbot,
            lambda: (
                p.session.backend_state is PM5020State.DISCONNECTED and _owner(registry, DeviceResource.PM5020) is None
            ),
        )
        lease = registry.acquire("shg", (DeviceResource.CT400, DeviceResource.PM5020))
        registry.release(lease, operations_complete=True)
    finally:
        _shutdown(qtbot, p)


def test_existing_pm_lease_denies_connect_without_constructing_backend(qtbot):
    registry = DeviceLeaseRegistry()
    competing = registry.acquire("active-sync", (DeviceResource.CT400, DeviceResource.PM5020))
    created = []
    p = _pm_panel(qtbot, lambda: (created.append(True), DummyPM5020())[1], registry)
    try:
        p.request_connect()
        _until(qtbot, lambda: not p.session.connection_request_pending, 3000)
        assert not created and p.session.backend_state is PM5020State.DISCONNECTED
        assert _owner(registry, DeviceResource.PM5020) == "active-sync"
        registry.release(competing, operations_complete=True)
        p.request_connect()
        _until(qtbot, lambda: p.session.backend_state is PM5020State.IDLE, 3000)
        assert created
    finally:
        _shutdown(qtbot, p)


def test_close_during_pending_pm_handoff_keeps_scan_and_alignment_unopened(qtbot, monkeypatch, tmp_path):
    monkeypatch.setattr(matlab_fig_export, "MATLAB_ENGINE_AVAILABLE", False)
    cfg = make_in_memory_config(instruments_overrides={"pm5020_backend": "simulation", "edfa_backend": "simulation"})
    w = build_test_mainwindow(
        qtbot,
        monkeypatch,
        config=cfg,
        settings_path=tmp_path / "shg-close-no-lazy-views.ini",
        show=True,
    )
    w.ct400_controller.init_coordinator.on_ct400_initialized(DummyCT400(scan_duration=0))
    shg, pm = w.shg_tab, w.initialized_pm5020_panel()
    assert pm is not None and pm.backend_mode == "simulation"
    pm.configuration_timer.setInterval(0)
    worker, native_thread = pm.worker, pm.task.worker_thread
    finished, quiesced = QSignalSpy(shg.finished), QSignalSpy(worker.synchronized_quiesced)
    cleaned = QSignalSpy(worker.synchronized_cleaned)
    worker.synchronized_quiesced.disconnect(shg._on_pm_quiesced)
    worker.synchronized_cleaned.disconnect(shg._on_pm_cleaned)

    def assert_views_unopened():
        assert (
            w.initialized_panel("control_panel") is None
            and w.initialized_panel("plot_widget") is None
            and w.initialized_panel("alignment") is None
        )

    try:
        assert_views_unopened()
        shg.start_capture(destination_root=tmp_path / "cancelled-shg-close")
        snap = shg.sync_state_snapshot()
        assert shg.active and not shg.has_lease_request and not snap.ct_worker_active and not snap.pm_quiesced
        assert_views_unopened()
        assert not w.close()
        assert w.is_shutdown_requested() and shg.sync_state_snapshot().cancelled and not w.is_shutdown_complete()
        for idx in (1, 2):
            w.lazy_tabs.on_tab_selected(idx)
            w.tab_widget.setCurrentIndex(idx)
        assert_views_unopened()
        _until(qtbot, lambda: quiesced.count() == 1, 5000)
        tok, gen, ok, reason = quiesced.at(0)
        assert ok, reason
        shg._on_pm_quiesced(tok, gen, ok, reason)
        snap = shg.sync_state_snapshot()
        assert (
            snap.pm_quiesced and snap.pm_cleanup_requested and not shg.has_lease_request and not snap.ct_worker_active
        )
        assert_views_unopened()
        _until(qtbot, lambda: cleaned.count() == 1, 5000)
        ctok, cgen, cok, creason = cleaned.at(0)
        assert cok, creason
        shg._on_pm_cleaned(ctok, cgen, cok, creason)
        assert (
            not shg.active
            and shg.sync_state_snapshot().token is None
            and not shg.has_lease_request
            and finished.count() == 1
        )
        assert w.synchronized_owner_leases.active_request is None
        assert all(item.owner is None for item in w.device_lease_registry.snapshot())
        assert worker.sync_handoff.token is None and worker.sync_handoff.lease is None
        assert worker._connection_lease is None and worker.backend is None
        assert not any((tmp_path / "cancelled-shg-close").rglob("*"))
        assert_views_unopened()
        _until(qtbot, w.is_shutdown_complete, 5000)
        _until(qtbot, lambda: not shiboken6.isValid(native_thread) or not native_thread.isRunning(), 5000)
        assert pm.shutdown_finished and w.close()
    finally:
        if shg.active:
            sink = SimpleNamespace(set_ct400_operation_state=lambda _state: None)
            with monkeypatch.context() as rec:
                rec.setattr(main_window_module.MainWindow, "control_panel", property(lambda _s: sink))
                rec.setattr(main_window_module.MainWindow, "alignment_tab", property(lambda _s: sink))
                w.close()
                _until(qtbot, lambda: quiesced.count() == 1, 5000)
                if not shg.sync_state_snapshot().pm_quiesced:
                    shg._on_pm_quiesced(*quiesced.at(0))
                if shg.active:
                    _until(qtbot, lambda: cleaned.count() == 1, 5000)
                    shg._finalize() if shg.sync_state_snapshot().pm_ack else shg._on_pm_cleaned(*cleaned.at(0))
                _until(qtbot, lambda: not shg.active and w.is_shutdown_complete(), 5000)
                _until(qtbot, lambda: not shiboken6.isValid(native_thread) or not native_thread.isRunning(), 5000)


def test_shg_start_capture_lazy_edfa_and_connected_block(qtbot, monkeypatch, tmp_path) -> None:
    """Lazy EDFA panel stays uninstantiated during SHG capture and blocks capture only while connected."""
    monkeypatch.setattr(matlab_fig_export, "MATLAB_ENGINE_AVAILABLE", False)
    cfg = make_in_memory_config(instruments_overrides={"pm5020_backend": "simulation", "edfa_backend": "simulation"})
    window = build_test_mainwindow(
        qtbot,
        monkeypatch,
        config=cfg,
        settings_path=tmp_path / "shg-lazy-edfa.ini",
    )
    window.ct400_controller.init_coordinator.on_ct400_initialized(DummyCT400(scan_duration=0))
    shg = window.shg_tab
    try:
        assert window.initialized_panel("edfa") is None

        # 1. Calling start_capture without an archive directory passes the EDFA check without opening EDFA tab.
        shg.start_capture()
        assert not shg.active
        assert "archive directory" in shg.status_label.text().lower()
        assert window.initialized_panel("edfa") is None

        # 2. Running a full simulated synchronized capture also keeps EDFA panel strictly lazy (None).
        finished = QSignalSpy(shg.finished)
        shg.start_capture(destination_root=tmp_path / "shg_archive")
        assert shg.active
        assert window.initialized_panel("edfa") is None
        _until(qtbot, lambda: finished.count() == 1, 7000)
        assert finished.at(0)[0] is True
        assert not shg.active
        assert window.initialized_panel("edfa") is None

        # 3. Connecting the lazy EDFA panel blocks SHG capture until EDFA disconnects.
        edfa = window.edfa_panel
        edfa.request_connect()
        _until(qtbot, lambda: edfa.backend_state is EDFAState.IDLE, 3000)

        shg.start_capture(destination_root=tmp_path / "blocked_by_edfa")
        assert not shg.active
        assert "disconnect edfa" in shg.status_label.text().lower()

        edfa.request_disconnect()
        _until(qtbot, lambda: edfa.backend_state is EDFAState.DISCONNECTED, 3000)

        finished_after = QSignalSpy(shg.finished)
        shg.start_capture(destination_root=tmp_path / "allowed_after_edfa_disconnect")
        _until(qtbot, lambda: finished_after.count() == 1, 7000)
        assert finished_after.at(0)[0] is True
    finally:
        window.close()
        _until(qtbot, window.is_shutdown_complete, 5000)
