"""Layer 2B QtCore-only background workers for simulated synchronized SHG acquisition."""

from __future__ import annotations

import threading
from collections.abc import Callable
from typing import Any, override

from PySide6.QtCore import QObject, Qt, QThread, Signal, Slot

from hardware.dummy_ct400 import DummyCT400
from logic.shg_sync_controller import (
    SHGArchiveRequest,
    SHGFinalizeInput,
    SHGFinalizePlan,
    SimulatedSHGArchiveOutcome,
    apply_shg_lease_finalization,
    build_shg_finalize_plan,
    execute_shg_archive_request,
)
from logic.simulated_synchronized_acquisition import SimulatedSyncSettings, execute_ct400_synchronized_scan
from logic.sync_types import CT400ScanPhaseHooks, OneShotScanStopGuard
from logic.task_runner import BaseWorker

__all__ = [
    "SHGArchiveRequest",
    "SimulatedCT400SyncWorker",
    "SimulatedSHGArchiveOutcome",
    "SimulatedSHGArchiveWorker",
    "acknowledge_pm_cleaned_leases",
    "apply_timeout_quarantine",
    "confirm_shg_post_recovery",
    "connect_pm5020_sync_signals",
    "finalize_shg_host_and_leases",
    "reserve_synchronized_leases",
    "start_ct400_sync_thread",
    "start_shg_archive_worker",
]


