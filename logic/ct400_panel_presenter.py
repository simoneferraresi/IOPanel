"""Zero-Qt CT400 scan/monitor presenter, input validation, action policy, and ETA formatting."""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from hardware.ct400_types import CT400ScanResultKind, Detector, LaserInput, PowerData
from logic.laser_power import (
    SafeDisableParameters,
    parse_wavelength_nm,
    validate_laser_power_mw,
    validate_scan_wavelength_range,
)
from logic.scan_eta import ScanTimeEstimate, estimate_scan_duration, format_duration
from logic.scan_measurement import ScanAcquisitionSettings

SCAN_STATUS_COMPLETED = "Status: Completed"
SCAN_STATUS_COMPLETED_WITH_WARNING = "Status: Completed with warning"
SCAN_STATUS_CANCELLED = "Status: Cancelled"
SCAN_STATUS_FAILED = "Status: Failed"

_CALIBRATED_ETA_TOOLTIP = (
    "Lab-calibrated approximate total scan duration (including worker setup and cleanup). "
    "Valid only for the tested single-detector CT400 conditions; speed is a Connect-time command, "
    "not device readback. The 5 nm/s correction is provisional."
)
_NOMINAL_ETA_TOOLTIP = (
    "Nominal wavelength sweep time only; no validated empirical calibration for these settings. "
    "Setup and cleanup are excluded. Speed is the configured Connect-time command, not device readback."
)

_MONITOR_DETECTOR_LABELS: tuple[tuple[Detector, str], ...] = (
    (Detector.DE_1, "Det 1"),
    (Detector.DE_2, "Det 2"),
    (Detector.DE_3, "Det 3"),
    (Detector.DE_4, "Det 4"),
)


def _validate_request_wavelengths(start_wl: float, end_wl: float, disable_wl: float) -> tuple[float, float, float]:
    if isinstance(start_wl, bool) or isinstance(end_wl, bool) or isinstance(disable_wl, bool):
        raise TypeError("ScanWorker wavelengths must be finite numbers.")
    start_f, end_f, disable_f = float(start_wl), float(end_wl), float(disable_wl)
    if not (math.isfinite(start_f) and math.isfinite(end_f) and math.isfinite(disable_f)):
        raise ValueError("ScanWorker wavelengths must be finite.")
    if start_f <= 0.0 or end_f <= 0.0 or disable_f <= 0.0 or start_f >= end_f:
        raise ValueError("ScanWorker requires positive, strictly ascending wavelengths.")
    return start_f, end_f, disable_f


def _validate_request_resolution(resolution: int) -> int:
    if isinstance(resolution, bool):
        raise TypeError("ScanWorker resolution must be a positive integer.")
    resolution_int = int(resolution)
    if resolution_int <= 0:
        raise ValueError("ScanWorker resolution must be a positive integer.")
    return resolution_int


@dataclass(frozen=True)
class ScanRequest:
    """Validated immutable command payload for ``ScanWorker``."""

    start_wl: float
    end_wl: float
    resolution: int
    laser_power: float
    input_port: LaserInput
    disable_wl: float = 1550.0
    disable_power: float = 1.0
    acquisition_settings: ScanAcquisitionSettings | None = None
    configured_speed_nm_s: float | None = None
    scan_id: str | None = None

    def __post_init__(self) -> None:
        start_f, end_f, disable_f = _validate_request_wavelengths(self.start_wl, self.end_wl, self.disable_wl)
        resolution_int = _validate_request_resolution(self.resolution)
        validated_power_mw = validate_laser_power_mw(self.laser_power)
        validated_disable_power_mw = validate_laser_power_mw(self.disable_power)
        object.__setattr__(self, "start_wl", start_f)
        object.__setattr__(self, "end_wl", end_f)
        object.__setattr__(self, "disable_wl", disable_f)
        object.__setattr__(self, "resolution", resolution_int)
        object.__setattr__(self, "laser_power", validated_power_mw)
        object.__setattr__(self, "disable_power", validated_disable_power_mw)


