"""M4-E2B: Qt-owner synchronized acquisition, strictly Dummy instruments."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtCore import QThread, QTimer, Signal, Slot
from PySide6.QtWidgets import QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

from hardware.dummy_ct400 import DummyCT400
from hardware.pm5020_types import BurstAcquisitionConfig, BurstPowerData, ChannelConfig, PowerChannel
from logic import shg_sync_controller as shg_ctrl
from logic import shg_sync_workers as shg_w
from logic.export_task_lifecycle import ExportTaskLifecycle
from logic.qt_worker_lifecycle import retire_worker_on_thread_finish
from logic.shg_sync_workers import (
    SimulatedCT400SyncWorker,
    SimulatedSHGArchiveOutcome,
    SimulatedSHGArchiveWorker,
)
from logic.simulated_synchronized_acquisition import CT400SynchronizedPhaseResult, SimulatedSyncSettings
from logic.simulated_synchronized_archive import archive_simulated_synchronized_capture
from logic.synchronized_owner_leases import OwnerRequest
from ui.primitives.forms import DirectoryBrowseRow
from ui.primitives.lifecycle import AsyncExportRunner
from ui.primitives.modals import confirm_guarded_action

if TYPE_CHECKING:
    from ui.host_protocols import MainWindowHostProtocol

logger = logging.getLogger("LabApp.shg_simulation")
__all__ = [
    "SHGSyncStateSnapshot",
    "SimulatedCT400SyncWorker",
    "SimulatedSHGArchiveOutcome",
    "SimulatedSHGArchiveWorker",
    "SimulatedSHGPanel",
    "archive_simulated_synchronized_capture",
    "retire_worker_on_thread_finish",
]
_RECOVER_MSG = (
    "Synchronized CT400/PM5020 resources are quarantined after an unconfirmed cleanup or timeout.\n\n"
    "Have you verified both instruments are in a safe state and ready to release the quarantine?"
)


@dataclass(frozen=True, slots=True)
class SHGSyncStateSnapshot:
    """Immutable read-only snapshot of synchronized SHG acquisition lifecycle state."""

    token: int | None
    pm_generation: int | None
    pm_quiesced: bool
    pm_cleanup_requested: bool
    pm_ack: bool
    ct_ack: bool
    ct_worker_active: bool
    ct_thread_active: bool
    cancelled: bool
    timed_out: bool
    closing: bool
    active: bool
    archiving: bool
    quarantined: bool
    has_lease_request: bool


class SimulatedSHGPanel(QWidget):
    """Complete simulator-only tab with ownership/recovery mediated by Qt workers."""

    finished = Signal(bool, str)

    def __init__(self, window: MainWindowHostProtocol) -> None:
        super().__init__(window if isinstance(window, QWidget) else None)
        self.host = window
        self.setObjectName("simulatedSHGTab")
        self._generation, self._closing = 0, False
        self._ct_thread: QThread | None = None
        self._ct_worker: SimulatedCT400SyncWorker | None = None
        self._pending_archive_outcome: SimulatedSHGArchiveOutcome | None = None
        self._reset_run_fields()
        self._archive_runner = AsyncExportRunner[SimulatedSHGArchiveOutcome](self)
        self._archive_runner.completed.connect(self._on_archive_completed)
        self._archive_runner.became_idle.connect(self._on_archive_idle)
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(30_000)
        self._timer.timeout.connect(self._on_timeout)
        self._build_ui()
        shg_w.connect_pm5020_sync_signals(
            self.host.pm5020_panel.worker,
            on_quiesced=self._on_pm_quiesced,
            on_armed=self._on_pm_armed,
            on_data=self._on_pm_data,
            on_cleaned=self._on_pm_cleaned,
        )

    def _reset_run_fields(self) -> None:
        self._token = self._pm_generation = None
        self._request: OwnerRequest | None = None
        self._settings: SimulatedSyncSettings | None = None
        self._burst_config = BurstAcquisitionConfig()
        self._pm_channel_configs: tuple[tuple[PowerChannel, ChannelConfig], ...] = ()
        self._destination: Path | None = None
        self._ct_result: CT400SynchronizedPhaseResult | None = None
        self._pm_data: BurstPowerData | None = None
        self._ct_error = self._failure = ""
        self._ct_ack = self._pm_ack = self._pm_quiesced = self._pm_cleanup_requested = False
        self._cancelled = self._timed_out = False
        self._ct_thread_stopped = True

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        for text in (
            "SHG synchronized acquisition — SIMULATION ONLY. Physical CT400/PM5020 and EDFA are never operated.",
            "Timing unqualified; PM ticks are raw uint32. Zero-based alignment is provisional.",
        ):
            layout.addWidget(QLabel(text))
        self._output_dir_row = DirectoryBrowseRow(
            placeholder="Choose a directory for checksum-linked simulated archives",
            browse_label="Browse…",
            dialog_title="Choose simulated SHG archive directory",
            parent=self,
        )
        self.output_path, self.browse_button = self._output_dir_row.line_edit, self._output_dir_row.browse_button
        layout.addWidget(self._output_dir_row)
        buttons = QHBoxLayout()
        self.start_button = QPushButton("Start simulated synchronized SHG capture", self)
        self.stop_button = QPushButton("Cancel", self)
        self.recover_button = QPushButton("Confirm Operator Recovery", self)
        for btn, name, en, vis, fn in (
            (self.start_button, "shgSimulatedStartButton", True, True, self.start_capture),
            (self.stop_button, "shgSimulatedCancelButton", False, True, self.cancel),
            (self.recover_button, "shgSimulatedRecoverButton", False, False, self._on_recover_clicked),
        ):
            btn.setObjectName(name)
            btn.setEnabled(en)
            btn.setVisible(vis)
            btn.clicked.connect(fn)
            buttons.addWidget(btn)
        layout.addLayout(buttons)
        self.status_label = QLabel("Idle — simulated hardware only", self)
        self.status_label.setWordWrap(True)
        layout.addWidget(self.status_label)
        layout.addStretch(1)

    @property
    def _archive_lifecycle(self) -> ExportTaskLifecycle[SimulatedSHGArchiveOutcome]:
        return self._archive_runner.lifecycle

    @property
    def archiving(self) -> bool:
        return self._archive_runner.busy

    @property
    def active(self) -> bool:
        return self._token is not None or self._archive_runner.busy

    @property
    def quarantined(self) -> bool:
        return self._request is not None and not self.active

    @property
    def quarantined_request(self) -> OwnerRequest | None:
        return self._request if self.quarantined else None

    @property
    def has_lease_request(self) -> bool:
        return self._request is not None

    def sync_state_snapshot(self) -> SHGSyncStateSnapshot:
        """Return an immutable snapshot of the synchronized SHG lifecycle state."""
        return SHGSyncStateSnapshot(
            token=self._token,
            pm_generation=self._pm_generation,
            pm_quiesced=self._pm_quiesced,
            pm_cleanup_requested=self._pm_cleanup_requested,
            pm_ack=self._pm_ack,
            ct_ack=self._ct_ack,
            ct_worker_active=self._ct_worker is not None,
            ct_thread_active=self._ct_thread is not None,
            cancelled=self._cancelled,
            timed_out=self._timed_out,
            closing=self._closing,
            active=self.active,
            archiving=self.archiving,
            quarantined=self.quarantined,
            has_lease_request=self.has_lease_request,
        )

    def is_shutdown_requested(self) -> bool:
        return self._closing or self.host.is_shutdown_requested()

    def _update_recovery_controls(self) -> None:
        is_q, can_act = self.quarantined, not self.is_shutdown_requested()
        self.start_button.setEnabled(can_act and not self.active and not is_q)
        self.stop_button.setEnabled(self._token is not None)
        self.recover_button.setVisible(is_q)
        self.recover_button.setEnabled(can_act and is_q)

    @Slot()
    def _on_recover_clicked(self) -> None:
        if not self.quarantined or self.is_shutdown_requested():
            return
        still_ok = lambda: self.quarantined and not self.is_shutdown_requested()
        if not confirm_guarded_action(
            self,
            "Confirm Synchronized Resource Recovery",
            _RECOVER_MSG,
            still_valid=still_ok,
            context="SimulatedSHGPanel._on_recover_clicked",
        ):
            return
        try:
            self.confirm_operator_recovery(operator_confirmed=True)
        except Exception as exc:  # noqa: BLE001 - surface recovery refusal cleanly.
            logger.error("Synchronized operator recovery failed: %s", exc)
            self.status_label.setText(f"Operator recovery failed: {exc}")

    def confirm_operator_recovery(self, *, operator_confirmed: bool = False) -> bool:
        if self.active or self.is_shutdown_requested() or self._request is None:
            return False
        self.host.synchronized_owner_leases.confirm_operator_recovery(
            self._request, operator_confirmed=operator_confirmed
        )
        self._request = None
        shg_w.confirm_shg_post_recovery(self.host, operator_confirmed=operator_confirmed)
        self._update_recovery_controls()
        self.status_label.setText("Operator recovery confirmed — synchronized resources released.")
        return True

    @Slot()
    def start_capture(
        self, *, settings: SimulatedSyncSettings | None = None, destination_root: str | Path | None = None
    ) -> None:
        pre = shg_ctrl.evaluate_shg_host_preconditions(
            self.host,
            active=self.active,
            closing=self._closing,
            has_lease=self._request is not None,
            destination_root=destination_root,
            output_path_text=self.output_path.text(),
        )
        if not pre.can_start or pre.destination is None:
            if pre.status_message:
                self.status_label.setText(pre.status_message)
            return
        try:
            cfg = self.host.config
            resolved_settings = settings or shg_ctrl.build_default_sync_settings(cfg.scan_defaults, cfg.instruments)
        except (TypeError, ValueError) as exc:
            self.status_label.setText(f"Refused: invalid synchronized settings: {exc}")
            return
        panel = self.host.pm5020_panel
        pm_configs = panel.synchronized_channel_configs()
        self._generation += 1
        token = self._generation
        try:
            generation = panel.begin_synchronized_handoff(token)
        except RuntimeError as exc:
            self.status_label.setText(f"PM5020 handoff refused: {exc}")
            return
        self._reset_run_fields()
        self._token, self._pm_generation, self._settings = token, generation, resolved_settings
        self._pm_channel_configs, self._destination = pm_configs, pre.destination
        self.start_button.setEnabled(False)
        self.stop_button.setEnabled(True)
        self.status_label.setText("Waiting for PM owner-thread monitoring quiescence…")
        self._timer.start()

    def _matches(self, token: int, generation: int) -> bool:
        return self._token == token and self._pm_generation == generation

    @Slot(int, int, bool, str)
    def _on_pm_quiesced(self, token: int, generation: int, ok: bool, reason: str) -> None:
        if not self._matches(token, generation):
            if ok and (pm := self.host.initialized_pm5020_panel()) is not None:
                pm.sync_cleanup_requested.emit(token, generation)
            return
        if not ok:
            self._failure = f"PM owner handoff not confirmed: {reason}"
            self._finalize()
            return
        self._pm_quiesced = True
        if self._cancelled:
            self._fail("Cancelled during PM handoff")
            return
        try:
            req = self._request = shg_w.reserve_synchronized_leases(self.host, token, generation)
            self.host.pm5020_panel.sync_arm_requested.emit(
                token, generation, req.lease, self._burst_config, self._pm_channel_configs
            )
            self.status_label.setText("Both resources atomically reserved; awaiting PM arm acknowledgement…")
        except Exception as exc:  # noqa: BLE001 - an invalid lease is never permission to scan.
            self._fail(f"Synchronized reservation failed: {exc}")

    @Slot(int, int, bool, str)
    def _on_pm_armed(self, token: int, generation: int, ok: bool, reason: str) -> None:
        if not self._matches(token, generation):
            return
        if not ok or self._cancelled:
            self._fail(reason or "Cancelled before CT scan")
            return
        req, leases = self._request, self.host.synchronized_owner_leases
        if (
            req is None
            or not leases.acknowledge_pm_armed(req, generation=generation)
            or not leases.may_start_ct400(req)
        ):
            self._fail(
                "Missing atomic lease before CT start"
                if req is None
                else "CT start denied: PM arm or lease acknowledgement missing"
            )
            return
        try:
            device = self.host.ct400_device
            if not isinstance(device, DummyCT400) or self._settings is None:
                raise RuntimeError("CT device changed after reservation")
            worker = SimulatedCT400SyncWorker(device, self._settings)
            self._ct_worker, self._ct_thread_stopped = worker, False
            self._ct_thread = shg_w.start_ct400_sync_thread(
                self,
                worker,
                retire_fn=retire_worker_on_thread_finish,
                on_result=self._on_ct_result,
                on_finished=self._on_ct_thread_finished,
            )
            self.status_label.setText("PM armed; simulated CT400 synchronized scan running…")
        except Exception as exc:  # noqa: BLE001 - dispatch failure is not a successful CT scan.
            self._ct_worker, self._ct_thread, self._ct_thread_stopped = None, None, True
            self._fail(f"CT scan dispatch failed: {exc}")

    @Slot(object, str, bool)
    def _on_ct_result(self, result: object, error: str, cleanup_failed: bool) -> None:
        if self._token is None:
            return
        self._ct_result = result if isinstance(result, CT400SynchronizedPhaseResult) else None
        self._ct_error = error
        if cleanup_failed and self._request is not None:
            self.host.synchronized_owner_leases.quarantine(
                self._request, error or "CT400 synchronized cleanup did not confirm safe state"
            )
        self._on_ct_completion_ready()

    @Slot()
    def _on_ct_thread_finished(self) -> None:
        self._ct_thread_stopped, self._ct_thread, self._ct_worker = True, None, None
        self._on_ct_completion_ready()

    def _on_ct_completion_ready(self) -> None:
        if self._token is None or not self._ct_thread_stopped or self._ct_ack or self._request is None:
            return
        if self._ct_result is None and not self._ct_error:
            return
        self.host.synchronized_owner_leases.acknowledge_ct400_complete(
            self._request, generation=self._request.ct400_generation
        )
        self._ct_ack = True
        if self._ct_error or self._cancelled:
            self._fail(self._ct_error or "CT scan cancelled")
        elif self._pm_generation is not None and self._ct_result is not None:
            pm = self.host.pm5020_panel
            pm.sync_triggers_delivered.emit(self._token, self._pm_generation, self._ct_result.emitted_trigger_count)
            pm.sync_retrieve_requested.emit(self._token, self._pm_generation)

    @Slot(int, int, object, str)
    def _on_pm_data(self, token: int, generation: int, data: object, reason: str) -> None:
        if not self._matches(token, generation):
            return
        if reason or not isinstance(data, BurstPowerData) or self._cancelled:
            self._fail(reason or "PM retrieval cancelled or empty")
            return
        self._pm_data = data
        self._request_pm_cleanup()

    def _request_pm_cleanup(self) -> None:
        if not self._pm_cleanup_requested and self._token is not None:
            self._pm_cleanup_requested = True
            self.host.pm5020_panel.sync_cleanup_requested.emit(self._token, self._pm_generation)

    def _fail(self, reason: str) -> None:
        self._failure = self._failure or reason
        self.status_label.setText(f"Synchronized acquisition aborted: {self._failure}")
        if self._ct_worker is not None and not self._ct_thread_stopped:
            self._ct_worker.cancel()
            return
        if not self._pm_quiesced:
            return
        if self._request is not None and not self._ct_ack:
            self.host.synchronized_owner_leases.acknowledge_ct400_complete(
                self._request, generation=self._request.ct400_generation
            )
            self._ct_ack = True
        self._request_pm_cleanup()

    @Slot(int, int, bool, str)
    def _on_pm_cleaned(self, token: int, generation: int, ok: bool, reason: str) -> None:
        if not self._matches(token, generation):
            return
        req, leases = self._request, self.host.synchronized_owner_leases
        pm_ack, self._failure = shg_w.acknowledge_pm_cleaned_leases(
            leases, req, ok=ok, generation=generation, failure=self._failure, reason=reason
        )
        self._pm_ack = self._pm_ack or pm_ack
        if not self._ct_ack and req is not None and self._ct_thread_stopped:
            leases.acknowledge_ct400_complete(req, generation=req.ct400_generation)
            self._ct_ack = True
        self._finalize()

    @Slot(object)
    def _on_archive_completed(self, outcome: object) -> None:
        fallback = SimulatedSHGArchiveOutcome(False, "Unexpected archive worker outcome")
        self._pending_archive_outcome = outcome if isinstance(outcome, SimulatedSHGArchiveOutcome) else fallback

    @Slot()
    def _on_archive_idle(self) -> None:
        fallback = SimulatedSHGArchiveOutcome(False, "Archive worker stopped without reporting an outcome")
        outcome, self._pending_archive_outcome = self._pending_archive_outcome or fallback, None
        self._finish_ui_and_signal(outcome.success, outcome.message)

    def _finish_ui_and_signal(self, success: bool, message: str) -> None:
        self._update_recovery_controls()
        self.host.refresh_synchronized_status_ui()
        self.status_label.setText(message)
        self.finished.emit(success, message)
        if self._closing and not self.host.is_shutdown_complete():
            self.host.request_deferred_close()

    def _finalize(self) -> None:
        req, pm_data, ct_res = self._request, self._pm_data, self._ct_result
        arc = shg_ctrl.build_shg_archive_request(
            self._settings,
            ct_res,
            pm_data,
            self._destination,
            self._pm_channel_configs,
            archive_simulated_synchronized_capture,
        )
        fin = shg_ctrl.SHGFinalizeInput(
            req is not None,
            self._failure,
            self._cancelled,
            self._timed_out,
            self._closing,
            pm_data is not None,
            ct_res is not None,
            self._ct_ack,
            self._pm_ack,
            arc is not None,
        )
        plan, quarantined_req, success, message = shg_w.finalize_shg_host_and_leases(self.host, req, fin, self._failure)
        self._timer.stop()
        self._token = self._pm_generation = self._ct_result = self._pm_data = None
        self._request = quarantined_req
        if plan.should_archive and success and arc is not None:
            self._pending_archive_outcome = None
            archive_err = shg_w.start_shg_archive_worker(self._archive_runner, SimulatedSHGArchiveWorker, arc)
            if archive_err is None:
                self._update_recovery_controls()
                self.host.refresh_synchronized_status_ui()
                self.status_label.setText("Archiving simulated SHG capture in background…")
                return
            success, message = False, archive_err
        self._finish_ui_and_signal(success, message)

    @Slot()
    def cancel(self) -> None:
        if self._token is None:
            return
        self._cancelled = True
        if self._request is not None:
            self.host.synchronized_owner_leases.cancel(self._request)
        self._fail("Operator requested cancellation")

    def request_shutdown(self) -> None:
        self._closing = True
        self._update_recovery_controls()
        if self._token is not None:
            self.cancel()

    @Slot()
    def _on_timeout(self) -> None:
        if self._token is None:
            return
        self._timed_out = True
        self._failure = shg_w.apply_timeout_quarantine(
            self.host.synchronized_owner_leases, self._request, self._failure
        )
        if self._ct_worker is not None and not self._ct_thread_stopped:
            self.status_label.setText(f"Synchronized acquisition aborted: {self._failure}")
            self._ct_worker.cancel()
            self._timer.start()
            return
        if self._pm_quiesced and not self._pm_cleanup_requested:
            self._request_pm_cleanup()
        elif not self._pm_quiesced and self._pm_generation is not None and (pm := self.host.initialized_pm5020_panel()):
            pm.sync_cleanup_requested.emit(self._token, self._pm_generation)
        self._finalize()
