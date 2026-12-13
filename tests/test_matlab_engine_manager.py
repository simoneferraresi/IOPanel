"""MATLAB Engine manager, deferred import, cooperative shutdown, and PlotWidget integration tests."""

from __future__ import annotations

import logging
import threading
import time
from threading import get_ident
from types import SimpleNamespace

import numpy as np
import pytest
import shiboken6
from PySide6.QtCore import QCoreApplication, QEvent, QObject, QThread, QTimer, Signal, Slot
from PySide6.QtTest import QSignalSpy

from config_model import CameraConfig
from hardware.ct400_types import PowerData
from hardware.dummy_ct400 import DummyCT400
from logic import matlab_deferred_start
from logic.matlab_engine_manager import MatlabEngineManager, MatlabEngineState
from logic.qt_worker_lifecycle import retire_worker_on_thread_finish
from tests.pure_helpers import make_gate
from tests.qt_helpers import (
    ControlledFuture,
    FakeEngine,
    FakeFuture,
    FastSimulatedCamera,
    build_test_mainwindow,
    cleanup_module_widget,
    make_in_memory_config,
    reset_plot_widget,
)
from tools.qt_test_lifecycle import native_window_roots
from ui import plot_widgets
from ui.control_panel import ScanSettings
from ui.plot_widgets import PlotWidget


class FinishedWorker(QObject):
    finished_saving = Signal(str, bool, str)
    engine_unhealthy = Signal(str)

    @Slot()
    def run(self) -> None:
        self.finished_saving.emit("fig", True, "scan.fig")


def _patch_plotwidget_matlab(monkeypatch, start_matlab, *, double=None):
    monkeypatch.setitem(MatlabEngineManager.__init__.__kwdefaults__, "poll_interval_ms", 5)
    monkeypatch.setattr(plot_widgets, "MATLAB_ENGINE_AVAILABLE", True)
    namespace = SimpleNamespace(engine=SimpleNamespace(start_matlab=start_matlab))
    if double is not None:
        namespace.double = double
    monkeypatch.setattr(plot_widgets, "matlab", namespace, raising=False)


def _mgr(start_engine=lambda **_kwargs: None, available: bool = True, **kwargs) -> MatlabEngineManager:
    return MatlabEngineManager(available=available, start_engine=start_engine, poll_interval_ms=5, **kwargs)


def _failed_future(message: str) -> FakeFuture:
    future = FakeFuture()
    future.complete = True
    future.error = RuntimeError(message)
    return future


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


# --- Deferred MATLAB import wrapper ---


def test_deferred_matlab_import_never_runs_on_caller_thread(monkeypatch):
    gui_thread = threading.get_ident()
    entered, release = make_gate()
    seen: list[tuple[str, int]] = []
    engine = object()

    class NativeFuture:
        def result(self):
            seen.append(("native-result", threading.get_ident()))
            assert release.wait(5), "test failed to release native startup"
            return engine

    def importer():
        seen.append(("import", threading.get_ident()))
        entered.set()
        return SimpleNamespace(start_matlab=lambda **kwargs: NativeFuture())

    monkeypatch.setattr(matlab_deferred_start, "_import_engine_module", importer)
    try:
        result = matlab_deferred_start.start_matlab_with_deferred_import(background=True)
        assert entered.wait(2) and not result.done() and result.cancel() is False
        release.set()
        assert result.result(timeout=3) is engine
        assert all(tid != gui_thread for _p, tid in seen) and [p for p, _ in seen] == ["import", "native-result"]
    finally:
        release.set()


def test_deferred_matlab_import_failure_is_future_error(monkeypatch):
    def _fail():
        raise ImportError("simulated binding failure")

    monkeypatch.setattr(matlab_deferred_start, "_import_engine_module", _fail)
    future = matlab_deferred_start.start_matlab_with_deferred_import()
    with pytest.raises(RuntimeError, match="simulated binding failure"):
        future.result(timeout=3)


def test_explicit_synchronous_deferred_start_is_rejected():
    with pytest.raises(ValueError, match="background=True"):
        matlab_deferred_start.start_matlab_with_deferred_import(background=False)