@dataclass(frozen=True)
class ScanInputDraft:
    """Snapshot of raw scan panel inputs captured before pure validation."""

    start_wl_text: str
    start_wl_acceptable: bool
    end_wl_text: str
    end_wl_acceptable: bool
    resolution_text: str
    resolution_acceptable: bool
    motor_speed_text: str
    motor_speed_acceptable: bool
    entered_laser_power: str
    entered_laser_power_unit: str
    laser_power_mw: float
    input_port: object
    selected_detectors: tuple[Detector, ...]
    min_wavelength_nm: float
    max_wavelength_nm: float
    disable_params: SafeDisableParameters
    is_simulated: bool = False
    connected_speed_nm_s: int | None = None


@dataclass(frozen=True)
class ValidatedScanParameters:
    """Validated scan parameters ready to launch a CT400 scan worker."""

    start_wl: float
    end_wl: float
    resolution: int
    motor_speed: str
    laser_power_mw: float
    input_port_enum: LaserInput
    selected_detectors: tuple[Detector, ...]
    entered_laser_power: str
    entered_laser_power_unit: str
    disable_params: SafeDisableParameters


@dataclass(frozen=True)
class MonitorInputDraft:
    """Snapshot of raw monitor panel inputs captured before pure validation."""

    wavelength_text: str
    wavelength_acceptable: bool
    laser_power_mw: float
    input_port: object
    detector_flags: tuple[bool, ...]
    min_wavelength_nm: float
    max_wavelength_nm: float


@dataclass(frozen=True)
class ValidatedMonitorParameters:
    """Validated monitor parameters ready to command the CT400 laser."""

    wavelength_nm: float
    laser_power_mw: float
    input_port: LaserInput
    detector_flags: tuple[bool, bool, bool, bool]


@dataclass(frozen=True)
class CT400ActionPolicyState:
    """Pure state snapshot governing enablement and disabled-reason tooltips on scan/monitor panels."""

    action_kind: Literal["scan", "monitor"]
    is_connected: bool
    shutting_down: bool
    operation_state: str
    owns_operation: bool
    selected_input_authorized: bool
    connected_laser_input: LaserInput | None
    calibration_blocked: bool = False
    stop_pending: bool = False
    safety_quarantined: bool = False


@dataclass(frozen=True)
class CT400ControlAvailability:
    """Computed enablement flags and disabled-reason tooltip for CT400 panels."""

    config_inputs_enabled: bool
    action_button_enabled: bool
    disabled_reason: str


@dataclass(frozen=True)
class EnrichedScanTiming:
    """Pure GUI-side scan timing enrichment result returned to the scan panel."""

    summary: dict[str, object] | None
    gui_completion_latency_seconds: float | None
    duration_mismatch: tuple[float, float] | None


def _validate_scan_speed_draft(draft: ScanInputDraft) -> None:
    if not draft.motor_speed_acceptable:
        raise ValueError(f"Scan speed {draft.motor_speed_text!r} nm/s is outside the allowed range.")
    try:
        parsed_speed = float(draft.motor_speed_text.strip())
    except ValueError as exc:
        raise ValueError(f"Scan speed {draft.motor_speed_text!r} nm/s must be numeric.") from exc
    if not math.isfinite(parsed_speed) or parsed_speed <= 0:
        raise ValueError("Scan speed must be positive.")
    if not draft.is_simulated and draft.connected_speed_nm_s is not None and draft.connected_speed_nm_s <= 0:
        raise ValueError("Connected CT400 scan speed must be positive.")


def _validate_scan_wavelength_draft(draft: ScanInputDraft) -> tuple[float, float]:
    min_wl, max_wl = draft.min_wavelength_nm, draft.max_wavelength_nm
    if not draft.start_wl_acceptable:
        raise ValueError(
            f"Start wavelength {draft.start_wl_text!r} nm is outside allowed range [{min_wl:g}, {max_wl:g}] nm."
        )
    if not draft.end_wl_acceptable:
        raise ValueError(
            f"End wavelength {draft.end_wl_text!r} nm is outside allowed range [{min_wl:g}, {max_wl:g}] nm."
        )
    start_wl = parse_wavelength_nm(
        draft.start_wl_text, min_wavelength_nm=min_wl, max_wavelength_nm=max_wl, field_name="Start wavelength"
    )
    end_wl = parse_wavelength_nm(
        draft.end_wl_text, min_wavelength_nm=min_wl, max_wavelength_nm=max_wl, field_name="End wavelength"
    )
    return validate_scan_wavelength_range(start_wl, end_wl, min_wavelength_nm=min_wl, max_wavelength_nm=max_wl)


