from __future__ import annotations

import importlib.util
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from threading import Event, Thread
from typing import Any

from PySide6.QtCore import QObject, QTimer, Signal

from logic.matlab_types import MatlabEngineState

logger = logging.getLogger("LabApp.matlab_engine")

try:
    MATLAB_ENGINE_AVAILABLE = (
        importlib.util.find_spec("matlab") is not None and importlib.util.find_spec("matlab.engine") is not None
    )
except ModuleNotFoundError:
    MATLAB_ENGINE_AVAILABLE = False
except (ImportError, AttributeError, ValueError) as _matlab_discovery_error:
    logger.warning("MATLAB Engine discovery failed: %s", _matlab_discovery_error)
    MATLAB_ENGINE_AVAILABLE = False

__all__ = ["MATLAB_ENGINE_AVAILABLE", "MatlabEngineManager", "MatlabEngineState"]


@dataclass
class _EngineDisposal:
    """Transferred native ownership; the worker never accesses a QObject."""

    future: Any = None
    engine: Any = None
    error: str | None = None
    thread: Thread | None = None
    release_future_only: bool = False
    future_handoff: Event | None = None


def _collect_startup_engine(job: _EngineDisposal, future: Any) -> None:
    cancel = getattr(future, "cancel", None)
    try:
        cancelled = bool(cancel()) if callable(cancel) else False
    except Exception:
        logger.info("MATLAB startup cancellation raised; waiting for startup disposal.", exc_info=True)
        cancelled = False
    logger.info("MATLAB startup cancellation returned %s after cancellation request.", cancelled)
    if cancelled:
        return
    logger.info("Waiting for in-progress MATLAB startup to finish before disposal.")
    try:
        job.engine = future.result()
    except Exception:
        logger.info("MATLAB startup disposal completed with exception.", exc_info=True)


def _dispose_engine(job: _EngineDisposal) -> None:
    if job.future_handoff is not None:
        job.future_handoff.wait()
    if job.future is not None:
        future = job.future
        try:
            if not job.release_future_only:
                _collect_startup_engine(job, future)
        finally:
            # Future destruction also enters the vendor API. Release its final
            # reference here, never in a GUI completion callback.
            job.future = None
            del future
    if job.engine is not None:
        try:
            job.engine.quit()
        except Exception as error:
            job.error = str(error)
            logger.exception("Could not quit MATLAB Engine cleanly; ownership retained.")
        else:
            job.engine = None
            logger.info("Late MATLAB startup disposed after native cleanup.")


