"""MATLAB Engine manager, deferred import, cooperative shutdown, process-exit boundary, and GUI integration tests."""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from threading import get_ident
from types import SimpleNamespace

import numpy as np
import pytest
import shiboken6
from PySide6.QtCore import QCoreApplication, QEvent, QObject, QThread, QTimer
from PySide6.QtTest import QSignalSpy

from hardware.ct400_types import PowerData
from hardware.dummy_ct400 import DummyCT400
from logic import matlab_deferred_start
from logic.config_model import CameraConfig
from logic.matlab_engine_manager import MatlabEngineManager, MatlabEngineState
from logic.qt_worker_lifecycle import retire_worker_on_thread_finish
from tests.pure_helpers import make_gate, make_in_memory_config
from tests.qt_helpers import (
    ControlledFuture,
    FakeEngine,
    FakeFuture,
    FastSimulatedCamera,
    FinishedSignalWorker,
    build_test_mainwindow,
    module_widget_scope,
    reset_plot_widget,
    stub_message_boxes,
)
from tools.qt_stall_stress_supervisor import _terminate_process_tree
from ui.control_panel import ScanSettings
from ui.plot_widgets import PlotWidget
from ui.plots import matlab_fig_export


def _patch_plotwidget_matlab(monkeypatch, start_matlab, *, double=None):
    monkeypatch.setitem(MatlabEngineManager.__init__.__kwdefaults__, "poll_interval_ms", 5)
    monkeypatch.setattr(matlab_fig_export, "MATLAB_ENGINE_AVAILABLE", True)
    ns = SimpleNamespace(engine=SimpleNamespace(start_matlab=start_matlab))
    if double is not None:
        ns.double = double
    monkeypatch.setattr(matlab_fig_export, "matlab", ns, raising=False)


def _mgr(start_engine=lambda **_kw: None, available: bool = True, **kw) -> MatlabEngineManager:
    return MatlabEngineManager(available=available, start_engine=start_engine, poll_interval_ms=5, **kw)


def _failed_future(msg: str) -> FakeFuture:
    f = FakeFuture()
    f.complete, f.error = True, RuntimeError(msg)
    return f


def _complete(future):
    future.complete = True
    return future


def _clear_deferred() -> None:
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    QCoreApplication.processEvents()


def _wait_done(qtbot, obj, timeout=1000) -> None:
    qtbot.waitUntil(lambda: obj.shutdown_finished, timeout=timeout)


def _wait_state(qtbot, mgr, state, timeout=1000) -> None:
    qtbot.waitUntil(lambda: mgr.state is state, timeout=timeout)


def _start_sequence(futures):
    starts = []
    return starts, lambda **kw: (starts.append(kw), futures[len(starts) - 1])[1]


# --- Deferred MATLAB import wrapper ---


def test_deferred_matlab_import_off_caller_thread_errors_and_sync_rejection(monkeypatch):
    gui_thread = threading.get_ident()
    entered, release = make_gate()
    seen, engine = [], object()

    class NativeFuture:
        def result(self):
            seen.append(("native-result", threading.get_ident()))
            assert release.wait(5)
            return engine

    monkeypatch.setattr(
        matlab_deferred_start,
        "_import_engine_module",
        lambda: (
            seen.append(("import", threading.get_ident())),
            entered.set(),
            SimpleNamespace(start_matlab=lambda **kw: NativeFuture()),
        )[2],
    )
    try:
        res = matlab_deferred_start.start_matlab_with_deferred_import(background=True)
        assert entered.wait(2) and not res.done() and res.cancel() is False
        release.set()
        assert res.result(timeout=3) is engine
        assert all(tid != gui_thread for _p, tid in seen) and [p for p, _ in seen] == ["import", "native-result"]
    finally:
        release.set()

    monkeypatch.setattr(
        matlab_deferred_start,
        "_import_engine_module",
        lambda: (_ for _ in ()).throw(ImportError("simulated binding failure")),
    )
    with pytest.raises(RuntimeError, match="simulated binding failure"):
        matlab_deferred_start.start_matlab_with_deferred_import().result(timeout=3)
    with pytest.raises(ValueError, match="background=True"):
        matlab_deferred_start.start_matlab_with_deferred_import(background=False)