def test_close_while_import_or_native_start_is_in_progress_quits_late_engine(monkeypatch, qtbot):
    entered, release = make_gate()
    native_called, engine = threading.Event(), FakeEngine()

    class NativeFuture:
        def result(self):
            native_called.set()
            assert release.wait(5), "test failed to release native startup"
            return engine

    monkeypatch.setattr(
        matlab_deferred_start,
        "_import_engine_module",
        lambda: (entered.set(), SimpleNamespace(start_matlab=lambda **kw: NativeFuture()))[1],
    )
    manager = _mgr(matlab_deferred_start.start_matlab_with_deferred_import)
    try:
        manager.prewarm()
        assert manager.state is MatlabEngineState.STARTING and entered.wait(2) and native_called.wait(2)
        manager.shutdown()
        assert manager.state is MatlabEngineState.SHUTTING_DOWN and not manager.shutdown_finished
        release.set()
        _wait_done(qtbot, manager, timeout=4000)
        assert engine.quit_calls == 1 and manager.engine is None
    finally:
        release.set()


def test_unavailable_manager_has_no_timers_or_start_attempts(qtbot):
    starts = []
    manager = _mgr(lambda **kw: starts.append(kw), available=False)
    manager.schedule_prewarm()
    manager.prewarm()
    manager.request_engine()
    assert manager.state is MatlabEngineState.UNAVAILABLE
    assert manager._prewarm_timer is None and manager._poll_timer is None and starts == []


def test_prewarm_is_deferred_background_and_polled_without_early_result(qtbot):
    future, engine, calls = FakeFuture(), FakeEngine(), []
    manager = _mgr(lambda **kw: calls.append(kw) or future, prewarm_delay_ms=1)
    ready = QSignalSpy(manager.ready)
    manager.schedule_prewarm()
    assert calls == [] and manager.state is MatlabEngineState.IDLE
    qtbot.waitUntil(lambda: bool(calls), timeout=1000)
    assert calls == [{"background": True}] and manager.state is MatlabEngineState.STARTING
    future.value = engine
    manager._poll_startup()
    assert future.done_calls >= 1 and future.result_calls == 0 and manager.state is MatlabEngineState.STARTING
    future.complete = True
    _wait_state(qtbot, manager, MatlabEngineState.READY)
    assert future.result_calls == 1 and manager.engine is engine and ready.count() == 1
    manager.shutdown()
    _wait_done(qtbot, manager)


def test_repeated_prewarm_and_request_share_one_start(qtbot):
    future, engine, calls = FakeFuture(), FakeEngine(), []
    manager = _mgr(lambda **kw: calls.append(kw) or future, prewarm_delay_ms=0)
    manager.prewarm()
    manager.prewarm()
    manager.request_engine()
    assert calls == [{"background": True}]
    future.value, future.complete = engine, True
    _wait_state(qtbot, manager, MatlabEngineState.READY)
    manager.prewarm()
    manager.request_engine()
    assert calls == [{"background": True}]
    manager.shutdown()
    _wait_done(qtbot, manager)


def _start_sequence(futures):
    starts = []
    return starts, lambda **kw: (starts.append(kw), futures[len(starts) - 1])[1]


def test_start_failure_is_non_modal_and_only_retries_on_explicit_request(qtbot):
    futures = [_failed_future("startup failed"), FakeFuture()]
    calls, start_engine = _start_sequence(futures)
    manager = _mgr(start_engine)
    failures = QSignalSpy(manager.startup_failed)
    manager.prewarm()
    _wait_state(qtbot, manager, MatlabEngineState.FAILED)
    assert manager.engine is None and failures.count() == 1
    manager.prewarm()
    assert len(calls) == 1
    manager.request_engine()
    qtbot.waitUntil(lambda: len(calls) == 2, timeout=1000)
    assert calls == [{"background": True}, {"background": True}]
    futures[1].complete, futures[1].value = True, FakeEngine()
    _wait_state(qtbot, manager, MatlabEngineState.READY)
    manager.shutdown()
    _wait_done(qtbot, manager)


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
    manager = _mgr(lambda **_kw: _complete(FinalizingFuture()))
    manager.prewarm()
    _wait_state(qtbot, manager, MatlabEngineState.FAILED if fails else MatlabEngineState.READY)
    qtbot.waitUntil(lambda: destroyed.is_set() and not manager._disposals, timeout=1000)
    assert destruction_threads and destruction_threads[0] != gui_thread and (manager.engine is None) is fails
    manager.shutdown()
    _wait_done(qtbot, manager)
    assert engine.quit_calls == (0 if fails else 1)


