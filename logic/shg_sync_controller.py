"""Pure zero-Qt orchestration helpers for SimulatedSHGPanel."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import numpy as np

from hardware.ct400_types import LaserInput, LaserSource, ScanWaitResult
from hardware.pm5020_types import BurstAcquisitionConfig, BurstPowerData, ChannelConfig, PowerChannel
from logic.laser_power import resolve_laser_source, resolve_safe_disable_parameters
from logic.simulated_synchronized_acquisition import (
    CT400SynchronizedPhaseResult,
    SimulatedSynchronizedCapture,
    SimulatedSyncSettings,
)
from logic.simulated_synchronized_archive import archive_simulated_synchronized_capture
from logic.trigger_sync_alignment import DEFAULT_TICK_STEP_RELATIVE_TOLERANCE, align_ct400_burst, parse_ct400_sync_text

logger = logging.getLogger("LabApp.shg_simulation")
LeaseFinalizeAction = Literal["none", "release", "quarantine"]


@dataclass(frozen=True, slots=True)
class SimulatedSHGArchiveOutcome:
    """Result of off-GUI sync parsing, alignment, and checksummed archival."""

    success: bool
    message: str
    archive_path: Path | None = None


@dataclass(frozen=True, slots=True)
class SHGArchiveRequest:
    """Immutable inputs for off-GUI sync parsing, burst alignment, and archival."""

    settings: SimulatedSyncSettings
    status: ScanWaitResult
    pm_burst: BurstPowerData
    sync_text: str
    ct400_wavelengths_nm: np.ndarray
    ct400_detector_data: np.ndarray
    destination_root: Path
    milestone: str
    burst_config: BurstAcquisitionConfig
    pm5020_channel_configs: tuple[tuple[PowerChannel, ChannelConfig], ...]
    completed_at_utc: datetime
    max_tick_step_relative_deviation: float | None = DEFAULT_TICK_STEP_RELATIVE_TOLERANCE
    archive_fn: Callable[..., Path] = archive_simulated_synchronized_capture


@dataclass(frozen=True, slots=True)
class SHGStartPreconditionInput:
    active: bool
    closing: bool
    shutdown_requested: bool
    has_lease_request: bool
    ct400_is_dummy: bool
    pm5020_backend_mode: str
    ct400_available: bool
    ct400_campaign_active: bool
    edfa_disconnected: bool
    destination_root: str | Path | None
    output_path_text: str


@dataclass(frozen=True, slots=True)
class SHGStartPreconditionResult:
    can_start: bool
    status_message: str | None = None
    destination: Path | None = None


@dataclass(frozen=True, slots=True)
class SHGFinalizeInput:
    has_request: bool
    failure: str
    cancelled: bool
    timed_out: bool
    closing: bool
    has_pm_data: bool
    has_ct_result: bool
    ct_ack: bool
    pm_ack: bool
    has_archive_inputs: bool


@dataclass(frozen=True, slots=True)
class SHGFinalizePlan:
    lease_action: LeaseFinalizeAction
    quarantine_timeout_first: bool
    quarantine_reason: str
    should_archive: bool
    final_success: bool
    status_message: str


def build_default_sync_settings(scan_defaults: Any, instruments: Any) -> SimulatedSyncSettings:
    """Derive safe-state and laser-configuration defaults from MainWindow config."""
    try:
        laser_input = LaserInput(scan_defaults.input_port)
    except ValueError:
        laser_input = LaserInput.LI_1
    try:
        laser_type = resolve_laser_source(instruments.tunics_laser_type)
    except ValueError:
        laser_type = LaserSource.LS_TunicsPlus
    gpib_address = instruments.tunics_gpib_address if 0 <= instruments.tunics_gpib_address <= 30 else 10
    speed_nm_s = scan_defaults.speed_nm_s if 10 <= scan_defaults.speed_nm_s <= 100 else 10
    disable_params = resolve_safe_disable_parameters(scan_defaults)
    disable_power = disable_params.power_mw if 1.0 <= disable_params.power_mw <= 10.0 else 1.0
    start_nm, stop_nm = 1545.0, 1555.0
    laser_min = (
        min(float(scan_defaults.min_wavelength_nm), start_nm) if scan_defaults.min_wavelength_nm > 0 else start_nm
    )
    laser_max = max(float(scan_defaults.max_wavelength_nm), stop_nm) if scan_defaults.max_wavelength_nm > 0 else stop_nm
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


def _resolve_archive_destination(destination_root: str | Path | None, output_path_text: str) -> Path | None:
    if destination_root is None:
        return Path(output_path_text) if output_path_text.strip() else None
    destination = Path(destination_root)
    return destination if str(destination).strip() else None


def evaluate_shg_start_preconditions(inputs: SHGStartPreconditionInput) -> SHGStartPreconditionResult:
    """Validate host, lease, simulation-mode, EDFA, and destination preconditions in strict order."""
    if inputs.active or inputs.closing or inputs.shutdown_requested:
        return SHGStartPreconditionResult(False)
    refusals: tuple[tuple[bool, str], ...] = (
        (inputs.has_lease_request, "Refused: synchronized resources are quarantined; confirm operator recovery first."),
        (
            not inputs.ct400_is_dummy or inputs.pm5020_backend_mode != "simulation",
            "Refused: both instrument backends must be simulated.",
        ),
        (not inputs.ct400_available, "Refused: CT400 is busy, recovering, or not authorized."),
        (inputs.ct400_campaign_active, "Refused: supervised calibration owns CT400."),
        (not inputs.edfa_disconnected, "Refused: disconnect EDFA before simulated synchronized acquisition."),
    )
    for blocked, reason in refusals:
        if blocked:
            return SHGStartPreconditionResult(False, reason)
    destination = _resolve_archive_destination(inputs.destination_root, inputs.output_path_text)
    if destination is None:
        return SHGStartPreconditionResult(False, "Choose an archive directory before starting.")
    return SHGStartPreconditionResult(True, destination=destination)


def evaluate_shg_host_preconditions(
    host: Any,
    *,
    active: bool,
    closing: bool,
    has_lease: bool,
    destination_root: str | Path | None,
    output_path_text: str,
) -> SHGStartPreconditionResult:
    """Gather host/panel flags and evaluate SHG start preconditions."""
    from hardware.dummy_ct400 import DummyCT400

    return evaluate_shg_start_preconditions(
        SHGStartPreconditionInput(
            active,
            closing,
            host.is_shutdown_requested(),
            has_lease,
            isinstance(host.ct400_device, DummyCT400),
            host.pm5020_panel.backend_mode,
            host.is_ct400_available_for_new_operation(),
            host.is_ct400_campaign_active(),
            host.is_edfa_disconnected(),
            destination_root,
            output_path_text,
        )
    )


def build_shg_finalize_plan(inputs: SHGFinalizeInput) -> SHGFinalizePlan:
    """Decide lease disposition, archival dispatch, and final status text for a synchronized run."""
    run_clean = not inputs.failure and not inputs.cancelled and not inputs.timed_out and not inputs.closing
    initial_success = run_clean and inputs.has_pm_data and inputs.has_ct_result
    message = inputs.failure or (
        "Synchronized simulation completed" if initial_success else "Synchronized run cancelled"
    )
    lease_action: LeaseFinalizeAction = "none"
    quarantine_timeout_first, final_success = False, initial_success
    if inputs.has_request:
        quarantine_timeout_first = inputs.timed_out
        if inputs.ct_ack and inputs.pm_ack and not inputs.timed_out:
            lease_action = "release"
        else:
            lease_action, final_success = "quarantine", False
    if final_success and not inputs.has_archive_inputs:
        return SHGFinalizePlan(
            lease_action,
            quarantine_timeout_first,
            message,
            False,
            False,
            "Archive failed: Missing synchronized capture state",
        )
    return SHGFinalizePlan(lease_action, quarantine_timeout_first, message, final_success, final_success, message)


def format_lease_release_error(failure: str, exc: Exception) -> str:
    return f"{failure}; Recovery required: {exc}" if failure else f"Recovery required: {exc}"


def apply_shg_lease_finalization(leases: Any, req: Any, plan: SHGFinalizePlan, failure: str) -> tuple[Any, str | None]:
    """Execute the pure finalization plan against the synchronized owner lease coordinator."""
    if req is None or plan.lease_action == "none":
        return None, None
    try:
        if plan.quarantine_timeout_first:
            leases.quarantine(req, "Synchronized owner response timeout")
        if plan.lease_action == "release":
            leases.release_after_cleanup(req)
            return None, None
        leases.quarantine(req, plan.quarantine_reason)
        return req, None
    except Exception as exc:  # noqa: BLE001 - quarantine never authorizes another run.
        logger.error("Synchronized lease cannot be released: %s", exc)
        return (req if leases.active_request is req else None), format_lease_release_error(failure, exc)


def build_shg_archive_request(
    settings: SimulatedSyncSettings | None,
    ct_result: CT400SynchronizedPhaseResult | None,
    pm_data: BurstPowerData | None,
    destination: Path | None,
    pm_channel_configs: tuple[tuple[PowerChannel, ChannelConfig], ...],
    archive_fn: Callable[..., Path],
) -> SHGArchiveRequest | None:
    if settings is None or ct_result is None or destination is None or pm_data is None:
        return None
    return SHGArchiveRequest(
        settings,
        ct_result.status,
        pm_data,
        ct_result.sync_text,
        ct_result.wavelengths_nm,
        ct_result.detector_data,
        destination,
        "M4-E2B",
        BurstAcquisitionConfig(),
        pm_channel_configs,
        datetime.now(UTC),
        archive_fn=archive_fn,
    )


def execute_shg_archive_request(request: SHGArchiveRequest) -> SimulatedSHGArchiveOutcome:
    """Parse sync pulses, align PM5020 burst, enforce Gate Q2-E ``timing_qualified=False``, and archive."""
    try:
        pulses = parse_ct400_sync_text(request.sync_text)
        aligned = align_ct400_burst(
            pulses,
            request.pm_burst,
            index_base=0,
            max_tick_step_relative_deviation=request.max_tick_step_relative_deviation,
        )
        capture = SimulatedSynchronizedCapture(
            settings=request.settings,
            status=request.status,
            pm_burst=request.pm_burst,
            sync_text=request.sync_text,
            pulses=pulses,
            aligned=aligned,
            ct400_wavelengths_nm=request.ct400_wavelengths_nm,
            ct400_detector_data=request.ct400_detector_data,
            completed_at_utc=request.completed_at_utc,
            timing_qualified=False,
            burst_config=request.burst_config,
            pm5020_channel_configs=request.pm5020_channel_configs,
            tick_step_relative_tolerance=request.max_tick_step_relative_deviation,
        )
        path = request.archive_fn(capture, request.destination_root, milestone=request.milestone)
        return SimulatedSHGArchiveOutcome(True, f"Simulated SHG capture archived to {path}", path)
    except Exception as exc:  # noqa: BLE001 - never report a partial archive as success.
        logger.warning("Simulated SHG background archival failed: %s", exc)
        return SimulatedSHGArchiveOutcome(False, f"Archive failed: {exc}", None)