def test_close_while_import_or_native_start_is_in_progress_quits_late_engine(monkeypatch, qtbot):
    entered, release = make_gate()
    native_called, engine = threading.Event(), FakeEngine()
    nf = SimpleNamespace(result=lambda: (native_called.set(), release.wait(5), engine)[2])
    monkeypatch.setattr(
        matlab_deferred_start,
        "_import_engine_module",
        lambda: (entered.set(), SimpleNamespace(start_matlab=lambda **kw: nf))[1],
    )
    mgr = _mgr(matlab_deferred_start.start_matlab_with_deferred_import)
    try:
        mgr.prewarm()
        assert mgr.state is MatlabEngineState.STARTING and entered.wait(2) and native_called.wait(2)
        mgr.shutdown()
        assert mgr.state is MatlabEngineState.SHUTTING_DOWN and not mgr.shutdown_finished
        release.set()
        _wait_done(qtbot, mgr, timeout=4000)
        assert engine.quit_calls == 1 and mgr.engine is None
    finally:
        release.set()


# --- MatlabEngineManager state machine & disposal ownership ---


def test_unavailable_prewarm_dedup_and_retry_only_on_explicit_request(qtbot):
    unavail_starts = []
    unavail = _mgr(lambda **kw: unavail_starts.append(kw), available=False)
    for fn in (unavail.schedule_prewarm, unavail.prewarm, unavail.request_engine):
        fn()
    assert unavail.state is MatlabEngineState.UNAVAILABLE and unavail.prewarm_timer is None
    assert unavail.poll_timer is None and unavail_starts == []

    future, engine, calls = FakeFuture(), FakeEngine(), []
    mgr = _mgr(lambda **kw: calls.append(kw) or future, prewarm_delay_ms=1)
    ready = QSignalSpy(mgr.ready)
    mgr.schedule_prewarm()
    assert calls == [] and mgr.state is MatlabEngineState.IDLE
    qtbot.waitUntil(lambda: bool(calls), timeout=1000)
    assert calls == [{"background": True}] and mgr.state is MatlabEngineState.STARTING
    mgr.prewarm()
    mgr.request_engine()
    assert calls == [{"background": True}]
    future.value = engine
    assert mgr.poll_timer is not None
    mgr.poll_timer.timeout.emit()
    assert future.done_calls >= 1 and future.result_calls == 0 and mgr.state is MatlabEngineState.STARTING
    future.complete = True
    _wait_state(qtbot, mgr, MatlabEngineState.READY)
    assert future.result_calls == 1 and mgr.engine is engine and ready.count() == 1
    mgr.prewarm()
    mgr.request_engine()
    assert calls == [{"background": True}]
    mgr.shutdown()
    _wait_done(qtbot, mgr)

    futures = [_failed_future("startup failed"), FakeFuture()]
    retry_calls, start_engine = _start_sequence(futures)
    rmgr = _mgr(start_engine)
    failures = QSignalSpy(rmgr.startup_failed)
    rmgr.prewarm()
    _wait_state(qtbot, rmgr, MatlabEngineState.FAILED)
    assert rmgr.engine is None and failures.count() == 1
    rmgr.prewarm()
    assert len(retry_calls) == 1
    rmgr.request_engine()
    qtbot.waitUntil(lambda: len(retry_calls) == 2, timeout=1000)
    futures[1].complete, futures[1].value = True, FakeEngine()
    _wait_state(qtbot, rmgr, MatlabEngineState.READY)
    rmgr.shutdown()
    _wait_done(qtbot, rmgr)


@pytest.mark.parametrize("fails", [False, True])
def test_completed_startup_future_is_released_off_gui_thread(qtbot, fails):
    destroyed, destruction_threads, engine = threading.Event(), [], FakeEngine()

    class FinalizingFuture(FakeFuture):
        def result(self):
            if fails:
                raise RuntimeError("startup failed")
            return engine

        def __del__(self):
            destruction_threads.append(threading.get_ident())
            destroyed.set()

    gui_thread = threading.get_ident()
    mgr = _mgr(lambda **_kw: _complete(FinalizingFuture()))
    mgr.prewarm()
    _wait_state(qtbot, mgr, MatlabEngineState.FAILED if fails else MatlabEngineState.READY)
    qtbot.waitUntil(lambda: destroyed.is_set() and not mgr.has_active_disposals, timeout=1000)
    assert destruction_threads and destruction_threads[0] != gui_thread and (mgr.engine is None) is fails
    mgr.shutdown()
    _wait_done(qtbot, mgr)
    assert engine.quit_calls == (0 if fails else 1)


