"""Zero-hardware Qt widget lifecycle, deferred-close, service-task, and export-runner primitives."""

from __future__ import annotations

from collections.abc import Callable
from typing import cast

import shiboken6
from PySide6.QtCore import QCoreApplication, QObject, Qt, QThread, QTimer, Signal, SignalInstance, Slot
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import QWidget

from logic.export_task_lifecycle import ExportTaskLifecycle
from logic.task_runner import BaseWorker, TaskRunner

_SHUTDOWN_PREDICATE_NAMES: tuple[str, ...] = (
    "is_shutting_down",
    "is_shutdown_requested",
    "is_shutdown_in_progress",
)


def _object_reports_shutdown(target: object) -> bool:
    """Invoke only public zero-arg shutdown predicates; never evaluate Qt SignalInstance truthiness."""
    for method_name in _SHUTDOWN_PREDICATE_NAMES:
        probe = getattr(target, method_name, None)
        if isinstance(probe, SignalInstance):
            continue
        if callable(probe) and bool(probe()):
            return True
    return False


def _widget_and_window(widget: QWidget) -> tuple[object, ...]:
    window_getter = getattr(widget, "window", None)
    top_window = window_getter() if callable(window_getter) else None
    if top_window is not None and top_window is not widget:
        return (widget, top_window)
    return (widget,)


def is_widget_shutting_down(widget: QWidget | None, *local_flags: bool) -> bool:
    """Return True when local flags, app teardown, invalid C++ wrapper, or window predicates indicate shutdown."""
    if any(local_flags):
        return True
    if QCoreApplication.closingDown():
        return True
    if widget is None:
        return False
    if not shiboken6.isValid(widget):
        return True
    for candidate in _widget_and_window(widget):
        if not shiboken6.isValid(candidate):
            return True
        if _object_reports_shutdown(candidate):
            return True
    return False


class DeferredCloseGuard:
    """Composition helper for asynchronous ``closeEvent`` deferral on a ``QWidget``."""

    def __init__(self, owner: QWidget) -> None:
        self._owner = owner
        self._close_pending = False

    @property
    def close_pending(self) -> bool:
        return self._close_pending

    def mark_close_pending(self) -> None:
        self._close_pending = True

    def clear_close_pending(self) -> None:
        self._close_pending = False

    def handle_close_event(
        self,
        event: QCloseEvent,
        *,
        is_ready_to_close: bool | Callable[[], bool],
        begin_shutdown: Callable[[], None] | None = None,
    ) -> bool:
        """Initiate shutdown if provided and defer ``event`` until ready; return True when close may proceed."""
        if begin_shutdown is not None:
            begin_shutdown()
        ready = is_ready_to_close() if callable(is_ready_to_close) else bool(is_ready_to_close)
        if not ready:
            self._close_pending = True
            event.ignore()
            return False
        self._close_pending = False
        return True

    def resume_close_if_pending(self) -> bool:
        """Schedule a single deferred ``owner.close()`` on the GUI event loop when pending."""
        if not self._close_pending:
            return False
        self._close_pending = False
        if shiboken6.isValid(self._owner):
            QTimer.singleShot(0, self._owner, self._owner.close)
            return True
        return False