def validate_scan_inputs(draft: ScanInputDraft) -> ValidatedScanParameters:
    """Validate raw scan draft inputs and return normalized scan parameters."""
    start_wl, end_wl = _validate_scan_wavelength_draft(draft)
    if not draft.resolution_acceptable:
        raise ValueError(f"Resolution {draft.resolution_text!r} pm is outside the allowed range.")
    _validate_scan_speed_draft(draft)
    resolution = int(draft.resolution_text.strip())
    if resolution <= 0:
        raise ValueError("Resolution must be positive.")
    validated_power_mw = validate_laser_power_mw(draft.laser_power_mw)
    if not isinstance(draft.input_port, LaserInput):
        raise TypeError("Invalid laser input port configuration.")
    return ValidatedScanParameters(
        start_wl=start_wl,
        end_wl=end_wl,
        resolution=resolution,
        motor_speed=draft.motor_speed_text,
        laser_power_mw=validated_power_mw,
        input_port_enum=draft.input_port,
        selected_detectors=draft.selected_detectors,
        entered_laser_power=draft.entered_laser_power,
        entered_laser_power_unit=draft.entered_laser_power_unit,
        disable_params=draft.disable_params,
    )


def validate_monitor_inputs(draft: MonitorInputDraft) -> ValidatedMonitorParameters:
    """Validate raw monitor draft inputs and return normalized monitor parameters."""
    min_wl, max_wl = draft.min_wavelength_nm, draft.max_wavelength_nm
    if not draft.wavelength_acceptable:
        raise ValueError(
            f"Wavelength {draft.wavelength_text!r} nm is outside allowed range [{min_wl:g}, {max_wl:g}] nm."
        )
    wavelength_nm = parse_wavelength_nm(
        draft.wavelength_text, min_wavelength_nm=min_wl, max_wavelength_nm=max_wl, field_name="Wavelength"
    )
    power_mw = validate_laser_power_mw(draft.laser_power_mw)
    if not isinstance(draft.input_port, LaserInput):
        raise TypeError("Invalid laser input port configuration.")
    if len(draft.detector_flags) != 4:
        raise ValueError(f"Expected 4 monitor detector checkboxes, got {len(draft.detector_flags)}.")
    flags = (
        bool(draft.detector_flags[0]),
        bool(draft.detector_flags[1]),
        bool(draft.detector_flags[2]),
        bool(draft.detector_flags[3]),
    )
    return ValidatedMonitorParameters(
        wavelength_nm=wavelength_nm,
        laser_power_mw=power_mw,
        input_port=draft.input_port,
        detector_flags=flags,
    )


def build_scan_request_and_estimate(
    params: ValidatedScanParameters,
    *,
    is_simulated: bool,
    connected_speed_nm_s: int | None,
    scan_id: str | None,
) -> tuple[ScanRequest, ScanTimeEstimate | None]:
    """Assemble ``ScanAcquisitionSettings``, ``ScanRequest``, and ETA estimate for a validated scan."""
    acquisition_settings = ScanAcquisitionSettings(
        requested_start_wavelength_nm=params.start_wl,
        requested_end_wavelength_nm=params.end_wl,
        requested_resolution_pm=params.resolution,
        requested_speed_nm_s=params.motor_speed,
        entered_laser_power=params.entered_laser_power,
        entered_laser_power_unit=params.entered_laser_power_unit,
        laser_power_mw=params.laser_power_mw,
        laser_input=params.input_port_enum,
        detectors=params.selected_detectors,
    )
    effective_speed = None if is_simulated else connected_speed_nm_s
    estimate = estimate_scan_duration(
        params.start_wl, params.end_wl, effective_speed, params.resolution, len(params.selected_detectors)
    )
    request = ScanRequest(
        start_wl=params.start_wl,
        end_wl=params.end_wl,
        resolution=params.resolution,
        laser_power=params.laser_power_mw,
        input_port=params.input_port_enum,
        disable_wl=params.disable_params.wavelength_nm,
        disable_power=params.disable_params.power_mw,
        acquisition_settings=acquisition_settings,
        configured_speed_nm_s=effective_speed,
        scan_id=scan_id,
    )
    return request, estimate