def test_shutdown_waits_for_completed_future_native_release_and_runs_quit_off_gui(qtbot):
    release_started, release_future, engine = threading.Event(), threading.Event(), FakeEngine()

    class BlockingFinalizerFuture(FakeFuture):
        def result(self):
            return engine

        def __del__(self):
            release_started.set()
            assert release_future.wait(5)

    mgr = _mgr(lambda **_kw: _complete(BlockingFinalizerFuture()))
    mgr.prewarm()
    _wait_state(qtbot, mgr, MatlabEngineState.READY)
    qtbot.waitUntil(release_started.is_set, timeout=1000)
    mgr.shutdown()
    assert engine.quit_calls == 0 and not mgr.shutdown_finished
    release_future.set()
    _wait_done(qtbot, mgr)
    assert engine.quit_calls == 1

    gui_ident, (entered, release), quit_threads = get_ident(), make_gate(), []
    ready_engine = SimpleNamespace(
        quit=lambda: (quit_threads.append(get_ident()), entered.set(), get_ident() == gui_ident or release.wait(5))
    )
    ready_mgr = _mgr(lambda **_kw: FakeFuture(complete=True, value=ready_engine))
    ready_mgr.prewarm()
    _wait_state(qtbot, ready_mgr, MatlabEngineState.READY)
    qtbot.waitUntil(lambda: not ready_mgr.has_active_disposals, timeout=1000)
    heartbeat = []
    QTimer.singleShot(0, lambda: heartbeat.append(True))
    try:
        ready_mgr.shutdown()
        qtbot.waitUntil(entered.is_set)
        assert quit_threads != [gui_ident] and not ready_mgr.shutdown_finished
        qtbot.waitUntil(lambda: heartbeat == [True])
        ready_mgr.shutdown()
        assert len(quit_threads) == 1
    finally:
        release.set()
    _wait_done(qtbot, ready_mgr, timeout=5000)
    assert ready_mgr.engine is None and ready_mgr.state is MatlabEngineState.SHUT_DOWN


@pytest.mark.parametrize(("cancelled", "error"), [(True, False), (False, False), (False, True)])
def test_pending_startup_has_owned_late_result_and_explicit_completion(qtbot, caplog, cancelled, error):
    caplog.set_level(logging.INFO, logger="LabApp.matlab_engine")
    gui_ident = get_ident()
    entered, release = make_gate()
    cancel_threads: list[int] = []
    quits, result_calls = [], 0

    class Future:
        def done(self):
            return False

        def cancel(self):
            cancel_threads.append(get_ident())
            entered.set()
            assert release.wait(5)
            return cancelled

        def result(self):
            nonlocal result_calls
            result_calls += 1
            if error:
                raise RuntimeError("startup failed")
            return SimpleNamespace(quit=lambda: quits.append(get_ident()))

    mgr = _mgr(lambda **_kw: Future())
    mgr.prewarm()
    completed = QSignalSpy(mgr.shutdown_complete)
    try:
        started = time.perf_counter()
        mgr.shutdown()
        assert not release.is_set() and time.perf_counter() - started < 2.0
        qtbot.waitUntil(entered.is_set)
        assert mgr.startup_disposal_thread is not None
        assert cancel_threads == [mgr.startup_disposal_thread.ident] and cancel_threads != [gui_ident]
        assert not mgr.shutdown_finished and not mgr.polling and mgr.state is MatlabEngineState.SHUTTING_DOWN
        assert not mgr.startup_disposal_thread.daemon and completed.count() == 0
        mgr.shutdown()
    finally:
        release.set()
    _wait_done(qtbot, mgr, timeout=5000)
    assert completed.count() == 1 and result_calls == (0 if cancelled else 1)
    assert len(quits) == (0 if cancelled or error else 1) and mgr.state is MatlabEngineState.SHUT_DOWN
    if cancelled:
        assert "MATLAB startup cancellation returned True after" in caplog.text
    elif error:
        assert "MATLAB startup disposal completed with exception" in caplog.text


def test_starting_shutdown_blocking_result_and_quit_failure_retention(qtbot, caplog):
    caplog.set_level(logging.INFO, logger="LabApp.matlab_engine")
    future, engine = ControlledFuture(cancel_result=False, block_result=True), FakeEngine()
    future.value = engine
    mgr = _mgr(lambda **_kw: future)
    mgr.prewarm()
    started = time.perf_counter()
    mgr.shutdown()
    assert not future.release_result.is_set() and time.perf_counter() - started < 2.0 and future.result_started.wait(5)
    dt = mgr.startup_disposal_thread
    assert dt is not None
    mgr.shutdown()
    assert (
        mgr.startup_disposal_thread is dt
        and future.cancel_calls == 1
        and future.result_calls == 1
        and engine.quit_calls == 0
    )

    future.release_result.set()
    dt.join(timeout=5)
    assert not dt.is_alive()
    _wait_done(qtbot, mgr, timeout=5000)
    assert engine.quit_calls == 1 and mgr.state is MatlabEngineState.SHUT_DOWN
    assert "Waiting for in-progress MATLAB startup to finish before disposal." in caplog.text
    assert "Late MATLAB startup disposed after" in caplog.text

    bad_engine = SimpleNamespace(quit=lambda: (_ for _ in ()).throw(RuntimeError("quit rejected")))
    fmgr = _mgr(lambda **_kw: FakeFuture(complete=True, value=bad_engine))
    fmgr.prewarm()
    _wait_state(qtbot, fmgr, MatlabEngineState.READY)
    qtbot.waitUntil(lambda: not fmgr.has_active_disposals, timeout=1000)
    failures, completed = QSignalSpy(fmgr.shutdown_failed), QSignalSpy(fmgr.shutdown_complete)
    fmgr.shutdown()
    qtbot.waitUntil(lambda: failures.count() == 1)
    fmgr.shutdown()
    assert fmgr.state is MatlabEngineState.SHUTDOWN_FAILED and not fmgr.shutdown_finished
    assert completed.count() == 0 and fmgr.failed_disposals[0].engine is bad_engine
    fmgr.deleteLater()


