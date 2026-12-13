from __future__ import annotations

import threading

import shiboken6
from PySide6.QtCore import QCoreApplication, QEvent, QMetaObject, QObject, Qt, QThread, Signal, Slot
from PySide6.QtTest import QSignalSpy

from logic.task_runner import BaseWorker, TaskRunner


class ThreadProbeWorker(BaseWorker):
    entered = Signal(object, object, int, str)
    service_stopped = Signal(object, object, int)

    def __init__(self, gate=None):
        super().__init__()
        self.gate = gate
        self.run_count = 0

    @Slot()
    def run(self):
        self.run_count += 1
        current = QThread.currentThread()
        affinity = self.thread()
        self.entered.emit(current, affinity, threading.get_ident(), current.objectName())
        if self.gate is not None:
            self.gate.wait(timeout=3)
        self.finished.emit()

    @Slot()
    def stop_service(self):
        self.service_stopped.emit(QThread.currentThread(), self.thread(), threading.get_ident())
        self.finished.emit()


def test_worker_run_executes_in_taskrunner_thread(qtbot):
    app = QCoreApplication.instance()
    gui_thread, gui_python_ident = app.thread(), threading.get_ident()
    worker = ThreadProbeWorker()
    entered, task = QSignalSpy(worker.entered), TaskRunner(worker)
    task.worker_thread.setObjectName("task-runner-execution-probe")
    assert isinstance(task.worker_thread, QThread) and isinstance(task.thread(), QThread)
    assert task.thread().objectName() != "task-runner-execution-probe"
    finished = QSignalSpy(task.worker_thread.finished)

    task.start()
    qtbot.waitUntil(lambda: entered.count() == 1, timeout=2000)
    current_thread, worker_thread, python_ident, thread_name = entered.at(0)
    assert current_thread == worker_thread == task.worker_thread
    assert current_thread != gui_thread and python_ident != gui_python_ident
    assert thread_name == "task-runner-execution-probe"
    qtbot.waitUntil(lambda: finished.count() == 1, timeout=2000)


def test_worker_finished_precedes_task_thread_finished(qtbot):
    gate = threading.Event()
    worker = ThreadProbeWorker(gate)
    entered, worker_finished, task = QSignalSpy(worker.entered), QSignalSpy(worker.finished), TaskRunner(worker)
    thread_done = QSignalSpy(task.worker_thread.finished)
    task.start()
    qtbot.waitUntil(lambda: entered.count() == 1, timeout=2000)
    assert worker_finished.count() == 0 and thread_done.count() == 0
    gate.set()
    qtbot.waitUntil(lambda: worker_finished.count() == 1 and thread_done.count() == 1, timeout=2000)


def test_immediate_worker_thread_quits_without_gui_event_processing(qtbot):
    run_returned = threading.Event()

    class ImmediateWorker(BaseWorker):
        @Slot()
        def run(self):
            self.finished.emit()
            run_returned.set()

    task = TaskRunner(ImmediateWorker())
    thread_finished = QSignalSpy(task.worker_thread.finished)
    task.start()
    assert run_returned.wait(timeout=2)
    terminated_without_gui_events = task.worker_thread.wait(2000)
    if not terminated_without_gui_events:
        qtbot.waitUntil(lambda: thread_finished.count() == 1, timeout=2000)
    assert terminated_without_gui_events, "QThread.quit depended on GUI event processing"
    assert thread_finished.count() == 1
    QCoreApplication.instance().processEvents()


def test_auto_start_run_false_keeps_worker_as_service(qtbot):
    worker = ThreadProbeWorker()
    started, service_stopped = QSignalSpy(worker.entered), QSignalSpy(worker.service_stopped)
    task = TaskRunner(worker, auto_start_run=False)
    thread_started, thread_finished = QSignalSpy(task.worker_thread.started), QSignalSpy(task.worker_thread.finished)
    task.start()
    qtbot.waitUntil(lambda: thread_started.count() == 1, timeout=2000)
    assert worker.run_count == 0 and started.count() == 0
    QMetaObject.invokeMethod(worker, "stop_service", Qt.ConnectionType.QueuedConnection)
    qtbot.waitUntil(lambda: service_stopped.count() == 1, timeout=2000)
    current, affinity, python_ident = service_stopped.at(0)
    assert current == affinity == task.worker_thread and python_ident != threading.get_ident()
    qtbot.waitUntil(lambda: thread_finished.count() == 1, timeout=2000)
    assert worker.run_count == 0


def test_stop_never_waits_for_blocked_worker_and_keeps_owner(qtbot, monkeypatch):
    gate = threading.Event()
    worker = ThreadProbeWorker(gate)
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


def test_stop_before_start_completes_once_and_prevents_late_run(qtbot):
    worker = ThreadProbeWorker()
    task = TaskRunner(worker)
    stopped = QSignalSpy(task.stopped)
    task.stop()
    task.stop()
    task.start()
    assert stopped.count() == 1 and not task.worker_thread.isRunning() and worker.run_count == 0
    task.deleteLater()


