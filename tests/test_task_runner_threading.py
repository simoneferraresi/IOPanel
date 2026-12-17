"""TaskRunner threading/lifecycle guarantees and ExportTaskLifecycle 3-gate state machine tests."""

from __future__ import annotations

import threading

import pytest
import shiboken6
from PySide6.QtCore import QCoreApplication, QEvent, QMetaObject, QObject, Qt, QThread, Signal, Slot
from PySide6.QtTest import QSignalSpy

from logic.export_task_lifecycle import ExportTaskLifecycle
from logic.task_runner import BaseWorker, TaskRunner


class _ProbeWorker(BaseWorker):
    entered = Signal(object, object, int, str)
    service_stopped = Signal(object, object, int)

    def __init__(self, gate: threading.Event | None = None) -> None:
        super().__init__()
        self.gate = gate
        self.run_count = 0

    @Slot()
    def run(self) -> None:
        self.run_count += 1
        current = QThread.currentThread()
        self.entered.emit(current, self.thread(), threading.get_ident(), current.objectName())
        if self.gate is not None:
            self.gate.wait(timeout=3)
        self.finished.emit()

    @Slot()
    def stop_service(self) -> None:
        self.service_stopped.emit(QThread.currentThread(), self.thread(), threading.get_ident())
        self.finished.emit()


def test_worker_run_affinity_and_duplicate_start_idempotency(qapp, qtbot) -> None:
    before = set(qapp.findChildren(TaskRunner))
    gui_thread, gui_ident = qapp.thread(), threading.get_ident()
    worker = _ProbeWorker()
    entered, task = QSignalSpy(worker.entered), TaskRunner(worker, auto_start_run=True)
    task.worker_thread.setObjectName("task-runner-execution-probe")
    assert isinstance(task.worker_thread, QThread) and isinstance(task.thread(), QThread)
    assert task.thread().objectName() != "task-runner-execution-probe"
    stopped = QSignalSpy(task.stopped)

    task.start()
    task.start()  # Duplicate start is a no-op (PR-14 / QT-010).
    qtbot.waitUntil(lambda: entered.count() == 1, timeout=2000)
    current_thread, worker_thread, python_ident, thread_name = entered.at(0)
    assert current_thread == worker_thread == task.worker_thread
    assert current_thread != gui_thread and python_ident != gui_ident and thread_name == "task-runner-execution-probe"
    qtbot.waitUntil(lambda: stopped.count() == 1 and not shiboken6.isValid(task), timeout=3000)
    assert worker.run_count == 1 and set(qapp.findChildren(TaskRunner)) == before


def test_worker_finished_precedes_thread_finished_and_immediate_quit_needs_no_gui_events(qtbot) -> None:
    gate = threading.Event()
    worker = _ProbeWorker(gate)
    entered, worker_finished, task = QSignalSpy(worker.entered), QSignalSpy(worker.finished), TaskRunner(worker)
    thread_done = QSignalSpy(task.worker_thread.finished)
    task.start()
    qtbot.waitUntil(lambda: entered.count() == 1, timeout=2000)
    assert worker_finished.count() == 0 and thread_done.count() == 0
    gate.set()
    qtbot.waitUntil(lambda: worker_finished.count() == 1 and thread_done.count() == 1, timeout=2000)

    run_returned = threading.Event()

    class ImmediateWorker(BaseWorker):
        @Slot()
        def run(self) -> None:
            self.finished.emit()
            run_returned.set()

    imm_task = TaskRunner(ImmediateWorker())
    imm_done = QSignalSpy(imm_task.worker_thread.finished)
    imm_task.start()
    assert run_returned.wait(timeout=2)
    terminated_without_gui_events = imm_task.worker_thread.wait(2000)
    if not terminated_without_gui_events:
        qtbot.waitUntil(lambda: imm_done.count() == 1, timeout=2000)
    assert terminated_without_gui_events, "QThread.quit depended on GUI event processing"
    assert imm_done.count() == 1
    QCoreApplication.instance().processEvents()


def test_auto_start_run_false_service_worker_and_duplicate_start_idempotency(qapp, qtbot) -> None:
    before = set(qapp.findChildren(TaskRunner))
    worker = _ProbeWorker()
    started, service_stopped = QSignalSpy(worker.entered), QSignalSpy(worker.service_stopped)
    task = TaskRunner(worker, auto_start_run=False)
    thread_started, stopped = QSignalSpy(task.worker_thread.started), QSignalSpy(task.stopped)
    task.start()
    task.start()
    qtbot.waitUntil(lambda: thread_started.count() == 1, timeout=2000)
    assert worker.run_count == 0 and started.count() == 0
    QMetaObject.invokeMethod(worker, "stop_service", Qt.ConnectionType.QueuedConnection)
    qtbot.waitUntil(lambda: service_stopped.count() == 1, timeout=2000)
    current, affinity, python_ident = service_stopped.at(0)
    assert current == affinity == task.worker_thread and python_ident != threading.get_ident()
    qtbot.waitUntil(lambda: stopped.count() == 1 and not shiboken6.isValid(task), timeout=3000)
    assert worker.run_count == 0 and set(qapp.findChildren(TaskRunner)) == before