def test_shutdown_waits_for_completed_future_native_release_before_engine_quit(qtbot):
    release_started, release_future, engine = threading.Event(), threading.Event(), FakeEngine()

    class BlockingFinalizerFuture(FakeFuture):
        def result(self):
            return engine

        def __del__(self):
            release_started.set()
            assert release_future.wait(5), "test did not release fake future destructor"

    manager = _mgr(lambda **_kw: _complete(BlockingFinalizerFuture()))
    manager.prewarm()
    _wait_state(qtbot, manager, MatlabEngineState.READY)
    qtbot.waitUntil(release_started.is_set, timeout=1000)
    manager.shutdown()
    assert engine.quit_calls == 0 and not manager.shutdown_finished
    release_future.set()
    _wait_done(qtbot, manager)
    assert engine.quit_calls == 1


def test_ready_shutdown_is_off_gui_and_does_not_report_blocked_quit_complete(qtbot):
    gui_ident, (entered, release), quit_threads = get_ident(), make_gate(), []

    def quit_fn():
        quit_threads.append(get_ident())
        entered.set()
        if get_ident() != gui_ident:
            assert release.wait(5)

    manager = _mgr()
    manager._engine = SimpleNamespace(quit=quit_fn)
    manager._set_state(MatlabEngineState.READY)
    heartbeat = []
    QTimer.singleShot(0, lambda: heartbeat.append(True))
    try:
        manager.shutdown()
        qtbot.waitUntil(entered.is_set)
        assert quit_threads != [gui_ident] and not manager.shutdown_finished
        qtbot.waitUntil(lambda: heartbeat == [True])
        manager.shutdown()
        assert len(quit_threads) == 1
    finally:
        release.set()
    _wait_done(qtbot, manager, timeout=5000)
    assert manager.engine is None and manager.state is MatlabEngineState.SHUT_DOWN


@pytest.mark.parametrize("cancelled,error", [(True, False), (False, False), (False, True)])
def test_pending_startup_has_owned_late_result_and_explicit_completion(qtbot, caplog, cancelled, error):
    caplog.set_level(logging.INFO, logger="LabApp.matlab_engine")
    entered, release = make_gate()
    quits, result_calls = [], 0

    class Future:
        def done(self):
            return False

        def cancel(self):
            entered.set()
            assert release.wait(5)
            return cancelled

        def result(self):
            nonlocal result_calls
            result_calls += 1
            if error:
                raise RuntimeError("startup failed")
            return SimpleNamespace(quit=lambda: quits.append(get_ident()))

    manager = _mgr(lambda **_kw: Future())
    manager.prewarm()
    completed = QSignalSpy(manager.shutdown_complete)
    try:
        started = time.perf_counter()
        manager.shutdown()
        assert time.perf_counter() - started < 0.2
        qtbot.waitUntil(entered.is_set)
        assert (
            not manager.shutdown_finished and not manager.polling and manager.state is MatlabEngineState.SHUTTING_DOWN
        )
        assert not manager._startup_disposal_thread.daemon and completed.count() == 0
        manager.shutdown()
    finally:
        release.set()
    _wait_done(qtbot, manager, timeout=5000)
    assert completed.count() == 1 and result_calls == (0 if cancelled else 1)
    assert len(quits) == (0 if cancelled or error else 1) and manager.state is MatlabEngineState.SHUT_DOWN
    if cancelled:
        assert "MATLAB startup cancellation returned True after" in caplog.text
    elif error:
        assert "MATLAB startup disposal completed with exception" in caplog.text


