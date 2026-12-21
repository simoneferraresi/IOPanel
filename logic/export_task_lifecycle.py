"""Shared Qt lifecycle bookkeeping for one-shot asynchronous worker tasks.

This object is deliberately not a QObject: the owning widget's existing Qt
slots receive queued outcome and QThread.finished signals in the GUI thread.
A native QThread can remain alive after finished, so its TaskRunner stays
strongly referenced until QObject.destroyed arrives.
"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import suppress

from PySide6.QtCore import QCoreApplication, QObject, Qt, QThread, SignalInstance
from shiboken6 import isValid

from logic.task_runner import BaseWorker, TaskRunner, WorkerProtocol

__all__ = ["ExportTaskLifecycle", "OneShotTaskLifecycle"]


def _require_owner_thread_qobject_method(callback: object, *, name: str, expected_thread: QThread) -> None:
    """Require a bound method on a live ``QObject`` living on ``expected_thread``."""
    if not callable(callback):
        raise TypeError(f"{name} must be a bound method on a QObject living on the owner thread.")
    receiver = getattr(callback, "__self__", None)
    if not isinstance(receiver, QObject):
        raise TypeError(
            f"{name} must be a bound method on a QObject so Qt marshals queued delivery safely, "
            f"got {type(callback).__name__}."
        )
    if not isValid(receiver):
        raise RuntimeError(f"{name} receiver native QObject has already been destroyed.")
    if receiver.thread() is not expected_thread:
        raise RuntimeError(f"{name} receiver must live on the owner's Qt thread.")


def _resolve_outcome_signal(worker: object, outcome_signal: str) -> SignalInstance:
    if not isinstance(outcome_signal, str) or not outcome_signal:
        raise TypeError("outcome_signal must be a non-empty Qt signal name.")
    signal = getattr(worker, outcome_signal, None)
    if not isinstance(signal, SignalInstance):
        raise TypeError(f"Worker {type(worker).__name__} has no Qt SignalInstance named {outcome_signal!r}.")
    return signal


class OneShotTaskLifecycle[Outcome]:
    """Track a single active one-shot worker and the native lifetime of all owned threads."""

    def __init__(self, owner: QObject, *, task_label: str = "export") -> None:
        if not isinstance(owner, QObject):
            raise TypeError(f"owner must be a QObject, got {type(owner).__name__}.")
        if not isValid(owner):
            raise RuntimeError("owner native QObject has already been destroyed.")
        if not isinstance(task_label, str) or not task_label:
            raise ValueError("task_label must be a non-empty string.")
        self._owner = owner
        self._task_label = task_label
        self.active_task: TaskRunner | None = None
        self.owned_tasks: dict[int, TaskRunner] = {}
        self.result: Outcome | None = None
        self.thread_stopped = False
        self._idle_notified = True

    @property
    def busy(self) -> bool:
        """True until the active job completes AND its QThread is destroyed."""
        return self.active_task is not None or bool(self.owned_tasks)

    def start(
        self,
        worker: BaseWorker | WorkerProtocol,
        *,
        on_outcome: Callable[[Outcome], None],
        on_thread_finished: Callable[[], None],
        on_destroyed: Callable[[int], None],
        outcome_signal: str = "outcome",
        thread_name: str | None = None,
    ) -> None:
        if self.busy:
            raise RuntimeError(
                f"Cannot start another {self._task_label} while a native {self._task_label} thread is owned."
            )
        if not isValid(self._owner):
            raise RuntimeError(f"Cannot start {self._task_label}: owner native QObject has already been destroyed.")

        expected_thread = self._owner.thread()
        app = QCoreApplication.instance()
        if app is not None and (expected_thread is not app.thread() or QThread.currentThread() is not app.thread()):
            raise RuntimeError(f"OneShotTaskLifecycle.start() for {self._task_label} must run on the GUI thread.")

        _require_owner_thread_qobject_method(on_outcome, name="on_outcome", expected_thread=expected_thread)
        _require_owner_thread_qobject_method(
            on_thread_finished, name="on_thread_finished", expected_thread=expected_thread
        )
        if not callable(on_destroyed):
            raise TypeError("on_destroyed must be callable.")
        outcome_sig = _resolve_outcome_signal(worker, outcome_signal)

        task = TaskRunner(worker, thread_name=thread_name)
        # The owning QObject owns the native QThread; this lifecycle retains the
        # Python TaskRunner until Qt emits the QThread.destroyed signal.
        task.worker_thread.setParent(self._owner)
        task_id = id(task)
        self.owned_tasks[task_id] = task
        task.worker_thread.destroyed.connect(lambda _obj=None, key=task_id: on_destroyed(key))
        self.active_task = task
        self.result = None
        self.thread_stopped = False
        self._idle_notified = False
        outcome_sig.connect(on_outcome, Qt.ConnectionType.QueuedConnection)
        task.worker_thread.finished.connect(on_thread_finished, Qt.ConnectionType.QueuedConnection)
        try:
            task.start()
        except Exception:
            self._cleanup_failed_start(
                task,
                outcome_sig=outcome_sig,
                on_outcome=on_outcome,
                on_thread_finished=on_thread_finished,
            )
            raise

    def _cleanup_failed_start(
        self,
        task: TaskRunner,
        *,
        outcome_sig: SignalInstance,
        on_outcome: Callable[[Outcome], None],
        on_thread_finished: Callable[[], None],
    ) -> None:
        self.active_task = None
        self.result = None
        self.thread_stopped = False
        with suppress(RuntimeError, TypeError):
            outcome_sig.disconnect(on_outcome)
        if isValid(task.worker_thread):
            with suppress(RuntimeError, TypeError):
                task.worker_thread.finished.disconnect(on_thread_finished)
        if isValid(task):
            task.stop()
        if isValid(task.worker_thread) and not task.worker_thread.isRunning():
            task.worker_thread.deleteLater()

    def set_outcome(self, result: Outcome) -> None:
        self.result = result

    def set_thread_finished(self) -> None:
        self.thread_stopped = True

    def take_ready_result(self) -> Outcome | None:
        """Return exactly once, only after both queued notifications have arrived."""
        if self.active_task is None or not self.thread_stopped or self.result is None:
            return None
        result = self.result
        self.active_task = None
        self.result = None
        self.thread_stopped = False
        return result

    def release_destroyed(self, task_id: int) -> None:
        """Release Python ownership only when Qt destroys the native thread."""
        self.owned_tasks.pop(task_id, None)

    def take_idle_notification(self) -> bool:
        """Notify at most once, never before native destruction and completion."""
        if self.busy or self._idle_notified:
            return False
        self._idle_notified = True
        return True


ExportTaskLifecycle = OneShotTaskLifecycle