def resolve_calibration_speed(
    *,
    configured_speed_nm_s: float | None,
    connected_speed_nm_s: int | None,
    default_speed_nm_s: float,
    requested_speed_nm_s: float,
) -> float:
    """Verify calibration run speed matches Connect-time CT400 speed and return effective speed."""
    if configured_speed_nm_s is not None:
        if connected_speed_nm_s is not None and float(connected_speed_nm_s) != float(configured_speed_nm_s):
            raise RuntimeError("Calibration configured speed differs from connected CT400 speed")
        effective_speed = float(configured_speed_nm_s)
    elif connected_speed_nm_s is not None:
        effective_speed = float(connected_speed_nm_s)
    else:
        effective_speed = float(default_speed_nm_s)
    if float(requested_speed_nm_s) != effective_speed:
        raise RuntimeError("Calibration requested speed differs from connected CT400 speed")
    return effective_speed


def resolve_disabled_action_reason(state: CT400ActionPolicyState) -> str:
    """Return the operator-facing tooltip explaining why the scan or monitor button is disabled."""
    if state.shutting_down:
        return "Disabled while the application is shutting down."
    if state.safety_quarantined:
        return "Disabled while CT400 safe-state recovery is required."
    if state.stop_pending:
        return (
            "Waiting for CT400_ScanWaitEnd to confirm the stop request."
            if state.action_kind == "scan"
            else "Waiting for Power Monitor shutdown to complete."
        )
    if state.calibration_blocked:
        return "Disabled while a supervised CT400 calibration campaign owns the instrument."
    if not state.is_connected:
        return (
            "Connect CT400 before starting a scan."
            if state.action_kind == "scan"
            else "Connect CT400 before starting Power Monitor."
        )
    if state.operation_state != "IDLE" and not state.owns_operation:
        return f"Disabled while CT400 is busy ({state.operation_state})."
    if not state.owns_operation and not state.selected_input_authorized:
        connected = state.connected_laser_input.name if state.connected_laser_input is not None else "none"
        return f"Selected laser input does not match the connected CT400 input ({connected})."
    return ""


def compute_ct400_control_availability(state: CT400ActionPolicyState, *, is_busy: bool) -> CT400ControlAvailability:
    """Compute config/action enablement flags and disabled-reason tooltip for scan or monitor panels."""
    config_inputs_enabled = (
        state.is_connected
        and not state.shutting_down
        and not is_busy
        and state.operation_state == "IDLE"
        and not state.calibration_blocked
    )
    action_button_enabled = (
        state.is_connected
        and not state.shutting_down
        and not state.safety_quarantined
        and not state.stop_pending
        and (state.operation_state == "IDLE" or state.owns_operation)
        and (state.owns_operation or state.selected_input_authorized)
        and not state.calibration_blocked
    )
    disabled_reason = "" if action_button_enabled else resolve_disabled_action_reason(state)
    return CT400ControlAvailability(
        config_inputs_enabled=config_inputs_enabled,
        action_button_enabled=action_button_enabled,
        disabled_reason=disabled_reason,
    )


def motor_speed_tooltip(*, is_connected: bool, is_simulated: bool, connected_speed_nm_s: int | None) -> str:
    """Return the tooltip explaining scan-speed read-only policy and source."""
    if is_connected and not is_simulated:
        if connected_speed_nm_s is not None:
            return (
                f"Physical scan speed configured at CT400 Connect time ({connected_speed_nm_s} nm/s "
                "via CT400_SetLaser from [ScanDefaults] speed_nm_s or calibration override). "
                "Read-only while connected."
            )
        return (
            "Physical scan speed is configured at CT400 Connect time from [ScanDefaults] speed_nm_s "
            "or a calibration override, and is read-only while connected."
        )
    if is_simulated:
        return "Simulated scan speed metadata (nm/s)."
    return (
        "Physical scan speed is configured at CT400 Connect time from [ScanDefaults] speed_nm_s "
        "or a calibration override."
    )