def test_starting_shutdown_does_not_wait_for_blocking_result_and_disposes_engine_once(qtbot, caplog):
    caplog.set_level(logging.INFO, logger="LabApp.matlab_engine")
    future, engine = ControlledFuture(cancel_result=False, block_result=True), FakeEngine()
    future.value = engine
    manager = _mgr(lambda **_kw: future)
    manager.prewarm()
    started = time.perf_counter()
    manager.shutdown()
    assert time.perf_counter() - started < 0.2 and future.result_started.wait(1)
    disposal_thread = manager._startup_disposal_thread
    manager.shutdown()
    assert manager._startup_disposal_thread is disposal_thread
    assert future.cancel_calls == 1 and future.result_calls == 1 and engine.quit_calls == 0

    future.release_result.set()
    disposal_thread.join(timeout=1)
    assert not disposal_thread.is_alive()
    _wait_done(qtbot, manager, timeout=5000)
    assert engine.quit_calls == 1 and manager.state is MatlabEngineState.SHUT_DOWN
    assert "Waiting for in-progress MATLAB startup to finish before disposal." in caplog.text
    assert "Late MATLAB startup disposed after" in caplog.text


def test_quit_failure_retains_engine_and_reports_failure_once(qtbot):
    engine = SimpleNamespace(quit=lambda: (_ for _ in ()).throw(RuntimeError("quit rejected")))
    manager = _mgr()
    manager._engine = engine
    manager._set_state(MatlabEngineState.READY)
    failures, completed = QSignalSpy(manager.shutdown_failed), QSignalSpy(manager.shutdown_complete)
    manager.shutdown()
    qtbot.waitUntil(lambda: failures.count() == 1)
    manager.shutdown()
    assert manager.state is MatlabEngineState.SHUTDOWN_FAILED and not manager.shutdown_finished
    assert completed.count() == 0 and manager._failed_disposals[0].engine is engine
    manager.deleteLater()


def test_starting_disposal_never_emits_qt_callbacks_after_owner_destroyed(qtbot, monkeypatch):
    future, engine = ControlledFuture(cancel_result=False, block_result=True), FakeEngine()
    future.value = engine
    _patch_plotwidget_matlab(monkeypatch, lambda **_kwargs: future)
    widget = PlotWidget(ScanSettings())
    manager = widget.matlab_engine_manager
    manager.prewarm()
    state_changes = QSignalSpy(manager.state_changed)

    widget.cleanup()
    assert future.result_started.wait(1)
    changes_after_shutdown = state_changes.count()
    widget.deleteLater()
    _clear_deferred()
    assert not shiboken6.isValid(widget) and not shiboken6.isValid(manager)

    future.release_result.set()
    manager._startup_disposal_thread.join(timeout=1)
    assert not manager._startup_disposal_thread.is_alive()
    assert engine.quit_calls == 1 and state_changes.count() == changes_after_shutdown


# --- PlotWidget & MainWindow MATLAB integration ---


def _wait_fig_thread_cleared(qtbot, widget, fig_thread) -> None:
    qtbot.waitUntil(lambda: widget.matlab_save_thread is None, timeout=1000)
    assert widget.matlab_save_worker is None
    _clear_deferred()
    assert not shiboken6.isValid(fig_thread)


def test_plotwidget_clears_finished_thread_refs_and_starts_later_fig_thread(qtbot, monkeypatch):
    _patch_plotwidget_matlab(monkeypatch, lambda **_kw: None)
    widget = PlotWidget(ScanSettings())
    qtbot.addWidget(widget)
    thread, worker = QThread(widget), FinishedWorker()
    widget.matlab_save_thread, widget.matlab_save_worker = thread, worker
    worker.moveToThread(thread)
    retire_worker_on_thread_finish(thread, worker)
    worker.finished_saving.connect(thread.quit)
    thread.started.connect(worker.run)
    thread.finished.connect(lambda t=thread, w=worker: widget._matlab_save_thread_finished.emit(t, w))
    thread.finished.connect(thread.deleteLater)
    thread.start()
    _wait_fig_thread_cleared(qtbot, widget, thread)
    assert not shiboken6.isValid(worker)

    monkeypatch.setattr(
        plot_widgets.QMetaObject,
        "invokeMethod",
        lambda target, *_a: QTimer.singleShot(0, lambda: target.finished_saving.emit("fig", True, "scan.fig")) or True,
    )
    monkeypatch.setattr(plot_widgets.QMessageBox, "information", lambda *_a: None)
    widget.matlab_engine_manager._engine = FakeEngine()
    widget.matlab_engine_manager._set_state(MatlabEngineState.READY)
    fig_threads = []
    for filename in ("first.fig", "second.fig"):
        widget.pending_saves, widget.saved_files_list, widget.error_list, widget._completion_reported = 1, [], [], False
        widget._pending_matlab_fig = ("payload", filename, "title", "x", "y")
        widget._start_pending_matlab_fig()
        fig_threads.append(widget.matlab_save_thread)
        _wait_fig_thread_cleared(qtbot, widget, widget.matlab_save_thread)
    assert fig_threads[1] is not fig_threads[0]
    widget.cleanup()
    _wait_done(qtbot, widget)