class MatlabEngineManager(QObject):
    """Own one optional MATLAB Engine and poll asynchronous startup on the Qt loop."""

    state_changed = Signal(object)
    ready = Signal()
    startup_failed = Signal(str)
    shutdown_complete = Signal()
    shutdown_failed = Signal(str)

    PREWARM_DELAY_MS = 350
    POLL_INTERVAL_MS = 150

    def __init__(
        self,
        *,
        available: bool,
        start_engine: Callable[..., Any] | None,
        parent: QObject | None = None,
        prewarm_delay_ms: int = PREWARM_DELAY_MS,
        poll_interval_ms: int = POLL_INTERVAL_MS,
    ) -> None:
        super().__init__(parent)
        self._available = available and start_engine is not None
        self._start_engine = start_engine
        self._state = MatlabEngineState.IDLE if self._available else MatlabEngineState.UNAVAILABLE
        self._engine: Any | None = None
        self._future: Any | None = None
        self._started_at: float | None = None
        self._shutdown = False
        self._startup_disposal_thread: Thread | None = None
        self._disposals: list[_EngineDisposal] = []
        self._failed_disposals: list[_EngineDisposal] = []
        self._engine_users = 0
        self._retire_engine_requested = False
        self._restart_requested = False
        self._shutdown_complete = False
        self._shutdown_failure_reported = False
        self._prewarm_delay_ms = prewarm_delay_ms
        self._poll_interval_ms = poll_interval_ms
        self._disposal_timer = QTimer(self)
        self._disposal_timer.setInterval(poll_interval_ms)
        self._disposal_timer.timeout.connect(self._poll_disposals)
        self._prewarm_timer: QTimer | None = None
        self._poll_timer: QTimer | None = None

        if self._available:
            self._ensure_available_timers()

    def _ensure_available_timers(self) -> None:
        if self._prewarm_timer is None:
            self._prewarm_timer = QTimer(self)
            self._prewarm_timer.setSingleShot(True)
            self._prewarm_timer.setInterval(self._prewarm_delay_ms)
            self._prewarm_timer.timeout.connect(self.prewarm)
        if self._poll_timer is None:
            self._poll_timer = QTimer(self)
            self._poll_timer.setInterval(self._poll_interval_ms)
            self._poll_timer.timeout.connect(self._poll_startup)

    @property
    def state(self) -> MatlabEngineState:
        return self._state

    @property
    def engine(self) -> Any | None:
        return self._engine if not self._shutdown and self._state is MatlabEngineState.READY else None

    @property
    def shutdown_finished(self) -> bool:
        return self._shutdown_complete

    def acquire_engine(self) -> Any | None:
        """GUI-thread lease, held until the export's native thread retires."""
        engine = self.engine
        if engine is not None:
            self._engine_users += 1
        return engine

    def release_engine(self) -> None:
        if self._engine_users <= 0:
            raise RuntimeError("MATLAB Engine lease released without an owner")
        self._engine_users -= 1
        if not self._engine_users and (self._shutdown or self._retire_engine_requested):
            self._dispose_owned_resources()

    @property
    def available(self) -> bool:
        return self._available

    @property
    def polling(self) -> bool:
        return self._poll_timer is not None and self._poll_timer.isActive()

    @property
    def startup_disposal_thread(self) -> Thread | None:
        return self._startup_disposal_thread

    @property
    def has_active_disposals(self) -> bool:
        return bool(self._disposals)

    @property
    def failed_disposals(self) -> tuple[_EngineDisposal, ...]:
        return tuple(self._failed_disposals)

    @property
    def poll_timer(self) -> QTimer | None:
        return self._poll_timer

    @property
    def disposal_timer(self) -> QTimer:
        return self._disposal_timer

    @property
    def prewarm_timer(self) -> QTimer | None:
        return self._prewarm_timer

    @property
    def started_at(self) -> float | None:
        return self._started_at

    def reset_for_test_reuse(
        self,
        *,
        start_engine: Callable[..., Any] | None = None,
        available: bool | None = None,
        poll_interval_ms: int | None = None,
    ) -> None:
        """Reset transient timers, disposal queues, and lifecycle state for test reuse."""
        for timer in (self._prewarm_timer, self._poll_timer, self._disposal_timer):
            if timer is not None:
                timer.stop()
        self._disposals.clear()
        self._failed_disposals.clear()
        self._startup_disposal_thread = None
        self._engine_users = 0
        self._future = self._engine = None
        self._started_at = None
        self._retire_engine_requested = self._restart_requested = False
        self._shutdown = self._shutdown_complete = self._shutdown_failure_reported = False
        if start_engine is not None:
            self._start_engine = start_engine
        if available is not None:
            self._available = bool(available and self._start_engine is not None)
        if self._available:
            self._ensure_available_timers()
        self._state = MatlabEngineState.IDLE if self._available else MatlabEngineState.UNAVAILABLE
        if poll_interval_ms is not None:
            self._poll_interval_ms = poll_interval_ms
            if self._poll_timer is not None:
                self._poll_timer.setInterval(poll_interval_ms)
            self._disposal_timer.setInterval(poll_interval_ms)

    def _set_state(self, state: MatlabEngineState) -> None:
        if self._state is state:
            return
        self._state = state
        self.state_changed.emit(state)

    def schedule_prewarm(self) -> None:
        if self._state is MatlabEngineState.IDLE and self._prewarm_timer is not None:
            logger.info("Scheduling MATLAB Engine prewarm after %d ms.", self._prewarm_timer.interval())
            self._prewarm_timer.start()

    def prewarm(self) -> None:
        """Start once after the GUI has been shown; background failure is non-modal."""
        if self._state is not MatlabEngineState.IDLE:
            return
        self._start_async()

    def request_engine(self) -> MatlabEngineState:
        """Ensure startup is underway, retrying FAILED only after an explicit request."""
        if self._shutdown or self._failed_disposals:
            return self._state
        if self._retire_engine_requested or (self._disposals and self._state is not MatlabEngineState.READY):
            self._restart_requested = True
            self._set_state(MatlabEngineState.STARTING)
            return self._state
        if self._state in (MatlabEngineState.IDLE, MatlabEngineState.FAILED):
            if self._prewarm_timer is not None:
                self._prewarm_timer.stop()
            self._start_async()
        return self._state

    def _start_async(self) -> None:
        if (
            self._shutdown
            or not self._available
            or self._state
            in (
                MatlabEngineState.STARTING,
                MatlabEngineState.READY,
                MatlabEngineState.SHUTTING_DOWN,
                MatlabEngineState.UNAVAILABLE,
            )
        ):
            return

        assert self._start_engine is not None
        self._set_state(MatlabEngineState.STARTING)
        self._started_at = time.perf_counter()
        logger.info("MATLAB prewarm requested.")
        try:
            self._future = self._start_engine(background=True)
        except Exception as error:  # noqa: BLE001 - MATLAB startup can raise package-specific exceptions.
            self._fail_startup(error)
            return
        if self._poll_timer is not None:
            self._poll_timer.start()

    def _retire_future_reference(self, future: Any, *, engine: Any = None) -> Event:
        """Hand a completed startup future (and optional engine) to a background disposal thread.

        Returns an unsignalled ``Event`` so callers drop their own local references
        before waking the disposal worker, ensuring native finalizers run off the GUI thread.
        """
        future_handoff = Event()
        job = _EngineDisposal(
            future=future,
            engine=engine,
            release_future_only=True,
            future_handoff=future_handoff,
        )
        future = None
        engine = None
        self._start_disposal(job)
        return future_handoff

    def _poll_startup(self) -> None:
        future = self._future
        if future is None or self._state is not MatlabEngineState.STARTING:
            if self._poll_timer is not None:
                self._poll_timer.stop()
            return

        try:
            if not future.done():
                return
            engine = future.result()
        except Exception as error:  # noqa: BLE001 - FutureResult exposes MATLAB-specific exceptions.
            message = str(error)
            error.__traceback__ = None
            error.__cause__ = None
            error.__context__ = None
            error = None
            if self._poll_timer is not None:
                self._poll_timer.stop()
            self._future = None
            handoff = self._retire_future_reference(future)
            try:
                future = None
            finally:
                handoff.set()
            if self._shutdown:
                return
            self._fail_startup(message)
            return

        if self._poll_timer is not None:
            self._poll_timer.stop()
        self._future = None
        if self._shutdown or self._state is MatlabEngineState.SHUTTING_DOWN:
            handoff = self._retire_future_reference(future, engine=engine)
            try:
                future = None
                engine = None
            finally:
                handoff.set()
            return

        # FutureResult destruction enters MATLAB's native API too. Retire its
        # final reference on a tracked worker instead of the GUI completion path.
        handoff = self._retire_future_reference(future)
        try:
            future = None
        finally:
            handoff.set()
        self._engine = engine
        elapsed = time.perf_counter() - (self._started_at or time.perf_counter())
        logger.info("MATLAB READY after %.2f s.", elapsed)
        self._set_state(MatlabEngineState.READY)
        self.ready.emit()

    def _fail_startup(self, error: Exception | str) -> None:
        self._engine = None
        self._future = None
        logger.error("MATLAB Engine startup failed: %s", error)
        self._set_state(MatlabEngineState.FAILED)
        self.startup_failed.emit(str(error))

    def engine_unresponsive(self, error: Exception) -> None:
        """Retire the unhealthy Engine after its last native user has returned."""
        if self._state is not MatlabEngineState.READY or self._shutdown:
            return
        logger.error("Shared MATLAB Engine health check failed: %s", error)
        self._retire_engine_requested = True
        self._set_state(MatlabEngineState.FAILED)
        if not self._engine_users:
            self._dispose_owned_resources()

    def _start_disposal(self, job: _EngineDisposal) -> None:
        # Required cleanup is non-daemon. MainWindow keeps Qt alive until the
        # job ends; an intrinsically blocked native call keeps close pending.
        thread = Thread(target=_dispose_engine, args=(job,), name="MatlabEngineDisposal", daemon=False)
        job.thread = thread
        self._disposals.append(job)
        self._startup_disposal_thread = thread
        try:
            thread.start()
        except RuntimeError as error:
            job.error = str(error)
            self._disposals.remove(job)
            self._failed_disposals.append(job)
            self._report_disposal_failure(job.error)
            return
        self._disposal_timer.start()

    def _dispose_owned_resources(self) -> None:
        if self._engine_users:
            return
        if any(job.release_future_only for job in self._disposals):
            return
        if self._engine is not None or self._future is not None:
            job = _EngineDisposal(future=self._future, engine=self._engine)
            self._engine = None
            self._future = None
            self._start_disposal(job)
        self._retire_engine_requested = False
        self._finish_shutdown_if_idle()

    def _poll_disposals(self) -> None:
        for job in tuple(self._disposals):
            thread = job.thread
            if thread is None or thread.is_alive():
                continue
            # No potentially blocked operation remains in this Python thread.
            thread.join(timeout=0)
            self._disposals.remove(job)
            if job.error is not None:
                self._failed_disposals.append(job)
                self._report_disposal_failure(job.error)
        if self._disposals:
            return
        self._disposal_timer.stop()
        if self._shutdown:
            self._dispose_owned_resources()
            self._finish_shutdown_if_idle()
        elif self._retire_engine_requested:
            self._dispose_owned_resources()
            if self._disposals:
                return
            if self._restart_requested and not self._failed_disposals:
                self._restart_requested = False
                self._set_state(MatlabEngineState.FAILED)
                self._start_async()
        elif self._restart_requested and not self._failed_disposals:
            self._restart_requested = False
            self._set_state(MatlabEngineState.FAILED)
            self._start_async()

    def _report_disposal_failure(self, error: str) -> None:
        self._restart_requested = False
        if self._shutdown:
            self._set_state(MatlabEngineState.SHUTDOWN_FAILED)
            if not self._shutdown_failure_reported:
                self._shutdown_failure_reported = True
                self.shutdown_failed.emit(error)
        else:
            self._set_state(MatlabEngineState.FAILED)
            self.startup_failed.emit(f"Could not retire the previous MATLAB Engine: {error}")

    def _finish_shutdown_if_idle(self) -> None:
        if not self._shutdown or self._shutdown_complete:
            return
        if self._failed_disposals:
            self._set_state(MatlabEngineState.SHUTDOWN_FAILED)
            if not self._shutdown_failure_reported:
                self._shutdown_failure_reported = True
                last_error = getattr(self._failed_disposals[-1], "error", None)
                message = str(last_error) if last_error else "Previous MATLAB Engine disposal failed."
                self.shutdown_failed.emit(message)
            return
        if self._engine_users or self._disposals or self._engine is not None or self._future is not None:
            return
        self._shutdown_complete = True
        if self._available or self._state is not MatlabEngineState.UNAVAILABLE:
            self._set_state(MatlabEngineState.SHUT_DOWN)
        self.shutdown_complete.emit()

    def shutdown(self) -> None:
        """Request cleanup; completion confirms API cleanup, not MATLAB PID absence."""
        if self._shutdown:
            return
        self._shutdown = True
        self._restart_requested = False
        if self._prewarm_timer is not None:
            self._prewarm_timer.stop()
        if self._poll_timer is not None:
            self._poll_timer.stop()
        if self._state is MatlabEngineState.STARTING:
            logger.info("MATLAB startup shutdown requested.")
        if self._state is not MatlabEngineState.UNAVAILABLE:
            self._set_state(MatlabEngineState.SHUTTING_DOWN)
        self._dispose_owned_resources()