def test_starting_disposal_never_emits_qt_callbacks_after_owner_destroyed(qtbot, monkeypatch):
    future, engine = ControlledFuture(cancel_result=False, block_result=True), FakeEngine()
    future.value = engine
    _patch_plotwidget_matlab(monkeypatch, lambda **_kw: future)
    widget = PlotWidget(ScanSettings())
    mgr = widget.matlab_engine_manager
    mgr.prewarm()
    state_changes = QSignalSpy(mgr.state_changed)

    widget.cleanup()
    assert future.result_started.wait(5)
    disposal_thread = mgr.startup_disposal_thread
    assert disposal_thread is not None
    changes_after = state_changes.count()
    widget.deleteLater()
    _clear_deferred()
    assert not shiboken6.isValid(widget) and not shiboken6.isValid(mgr)

    future.release_result.set()
    disposal_thread.join(timeout=5)
    assert not disposal_thread.is_alive()
    assert engine.quit_calls == 1 and state_changes.count() == changes_after


# --- PlotWidget & MainWindow MATLAB integration ---


def _reset_matlab_plot_widget(widget: PlotWidget) -> PlotWidget:
    assert widget.output_power_viewbox is None
    reset_plot_widget(widget)
    widget.matlab_engine_manager.reset_for_test_reuse(
        start_engine=matlab_fig_export.start_matlab_for_plot,
        available=True,
        poll_interval_ms=5,
    )
    return widget


def _make_matlab_plot_widget() -> PlotWidget:
    mgr = _mgr(matlab_fig_export.start_matlab_for_plot)
    widget = PlotWidget(ScanSettings(), matlab_engine_manager=mgr)
    mgr.setParent(widget)
    return widget


@pytest.fixture(scope="module")
def shared_matlab_plot_widget(qapp):
    with module_widget_scope(qapp, _make_matlab_plot_widget, before_close=_reset_matlab_plot_widget) as widget:
        yield widget


def _wait_fig_thread_cleared(qtbot, widget: PlotWidget, fig_thread: QThread) -> None:
    qtbot.waitUntil(lambda: widget.matlab_save_thread is None, timeout=1000)
    assert widget.matlab_save_worker is None
    _clear_deferred()
    assert not shiboken6.isValid(fig_thread)


