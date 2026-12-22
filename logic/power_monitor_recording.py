"""Immutable settings and completed snapshots for Power Monitor recordings."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from enum import Enum, auto

import numpy as np

from hardware.ct400_types import Detector, LaserInput
from logic.io.schemas import (
    freeze_float64_array,
    normalize_detectors,
    require_aware_utc,
    resolve_wall_clock_step,
)

_FORBIDDEN_RECORDING_DETECTORS = frozenset({Detector.POUT, Detector.DE_5})


@dataclass(frozen=True)
class PowerMonitorAcquisitionSettings:
    wavelength_nm: float
    entered_laser_power: str
    entered_laser_power_unit: str
    laser_power_mw: float
    laser_input: LaserInput
    detectors: tuple[Detector, ...]
    requested_poll_interval_ms: int

    def __post_init__(self) -> None:
        object.__setattr__(self, "detectors", _normalize_detectors(self.detectors))
        if not isinstance(self.laser_input, LaserInput):
            raise TypeError("laser_input must be a LaserInput enum member")
        if self.requested_poll_interval_ms <= 0:
            raise ValueError("requested_poll_interval_ms must be greater than zero")


class PowerMonitorRecordingStopReason(Enum):
    USER_STOPPED = auto()
    MONITORING_STOPPED = auto()
    MONITORING_ERROR = auto()


@dataclass(frozen=True)
class PowerMonitorRecordingSample:
    """One successfully captured monitor sample, including its unplotted Pout value."""

    elapsed_s: float
    pout: float
    detectors: tuple[Detector, ...]
    detector_values: tuple[float, ...]

    def __post_init__(self) -> None:
        elapsed = float(self.elapsed_s)
        if not np.isfinite(elapsed) or elapsed < 0:
            raise ValueError("elapsed_s must be finite and non-negative")
        detectors = _normalize_detectors(self.detectors)
        detector_values = tuple(float(value) for value in self.detector_values)
        if len(detector_values) != len(detectors):
            raise ValueError("detector_values length must match detectors")
        object.__setattr__(self, "elapsed_s", elapsed)
        object.__setattr__(self, "pout", float(self.pout))
        object.__setattr__(self, "detectors", detectors)
        object.__setattr__(self, "detector_values", detector_values)


@dataclass(frozen=True)
class PowerMonitorRecording:
    settings: PowerMonitorAcquisitionSettings
    elapsed_s: np.ndarray
    pout_data: np.ndarray
    detector_data: np.ndarray
    detectors: tuple[Detector, ...]
    started_at_utc: datetime
    completed_at_utc: datetime
    duration_s: float
    backend: str
    simulated: bool
    stop_reason: PowerMonitorRecordingStopReason
    detector_unit: str = "dBm"
    pout_unit: str = "dBm"
    wall_clock_step_detected: bool = False
    wall_clock_step_warning: str | None = None

    def __post_init__(self) -> None:
        detectors = _normalize_detectors(self.detectors)
        object.__setattr__(self, "detectors", detectors)
        if detectors != self.settings.detectors:
            raise ValueError("recording detectors must match settings.detectors in identity and order")
        if self.detector_unit != "dBm" or self.pout_unit != "dBm":
            raise ValueError("CT400 instantaneous Power Monitor readings must use dBm")
        require_aware_utc(self.started_at_utc, field_name="started_at_utc")
        require_aware_utc(self.completed_at_utc, field_name="completed_at_utc")
        step_detected, warning = resolve_wall_clock_step(
            self.started_at_utc,
            self.completed_at_utc,
            detected=self.wall_clock_step_detected,
            warning=self.wall_clock_step_warning,
        )
        object.__setattr__(self, "wall_clock_step_detected", step_detected)
        object.__setattr__(self, "wall_clock_step_warning", warning)
        if not np.isfinite(self.duration_s) or self.duration_s < 0:
            raise ValueError("duration_s must be finite and non-negative")

        elapsed, pout, detector_data = _freeze_and_validate_recording_arrays(
            self.elapsed_s,
            self.pout_data,
            self.detector_data,
            detector_count=len(detectors),
            duration_s=self.duration_s,
        )
        object.__setattr__(self, "elapsed_s", elapsed)
        object.__setattr__(self, "pout_data", pout)
        object.__setattr__(self, "detector_data", detector_data)


def _freeze_and_validate_recording_arrays(
    elapsed_s: np.ndarray,
    pout_data: np.ndarray,
    detector_data: np.ndarray,
    *,
    detector_count: int,
    duration_s: float,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    elapsed = freeze_float64_array(elapsed_s, copy_if_writeable=True)
    pout = freeze_float64_array(pout_data, copy_if_writeable=True)
    detectors_arr = freeze_float64_array(detector_data, copy_if_writeable=True)
    if elapsed.ndim != 1:
        raise ValueError("elapsed_s must be 1D")
    if pout.ndim != 1:
        raise ValueError("pout_data must be 1D")
    if detectors_arr.ndim != 2:
        raise ValueError("detector_data must be 2D")
    if len(pout) != len(elapsed):
        raise ValueError("pout_data and elapsed_s must have matching sample counts")
    expected_shape = (detector_count, len(elapsed))
    if detectors_arr.shape != expected_shape:
        raise ValueError(f"detector_data must have shape {expected_shape}, got {detectors_arr.shape}")
    if not np.all(np.isfinite(elapsed)) or np.any(elapsed < 0):
        raise ValueError("elapsed_s must contain finite non-negative values")
    if np.any(np.diff(elapsed) < 0):
        raise ValueError("elapsed_s must be monotonic non-decreasing")
    if len(elapsed) and duration_s < elapsed[-1] and not np.isclose(duration_s, elapsed[-1]):
        raise ValueError("duration_s must be at least the last elapsed sample time")
    return elapsed, pout, detectors_arr


def _normalize_detectors(detectors: Iterable[Detector]) -> tuple[Detector, ...]:
    return normalize_detectors(
        detectors,
        forbidden=_FORBIDDEN_RECORDING_DETECTORS,
        forbidden_message="only DE1-DE4 optical monitor detectors are valid recording rows",
    )