class _CountingWorker(BaseWorker):
    ran = Signal()
    service_pinged = Signal(int)

    def __init__(self) -> None:
        super().__init__()
        self.run_count = 0

    @Slot()
    def run(self) -> None:
        self.run_count += 1
        self.ran.emit()
        self.finished.emit()

    @Slot()
    def ping_and_finish(self) -> None:
        self.service_pinged.emit(threading.get_ident())
        self.finished.emit()


def test_unstarted_task_runner_stop_deletes_runner_and_prevents_qapp_leak(qapp, qtbot) -> None:
    before = set(qapp.findChildren(TaskRunner))
    worker = _CountingWorker()
    runner = TaskRunner(worker, auto_start_run=False)
    stopped = QSignalSpy(runner.stopped)
    assert runner in qapp.findChildren(TaskRunner)

    runner.stop()
    runner.stop()
    runner.start()
    assert stopped.count() == 1
    assert worker.run_count == 0
    assert not runner.worker_thread.isRunning()

    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    qapp.processEvents()
    qtbot.waitUntil(lambda: not shiboken6.isValid(runner), timeout=3000)
    assert not shiboken6.isValid(worker)
    assert set(qapp.findChildren(TaskRunner)) == before


def test_task_runner_duplicate_start_is_idempotent_and_runs_worker_once(qapp, qtbot) -> None:
    before = set(qapp.findChildren(TaskRunner))
    worker = _CountingWorker()
    runner = TaskRunner(worker, auto_start_run=True)
    stopped = QSignalSpy(runner.stopped)

    runner.start()
    runner.start()

    qtbot.waitUntil(lambda: stopped.count() == 1, timeout=3000)
    qtbot.waitUntil(lambda: not shiboken6.isValid(runner), timeout=3000)
    assert worker.run_count == 1
    assert set(qapp.findChildren(TaskRunner)) == before


def test_task_runner_duplicate_start_on_service_worker_starts_single_thread(qapp, qtbot) -> None:
    before = set(qapp.findChildren(TaskRunner))
    worker = _CountingWorker()
    runner = TaskRunner(worker, auto_start_run=False)
    pinged = QSignalSpy(worker.service_pinged)
    stopped = QSignalSpy(runner.stopped)

    runner.start()
    runner.start()
    QMetaObject.invokeMethod(worker, "ping_and_finish", Qt.ConnectionType.QueuedConnection)

    qtbot.waitUntil(lambda: pinged.count() == 1, timeout=3000)
    qtbot.waitUntil(lambda: stopped.count() == 1, timeout=3000)
    qtbot.waitUntil(lambda: not shiboken6.isValid(runner), timeout=3000)
    assert pinged.at(0)[0] != threading.get_ident()
    assert worker.run_count == 0
    assert set(qapp.findChildren(TaskRunner)) == before


def test_unstarted_stop_tolerates_slot_deleting_runner(qapp, qtbot) -> None:
    worker = _CountingWorker()
    runner = TaskRunner(worker, auto_start_run=False)
    observed: list[QThread] = []

    def _on_stopped() -> None:
        observed.append(runner.worker_thread)
        runner.deleteLater()

    runner.stopped.connect(_on_stopped)
    runner.stop()
    assert len(observed) == 1
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    qapp.processEvents()
    qtbot.waitUntil(lambda: not shiboken6.isValid(runner), timeout=3000)


class _ThreadFinishedObserver(QObject):
    def __init__(self, expected_thread: QThread) -> None:
        super().__init__()
        self._expected_thread = expected_thread
        self.called = False
        self.sender_is_thread = False
        self.thread_valid_in_slot = False

    @Slot()
    def on_thread_finished(self) -> None:
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.called = True
        self.sender_is_thread = self.sender() is self._expected_thread
        self.thread_valid_in_slot = shiboken6.isValid(self._expected_thread)


def test_finished_slot_connected_before_start_runs_before_thread_delete_later(qapp, qtbot) -> None:
    before = set(qapp.findChildren(TaskRunner))
    worker = _CountingWorker()
    task = TaskRunner(worker, auto_start_run=True)
    thread = task.worker_thread
    observer = _ThreadFinishedObserver(thread)

    def _flush_deferred_delete() -> None:
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    task.worker_thread.finished.connect(_flush_deferred_delete)
    task.worker_thread.finished.connect(observer.on_thread_finished)
    task.start()

    qtbot.waitUntil(lambda: observer.called, timeout=3000)
    assert observer.sender_is_thread is True
    assert observer.thread_valid_in_slot is True

    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    qapp.processEvents()
    qtbot.waitUntil(lambda: not shiboken6.isValid(thread), timeout=3000)
    qtbot.waitUntil(lambda: not shiboken6.isValid(task), timeout=3000)
    assert set(qapp.findChildren(TaskRunner)) == before