def test_plotwidget_cleanup_tolerates_deleted_qthread_and_always_shuts_manager(qtbot):
    widget = PlotWidget(ScanSettings())
    qtbot.addWidget(widget)
    thread, worker = QThread(widget), QObject()
    thread.start()
    thread.quit()
    assert thread.wait(1000)
    thread.deleteLater()
    worker.deleteLater()
    _clear_deferred()
    assert not shiboken6.isValid(thread) and not shiboken6.isValid(worker)
    widget.matlab_save_thread, widget.matlab_save_worker = thread, worker
    shutdown_calls, orig_shutdown = [], widget.matlab_engine_manager.shutdown
    widget.matlab_engine_manager.shutdown = lambda: (shutdown_calls.append(True), orig_shutdown())[1]
    widget.cleanup()
    widget.cleanup()
    assert shutdown_calls == [True] and widget.matlab_save_thread is None and widget.matlab_save_worker is None


def test_plotwidget_cleanup_retains_active_thread_until_retirement(qtbot):
    widget = PlotWidget(ScanSettings())
    qtbot.addWidget(widget)
    thread, worker = QThread(widget), QObject()
    worker.moveToThread(thread)
    retire_worker_on_thread_finish(thread, worker)
    thread.finished.connect(lambda: widget._matlab_save_thread_finished.emit(thread, worker))
    widget.matlab_save_thread, widget.matlab_save_worker = thread, worker
    thread.start()
    try:
        widget.cleanup()
        assert widget.matlab_save_thread is thread and not widget.shutdown_finished and not widget.close()
    finally:
        thread.quit()
        _wait_done(qtbot, widget, timeout=5000)


def _reset_matlab_plot_widget(widget: PlotWidget) -> PlotWidget:
    assert widget.output_power_viewbox is None
    reset_plot_widget(widget)
    widget._fig_engine_lease = None
    for a in ("_cleaned_up", "_matlab_shutdown_requested", "_cleanup_complete", "_pending_cleanup_widget_close"):
        setattr(widget, a, False)
    mgr = widget.matlab_engine_manager
    for timer in (mgr._prewarm_timer, mgr._poll_timer, mgr._disposal_timer):
        if timer is not None:
            timer.stop()
    mgr._disposals.clear()
    mgr._failed_disposals.clear()
    mgr._engine_users, mgr._future, mgr._engine = 0, None, None
    for a in ("_retire_engine_requested", "_restart_requested", "_shutdown", "_shutdown_complete"):
        setattr(mgr, a, False)
    mgr._available, mgr._start_engine, mgr._state = True, plot_widgets._start_matlab_for_plot, MatlabEngineState.IDLE
    if mgr._poll_timer is not None:
        mgr._poll_timer.setInterval(5)
    mgr._disposal_timer.setInterval(5)
    return widget


@pytest.fixture(scope="module")
def shared_matlab_plot_widget(qapp):
    prev_roots = native_window_roots(qapp)
    manager = _mgr(plot_widgets._start_matlab_for_plot)
    widget = PlotWidget(ScanSettings(), matlab_engine_manager=manager)
    manager.setParent(widget)
    try:
        yield widget
    finally:
        _reset_matlab_plot_widget(widget)
        cleanup_module_widget(widget, qapp, prev_roots)


