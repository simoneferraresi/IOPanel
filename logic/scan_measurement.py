"""Immutable acquisition request and completed CT400 scan snapshot."""

from __future__ import annotations

import math
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime

import numpy as np

from hardware.ct400_types import CT400ScanResultKind, Detector, LaserInput
from logic.io.schemas import freeze_float64_array, normalize_detectors, require_aware_utc

_FORBIDDEN_SCAN_DETECTORS = frozenset({Detector.POUT})


@dataclass(frozen=True)
class ScanAcquisitionSettings:
    requested_start_wavelength_nm: float
    requested_end_wavelength_nm: float
    requested_resolution_pm: int
    requested_speed_nm_s: str
    entered_laser_power: str
    entered_laser_power_unit: str
    laser_power_mw: float
    laser_input: LaserInput
    detectors: tuple[Detector, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "detectors", _normalize_detectors(self.detectors))


@dataclass(frozen=True)
class ScanMeasurement:
    """Completed scan result; ``completed_at_utc`` marks result assembly after retrieval."""

    settings: ScanAcquisitionSettings
    wavelengths_nm: np.ndarray
    detector_data: np.ndarray
    detectors: tuple[Detector, ...]
    final_pout: float | None
    result_kind: CT400ScanResultKind
    raw_result_code: int
    result_message: str
    backend: str
    simulated: bool
    completed_at_utc: datetime
    detector_unit: str | None = None  # Vendor dB/dBm meaning remains unverified.
    scan_id: str | None = None
    laser_output_power_dbm: np.ndarray | None = None  # Provisional dBm assumption (vendor: 'Power out').
    configured_speed_nm_s: float | None = None  # Actual Connect-time commanded speed (nm/s), if known.

    def __post_init__(self) -> None:
        require_aware_utc(self.completed_at_utc, field_name="completed_at_utc")
        detectors = _normalize_detectors(self.detectors)
        object.__setattr__(self, "detectors", detectors)
        if detectors != self.settings.detectors:
            raise ValueError("measurement detectors must match settings.detectors in identity and order")
        wavelengths = freeze_float64_array(self.wavelengths_nm, copy_if_writeable=True)
        detector_data = freeze_float64_array(self.detector_data, copy_if_writeable=True)
        if wavelengths.ndim != 1:
            raise ValueError(f"wavelengths_nm must be 1D, got {wavelengths.ndim}D")
        if detector_data.ndim != 2:
            raise ValueError(f"detector_data must be 2D, got {detector_data.ndim}D")
        expected_shape = (len(detectors), len(wavelengths))
        if detector_data.shape != expected_shape:
            raise ValueError(f"detector_data must have shape {expected_shape}, got {detector_data.shape}")
        power_trace = self.laser_output_power_dbm
        if power_trace is not None:
            power_trace = freeze_float64_array(power_trace, copy_if_writeable=True)
            if power_trace.ndim != 1 or power_trace.shape != wavelengths.shape:
                raise ValueError(f"laser_output_power_dbm must have shape {wavelengths.shape}, got {power_trace.shape}")
        if self.configured_speed_nm_s is not None:
            if isinstance(self.configured_speed_nm_s, bool) or not isinstance(
                self.configured_speed_nm_s, (int, float, np.number)
            ):
                raise TypeError("configured_speed_nm_s must be a finite positive number")
            speed_val = float(self.configured_speed_nm_s)
            if not math.isfinite(speed_val) or speed_val <= 0:
                raise ValueError("configured_speed_nm_s must be finite and positive")
            object.__setattr__(self, "configured_speed_nm_s", speed_val)
        object.__setattr__(self, "wavelengths_nm", wavelengths)
        object.__setattr__(self, "detector_data", detector_data)
        object.__setattr__(self, "laser_output_power_dbm", power_trace)


def _normalize_detectors(detectors: Iterable[Detector]) -> tuple[Detector, ...]:
    return normalize_detectors(
        detectors,
        forbidden=_FORBIDDEN_SCAN_DETECTORS,
        forbidden_message="Detector.POUT is represented separately by final_pout",
    )