def test_plotwidget_fig_thread_retirement_deleted_ref_tolerance_and_active_close_deferral(
    qtbot, monkeypatch, shared_matlab_plot_widget
):
    _patch_plotwidget_matlab(monkeypatch, lambda **_kw: None)
    widget = _reset_matlab_plot_widget(shared_matlab_plot_widget)
    thread, worker = (
        QThread(widget),
        FinishedSignalWorker(emit_finished=False, finished_saving_args=("fig", True, "scan.fig")),
    )
    widget.matlab_save_thread, widget.matlab_save_worker = thread, worker
    worker.moveToThread(thread)
    retire_worker_on_thread_finish(thread, worker)
    worker.finished_saving.connect(thread.quit)
    thread.started.connect(worker.run)
    thread.finished.connect(lambda t=thread, w=worker: widget.matlab_controller.save_thread_finished.emit(t, w))
    thread.finished.connect(thread.deleteLater)
    thread.start()
    _wait_fig_thread_cleared(qtbot, widget, thread)
    assert not shiboken6.isValid(worker)

    monkeypatch.setattr(
        matlab_fig_export.QMetaObject,
        "invokeMethod",
        lambda target, *_a: QTimer.singleShot(0, lambda: target.finished_saving.emit("fig", True, "scan.fig")) or True,
    )
    stub_message_boxes(monkeypatch)
    widget.matlab_engine_manager._engine = FakeEngine()
    widget.matlab_engine_manager._set_state(MatlabEngineState.READY)
    fig_threads = []
    for filename in ("first.fig", "second.fig"):
        widget.pending_saves, widget.saved_files_list, widget.error_list = 1, [], []
        widget.export_coordinator.completion_reported = False
        widget.matlab_controller.pending_fig = ("payload", filename, "title", "x", "y")
        widget.matlab_controller.start_pending()
        fig_threads.append(widget.matlab_save_thread)
        _wait_fig_thread_cleared(qtbot, widget, widget.matlab_save_thread)
    assert fig_threads[1] is not fig_threads[0]
    widget.cleanup()
    _wait_done(qtbot, widget)

    widget = _reset_matlab_plot_widget(shared_matlab_plot_widget)
    dead_thread, dead_worker = QThread(widget), QObject()
    dead_thread.start()
    dead_thread.quit()
    assert dead_thread.wait(1000)
    dead_thread.deleteLater()
    dead_worker.deleteLater()
    _clear_deferred()
    assert not shiboken6.isValid(dead_thread) and not shiboken6.isValid(dead_worker)
    widget.matlab_save_thread, widget.matlab_save_worker = dead_thread, dead_worker
    shutdown_calls, orig_shutdown = [], widget.matlab_engine_manager.shutdown
    monkeypatch.setattr(
        widget.matlab_engine_manager, "shutdown", lambda: (shutdown_calls.append(True), orig_shutdown())[1]
    )
    widget.cleanup()
    widget.cleanup()
    assert shutdown_calls == [True] and widget.matlab_save_thread is None and widget.matlab_save_worker is None
    _wait_done(qtbot, widget)

    monkeypatch.undo()
    widget = _reset_matlab_plot_widget(shared_matlab_plot_widget)
    active_thread, active_worker = QThread(widget), QObject()
    active_worker.moveToThread(active_thread)
    retire_worker_on_thread_finish(active_thread, active_worker)
    active_thread.finished.connect(
        lambda: widget.matlab_controller.save_thread_finished.emit(active_thread, active_worker)
    )
    widget.matlab_save_thread, widget.matlab_save_worker = active_thread, active_worker
    active_thread.start()
    try:
        widget.cleanup()
        assert widget.matlab_save_thread is active_thread and not widget.shutdown_finished and not widget.close()
    finally:
        active_thread.quit()
        _wait_done(qtbot, widget, timeout=5000)


def test_matlab_status_queue_reuse_and_unhealthy_retry(qtbot, monkeypatch, shared_matlab_plot_widget):
    widget = _reset_matlab_plot_widget(shared_matlab_plot_widget)
    widget.status_clear_timer.start(1000)
    widget.matlab_controller.on_engine_state_changed(MatlabEngineState.STARTING)
    assert widget.matlab_status_label.text() == "MATLAB Starting…" and not widget.status_clear_timer.isActive()
    monkeypatch.setattr(widget.matlab_engine_manager, "request_engine", lambda: MatlabEngineState.STARTING)
    widget.matlab_controller.queue_fig(("payload", "scan.fig", "title", "x", "y"))
    assert widget.matlab_status_label.text() == "Waiting for MATLAB…" and not widget.status_clear_timer.isActive()
    widget.set_matlab_status("Restarting MATLAB…", persistent=True)
    assert not widget.status_clear_timer.isActive()
    for trigger, expected in (
        (widget.matlab_controller.on_engine_ready, "MATLAB Ready"),
        (lambda: widget.matlab_controller.on_engine_startup_failed("startup failed"), "MATLAB Start Failed"),
    ):
        widget.matlab_controller.pending_fig = None
        trigger()
        assert widget.matlab_status_label.text() == expected and widget.status_clear_timer.isActive()

    monkeypatch.undo()
    future, starts, started_saves = FakeFuture(), [], []
    _patch_plotwidget_matlab(monkeypatch, lambda **kw: starts.append(kw) or future)
    widget = _reset_matlab_plot_widget(shared_matlab_plot_widget)
    monkeypatch.setattr(
        widget.matlab_controller, "start_pending", lambda: started_saves.append(widget.matlab_controller.pending_fig)
    )
    request = ("payload", "scan.fig", "title", "x", "y")
    widget.matlab_controller.queue_fig(request)
    assert widget.matlab_engine_manager.state is MatlabEngineState.STARTING and widget.pending_saves == 1
    assert widget.matlab_controller.pending_fig == request and starts == [{"background": True}]
    future.value, future.complete = FakeEngine(), True
    _wait_state(qtbot, widget.matlab_engine_manager, MatlabEngineState.READY)
    assert started_saves == [request]
    widget.matlab_controller.pending_fig = None
    widget.matlab_controller.queue_fig(("payload-2", "scan2.fig", "title", "x", "y"))
    assert started_saves[-1][1] == "scan2.fig" and starts == [{"background": True}]
    widget.cleanup()
    _wait_done(qtbot, widget)

    monkeypatch.undo()
    restart_future, r_starts, restarted = FakeFuture(), [], []
    _patch_plotwidget_matlab(monkeypatch, lambda **kw: r_starts.append(kw) or restart_future)
    widget = _reset_matlab_plot_widget(shared_matlab_plot_widget)
    widget.matlab_engine_manager._engine = FakeEngine()
    widget.matlab_engine_manager._set_state(MatlabEngineState.READY)
    widget.matlab_controller.pending_fig, widget.pending_saves = request, 1
    monkeypatch.setattr(widget.matlab_controller, "start_pending", lambda: restarted.append(request))
    widget.matlab_controller.handle_engine_unhealthy("unresponsive")
    assert widget.matlab_engine_manager.state is MatlabEngineState.STARTING
    assert widget.matlab_controller.pending_fig == request
    qtbot.waitUntil(lambda: r_starts == [{"background": True}])
    restart_future.value, restart_future.complete = FakeEngine(), True
    _wait_state(qtbot, widget.matlab_engine_manager, MatlabEngineState.READY)
    assert restarted == [request]
    widget.cleanup()
    _wait_done(qtbot, widget)