def test_matlab_status_persists_for_long_startup_states(monkeypatch, shared_matlab_plot_widget):
    widget = _reset_matlab_plot_widget(shared_matlab_plot_widget)
    widget._status_clear_timer.start(1000)

    widget._on_matlab_engine_state_changed(MatlabEngineState.STARTING)
    assert widget.matlab_status_label.text() == "MATLAB Starting…" and not widget._status_clear_timer.isActive()

    monkeypatch.setattr(widget.matlab_engine_manager, "request_engine", lambda: MatlabEngineState.STARTING)
    widget._queue_matlab_fig(("payload", "scan.fig", "title", "x", "y"))
    assert widget.matlab_status_label.text() == "Waiting for MATLAB…" and not widget._status_clear_timer.isActive()

    widget._set_matlab_status("Restarting MATLAB…", persistent=True)
    assert not widget._status_clear_timer.isActive()

    for trigger, expected in [
        (widget._on_matlab_engine_ready, "MATLAB Ready"),
        (lambda: widget._on_matlab_engine_startup_failed("startup failed"), "MATLAB Start Failed"),
    ]:
        widget._pending_matlab_fig = None
        trigger()
        assert widget.matlab_status_label.text() == expected and widget._status_clear_timer.isActive()


def test_plotwidget_queues_fig_while_starting_and_reuses_ready_engine(qtbot, monkeypatch, shared_matlab_plot_widget):
    future, starts, started_saves = FakeFuture(), [], []
    _patch_plotwidget_matlab(monkeypatch, lambda **kw: starts.append(kw) or future)
    widget = _reset_matlab_plot_widget(shared_matlab_plot_widget)
    monkeypatch.setattr(widget, "_start_pending_matlab_fig", lambda: started_saves.append(widget._pending_matlab_fig))
    request = ("payload", "scan.fig", "title", "x", "y")

    widget._queue_matlab_fig(request)
    assert widget.matlab_engine_manager.state is MatlabEngineState.STARTING and widget.pending_saves == 1
    assert widget._pending_matlab_fig == request and widget.matlab_status_label.text() == "Waiting for MATLAB…"
    assert starts == [{"background": True}]
    future.value, future.complete = FakeEngine(), True
    _wait_state(qtbot, widget.matlab_engine_manager, MatlabEngineState.READY)
    assert started_saves == [request]
    widget._pending_matlab_fig = None
    widget._queue_matlab_fig(("payload-2", "scan2.fig", "title", "x", "y"))
    assert started_saves[-1][1] == "scan2.fig" and starts == [{"background": True}]
    widget.cleanup()
    _wait_done(qtbot, widget)


def test_failed_prewarm_retries_only_for_fig_and_keeps_request(qtbot, monkeypatch, shared_matlab_plot_widget):
    retry = FakeFuture()
    starts, start_engine = _start_sequence([_failed_future("first startup failed"), retry])
    _patch_plotwidget_matlab(monkeypatch, start_engine)
    widget = _reset_matlab_plot_widget(shared_matlab_plot_widget)
    started_saves, warnings = [], []
    monkeypatch.setattr(widget, "_start_pending_matlab_fig", lambda: started_saves.append(widget._pending_matlab_fig))
    monkeypatch.setattr(plot_widgets.QMessageBox, "warning", lambda *a: warnings.append(a[-1]))

    widget.matlab_engine_manager.prewarm()
    _wait_state(qtbot, widget.matlab_engine_manager, MatlabEngineState.FAILED)
    assert warnings == []
    request = ("payload", "scan.fig", "title", "x", "y")
    widget._queue_matlab_fig(request)
    qtbot.waitUntil(lambda: len(starts) == 2, timeout=1000)
    assert starts == [{"background": True}, {"background": True}]
    assert widget.matlab_engine_manager.state is MatlabEngineState.STARTING
    assert widget._pending_matlab_fig == request and widget.pending_saves == 1

    retry.value, retry.complete = FakeEngine(), True
    _wait_state(qtbot, widget.matlab_engine_manager, MatlabEngineState.READY)
    assert started_saves == [request] and warnings == []
    widget.cleanup()
    _wait_done(qtbot, widget)