def test_stop_nonblocking_and_unstarted_stop_deletes_without_qapp_leak(qapp, qtbot, monkeypatch) -> None:
    # 1) Active stop() never blocks on worker_thread.wait().
    gate = threading.Event()
    worker = _ProbeWorker(gate)
    task = TaskRunner(worker)
    entered, done = QSignalSpy(worker.entered), QSignalSpy(task.worker_thread.finished)
    task.start()
    qtbot.waitUntil(lambda: entered.count() == 1)
    monkeypatch.setattr(
        task.worker_thread, "wait", lambda *_a: (_ for _ in ()).throw(AssertionError("TaskRunner.stop must not wait"))
    )
    try:
        task.stop()
        task.stop()
        assert task.worker_thread.isRunning() and task.parent() is not None and done.count() == 0
    finally:
        monkeypatch.undo()
        gate.set()
        qtbot.waitUntil(lambda: done.count() == 1)

    # 2) Unstarted stop() is idempotent, blocks late start(), deletes runner/worker, and tolerates slot deleteLater().
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    qapp.processEvents()
    before = set(qapp.findChildren(TaskRunner))
    u_worker = _ProbeWorker()
    runner = TaskRunner(u_worker, auto_start_run=False)
    stopped = QSignalSpy(runner.stopped)
    assert runner in qapp.findChildren(TaskRunner)
    runner.stop()
    runner.stop()
    runner.start()
    assert stopped.count() == 1 and u_worker.run_count == 0 and not runner.worker_thread.isRunning()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    qapp.processEvents()
    qtbot.waitUntil(lambda: not shiboken6.isValid(runner), timeout=3000)
    assert not shiboken6.isValid(u_worker) and set(qapp.findChildren(TaskRunner)) == before

    slot_runner = TaskRunner(_ProbeWorker(), auto_start_run=False)
    observed: list[QThread] = []
    slot_runner.stopped.connect(lambda: (observed.append(slot_runner.worker_thread), slot_runner.deleteLater()))
    slot_runner.stop()
    assert len(observed) == 1
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    qapp.processEvents()
    qtbot.waitUntil(lambda: not shiboken6.isValid(slot_runner), timeout=3000)


class _ThreadFinishedObserver(QObject):
    def __init__(self, expected_thread: QThread) -> None:
        super().__init__()
        self._expected_thread = expected_thread
        self.called = self.sender_is_thread = self.thread_valid_in_slot = False

    @Slot()
    def on_thread_finished(self) -> None:
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.called = True
        self.sender_is_thread = self.sender() is self._expected_thread
        self.thread_valid_in_slot = shiboken6.isValid(self._expected_thread)


def test_finished_slot_connected_before_start_runs_before_thread_delete_later(qapp, qtbot) -> None:
    before = set(qapp.findChildren(TaskRunner))
    task = TaskRunner(_ProbeWorker(), auto_start_run=True)
    thread = task.worker_thread
    observer = _ThreadFinishedObserver(thread)
    thread.finished.connect(lambda: QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete))
    thread.finished.connect(observer.on_thread_finished)
    task.start()
    qtbot.waitUntil(lambda: observer.called, timeout=3000)
    assert observer.sender_is_thread is True and observer.thread_valid_in_slot is True
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    qapp.processEvents()
    qtbot.waitUntil(lambda: not shiboken6.isValid(thread) and not shiboken6.isValid(task), timeout=3000)
    assert set(qapp.findChildren(TaskRunner)) == before


# --- ExportTaskLifecycle 3-gate state machine (outcome / finished / destroyed) ---


def test_export_task_lifecycle_three_gates_busy_guard_and_id_matching() -> None:
    for order in (("outcome", "finished"), ("finished", "outcome")):
        for native_destroyed_first in (False, True):
            lifecycle = ExportTaskLifecycle[str](QObject())
            task = object()
            task_id = id(task)
            lifecycle.active_task, lifecycle.owned_tasks[task_id], lifecycle._idle_notified = task, task, False
            if native_destroyed_first:
                lifecycle.release_destroyed(task_id)
                assert lifecycle.busy and not lifecycle.take_idle_notification()
            for signal in order:
                if signal == "outcome":
                    lifecycle.set_outcome("saved")
                else:
                    lifecycle.set_thread_finished()
                if signal != order[-1]:
                    assert lifecycle.take_ready_result() is None and lifecycle.busy
                    assert not lifecycle.take_idle_notification()
            assert lifecycle.take_ready_result() == "saved" and lifecycle.take_ready_result() is None
            if not native_destroyed_first:
                assert lifecycle.busy and not lifecycle.take_idle_notification()
                lifecycle.release_destroyed(task_id)
            assert not lifecycle.busy and lifecycle.take_idle_notification() and not lifecycle.take_idle_notification()

    busy_lc = ExportTaskLifecycle[str](QObject())
    owned = object()
    busy_lc.owned_tasks[id(owned)] = owned
    with pytest.raises(RuntimeError, match="native export thread"):
        busy_lc.start(
            object(), on_outcome=lambda _v: None, on_thread_finished=lambda: None, on_destroyed=lambda _k: None
        )

    id_lc = ExportTaskLifecycle[str](QObject())
    active, tracked = object(), object()
    id_lc.active_task, id_lc.owned_tasks[id(tracked)], id_lc._idle_notified = active, tracked, False
    id_lc.set_outcome("ok")
    id_lc.set_thread_finished()
    assert id_lc.take_ready_result() == "ok"
    id_lc.release_destroyed(id(active))
    assert id_lc.busy and not id_lc.take_idle_notification()
    id_lc.release_destroyed(id(tracked))
    assert id_lc.take_idle_notification()