@pytest.mark.parametrize("retry_succeeds", [True, False])
def test_failed_prewarm_retries_for_explicit_fig_and_handles_outcome(
    qtbot, monkeypatch, shared_matlab_plot_widget, retry_succeeds
):
    second = FakeFuture() if retry_succeeds else _failed_future("retry failed")
    starts, start_engine = _start_sequence([_failed_future("first startup failed"), second])
    _patch_plotwidget_matlab(monkeypatch, start_engine)
    widget = _reset_matlab_plot_widget(shared_matlab_plot_widget)
    started_saves = []
    monkeypatch.setattr(
        widget.matlab_controller, "start_pending", lambda: started_saves.append(widget.matlab_controller.pending_fig)
    )
    boxes = stub_message_boxes(monkeypatch)

    widget.matlab_engine_manager.prewarm()
    _wait_state(qtbot, widget.matlab_engine_manager, MatlabEngineState.FAILED)
    assert boxes.warnings == []
    request = ("payload", "scan.fig", "title", "x", "y")
    widget.matlab_controller.queue_fig(request)
    if retry_succeeds:
        qtbot.waitUntil(lambda: len(starts) == 2, timeout=1000)
        assert widget.matlab_engine_manager.state is MatlabEngineState.STARTING and widget.pending_saves == 1
        second.value, second.complete = FakeEngine(), True
        _wait_state(qtbot, widget.matlab_engine_manager, MatlabEngineState.READY)
        assert started_saves == [request] and boxes.warnings == []
    else:
        qtbot.waitUntil(lambda: widget.pending_saves == 0, timeout=1000)
        assert starts == [{"background": True}, {"background": True}]
        assert widget.matlab_engine_manager.state is MatlabEngineState.FAILED
        assert (
            widget.matlab_controller.pending_fig is None and boxes.warnings and "retry failed" in boxes.warnings[0][2]
        )
    widget.cleanup()
    _wait_done(qtbot, widget)


def _matlab_mw(qtbot, monkeypatch, *, stub_monitor_thread: bool):
    return build_test_mainwindow(
        qtbot,
        monkeypatch,
        config=make_in_memory_config(ct400_backend="simulation"),
        stub_monitor_thread=stub_monitor_thread,
        stub_vimba=False,
    )