def test_failed_explicit_fig_retry_reports_error_and_finishes_pending(qtbot, monkeypatch, shared_matlab_plot_widget):
    starts, start_engine = _start_sequence([_failed_future("background failed"), _failed_future("retry failed")])
    _patch_plotwidget_matlab(monkeypatch, start_engine)
    widget = _reset_matlab_plot_widget(shared_matlab_plot_widget)
    warnings = []
    monkeypatch.setattr(plot_widgets.QMessageBox, "warning", lambda *a: warnings.append(a[-1]))
    widget.matlab_engine_manager.prewarm()
    _wait_state(qtbot, widget.matlab_engine_manager, MatlabEngineState.FAILED)
    widget._queue_matlab_fig(("payload", "scan.fig", "title", "x", "y"))
    qtbot.waitUntil(lambda: widget.pending_saves == 0, timeout=1000)
    assert (
        starts == [{"background": True}, {"background": True}]
        and widget.matlab_engine_manager.state is MatlabEngineState.FAILED
    )
    assert widget._pending_matlab_fig is None and warnings and "retry failed" in warnings[0]
    widget.cleanup()
    _wait_done(qtbot, widget)


def test_unhealthy_ready_engine_retries_without_losing_fig_request(qtbot, monkeypatch, shared_matlab_plot_widget):
    future, starts, restarted = FakeFuture(), [], []
    _patch_plotwidget_matlab(monkeypatch, lambda **kw: starts.append(kw) or future)
    widget = _reset_matlab_plot_widget(shared_matlab_plot_widget)
    widget.matlab_engine_manager._engine = FakeEngine()
    widget.matlab_engine_manager._set_state(MatlabEngineState.READY)
    request = ("payload", "scan.fig", "title", "x", "y")
    widget._pending_matlab_fig, widget.pending_saves = request, 1
    monkeypatch.setattr(widget, "_start_pending_matlab_fig", lambda: restarted.append(request))

    widget._handle_matlab_engine_unhealthy("unresponsive")
    assert widget.matlab_engine_manager.state is MatlabEngineState.STARTING and widget._pending_matlab_fig == request
    qtbot.waitUntil(lambda: starts == [{"background": True}])
    future.value, future.complete = FakeEngine(), True
    _wait_state(qtbot, widget.matlab_engine_manager, MatlabEngineState.READY)
    assert restarted == [request]
    widget.cleanup()
    _wait_done(qtbot, widget)


def _matlab_mw(qtbot, monkeypatch, *, stub_monitor_thread: bool):
    return build_test_mainwindow(
        qtbot,
        monkeypatch,
        config=make_in_memory_config(ct400_backend="simulation"),
        disable_lazy_init=True,
        stub_histogram=True,
        stub_log_console=True,
        stub_monitor_thread=stub_monitor_thread,
        stub_vimba=False,
    )