class ServiceTaskController(QObject):
    """Manage a lazy-started service ``TaskRunner`` with ``QCoreApplication`` reparenting and safe retirement.

    Emits ``service_retired`` ONLY when the service thread retires (or immediately if never started).
    The owning panel remains solely responsible for its own ``closeEvent()`` and ``shutdown_complete`` barrier.
    """

    service_retired = Signal()
    shutdown_timed_out = Signal()

    def __init__(
        self,
        owner: QWidget,
        worker: BaseWorker,
        *,
        thread_name: str = "",
        shutdown_timeout_ms: int = 5000,
    ) -> None:
        super().__init__(owner)
        if isinstance(shutdown_timeout_ms, bool) or shutdown_timeout_ms < 0:
            raise ValueError("shutdown_timeout_ms must be a non-negative integer")
        self._owner = owner
        self._worker = worker
        self._started = False
        self._shutdown_requested = False
        self._retired = False

        self._task = TaskRunner(worker, auto_start_run=False)
        # Keep an unstarted runner owned by this controller (parented to owner) so closing
        # an unused panel never leaks a QCoreApplication child; reparent strictly before start().
        self._task.setParent(self)
        if thread_name:
            self._task.worker_thread.setObjectName(thread_name)
        self._task.worker_thread.finished.connect(self._on_thread_finished, Qt.ConnectionType.QueuedConnection)

        self._shutdown_timer = QTimer(self)
        self._shutdown_timer.setSingleShot(True)
        self._shutdown_timer.setInterval(int(shutdown_timeout_ms))
        self._shutdown_timer.timeout.connect(self._on_shutdown_timeout)

    @property
    def worker(self) -> BaseWorker:
        return self._worker

    @property
    def task(self) -> TaskRunner:
        return self._task

    @property
    def worker_thread(self) -> QThread:
        return self._task.worker_thread

    @property
    def started(self) -> bool:
        return self._started

    @property
    def retired(self) -> bool:
        return self._retired

    @property
    def shutdown_timer(self) -> QTimer:
        return self._shutdown_timer

    @property
    def is_running(self) -> bool:
        return (
            shiboken6.isValid(self._task)
            and shiboken6.isValid(self._task.worker_thread)
            and self._task.worker_thread.isRunning()
        )

    def ensure_started(self, *, is_shutting_down: bool = False) -> bool:
        """Start the service runner once, reparenting to ``QCoreApplication.instance()`` strictly before ``start()``."""
        if (
            self._started
            or self._shutdown_requested
            or self._retired
            or is_shutting_down
            or is_widget_shutting_down(self._owner)
        ):
            return False
        if not (shiboken6.isValid(self._task) and shiboken6.isValid(self._task.worker_thread)):
            return False
        self._started = True
        self._task.setParent(QCoreApplication.instance())
        self._task.start()
        return True

    def begin_shutdown(self, emit_worker_shutdown: Callable[[], None] | None = None) -> bool:
        """Request cooperative non-terminating service shutdown; return True if already retired."""
        if self._retired:
            return True
        if self._shutdown_requested:
            return False
        self._shutdown_requested = True
        if self.is_running:
            self._shutdown_timer.start()
            if emit_worker_shutdown is not None:
                emit_worker_shutdown()
            else:
                self._task.stop()
            return False
        self._mark_retired()
        return True

    def _mark_retired(self) -> None:
        if self._retired:
            return
        self._shutdown_timer.stop()
        self._retired = True
        self.service_retired.emit()

    @Slot()
    def _on_thread_finished(self) -> None:
        self._mark_retired()

    @Slot()
    def _on_shutdown_timeout(self) -> None:
        if not self._retired:
            self.shutdown_timed_out.emit()


class AsyncExportRunner[Outcome](QObject):
    """GUI-thread ``QObject`` wrapper around ``ExportTaskLifecycle`` delivering queued outcomes on the GUI thread."""

    completed = Signal(object)
    became_idle = Signal()

    def __init__(self, owner: QObject) -> None:
        super().__init__(owner)
        self._lifecycle = ExportTaskLifecycle[Outcome](owner)

    @property
    def lifecycle(self) -> ExportTaskLifecycle[Outcome]:
        return self._lifecycle

    @property
    def active_task(self) -> TaskRunner | None:
        return self._lifecycle.active_task

    @property
    def owned_tasks(self) -> dict[int, TaskRunner]:
        return self._lifecycle.owned_tasks

    @property
    def busy(self) -> bool:
        return self._lifecycle.busy

    def start(self, worker: BaseWorker) -> None:
        """Launch ``worker`` and deliver ``completed`` / ``became_idle`` strictly on this object's GUI thread."""
        self._lifecycle.start(
            worker,
            on_outcome=self._on_outcome,
            on_thread_finished=self._on_thread_finished,
            on_destroyed=self._on_task_destroyed,
        )

    @Slot(object)
    def _on_outcome(self, outcome: object) -> None:
        if not shiboken6.isValid(self):
            return
        self._lifecycle.set_outcome(cast(Outcome, outcome))
        self._finish_if_ready()

    @Slot()
    def _on_thread_finished(self) -> None:
        if not shiboken6.isValid(self):
            return
        self._lifecycle.set_thread_finished()
        self._finish_if_ready()

    def _on_task_destroyed(self, task_id: int) -> None:
        if not shiboken6.isValid(self):
            return
        self._lifecycle.release_destroyed(task_id)
        self._notify_idle_if_ready()

    def _finish_if_ready(self) -> None:
        result = self._lifecycle.take_ready_result()
        if result is not None:
            self.completed.emit(result)
        self._notify_idle_if_ready()

    def _notify_idle_if_ready(self) -> None:
        if self._lifecycle.take_idle_notification():
            self.became_idle.emit()