def test_mainwindow_close_during_fig_export_waits_for_worker_and_overlapped_hardware(qtbot, monkeypatch):
    entered, release = make_gate()
    events = []
    boxes = stub_message_boxes(monkeypatch)

    class Engine:
        def __getattr__(self, _name):
            return lambda *_a, **_kw: None

        def figure(self, **_kw):
            return "figure"

        def savefig(self, *_a, **_kw):
            events.append("save-started")
            entered.set()
            assert release.wait(5)
            events.append("save-returned")

        def close(self, *_a, **_kw):
            events.append("figure-closed")

        def quit(self):
            assert widget.matlab_controller.fig_engine_lease is None and events[-1] == "figure-closed"
            events.append("engine-quit")

    _patch_plotwidget_matlab(monkeypatch, lambda **_kw: None, double=lambda data: data)
    owner = _matlab_mw(qtbot, monkeypatch, stub_monitor_thread=False)
    widget = owner.plot_widget
    widget.matlab_engine_manager._engine = Engine()
    widget.matlab_engine_manager._set_state(MatlabEngineState.READY)
    payload = matlab_fig_export.PreparedMatlabFigPayload(
        np.array([1550.0, 1551.0]),
        (matlab_fig_export.PreparedMatlabFigTrace("Det 1", np.array([-1.0, -2.0]), (0.0, 0.0, 1.0)),),
    )
    widget.matlab_controller.queue_fig((payload, "fake.fig", "Fake", "x", "y"))
    qtbot.waitUntil(entered.is_set)
    thread, worker, forbidden_calls = widget.matlab_save_thread, widget.matlab_save_worker, []
    monkeypatch.setattr(thread, "terminate", lambda: forbidden_calls.append("terminate"))
    owner.show()
    monitor_entered, monitor_release = make_gate()
    camera = None
    try:
        device = DummyCT400(scan_duration=0)
        owner.ct400_controller.init_coordinator.on_ct400_initialized(device)
        owner.is_ct400_connected_state = True
        monitor = owner.histogram_control
        monitor.wavelength_input.setText("1550")
        monitor.laser_power.setText("1")
        monkeypatch.setattr(
            device, "get_all_powers", lambda: (monitor_entered.set(), monitor_release.wait(5), PowerData(1, {}))[2]
        )
        monitor.start_monitoring()
        monitor.timer.stop()
        monitor.timer.timeout.emit()
        qtbot.waitUntil(monitor_entered.is_set)
        cfg = CameraConfig(identifier="overlap", name="Overlap", backend="simulation")
        camera = FastSimulatedCamera("overlap", width=8, height=8)
        panel = owner.camera_controller.create_camera_panel(None, cfg)
        owner.camera_layout.addWidget(panel)
        panel.set_camera(camera)
        owner.camera_panels[cfg.identifier], owner.cameras[len(owner.cameras) :] = panel, [camera]
        assert camera.open() and not owner.close() and not owner.close()
        widget.matlab_engine_manager.shutdown()
        assert not widget.shutdown_finished and not widget.matlab_engine_manager.shutdown_finished
        assert widget.matlab_save_worker is worker and thread.isRunning() and events == ["save-started"]
        heartbeat = []
        QTimer.singleShot(0, lambda: heartbeat.append(True))
        qtbot.waitUntil(lambda: heartbeat == [True])
        qtbot.waitUntil(lambda: camera.frame_count >= 2)
        assert camera.is_streaming and owner.histogram_control.power_fetch_thread.isRunning()
    finally:
        monitor_release.set()
        release.set()
        _wait_done(qtbot, widget, timeout=5000)
    assert forbidden_calls == [] and boxes.calls == []
    assert events == ["save-started", "save-returned", "figure-closed", "engine-quit"]
    qtbot.waitUntil(lambda: owner.is_shutdown_complete())
    assert camera is not None and not camera.is_streaming and owner.close()


def test_mainwindow_defers_during_startup_without_building_lazy_ui(qtbot, monkeypatch):
    monkeypatch.setitem(MatlabEngineManager.__init__.__kwdefaults__, "poll_interval_ms", 5)
    window = _matlab_mw(qtbot, monkeypatch, stub_monitor_thread=True)
    mgr = window.matlab_engine_manager

    def _assert_no_ui():
        assert window.initialized_panel("plot") is None and window.initialized_panel("scan") is None
        assert window.findChildren(MatlabEngineManager) == [mgr]

    _assert_no_ui()
    entered, release = make_gate()
    calls, engines = [], []

    def _make_engine():
        eng = SimpleNamespace(quit_calls=0)
        eng.quit = lambda e=eng: (setattr(e, "quit_calls", e.quit_calls + 1), calls.append("quit"))
        engines.append(eng)
        return eng

    future = SimpleNamespace(cancel=lambda: False, result=lambda: (entered.set(), release.wait(5), _make_engine())[2])
    mgr.reset_for_test_reuse(
        available=True,
        start_engine=lambda **_kw: calls.append("start") or future,
        poll_interval_ms=5,
    )
    mgr.prewarm()
    window.show()
    try:
        assert not window.close()
        qtbot.waitUntil(entered.is_set)
        assert window.isVisible() and not window.is_shutdown_complete() and not mgr.shutdown_finished
        mgr.ready.emit()
        mgr.startup_failed.emit("late startup signal")
        mgr.request_engine()
        assert calls == ["start"]
        _assert_no_ui()
    finally:
        release.set()
        qtbot.waitUntil(lambda: window.is_shutdown_complete())
    assert calls == ["start", "quit"] and len(engines) == 1 and engines[0].quit_calls == 1
    _assert_no_ui()