@pytest.mark.parametrize("main_window", [False, True])
def test_close_during_fig_export_waits_for_worker_before_engine_quit(qtbot, monkeypatch, main_window):
    entered, release = make_gate()
    events, dialogs = [], []
    for method in ("warning", "information", "critical"):
        monkeypatch.setattr(plot_widgets.QMessageBox, method, lambda *a: dialogs.append(a))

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
            assert widget._fig_engine_lease is None and events[-1] == "figure-closed"
            events.append("engine-quit")

    _patch_plotwidget_matlab(monkeypatch, lambda **_kw: None, double=lambda data: data)
    if main_window:
        owner = _matlab_mw(qtbot, monkeypatch, stub_monitor_thread=False)
        widget = owner.plot_widget
    else:
        owner = widget = PlotWidget(ScanSettings())
        qtbot.addWidget(owner)
    widget.matlab_engine_manager._engine = Engine()
    widget.matlab_engine_manager._set_state(MatlabEngineState.READY)
    payload = plot_widgets.PreparedMatlabFigPayload(
        np.array([1550.0, 1551.0]),
        (plot_widgets.PreparedMatlabFigTrace("Det 1", np.array([-1.0, -2.0]), (0.0, 0.0, 1.0)),),
    )
    widget._queue_matlab_fig((payload, "fake.fig", "Fake", "x", "y"))
    qtbot.waitUntil(entered.is_set)
    thread, worker = widget.matlab_save_thread, widget.matlab_save_worker
    forbidden_calls = []
    monkeypatch.setattr(thread, "terminate", lambda: forbidden_calls.append("terminate"))
    owner.show()
    monitor_entered, monitor_release = make_gate()
    camera = None
    try:
        if main_window:
            device = DummyCT400(scan_duration=0)
            owner._on_ct400_initialized(device)
            owner.is_ct400_connected_state = True
            monitor = owner.histogram_control
            monitor.wavelength_input.setText("1550")
            monitor.laser_power.setText("1")
            monkeypatch.setattr(
                device, "get_all_powers", lambda: (monitor_entered.set(), monitor_release.wait(5), PowerData(1, {}))[2]
            )
            monitor._start_monitoring()
            monitor.timer.stop()
            monitor._request_power_fetch_from_worker()
            qtbot.waitUntil(monitor_entered.is_set)
            cfg = CameraConfig(identifier="overlap", name="Overlap", backend="simulation")
            camera = FastSimulatedCamera("overlap", width=8, height=8)
            panel = owner._create_camera_panel(None, cfg)
            owner.camera_layout.addWidget(panel)
            panel.set_camera(camera)
            owner.camera_panels[cfg.identifier], owner.cameras[len(owner.cameras) :] = panel, [camera]
            assert camera.open()
        assert not owner.close() and not owner.close()
        widget.matlab_engine_manager.shutdown()
        assert not widget.shutdown_finished and not widget.matlab_engine_manager.shutdown_finished
        assert widget.matlab_save_worker is worker and thread.isRunning() and events == ["save-started"]
        heartbeat = []
        QTimer.singleShot(0, lambda: heartbeat.append(True))
        qtbot.waitUntil(lambda: heartbeat == [True])
        if camera is not None:
            qtbot.waitUntil(lambda: camera._frame_count >= 2)
            assert camera.is_streaming and owner.histogram_control.power_fetch_thread.isRunning()
    finally:
        monitor_release.set()
        release.set()
        _wait_done(qtbot, widget, timeout=5000)
    assert forbidden_calls == [] and dialogs == []
    assert events == ["save-started", "save-returned", "figure-closed", "engine-quit"]
    if main_window:
        qtbot.waitUntil(lambda: owner._shutdown_complete)
        assert not camera.is_streaming
    assert owner.close()


@pytest.mark.parametrize("starting", [False, True])
def test_mainwindow_defers_during_startup_or_blocked_engine_quit(qtbot, monkeypatch, starting):
    monkeypatch.setitem(MatlabEngineManager.__init__.__kwdefaults__, "poll_interval_ms", 5)
    window = _matlab_mw(qtbot, monkeypatch, stub_monitor_thread=True)
    manager = window.matlab_engine_manager

    def _assert_no_ui():
        assert window._plot_widget is None and window._control_panel is None
        assert window.findChildren(MatlabEngineManager) == [manager]

    _assert_no_ui()
    entered, release = make_gate()
    calls, engines = [], []

    def _quit(eng):
        eng.quit_calls += 1
        if not starting:
            entered.set()
            assert release.wait(5)
        calls.append("quit")

    def _make_engine():
        eng = SimpleNamespace(quit_calls=0)
        eng.quit = lambda e=eng: _quit(e)
        engines.append(eng)
        return eng

    class Future:
        def cancel(self):
            return False

        def result(self):
            entered.set()
            assert release.wait(5)
            return _make_engine()

    manager._available = True
    manager._start_engine = lambda **_kw: calls.append("start") or Future()
    if starting:
        manager._set_state(MatlabEngineState.IDLE)
        manager.prewarm()
    else:
        manager._engine = _make_engine()
        manager._set_state(MatlabEngineState.READY)
    window.show()
    try:
        assert not window.close()
        qtbot.waitUntil(entered.is_set)
        assert window.isVisible() and not window._shutdown_complete and not manager.shutdown_finished
        manager.ready.emit()
        manager.startup_failed.emit("late startup signal")
        manager.request_engine()
        assert calls == (["start"] if starting else [])
        _assert_no_ui()
    finally:
        release.set()
        qtbot.waitUntil(lambda: window._shutdown_complete)
    assert calls == (["start", "quit"] if starting else ["quit"])
    _assert_no_ui()
    assert len(engines) == 1 and engines[0].quit_calls == 1
