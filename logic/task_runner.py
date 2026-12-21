"""Managed Qt worker thread runner with declarative wiring and safe retirement."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Protocol, overload

from PySide6.QtCore import QCoreApplication, QMetaObject, QObject, Qt, QThread, Signal, SignalInstance, Slot
from shiboken6 import isValid

from logic.qt_worker_lifecycle import retire_worker_on_thread_finish

logger = logging.getLogger("LabApp.TaskRunner")

__all__ = [
    "DEFAULT_TASK_WIRING",
    "BaseWorker",
    "TaskRunner",
    "TaskWiring",
    "WorkerProtocol",
]


class WorkerProtocol(Protocol):
    """Structural contract for ``QObject`` workers driven by ``TaskRunner``."""

    @property
    def finished(self) -> SignalInstance: ...

    @property
    def error(self) -> SignalInstance: ...

    def run(self) -> None: ...

    def parent(self) -> QObject | None: ...

    def setParent(self, parent: QObject | None, /) -> None: ...

    def moveToThread(self, thread: QThread, /) -> bool: ...

    def thread(self) -> QThread: ...

    def metaObject(self) -> QMetaObject: ...


@dataclass(frozen=True, slots=True)
class TaskWiring:
    """Declarative slot and signal names connecting a worker to ``TaskRunner``."""

    entry_slot: str = "run"
    auto_quit_signal: str | None = "finished"
    error_signal: str | None = "error"


DEFAULT_TASK_WIRING = TaskWiring()


def _validate_unstarted_parent(unstarted_parent: QObject | None, app: QCoreApplication | None) -> QObject | None:
    if unstarted_parent is None:
        return app
    if not isinstance(unstarted_parent, QObject):
        raise TypeError(f"unstarted_parent must be a QObject or None, got {type(unstarted_parent).__name__}.")
    if not isValid(unstarted_parent):
        raise RuntimeError("unstarted_parent native QObject has already been destroyed.")
    if app is not None and unstarted_parent.thread() is not app.thread():
        raise RuntimeError("unstarted_parent must live on the QCoreApplication GUI thread.")
    return unstarted_parent


def _resolve_worker_signal(worker: QObject, signal_name: str | None, *, role: str) -> SignalInstance | None:
    if signal_name is None:
        return None
    if not isinstance(signal_name, str) or not signal_name:
        raise TypeError(f"{role} must be a non-empty Qt signal name or None.")
    signal = getattr(worker, signal_name, None)
    if not isinstance(signal, SignalInstance):
        raise TypeError(f"Worker {type(worker).__name__} has no Qt SignalInstance named {signal_name!r}.")
    return signal


def _validate_entry_slot(worker: QObject, entry_slot: str, *, auto_start_run: bool) -> None:
    if not isinstance(entry_slot, str):
        raise TypeError(f"entry_slot must be a string, got {type(entry_slot).__name__}.")
    if not entry_slot:
        raise ValueError("entry_slot must be a non-empty Qt slot name.")
    if auto_start_run and worker.metaObject().indexOfSlot(f"{entry_slot}()") < 0:
        raise ValueError(f"Worker {type(worker).__name__} has no zero-argument @Slot() named {entry_slot!r}.")


class BaseWorker(QObject):
    """Standard interface for background workers managed by ``TaskRunner``."""

    finished = Signal()
    error = Signal(str)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)

    @Slot()
    def run(self) -> None:
        """Main entry point for one-shot background tasks."""


class TaskRunner(QObject):
    """Manage the lifecycle of a ``QThread`` and its ``QObject`` worker."""

    # Signal to re-emit errors from the worker to the main thread convenience.
    error_occurred = Signal(str)
    stopped = Signal()

    @overload
    def __init__(
        self,
        worker: BaseWorker | WorkerProtocol,
        auto_start_run: bool = True,
        *,
        unstarted_parent: QObject | None = None,
        thread_name: str | None = None,
    ) -> None: ...

    @overload
    def __init__(
        self,
        worker: QObject,
        auto_start_run: bool = True,
        *,
        unstarted_parent: QObject | None = None,
        thread_name: str | None = None,
        wiring: TaskWiring,
    ) -> None: ...

    def __init__(
        self,
        worker: BaseWorker | WorkerProtocol | QObject,
        auto_start_run: bool = True,
        *,
        unstarted_parent: QObject | None = None,
        thread_name: str | None = None,
        wiring: TaskWiring = DEFAULT_TASK_WIRING,
    ) -> None:
        """Configure a worker and its dedicated ``QThread`` without starting it.

        All input validation executes before ``super().__init__`` so invalid
        arguments never leak a native child onto ``QCoreApplication``.
        """
        if not isinstance(worker, QObject):
            raise TypeError(f"TaskRunner worker must be a QObject, got {type(worker).__name__}.")
        if not isValid(worker):
            raise RuntimeError("TaskRunner worker native QObject has already been destroyed.")
        if thread_name is not None and not isinstance(thread_name, str):
            raise TypeError(f"thread_name must be a str or None, got {type(thread_name).__name__}.")
        if not isinstance(wiring, TaskWiring):
            raise TypeError(f"wiring must be a TaskWiring instance, got {type(wiring).__name__}.")

        app = QCoreApplication.instance()
        if app is not None and worker.thread() is not app.thread():
            raise RuntimeError("TaskRunner worker must belong to the application thread before start().")
        initial_parent = _validate_unstarted_parent(unstarted_parent, app)
        auto_quit = _resolve_worker_signal(worker, wiring.auto_quit_signal, role="auto_quit_signal")
        error_signal = _resolve_worker_signal(worker, wiring.error_signal, role="error_signal")
        _validate_entry_slot(worker, wiring.entry_slot, auto_start_run=auto_start_run)

        # Native ownership must survive a caller dropping its Python reference
        # in a queued finished callback. When unstarted_parent is provided, the
        # runner stays owned by that GUI parent until start() reparents it.
        super().__init__(initial_parent)
        self.worker: QObject = worker
        self.auto_start_run = auto_start_run
        self._entry_slot = wiring.entry_slot
        self._stop_requested = False
        self._started = False
        self.worker_thread: QThread = QThread(self)
        if thread_name:
            self.worker_thread.setObjectName(thread_name)

        # An unstarted task has no worker event loop to drain deleteLater.
        # Keep its worker GUI-owned until execution actually starts.
        self.worker.setParent(self)

        if auto_quit is not None:
            auto_quit.connect(self.worker_thread.quit, Qt.ConnectionType.DirectConnection)

        # QObject destruction calls virtual disconnectNotify in PySide. Doing
        # that in a native worker thread can hold Qt's connection mutex while
        # waiting for the GIL, as the GUI holds the GIL while connecting objects.
        # Return the stopped worker before requesting GUI deferred destruction.
        retire_worker_on_thread_finish(self.worker_thread, self.worker)
        self.worker_thread.finished.connect(self._on_thread_finished)
        self.worker_thread.destroyed.connect(self.deleteLater)

        if error_signal is not None:
            error_signal.connect(self.error_occurred)

    def start(self) -> None:
        """Start the background thread (idempotent if already started or stopped)."""
        if self._stop_requested or self._started:
            return
        app = QCoreApplication.instance()
        if app is not None:
            if self.thread() is not app.thread() or QThread.currentThread() is not app.thread():
                raise RuntimeError("TaskRunner.start() must be called on the QCoreApplication GUI thread.")
            if self.parent() is not app:
                self.setParent(app)

        self._started = True
        logger.debug("Starting thread for worker: %s", self.worker.__class__.__name__)
        self.worker.setParent(None)
        self.worker.moveToThread(self.worker_thread)
        # Connect deleteLater after callers have connected finished slots
        # between __init__ and start(), so those slots observe a live thread
        # and valid sender() even if DeferredDelete is flushed during exit.
        self.worker_thread.finished.connect(self.worker_thread.deleteLater)
        self.worker_thread.start()
        if self.auto_start_run:
            invoked = QMetaObject.invokeMethod(self.worker, self._entry_slot, Qt.ConnectionType.QueuedConnection)
            if not invoked:
                self.stop()
                raise RuntimeError(
                    f"Failed to invoke worker entry slot {self._entry_slot!r} on {type(self.worker).__name__}."
                )

    def stop(self) -> None:
        """Request cooperative exit and return; stopped follows native retirement.

        Owners must retain this runner until stopped. quit cannot interrupt a
        synchronous native call; workers may observe the interruption request.
        Service-specific hardware cleanup must be requested before calling stop.
        """
        if self._stop_requested:
            return
        self._stop_requested = True
        if not self._started:
            self.stopped.emit()
            if isValid(self):
                self.deleteLater()
            return
        if isValid(self.worker_thread) and self.worker_thread.isRunning():
            self.worker_thread.requestInterruption()
            self.worker_thread.quit()

    @Slot()
    def _on_thread_finished(self) -> None:
        self.stopped.emit()