def test_reset_for_test_reuse_constructs_timers_and_resets_started_at(qtbot) -> None:
    mgr = MatlabEngineManager(available=False, start_engine=None, prewarm_delay_ms=10, poll_interval_ms=25)
    assert mgr.prewarm_timer is None and mgr.poll_timer is None and mgr.started_at is None
    future = FakeFuture(complete=True, value=FakeEngine())
    mgr.reset_for_test_reuse(available=True, start_engine=lambda **_kw: future, poll_interval_ms=5)
    assert mgr.available and mgr.state is MatlabEngineState.IDLE and mgr.started_at is None
    assert mgr.prewarm_timer is not None and mgr.poll_timer is not None
    assert mgr.poll_timer.interval() == 5 and mgr.disposal_timer.interval() == 5
    mgr.schedule_prewarm()
    assert mgr.prewarm_timer.isActive()
    qtbot.waitUntil(lambda: mgr.state is MatlabEngineState.READY and not mgr.has_active_disposals)
    assert mgr.started_at is not None and not mgr.polling
    mgr.reset_for_test_reuse(available=False)
    assert not mgr.available and mgr.state is MatlabEngineState.UNAVAILABLE and mgr.started_at is None
    mgr.shutdown()


# --- Fresh-process exit boundary (non-daemon disposal keeps interpreter alive across main return) ---

_CHILD_EXIT_PROBE = r"""
import sys
from pathlib import Path
from threading import Event, Lock
from types import SimpleNamespace
from PySide6.QtCore import QCoreApplication
from logic.matlab_engine_manager import MatlabEngineManager, MatlabEngineState

trace, lock = Path(sys.argv[1]), Lock()
def record(ev):
    with lock, trace.open("a", encoding="utf-8") as f:
        f.write(ev + "\n"); f.flush()

app = QCoreApplication([])
e1, r1 = Event(), Event()
f1 = SimpleNamespace(done=lambda: False, cancel=lambda: (record("resolved_cancel"), e1.set(), r1.wait(4), False)[3], result=lambda: SimpleNamespace(quit=lambda: record("resolved_quit")))
m1 = MatlabEngineManager(available=True, start_engine=lambda **_kw: f1)
m1.prewarm(); m1.shutdown()
assert e1.wait(4)
r1.set()
m1.startup_disposal_thread.join(timeout=4)
assert not m1.startup_disposal_thread.is_alive()
m1._poll_disposals()
assert m1.shutdown_finished
record("resolved_joined")

e2 = Event()
f2 = SimpleNamespace(done=lambda: False, cancel=lambda: (record("blocked_cancel"), e2.set(), sys.stdin.readline().strip() == "release", False)[3], result=lambda: SimpleNamespace(quit=lambda: record("blocked_quit")))
m2 = MatlabEngineManager(available=True, start_engine=lambda **_kw: f2)
m2.prewarm(); assert m2.state is MatlabEngineState.STARTING
m2.shutdown(); assert m2.state is MatlabEngineState.SHUTTING_DOWN
record("blocked_shutdown_returned")
assert e2.wait(4)
record("main_return")
print("MAIN_RETURN_READY", flush=True)
"""


def test_matlab_shutdown_process_exit_boundary_resolved_and_blocked(tmp_path: Path) -> None:
    """Single fresh-process probe verifying resolved join and blocked non-daemon disposal across main return."""
    trace = tmp_path / "startup-lifetime.events"
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    with subprocess.Popen(
        [sys.executable, "-c", _CHILD_EXIT_PROBE, str(trace)],
        cwd=Path(__file__).resolve().parents[1],
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    ) as proc:
        try:
            assert proc.stdout is not None
            ready = proc.stdout.readline().strip()
            assert ready == "MAIN_RETURN_READY", f"{ready!r} / {proc.stderr.read() if proc.stderr else ''}"
            assert proc.poll() is None
            with pytest.raises(subprocess.TimeoutExpired):
                proc.wait(timeout=0.05)
            stdout, stderr = proc.communicate(input="release\n", timeout=8)
        finally:
            if proc.poll() is None:
                _terminate_process_tree(proc)
                proc.communicate(timeout=5)
    assert proc.returncode == 0, stdout + stderr
    events = trace.read_text(encoding="utf-8").splitlines()
    assert events.index("resolved_quit") < events.index("resolved_joined") < events.index("main_return")
    assert events.count("blocked_shutdown_returned") == 1 and events.count("blocked_cancel") == 1
    assert events.count("main_return") == 1 and events.count("blocked_quit") == 1
    assert events.index("main_return") < events.index("blocked_quit")
