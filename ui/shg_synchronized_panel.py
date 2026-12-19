"""M4-E2B: Qt-owner synchronized acquisition, strictly Dummy instruments.

A PM5020 QThread owns every PM backend call. A dedicated CT400 scan QThread
owns all CT scan commands. Sync parsing, alignment, CSV writing, and streaming
SHA-256 archival execute off the GUI thread via ``ExportTaskLifecycle`` /
``TaskRunner``. This is NOT physical-trigger qualification.
"""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, override

import numpy as np
from PySide6.QtCore import QObject, Qt, QThread, QTimer, Signal, Slot
from PySide6.QtWidgets import (
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from hardware.ct400_types import LaserInput, LaserSource, ScanWaitResult
from hardware.dummy_ct400 import DummyCT400
from hardware.pm5020_types import BurstAcquisitionConfig, BurstPowerData, ChannelConfig, PowerChannel
from logic.export_task_lifecycle import ExportTaskLifecycle
from logic.laser_power import resolve_laser_source, resolve_safe_disable_parameters
from logic.qt_worker_lifecycle import retire_worker_on_thread_finish
from logic.simulated_synchronized_acquisition import (
    CT400SynchronizedPhaseResult,
    SimulatedSynchronizedCapture,
    SimulatedSyncSettings,
    execute_ct400_synchronized_scan,
)
from logic.simulated_synchronized_archive import archive_simulated_synchronized_capture
from logic.synchronized_owner_leases import OwnerRequest
from logic.task_runner import BaseWorker
from logic.trigger_sync_alignment import (
    DEFAULT_TICK_STEP_RELATIVE_TOLERANCE,
    align_ct400_burst,
    parse_ct400_sync_text,
)

if TYPE_CHECKING:
    from ui.main_window import MainWindow

logger = logging.getLogger("LabApp.shg_simulation")


@dataclass(frozen=True, slots=True)
class SimulatedSHGArchiveOutcome:
    """Result of off-GUI sync parsing, alignment, and checksummed archival."""

    success: bool
    message: str
    archive_path: Path | None = None


class SimulatedSHGArchiveWorker(BaseWorker):
    """Run sync parsing, burst alignment, CSV writing, and SHA-256 off the GUI thread."""

    outcome = Signal(object)

    def __init__(
        self,
        *,
        settings: SimulatedSyncSettings,
        status: ScanWaitResult,
        pm_burst: BurstPowerData,
        sync_text: str,
        ct400_wavelengths_nm: np.ndarray,
        ct400_detector_data: np.ndarray,
        destination_root: Path,
        milestone: str,
        burst_config: BurstAcquisitionConfig,
        pm5020_channel_configs: tuple[tuple[PowerChannel, ChannelConfig], ...],
        completed_at_utc: datetime,
        max_tick_step_relative_deviation: float | None = DEFAULT_TICK_STEP_RELATIVE_TOLERANCE,
    ) -> None:
        super().__init__()
        self._settings = settings
        self._status = status
        self._pm_burst = pm_burst
        self._sync_text = sync_text
        self._ct400_wavelengths_nm = ct400_wavelengths_nm
        self._ct400_detector_data = ct400_detector_data
        self._destination_root = destination_root
        self._milestone = milestone
        self._burst_config = burst_config
        self._pm5020_channel_configs = pm5020_channel_configs
        self._completed_at_utc = completed_at_utc
        self._max_tick_step_relative_deviation = max_tick_step_relative_deviation

    @Slot()
    @override
    def run(self) -> None:
        try:
            pulses = parse_ct400_sync_text(self._sync_text)
            aligned = align_ct400_burst(
                pulses,
                self._pm_burst,
                index_base=0,
                max_tick_step_relative_deviation=self._max_tick_step_relative_deviation,
            )
            capture = SimulatedSynchronizedCapture(
                settings=self._settings,
                status=self._status,
                pm_burst=self._pm_burst,
                sync_text=self._sync_text,
                pulses=pulses,
                aligned=aligned,
                ct400_wavelengths_nm=self._ct400_wavelengths_nm,
                ct400_detector_data=self._ct400_detector_data,
                completed_at_utc=self._completed_at_utc,
                burst_config=self._burst_config,
                pm5020_channel_configs=self._pm5020_channel_configs,
                tick_step_relative_tolerance=self._max_tick_step_relative_deviation,
            )
            path = archive_simulated_synchronized_capture(
                capture,
                self._destination_root,
                milestone=self._milestone,
            )
            self.outcome.emit(
                SimulatedSHGArchiveOutcome(
                    success=True,
                    message=f"Simulated SHG capture archived to {path}",
                    archive_path=path,
                )
            )
        except Exception as exc:  # noqa: BLE001 - never report a partial archive as success.
            logger.warning("Simulated SHG background archival failed: %s", exc)
            self.outcome.emit(
                SimulatedSHGArchiveOutcome(
                    success=False,
                    message=f"Archive failed: {exc}",
                    archive_path=None,
                )
            )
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
        self.cancel_event = threading.Event()
        self._stop_call_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._scan_started = False
        self._stop_issued = False
        self._stop_error = ""

    def _set_scan_started(self, active: bool) -> None:
        with self._state_lock:
            self._scan_started = active

    def _await_stop_error(self) -> str:
        with self._stop_call_lock, self._state_lock:
            return self._stop_error

    def _issue_stop_once(self) -> None:
        with self._stop_call_lock:
            with self._state_lock:
                if not self._scan_started or self._stop_issued:
                    return
                self._stop_issued = True
            try:
                # Uses only AbstractCT400.stop_scan(), never inspecting device._is_scanning.
                self.device.stop_scan()
            except Exception as exc:
                logger.exception("CT400 stop_scan failed during synchronized cancellation")
                with self._state_lock:
                    self._stop_error = str(exc)

    def cancel(self) -> None:
        self.cancel_event.set()
        self._issue_stop_once()

    @Slot()
    def run(self) -> None:
        result, error, cleanup_failed = execute_ct400_synchronized_scan(
            self.device,
            self.settings,
            cancel_event=self.cancel_event,
            on_scan_active_changed=self._set_scan_started,
            issue_stop=self._issue_stop_once,
            await_stop_error=self._await_stop_error,
        )
        self.completed.emit(result, error, cleanup_failed)


class SimulatedSHGPanel(QWidget):
    """Complete simulator-only tab with ownership/recovery mediated by Qt workers."""

    finished = Signal(bool, str)

    def __init__(self, window: MainWindow) -> None:
        super().__init__(window)
        self.host = window
        self.setObjectName("simulatedSHGTab")
        self._generation = 0
        self._token: int | None = None
        self._pm_generation: int | None = None
        self._request: OwnerRequest | None = None
        self._settings: SimulatedSyncSettings | None = None
        self._burst_config = BurstAcquisitionConfig()
        self._pm_channel_configs: tuple[tuple[PowerChannel, ChannelConfig], ...] = ()
        self._destination: Path | None = None
        self._ct_thread: QThread | None = None
        self._ct_worker: SimulatedCT400SyncWorker | None = None
        self._ct_thread_stopped = True
        self._ct_result: CT400SynchronizedPhaseResult | None = None
        self._ct_error = ""
        self._ct_ack = False
        self._pm_ack = False
        self._pm_quiesced = False
        self._pm_cleanup_requested = False
        self._pm_data: BurstPowerData | None = None
        self._failure = ""
        self._cancelled = False
        self._timed_out = False
        self._closing = False
        self._archive_lifecycle = ExportTaskLifecycle[SimulatedSHGArchiveOutcome](self)
        self._pending_archive_outcome: SimulatedSHGArchiveOutcome | None = None
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(30_000)
        self._timer.timeout.connect(self._on_timeout)

        layout = QVBoxLayout(self)
        layout.addWidget(
            QLabel("SHG synchronized acquisition — SIMULATION ONLY. Physical CT400/PM5020 and EDFA are never operated.")
        )
        layout.addWidget(QLabel("Timing unqualified; PM ticks are raw uint32. Zero-based alignment is provisional."))
        folder = QHBoxLayout()
        self.output_path = QLineEdit(self)
        self.output_path.setPlaceholderText("Choose a directory for checksum-linked simulated archives")
        self.browse_button = QPushButton("Browse…", self)
        self.browse_button.clicked.connect(self._browse)
        folder.addWidget(self.output_path)
        folder.addWidget(self.browse_button)
        layout.addLayout(folder)
        buttons = QHBoxLayout()
        self.start_button = QPushButton("Start simulated synchronized SHG capture", self)
        self.start_button.setObjectName("shgSimulatedStartButton")
        self.stop_button = QPushButton("Cancel", self)
        self.stop_button.setObjectName("shgSimulatedCancelButton")
        self.stop_button.setEnabled(False)
        self.recover_button = QPushButton("Confirm Operator Recovery", self)
        self.recover_button.setObjectName("shgSimulatedRecoverButton")
        self.recover_button.setEnabled(False)
        self.recover_button.setVisible(False)
        self.start_button.clicked.connect(self.start_capture)
        self.stop_button.clicked.connect(self.cancel)
        self.recover_button.clicked.connect(self._on_recover_clicked)
        buttons.addWidget(self.start_button)
        buttons.addWidget(self.stop_button)
        buttons.addWidget(self.recover_button)
        layout.addLayout(buttons)
        self.status_label = QLabel("Idle — simulated hardware only", self)
        self.status_label.setWordWrap(True)
        layout.addWidget(self.status_label)
        layout.addStretch(1)
        worker = self.host.pm5020_panel.worker
        worker.synchronized_quiesced.connect(self._on_pm_quiesced, Qt.ConnectionType.QueuedConnection)
        worker.synchronized_armed.connect(self._on_pm_armed, Qt.ConnectionType.QueuedConnection)
        worker.synchronized_data.connect(self._on_pm_data, Qt.ConnectionType.QueuedConnection)
        worker.synchronized_cleaned.connect(self._on_pm_cleaned, Qt.ConnectionType.QueuedConnection)

    @property
    def archiving(self) -> bool:
        """Whether background sync parsing, alignment, and archival is active."""
        return self._archive_lifecycle.busy

    @property
    def active(self) -> bool:
        return self._token is not None or self._archive_lifecycle.busy

    @property
    def quarantined(self) -> bool:
        return self._request is not None and not self.active

    @property
    def quarantined_request(self) -> OwnerRequest | None:
        return self._request if self.quarantined else None

    @property
    def has_lease_request(self) -> bool:
        """Whether this panel currently holds or quarantines a synchronized lease request."""
        return self._request is not None

    def _default_sync_settings(self) -> SimulatedSyncSettings:
        """Derive safe-state and laser-configuration defaults from MainWindow config."""
        defaults = self.host.config.scan_defaults
        instruments = self.host.config.instruments
        try:
            laser_input = LaserInput(defaults.input_port)
        except ValueError:
            laser_input = LaserInput.LI_1
        try:
            laser_type = resolve_laser_source(instruments.tunics_laser_type)
        except ValueError:
            laser_type = LaserSource.LS_TunicsPlus
        gpib_address = instruments.tunics_gpib_address if 0 <= instruments.tunics_gpib_address <= 30 else 10
        speed_nm_s = defaults.speed_nm_s if 10 <= defaults.speed_nm_s <= 100 else 10
        disable_params = resolve_safe_disable_parameters(defaults)
        disable_power = disable_params.power_mw if 1.0 <= disable_params.power_mw <= 10.0 else 1.0
        start_nm = 1545.0
        stop_nm = 1555.0
        laser_min = min(float(defaults.min_wavelength_nm), start_nm) if defaults.min_wavelength_nm > 0 else start_nm
        laser_max = max(float(defaults.max_wavelength_nm), stop_nm) if defaults.max_wavelength_nm > 0 else stop_nm
        return SimulatedSyncSettings(
            start_nm=start_nm,
            stop_nm=stop_nm,
            speed_nm_s=speed_nm_s,
            laser_input=laser_input,
            gpib_address=gpib_address,
            laser_type=laser_type,
            laser_min_wavelength_nm=laser_min,
            laser_max_wavelength_nm=laser_max,
            safe_disable_wavelength_nm=disable_params.wavelength_nm,
            safe_disable_power_mw=disable_power,
        )

    def _update_recovery_controls(self) -> None:
        is_quarantined = self.quarantined
        can_interact = not self._closing and not self.host.is_shutdown_requested()
        self.start_button.setEnabled(can_interact and not self.active and not is_quarantined)
        self.stop_button.setEnabled(self._token is not None)
        self.recover_button.setVisible(is_quarantined)
        self.recover_button.setEnabled(can_interact and is_quarantined)

    @Slot()
    def _on_recover_clicked(self) -> None:
        if not self.quarantined or self._closing or self.host.is_shutdown_requested():
            return
        reply = QMessageBox.question(
            self,
            "Confirm Synchronized Resource Recovery",
            "Synchronized CT400/PM5020 resources are quarantined after an unconfirmed cleanup or timeout.\n\n"
            "Have you verified both instruments are in a safe state and ready to release the quarantine?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        if self._closing or self.host.is_shutdown_requested():
            return
        try:
            self.confirm_operator_recovery(operator_confirmed=True)
        except Exception as exc:  # noqa: BLE001 - surface recovery refusal cleanly.
            logger.error("Synchronized operator recovery failed: %s", exc)
            self.status_label.setText(f"Operator recovery failed: {exc}")

    def confirm_operator_recovery(self, *, operator_confirmed: bool = False) -> bool:
        """Explicit operator recovery hook for a quarantined synchronized lease."""
        if self.active or self._closing or self.host.is_shutdown_requested():
            return False
        request = self._request
        if request is None:
            return False
        self.host.synchronized_owner_leases.confirm_operator_recovery(
            request,
            operator_confirmed=operator_confirmed,
        )
        self._request = None
        pm_panel = self.host.initialized_pm5020_panel()
        if pm_panel is not None:
            pm_panel.request_synchronized_recovery(operator_confirmed=operator_confirmed)
            pm_panel.refresh_after_external_recovery()
        self._update_recovery_controls()
        self.host.restore_synchronized_ct400_ui()
        self.host.refresh_synchronized_status_ui(refresh_ct400_visuals=True)
        self.status_label.setText("Operator recovery confirmed — synchronized resources released.")
        return True

    def _browse(self) -> None:
        if self._closing or self.host.is_shutdown_requested():
            return
        directory = QFileDialog.getExistingDirectory(self, "Choose simulated SHG archive directory")
        if self._closing or self.host.is_shutdown_requested():
            return
        if directory:
            self.output_path.setText(directory)

    @Slot()
    def start_capture(
        self, *, settings: SimulatedSyncSettings | None = None, destination_root: str | Path | None = None
    ) -> None:
        if self.active or self._closing or self.host.is_shutdown_requested():
            return
        if self._request is not None:
            self.status_label.setText(
                "Refused: synchronized resources are quarantined; confirm operator recovery first."
            )
            return
        panel = self.host.pm5020_panel
        device = self.host.ct400_device
        if not isinstance(device, DummyCT400) or panel.backend_mode != "simulation":
            self.status_label.setText("Refused: both instrument backends must be simulated.")
            return
        if not self.host.is_ct400_available_for_new_operation():
            self.status_label.setText("Refused: CT400 is busy, recovering, or not authorized.")
            return
        if self.host.is_ct400_campaign_active():
            self.status_label.setText("Refused: supervised calibration owns CT400.")
            return
        if not self.host.is_edfa_disconnected():
            self.status_label.setText("Refused: disconnect EDFA before simulated synchronized acquisition.")
            return
        destination = Path(destination_root) if destination_root is not None else Path(self.output_path.text())
        if not str(destination).strip() or (destination_root is None and not self.output_path.text().strip()):
            self.status_label.setText("Choose an archive directory before starting.")
            return
        try:
            resolved_settings = settings if settings is not None else self._default_sync_settings()
        except (TypeError, ValueError) as exc:
            self.status_label.setText(f"Refused: invalid synchronized settings: {exc}")
            return
        pm_channel_configs = panel.synchronized_channel_configs()
        self._generation += 1
        token = self._generation
        try:
            generation = panel.begin_synchronized_handoff(token)
        except RuntimeError as exc:
            self.status_label.setText(f"PM5020 handoff refused: {exc}")
            return
        self._token = token
        self._pm_generation = generation
        self._request = None
        self._settings = resolved_settings
        self._burst_config = BurstAcquisitionConfig()
        self._pm_channel_configs = pm_channel_configs
        self._destination = destination
        self._ct_result = None
        self._ct_error = ""
        self._ct_ack = False
        self._pm_ack = False
        self._pm_quiesced = False
        self._pm_cleanup_requested = False
        self._pm_data = None
        self._failure = ""
        self._cancelled = False
        self._timed_out = False
        self._ct_thread_stopped = True
        self.start_button.setEnabled(False)
        self.stop_button.setEnabled(True)
        self.status_label.setText("Waiting for PM owner-thread monitoring quiescence…")
        self._timer.start()

    def _matches(self, token: int, generation: int) -> bool:
        return self._token == token and self._pm_generation == generation

    @Slot(int, int, bool, str)
    def _on_pm_quiesced(self, token: int, generation: int, ok: bool, reason: str) -> None:
        if not self._matches(token, generation):
            if ok:
                pm_panel = self.host.initialized_pm5020_panel()
                if pm_panel is not None:
                    pm_panel.sync_cleanup_requested.emit(token, generation)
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
            if not self.host.is_ct400_available_for_new_operation():
                raise RuntimeError("CT400 was claimed while PM handoff was pending")
            protocol = self.host.synchronized_owner_leases
            req = protocol.reserve(ct400_generation=token, pm5020_generation=generation)
            self._request = req
            # Project the combined lease into existing CT controls without
            # forging a second CT400OperationState/lease.
            self.host.begin_synchronized_acquisition_ui()
            protocol.acknowledge_pm_quiesced(req, generation=generation)
            protocol.acknowledge_ct400_ready(req, generation=token)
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
        request = self._request
        if request is None:
            self._fail("Missing atomic lease before CT start")
            return
        protocol = self.host.synchronized_owner_leases
        if not protocol.acknowledge_pm_armed(request, generation=generation) or not protocol.may_start_ct400(request):
            self._fail("CT start denied: PM arm or lease acknowledgement missing")
            return
        try:
            device = self.host.ct400_device
            if not isinstance(device, DummyCT400) or self._settings is None:
                raise RuntimeError("CT device changed after reservation")
            worker = SimulatedCT400SyncWorker(device, self._settings)
            thread = QThread(self)
            self._ct_worker = worker
            self._ct_thread = thread
            self._ct_thread_stopped = False
            # Until dispatch wiring succeeds, an unstarted worker has no
            # execution event loop. Keep its native tree GUI-owned.
            worker.setParent(thread)
            thread.started.connect(worker.run)
            worker.completed.connect(self._on_ct_result, Qt.ConnectionType.QueuedConnection)
            worker.completed.connect(thread.quit, Qt.ConnectionType.DirectConnection)
            # Register first: return affinity and discard pending commands in
            # the finishing thread, then join/parent/delete on the GUI thread
            # before the owner consumes completion or drops its references.
            retire_worker_on_thread_finish(thread, worker)
            thread.finished.connect(self._on_ct_thread_finished, Qt.ConnectionType.QueuedConnection)
            thread.finished.connect(thread.deleteLater)
            worker.setParent(None)
            worker.moveToThread(thread)
            thread.start()
            self.status_label.setText("PM armed; simulated CT400 synchronized scan running…")
        except Exception as exc:  # noqa: BLE001 - dispatch failure is not a successful CT scan.
            if self._ct_thread is not None and not self._ct_thread.isRunning():
                self._ct_thread_stopped = True
                self._ct_thread.deleteLater()
                self._ct_thread = None
                if self._ct_worker is not None:
                    self._ct_worker.deleteLater()
                self._ct_worker = None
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
        self._ct_thread_stopped = True
        self._ct_thread = None
        self._ct_worker = None
        self._on_ct_completion_ready()

    def _on_ct_completion_ready(self) -> None:
        if self._token is None or not self._ct_thread_stopped or self._ct_ack:
            return
        if self._ct_result is None and not self._ct_error:
            return
        request = self._request
        if request is None:
            return
        self.host.synchronized_owner_leases.acknowledge_ct400_complete(request, generation=request.ct400_generation)
        self._ct_ack = True
        if self._ct_error or self._cancelled:
            self._fail(self._ct_error or "CT scan cancelled")
        elif self._pm_generation is not None and self._token is not None and self._ct_result is not None:
            self.host.pm5020_panel.sync_triggers_delivered.emit(
                self._token, self._pm_generation, self._ct_result.emitted_trigger_count
            )
            self.host.pm5020_panel.sync_retrieve_requested.emit(self._token, self._pm_generation)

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
        if self._pm_cleanup_requested or self._token is None:
            return
        self._pm_cleanup_requested = True
        self.host.pm5020_panel.sync_cleanup_requested.emit(self._token, self._pm_generation)

    def _fail(self, reason: str) -> None:
        self._failure = self._failure or reason
        self.status_label.setText(f"Synchronized acquisition aborted: {self._failure}")
        if self._ct_worker is not None and not self._ct_thread_stopped:
            self._ct_worker.cancel()
            return
        if not self._pm_quiesced:
            # A queued owner-thread close is still outstanding; never send a
            # competing cleanup request ahead of its acknowledgment.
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
        request = self._request
        if not ok:
            self._failure = self._failure or f"PM cleanup not confirmed: {reason}"
            if request is not None:
                self.host.synchronized_owner_leases.quarantine(request, self._failure)
        else:
            self._pm_ack = True
            if request is not None:
                self.host.synchronized_owner_leases.acknowledge_pm_complete(request, generation=generation)
        if not self._ct_ack and request is not None and self._ct_thread_stopped:
            self.host.synchronized_owner_leases.acknowledge_ct400_complete(request, generation=request.ct400_generation)
            self._ct_ack = True
        self._finalize()

    def _start_background_archive(
        self,
        *,
        settings: SimulatedSyncSettings,
        ct_result: CT400SynchronizedPhaseResult,
        pm_burst: BurstPowerData,
        destination: Path,
        burst_config: BurstAcquisitionConfig,
        pm_channel_configs: tuple[tuple[PowerChannel, ChannelConfig], ...],
    ) -> None:
        worker = SimulatedSHGArchiveWorker(
            settings=settings,
            status=ct_result.status,
            pm_burst=pm_burst,
            sync_text=ct_result.sync_text,
            ct400_wavelengths_nm=ct_result.wavelengths_nm,
            ct400_detector_data=ct_result.detector_data,
            destination_root=destination,
            milestone="M4-E2B",
            burst_config=burst_config,
            pm5020_channel_configs=pm_channel_configs,
            completed_at_utc=datetime.now(UTC),
        )
        self._pending_archive_outcome = None
        self._archive_lifecycle.start(
            worker,
            on_outcome=self._on_archive_outcome,
            on_thread_finished=self._on_archive_thread_finished,
            on_destroyed=self._on_archive_task_destroyed,
        )

    @Slot(object)
    def _on_archive_outcome(self, outcome: object) -> None:
        if isinstance(outcome, SimulatedSHGArchiveOutcome):
            self._archive_lifecycle.set_outcome(outcome)
        else:
            self._archive_lifecycle.set_outcome(SimulatedSHGArchiveOutcome(False, "Unexpected archive worker outcome"))
        self._finish_archive_if_ready()

    @Slot()
    def _on_archive_thread_finished(self) -> None:
        self._archive_lifecycle.set_thread_finished()
        self._finish_archive_if_ready()

    def _finish_archive_if_ready(self) -> None:
        result = self._archive_lifecycle.take_ready_result()
        if result is not None:
            self._pending_archive_outcome = result
        self._notify_archive_idle()

    def _on_archive_task_destroyed(self, task_id: int) -> None:
        self._archive_lifecycle.release_destroyed(task_id)
        self._notify_archive_idle()

    def _notify_archive_idle(self) -> None:
        if not self._archive_lifecycle.take_idle_notification():
            return
        outcome = self._pending_archive_outcome or SimulatedSHGArchiveOutcome(
            False, "Archive worker stopped without reporting an outcome"
        )
        self._pending_archive_outcome = None
        self._update_recovery_controls()
        self.host.refresh_synchronized_status_ui()
        self.status_label.setText(outcome.message)
        self.finished.emit(outcome.success, outcome.message)
        if self._closing and not self.host.is_shutdown_complete():
            self.host.request_deferred_close()

    def _finalize(self) -> None:
        request = self._request
        success = bool(
            not self._failure
            and not self._cancelled
            and not self._timed_out
            and not self._closing
            and self._pm_data is not None
            and self._ct_result is not None
        )
        message = self._failure or ("Synchronized simulation completed" if success else "Synchronized run cancelled")
        quarantined_request: OwnerRequest | None = None
        if request is not None:
            try:
                if self._timed_out:
                    self.host.synchronized_owner_leases.quarantine(request, "Synchronized owner response timeout")
                if self._ct_ack and self._pm_ack and not self._timed_out:
                    self.host.synchronized_owner_leases.release_after_cleanup(request)
                else:
                    self.host.synchronized_owner_leases.quarantine(request, message)
                    quarantined_request = request
                    success = False
            except Exception as exc:  # noqa: BLE001 - quarantine never authorizes another run.
                logger.error("Synchronized lease cannot be released: %s", exc)
                if self.host.synchronized_owner_leases.active_request is request:
                    quarantined_request = request
                success = False
                message = f"{self._failure}; Recovery required: {exc}" if self._failure else f"Recovery required: {exc}"

        archive_settings = self._settings
        archive_ct_result = self._ct_result
        archive_destination = self._destination
        archive_pm_data = self._pm_data
        archive_burst_config = self._burst_config
        archive_pm_configs = self._pm_channel_configs

        self._timer.stop()
        pm_panel = self.host.initialized_pm5020_panel()
        if pm_panel is not None:
            pm_panel.finish_synchronized_handoff()
        self.host.restore_synchronized_ct400_ui()
        self._token = None
        self._pm_generation = None
        self._request = quarantined_request
        self._ct_result = None
        self._pm_data = None

        if success:
            try:
                if (
                    archive_settings is None
                    or archive_ct_result is None
                    or archive_destination is None
                    or archive_pm_data is None
                ):
                    raise RuntimeError("Missing synchronized capture state")
                self._start_background_archive(
                    settings=archive_settings,
                    ct_result=archive_ct_result,
                    pm_burst=archive_pm_data,
                    destination=archive_destination,
                    burst_config=archive_burst_config,
                    pm_channel_configs=archive_pm_configs,
                )
            except Exception as exc:  # noqa: BLE001 - never report a failed dispatch as success.
                success = False
                message = f"Archive failed: {exc}"
            else:
                self._update_recovery_controls()
                self.host.refresh_synchronized_status_ui()
                self.status_label.setText("Archiving simulated SHG capture in background…")
                return

        self._update_recovery_controls()
        self.host.refresh_synchronized_status_ui()
        self.status_label.setText(message)
        self.finished.emit(success, message)
        if self._closing and not self.host.is_shutdown_complete():
            self.host.request_deferred_close()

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
        if self._request is not None:
            self._failure = self._failure or "Owner-thread response timed out; resources quarantined"
            self.host.synchronized_owner_leases.quarantine(self._request, "Synchronized owner response timeout")
        else:
            self._failure = self._failure or "Owner-thread quiesce timed out before lease reservation"
        if self._ct_worker is not None and not self._ct_thread_stopped:
            self.status_label.setText(f"Synchronized acquisition aborted: {self._failure}")
            self._ct_worker.cancel()
            # Keep the timer armed so a wedged cleanup after CT exit still finalizes.
            self._timer.start()
            return
        if self._pm_quiesced and not self._pm_cleanup_requested:
            self._request_pm_cleanup()
        elif not self._pm_quiesced and self._token is not None and self._pm_generation is not None:
            pm_panel = self.host.initialized_pm5020_panel()
            if pm_panel is not None:
                pm_panel.sync_cleanup_requested.emit(self._token, self._pm_generation)
        self._finalize()