class ScanActivityPresenter:
    """Pure formatter for scan elapsed/ETA labels, tooltips, timing summaries, and terminal status."""

    @staticmethod
    def tooltip_for_eta(*, calibrated: bool) -> str:
        return _CALIBRATED_ETA_TOOLTIP if calibrated else _NOMINAL_ETA_TOOLTIP

    @staticmethod
    def format_elapsed_label(
        elapsed_seconds: float,
        *,
        stopping: bool,
        estimated_duration_seconds: float | None,
        eta_calibrated: bool,
    ) -> str:
        elapsed = max(0.0, float(elapsed_seconds))
        elapsed_minutes, elapsed_remainder = divmod(int(elapsed), 60)
        elapsed_text = f"{elapsed_minutes:02d}:{elapsed_remainder:02d}"
        if stopping:
            state = "Stopping…"
        elif estimated_duration_seconds is None:
            state = "Estimated remaining: unavailable"
        elif elapsed >= estimated_duration_seconds:
            state = "Estimated duration exceeded"
        else:
            remaining = estimated_duration_seconds - elapsed
            remaining_prefix = "Calibrated ETA remaining" if eta_calibrated else "Estimated remaining"
            state = f"{remaining_prefix}: {format_duration(remaining)}"
        return f"Elapsed: {elapsed_text}    {state}"

    @staticmethod
    def enrich_scan_timing_summary(
        raw_summary: dict[str, object] | None,
        *,
        scan_started_at: float | None,
        finished_emitted_at: float | None,
        now_perf: float,
    ) -> EnrichedScanTiming:
        summary = raw_summary.copy() if raw_summary is not None else None
        duration_mismatch: tuple[float, float] | None = None
        if summary is not None:
            gui_duration = round(max(0.0, now_perf - scan_started_at), 6) if scan_started_at is not None else None
            summary["gui_start_to_completion_seconds"] = gui_duration
            worker_duration = summary.get("worker_duration_seconds")
            if (
                gui_duration is not None
                and isinstance(worker_duration, (int, float))
                and not isinstance(worker_duration, bool)
                and math.isfinite(worker_duration)
                and gui_duration < float(worker_duration)
            ):
                duration_mismatch = (gui_duration, float(worker_duration))

        gui_completion_latency: float | None = None
        if finished_emitted_at is not None:
            gui_completion_latency = round(max(0.0, now_perf - finished_emitted_at), 6)
            if summary is not None:
                summary["gui_completion_dispatch_latency_seconds"] = gui_completion_latency

        return EnrichedScanTiming(
            summary=summary,
            gui_completion_latency_seconds=gui_completion_latency,
            duration_mismatch=duration_mismatch,
        )

    @staticmethod
    def status_text_for_scan_result(
        final_kind: CT400ScanResultKind | None,
        *,
        warning_received: bool,
    ) -> str:
        if final_kind == CT400ScanResultKind.USER_CANCELLED:
            return SCAN_STATUS_CANCELLED
        if final_kind in (CT400ScanResultKind.FATAL_ERROR, CT400ScanResultKind.UNEXPECTED):
            return SCAN_STATUS_FAILED
        if warning_received or final_kind == CT400ScanResultKind.WARNING:
            return SCAN_STATUS_COMPLETED_WITH_WARNING
        if final_kind == CT400ScanResultKind.SUCCESS:
            return SCAN_STATUS_COMPLETED
        return SCAN_STATUS_FAILED


def map_detector_powers_to_ui(power_data: PowerData, checked_mask: Sequence[bool]) -> dict[str, object]:
    """Map raw CT400 ``PowerData`` into UI display payload respecting active detector checkboxes."""
    detectors_payload = power_data.detectors or {}
    mapped_detector_values: dict[str, object] = {}
    for index, (enum_key, str_key) in enumerate(_MONITOR_DETECTOR_LABELS):
        is_checked = index < len(checked_mask) and bool(checked_mask[index])
        mapped_detector_values[str_key] = (
            detectors_payload[enum_key] if (is_checked and enum_key in detectors_payload) else float("nan")
        )
    return {"pout": power_data.pout, "detectors": mapped_detector_values}
