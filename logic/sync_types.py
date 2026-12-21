"""Pure Layer-1 data types, hook contracts, and one-shot stop guard for synchronized scans.

Zero Qt, zero ``hardware.interfaces``, and zero simulator/physical driver imports.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from threading import Event, Lock
from typing import TypedDict, cast

import numpy as np

from hardware.ct400_types import CT400ScanResultKind, Detector, Enable, LaserInput, LaserSource, ScanWaitResult
from hardware.pm5020_types import BurstAcquisitionConfig, BurstPowerData, ChannelConfig, PowerChannel
from logic.io.schemas import freeze_float64_array
from logic.trigger_sync_alignment import DEFAULT_TICK_STEP_RELATIVE_TOLERANCE, SynchronizedBurst, SyncPulse

logger = logging.getLogger("LabApp.SimulatedSync")

_VALID_DETECTORS: frozenset[Detector] = frozenset(Detector(i) for i in range(1, 5))
_FORBIDDEN_PHYSICAL_DRIVERS: frozenset[tuple[str, str]] = frozenset(
    {
        ("hardware.ct400", "CT400"),
        ("hardware.pm5020", "TLPMXPM5020"),
    }
)
_LEGACY_HOOK_KEYS: frozenset[str] = frozenset(
    {
        "on_scan_active_changed",
        "issue_stop",
        "await_stop_error",
        "sync_text_source",
    }
)


class LegacyScanPhaseHooks(TypedDict, total=False):
    """Legacy keyword-argument mapping accepted by ``execute_ct400_synchronized_scan``."""

    on_scan_active_changed: Callable[[bool], None] | None
    issue_stop: Callable[[], None] | None
    await_stop_error: Callable[[], str] | None
    sync_text_source: Callable[[], str] | None


def is_forbidden_physical_driver(device: object) -> bool:
    """Return True if *device* is a physical CT400 or TLPMXPM5020 driver instance."""
    return any((cls.__module__, cls.__name__) in _FORBIDDEN_PHYSICAL_DRIVERS for cls in type(device).__mro__)


def to_readonly_float64(data: object, *, ndim: int, name: str) -> np.ndarray:
    """Convert array-like data to an isolated, C-contiguous read-only float64 array."""
    return freeze_float64_array(data, copy_if_writeable=True, expected_ndim=ndim, name=name)


def append_unique_error(errors: list[str], message: str) -> None:
    """Append *message* to *errors* only if not already present."""
    if message not in errors:
        errors.append(message)


def attach_unique_notes(exc: BaseException, notes: Sequence[str]) -> None:
    """Attach each note to *exc* via ``add_note`` without duplicating existing notes."""
    existing: set[str] = set(getattr(exc, "__notes__", ()))
    for note in notes:
        if note not in existing:
            exc.add_note(note)
            existing.add(note)


def check_not_cancelled(cancel_event: Event, message: str) -> None:
    """Raise ``SynchronizedAcquisitionCancelled`` if *cancel_event* is set."""
    if cancel_event.is_set():
        raise SynchronizedAcquisitionCancelled(message)


def run_cleanup_step(errors: list[str], prefix: str, fn: Callable[[], None]) -> None:
    """Execute one safe-state cleanup step, logging and recording any exception."""
    try:
        fn()
    except Exception as cleanup_exc:
        append_unique_error(errors, f"{prefix}: {cleanup_exc}")
        logger.exception("%s", prefix)


class SynchronizedAcquisitionError(RuntimeError):
    """Simulated coordinated scan could not produce a valid result."""


class SynchronizedAcquisitionCancelled(SynchronizedAcquisitionError):
    """Operator cancellation; partial measurements must not be exported."""


def _reject_bool_fields(fields: tuple[tuple[str, object], ...]) -> None:
    for field_name, value in fields:
        if isinstance(value, bool):
            raise TypeError(f"{field_name} must be a finite number, not bool")


def _validate_int_range(value: object, low: int, high: int, message: str) -> None:
    if type(value) is not int or not low <= value <= high:
        raise ValueError(message)


def _validate_positive_finite_optional(value: float | None, field_name: str) -> None:
    if value is not None and (not math.isfinite(value) or value <= 0):
        raise ValueError(f"{field_name} must be positive and finite")


def _validate_power_mw(value: float, message: str) -> None:
    if not math.isfinite(value) or not 1 <= value <= 10:
        raise ValueError(message)


def _validate_detectors(detectors: tuple[Detector, ...]) -> None:
    if (
        not detectors
        or any(type(item) is not Detector or item not in _VALID_DETECTORS for item in detectors)
        or len(set(detectors)) != len(detectors)
    ):
        raise ValueError("Select one or more unique CT400 detectors DE_1–DE_4")


@dataclass(frozen=True, slots=True)
class SimulatedSyncSettings:
    start_nm: float = 1545.0
    stop_nm: float = 1555.0
    speed_nm_s: int = 10
    laser_power_mw: float = 1.0
    resolution_pm: int = 50
    detectors: tuple[Detector, ...] = (Detector.DE_1,)
    laser_input: LaserInput = LaserInput.LI_1
    gpib_address: int = 10
    laser_type: LaserSource = LaserSource.LS_TunicsPlus
    laser_min_wavelength_nm: float | None = None
    laser_max_wavelength_nm: float | None = None
    safe_disable_wavelength_nm: float | None = None
    safe_disable_power_mw: float | None = None

    def __post_init__(self) -> None:
        _reject_bool_fields(
            (
                ("start_nm", self.start_nm),
                ("stop_nm", self.stop_nm),
                ("laser_power_mw", self.laser_power_mw),
                ("laser_min_wavelength_nm", self.laser_min_wavelength_nm),
                ("laser_max_wavelength_nm", self.laser_max_wavelength_nm),
                ("safe_disable_wavelength_nm", self.safe_disable_wavelength_nm),
                ("safe_disable_power_mw", self.safe_disable_power_mw),
            )
        )
        if not (math.isfinite(self.start_nm) and math.isfinite(self.stop_nm) and 0 < self.start_nm < self.stop_nm):
            raise ValueError("A finite increasing positive wavelength range is required")
        _validate_int_range(self.speed_nm_s, 10, 100, "CT400 speed must be an integer within 10–100 nm/s")
        _validate_power_mw(self.laser_power_mw, "CT400 laser power must be within 1–10 mW")
        _validate_int_range(self.resolution_pm, 1, 250, "CT400 resolution must be an integer within 1–250 pm")
        _validate_detectors(self.detectors)
        if not isinstance(self.laser_input, LaserInput):
            raise TypeError("laser_input must be a LaserInput enum value")
        _validate_int_range(self.gpib_address, 0, 30, "gpib_address must be an integer within 0–30")
        if not isinstance(self.laser_type, LaserSource):
            raise TypeError("laser_type must be a LaserSource enum value")
        _validate_positive_finite_optional(self.laser_min_wavelength_nm, "laser_min_wavelength_nm")
        _validate_positive_finite_optional(self.laser_max_wavelength_nm, "laser_max_wavelength_nm")
        if (
            self.effective_laser_min_wavelength_nm > self.start_nm
            or self.effective_laser_max_wavelength_nm < self.stop_nm
        ):
            raise ValueError("Laser operating wavelength bounds must contain [start_nm, stop_nm]")
        _validate_positive_finite_optional(self.safe_disable_wavelength_nm, "safe_disable_wavelength_nm")
        if self.safe_disable_power_mw is not None:
            _validate_power_mw(self.safe_disable_power_mw, "safe_disable_power_mw must be within 1–10 mW")

    @property
    def effective_laser_min_wavelength_nm(self) -> float:
        return self.start_nm if self.laser_min_wavelength_nm is None else float(self.laser_min_wavelength_nm)

    @property
    def effective_laser_max_wavelength_nm(self) -> float:
        return self.stop_nm if self.laser_max_wavelength_nm is None else float(self.laser_max_wavelength_nm)

    @property
    def effective_disable_wavelength_nm(self) -> float:
        return self.start_nm if self.safe_disable_wavelength_nm is None else float(self.safe_disable_wavelength_nm)

    @property
    def effective_disable_power_mw(self) -> float:
        return self.laser_power_mw if self.safe_disable_power_mw is None else float(self.safe_disable_power_mw)

    def detector_array_enables(self) -> tuple[Enable, Enable, Enable, Enable]:
        selected = set(self.detectors)
        return (
            Enable.ENABLE if Detector.DE_2 in selected else Enable.DISABLE,
            Enable.ENABLE if Detector.DE_3 in selected else Enable.DISABLE,
            Enable.ENABLE if Detector.DE_4 in selected else Enable.DISABLE,
            Enable.DISABLE,
        )


@dataclass(frozen=True, slots=True)
class SimulatedSynchronizedCapture:
    settings: SimulatedSyncSettings
    status: ScanWaitResult
    pm_burst: BurstPowerData
    sync_text: str
    pulses: tuple[SyncPulse, ...]
    aligned: SynchronizedBurst
    ct400_wavelengths_nm: np.ndarray
    ct400_detector_data: np.ndarray
    completed_at_utc: datetime
    simulated: bool = True
    index_base: int = 0
    timing_qualified: bool = False
    burst_config: BurstAcquisitionConfig | None = None
    pm5020_channel_configs: tuple[tuple[PowerChannel, ChannelConfig], ...] = ()
    tick_step_relative_tolerance: float | None = DEFAULT_TICK_STEP_RELATIVE_TOLERANCE

    def __post_init__(self) -> None:
        wavelengths = to_readonly_float64(self.ct400_wavelengths_nm, ndim=1, name="ct400_wavelengths_nm")
        detectors = to_readonly_float64(self.ct400_detector_data, ndim=2, name="ct400_detector_data")
        object.__setattr__(self, "ct400_wavelengths_nm", wavelengths)
        object.__setattr__(self, "ct400_detector_data", detectors)

    @classmethod
    def from_phase_result(
        cls,
        settings: SimulatedSyncSettings,
        phase: CT400SynchronizedPhaseResult,
        *,
        pm_burst: BurstPowerData,
        pulses: tuple[SyncPulse, ...],
        aligned: SynchronizedBurst,
        metadata: CaptureAssemblyMetadata,
    ) -> SimulatedSynchronizedCapture:
        return cls(
            settings=settings,
            status=phase.status,
            pm_burst=pm_burst,
            sync_text=phase.sync_text,
            pulses=pulses,
            aligned=aligned,
            ct400_wavelengths_nm=phase.wavelengths_nm,
            ct400_detector_data=phase.detector_data,
            completed_at_utc=metadata.completed_at_utc,
            simulated=metadata.simulated,
            burst_config=metadata.burst_config,
            pm5020_channel_configs=metadata.pm5020_channel_configs,
            tick_step_relative_tolerance=metadata.tick_step_relative_tolerance,
        )


@dataclass(frozen=True, slots=True)
class CaptureAssemblyMetadata:
    """Provenance metadata bundled when constructing a ``SimulatedSynchronizedCapture``."""

    completed_at_utc: datetime
    simulated: bool
    burst_config: BurstAcquisitionConfig | None
    pm5020_channel_configs: tuple[tuple[PowerChannel, ChannelConfig], ...]
    tick_step_relative_tolerance: float | None


@dataclass(frozen=True, slots=True)
class CT400SynchronizedPhaseResult:
    """Result returned by the shared CT400 synchronized scan phase (no tuple boxing)."""

    status: ScanWaitResult
    wavelengths_nm: np.ndarray
    detector_data: np.ndarray
    sync_text: str
    emitted_trigger_count: int


@dataclass(slots=True)
class CT400PhaseState:
    """Mutable execution flags for a single CT400 synchronized scan phase."""

    laser_touched: bool = False
    sync_attempted: bool = False
    scan_active: bool = False
    cleanup_errors: list[str] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class CT400ScanPhaseHooks:
    """Optional lifecycle callbacks for the unified CT400 synchronized scan phase."""

    before_sync_enable: Callable[[], None] | None = None
    after_ct400_data: Callable[[CT400SynchronizedPhaseResult], None] | None = None
    on_unwind: Callable[[BaseException | None, list[str]], None] | None = None
    on_scan_active_changed: Callable[[bool], None] | None = None
    issue_stop: Callable[[], None] | None = None
    await_stop_error: Callable[[], str] | None = None
    sync_text_source: Callable[[], str] | None = None


def validate_ct400_scan_status(status: ScanWaitResult, *, cancelled: bool, stop_error: str) -> None:
    """Validate CT400 scan completion status, cancellation, and stop_scan error."""
    if stop_error:
        raise SynchronizedAcquisitionError(f"CT400 stop_scan failed: {stop_error}")
    if cancelled or status.kind is CT400ScanResultKind.USER_CANCELLED:
        raise SynchronizedAcquisitionCancelled("CT400 synchronized scan cancelled")
    if status.kind not in (CT400ScanResultKind.SUCCESS, CT400ScanResultKind.WARNING):
        raise SynchronizedAcquisitionError(f"CT400 scan failed: raw code {status.raw_code}; {status.error_message}")


def build_ct400_phase_result(
    status: ScanWaitResult,
    wavelengths: object,
    detector_data: object,
    *,
    sync_text: str,
    emitted_trigger_count: int,
) -> CT400SynchronizedPhaseResult:
    """Freeze CT400 scan arrays and assemble an immutable ``CT400SynchronizedPhaseResult``."""
    return CT400SynchronizedPhaseResult(
        status=status,
        wavelengths_nm=to_readonly_float64(wavelengths, ndim=1, name="wavelengths"),
        detector_data=to_readonly_float64(detector_data, ndim=2, name="detector_data"),
        sync_text=sync_text,
        emitted_trigger_count=emitted_trigger_count,
    )


def format_phase_failure_message(exc: Exception, cleanup_errors: Sequence[str]) -> str:
    """Combine a scan failure with any unique cleanup errors into one summary string."""
    primary = str(exc)
    parts = [primary, *(item for item in cleanup_errors if item not in primary)]
    return "; ".join(dict.fromkeys(parts))


def resolve_scan_phase_hooks(
    hooks: CT400ScanPhaseHooks | None,
    legacy_hooks: Mapping[str, object],
) -> CT400ScanPhaseHooks:
    """Normalize explicit *hooks* or legacy keyword hooks, rejecting mixed/unknown calls."""
    unknown = set(legacy_hooks) - _LEGACY_HOOK_KEYS
    if unknown:
        raise TypeError(f"Unexpected keyword argument(s): {', '.join(sorted(unknown))}")
    if hooks is not None:
        if legacy_hooks:
            raise TypeError("Pass either hooks or legacy hook keyword arguments, not both")
        if not isinstance(hooks, CT400ScanPhaseHooks):
            raise TypeError("hooks must be a CT400ScanPhaseHooks instance or None")
        return hooks
    return CT400ScanPhaseHooks(
        on_scan_active_changed=cast("Callable[[bool], None] | None", legacy_hooks.get("on_scan_active_changed")),
        issue_stop=cast("Callable[[], None] | None", legacy_hooks.get("issue_stop")),
        await_stop_error=cast("Callable[[], str] | None", legacy_hooks.get("await_stop_error")),
        sync_text_source=cast("Callable[[], str] | None", legacy_hooks.get("sync_text_source")),
    )


class OneShotScanStopGuard:
    """Thread-safe one-shot ``stop_scan`` guard and cancellation latch for a single scan run."""

    def __init__(self, stop_fn: Callable[[], None]) -> None:
        if not callable(stop_fn):
            raise TypeError("stop_fn must be callable")
        self._stop_fn = stop_fn
        self._stop_call_lock = Lock()
        self._state_lock = Lock()
        self._cancel_event = Event()
        self._run_active = False
        self._scan_started = False
        self._stop_issued = False
        self._stop_error = ""

    @property
    def cancel_event(self) -> Event:
        return self._cancel_event

    @property
    def is_cancelled(self) -> bool:
        return self._cancel_event.is_set()

    def begin_run(self) -> None:
        """Reset cancellation, scan-active, and one-shot stop state for a new run."""
        with self._stop_call_lock, self._state_lock:
            self._cancel_event.clear()
            self._scan_started = False
            self._stop_issued = False
            self._stop_error = ""
            self._run_active = True

    def end_run(self) -> None:
        """Mark the run inactive so subsequent ``cancel()`` calls become no-ops."""
        with self._state_lock:
            self._run_active = False
            self._scan_started = False

    def set_scan_active(self, active: bool) -> None:
        """Track whether the underlying instrument scan is currently running."""
        with self._state_lock:
            self._scan_started = active

    def issue_stop_once(self) -> None:
        """Invoke ``stop_fn`` at most once while a scan is active; latch any failure."""
        with self._stop_call_lock:
            with self._state_lock:
                if not self._scan_started or self._stop_issued:
                    return
                self._stop_issued = True
            try:
                self._stop_fn()
            except Exception as exc:
                logger.exception("CT400 stop_scan failed during synchronized cancellation")
                with self._state_lock:
                    self._stop_error = str(exc)

    def cancel(self) -> None:
        """Request cancellation for the active run; never raises from ``stop_fn``."""
        with self._state_lock:
            if not self._run_active:
                return
            self._cancel_event.set()
        self.issue_stop_once()

    def await_stop_error(self) -> str:
        """Wait for any in-flight ``stop_fn`` call to finish and return its error string."""
        with self._stop_call_lock, self._state_lock:
            return self._stop_error


def synthetic_ct400_sync_text(
    *,
    first_index: int = 14,
    point_count: int = 240,
    start_nm: float = 1545.0,
    stop_nm: float = 1555.0,
) -> str:
    """Build an *explicitly synthetic* vendor-style file for offline testing."""
    if type(first_index) is not int or first_index < 0 or type(point_count) is not int or point_count < 2:
        raise ValueError("Invalid synthetic sync index range")
    if not (math.isfinite(start_nm) and math.isfinite(stop_nm) and 0 < start_nm < stop_nm):
        raise ValueError("Invalid synthetic wavelength range")
    return "".join(
        f"{first_index + i} {start_nm + (stop_nm - start_nm) * i / (point_count - 1):.9f}\n" for i in range(point_count)
    )


__all__ = [
    "CT400PhaseState",
    "CT400ScanPhaseHooks",
    "CT400SynchronizedPhaseResult",
    "CaptureAssemblyMetadata",
    "LegacyScanPhaseHooks",
    "OneShotScanStopGuard",
    "SimulatedSyncSettings",
    "SimulatedSynchronizedCapture",
    "SynchronizedAcquisitionCancelled",
    "SynchronizedAcquisitionError",
    "append_unique_error",
    "attach_unique_notes",
    "build_ct400_phase_result",
    "check_not_cancelled",
    "format_phase_failure_message",
    "is_forbidden_physical_driver",
    "resolve_scan_phase_hooks",
    "run_cleanup_step",
    "synthetic_ct400_sync_text",
    "to_readonly_float64",
    "validate_ct400_scan_status",
]