class SimulatedSHGArchiveWorker(BaseWorker):
    """Run sync parsing, burst alignment, CSV writing, and SHA-256 off the GUI thread."""

    outcome = Signal(object)

    def __init__(self, request: SHGArchiveRequest, *, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._request = request

    @Slot()
    @override
    def run(self) -> None:
        try:
            self.outcome.emit(execute_shg_archive_request(self._request))
        finally:
            self.finished.emit()


class SimulatedCT400SyncWorker(QObject):
    """Never accepts a physical handle; completion follows sync and laser safe-state cleanup."""

    completed = Signal(object, str, bool)

    def __init__(self, device: DummyCT400, settings: SimulatedSyncSettings) -> None:
        super().__init__()
        if not isinstance(device, DummyCT400):
            raise TypeError("CT synchronized worker is restricted to DummyCT400")
        self.device = device
        self.settings = settings
        self._stop_guard = OneShotScanStopGuard(self.device.stop_scan)
        self._stop_guard.begin_run()

    @property
    def cancel_event(self) -> threading.Event:
        return self._stop_guard.cancel_event

    def cancel(self) -> None:
        """Request cancellation safely using one-shot guarded ``stop_scan``."""
        self._stop_guard.cancel()

    @Slot()
    def run(self) -> None:
        hooks = CT400ScanPhaseHooks(
            on_scan_active_changed=self._stop_guard.set_scan_active,
            issue_stop=self._stop_guard.issue_stop_once,
            await_stop_error=self._stop_guard.await_stop_error,
        )
        try:
            result, error, cleanup_failed = execute_ct400_synchronized_scan(
                self.device,
                self.settings,
                cancel_event=self._stop_guard.cancel_event,
                hooks=hooks,
            )
        finally:
            self._stop_guard.end_run()
        self.completed.emit(result, error, cleanup_failed)


def start_ct400_sync_thread(
    owner: QObject,
    worker: SimulatedCT400SyncWorker,
    *,
    retire_fn: Callable[[QThread, QObject], Any],
    on_result: Callable[..., Any],
    on_finished: Callable[..., Any],
) -> QThread:
    """Attach *worker* to a dedicated ``QThread``, preserving parent-before-retire cleanup on setup errors."""
    thread = QThread(owner)
    try:
        worker.setParent(thread)
        thread.started.connect(worker.run)
        worker.completed.connect(on_result, Qt.ConnectionType.QueuedConnection)
        worker.completed.connect(thread.quit, Qt.ConnectionType.DirectConnection)
        retire_fn(thread, worker)
        thread.finished.connect(on_finished, Qt.ConnectionType.QueuedConnection)
        thread.finished.connect(thread.deleteLater)
        worker.setParent(None)
        worker.moveToThread(thread)
        thread.start()
    except Exception:
        if not thread.isRunning():
            thread.deleteLater()
            worker.deleteLater()
        raise
    return thread


def connect_pm5020_sync_signals(
    worker: Any,
    *,
    on_quiesced: Callable[..., Any],
    on_armed: Callable[..., Any],
    on_data: Callable[..., Any],
    on_cleaned: Callable[..., Any],
) -> None:
    """Connect PM5020 synchronized-acquisition worker signals via ``QueuedConnection``."""
    queued = Qt.ConnectionType.QueuedConnection
    for sig, slot in (
        (worker.synchronized_quiesced, on_quiesced),
        (worker.synchronized_armed, on_armed),
        (worker.synchronized_data, on_data),
        (worker.synchronized_cleaned, on_cleaned),
    ):
        sig.connect(slot, queued)


def reserve_synchronized_leases(host: Any, token: int, generation: int) -> Any:
    """Atomically reserve CT400+PM5020 synchronized leases and record initial readiness acks."""
    if not host.is_ct400_available_for_new_operation():
        raise RuntimeError("CT400 was claimed while PM handoff was pending")
    leases = host.synchronized_owner_leases
    req = leases.reserve(ct400_generation=token, pm5020_generation=generation)
    host.begin_synchronized_acquisition_ui()
    leases.acknowledge_pm_quiesced(req, generation=generation)
    leases.acknowledge_ct400_ready(req, generation=token)
    return req


def confirm_shg_post_recovery(host: Any, *, operator_confirmed: bool) -> None:
    """Notify PM5020 and MainWindow host UI after synchronized owner quarantine is released."""
    if (pm := host.initialized_pm5020_panel()) is not None:
        pm.request_synchronized_recovery(operator_confirmed=operator_confirmed)
        pm.refresh_after_external_recovery()
    host.restore_synchronized_ct400_ui()
    host.refresh_synchronized_status_ui(refresh_ct400_visuals=True)


def acknowledge_pm_cleaned_leases(
    leases: Any, req: Any, *, ok: bool, generation: int, failure: str, reason: str
) -> tuple[bool, str]:
    """Record PM cleanup outcome on the lease coordinator, returning ``(pm_ack, failure)``."""
    if not ok:
        merged = failure or f"PM cleanup not confirmed: {reason}"
        if req is not None:
            leases.quarantine(req, merged)
        return False, merged
    if req is not None:
        leases.acknowledge_pm_complete(req, generation=generation)
    return True, failure


def apply_timeout_quarantine(leases: Any, req: Any, current_failure: str) -> str:
    """Quarantine an active synchronized lease on timeout and return the failure description."""
    if req is not None:
        leases.quarantine(req, "Synchronized owner response timeout")
        return current_failure or "Owner-thread response timed out; resources quarantined"
    return current_failure or "Owner-thread quiesce timed out before lease reservation"


def start_shg_archive_worker(runner: Any, worker_cls: type[Any], request: SHGArchiveRequest) -> str | None:
    """Start the background SHG archive worker, returning an error string if dispatch fails."""
    try:
        runner.start(worker_cls(request))
    except Exception as exc:  # noqa: BLE001 - never report a failed dispatch as success.
        return f"Archive failed: {exc}"
    return None


def finalize_shg_host_and_leases(
    host: Any, req: Any, fin: SHGFinalizeInput, failure: str
) -> tuple[SHGFinalizePlan, Any, bool, str]:
    """Resolve finalization plan, release or quarantine leases, and restore PM5020/CT400 host UI."""
    plan = build_shg_finalize_plan(fin)
    quarantined_req, err = apply_shg_lease_finalization(host.synchronized_owner_leases, req, plan, failure)
    success, message = plan.final_success and err is None, err or plan.status_message
    if (pm := host.initialized_pm5020_panel()) is not None:
        pm.finish_synchronized_handoff()
    host.restore_synchronized_ct400_ui()
    return plan, quarantined_req, success, message
