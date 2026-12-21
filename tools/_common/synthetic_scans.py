"""Deterministic synthetic ScanMeasurement builders for hardware-free benchmarks."""

from __future__ import annotations

from datetime import UTC, datetime

import numpy as np

from hardware.ct400_types import CT400ScanResultKind, Detector, LaserInput
from logic.scan_measurement import ScanAcquisitionSettings, ScanMeasurement


def build_synthetic_overlay_scan(
    points: int,
    detectors: tuple[Detector, ...],
    *,
    phase: float,
    nonfinite_pattern: str,
) -> ScanMeasurement:
    """Build a deterministic wavelength sweep with narrow resonance and optional non-finite samples."""
    start_nm = 1500.0 + phase * 0.17
    stop_nm = 1600.0 - phase * 0.11
    wavelengths = np.linspace(start_nm, stop_nm, points, dtype=np.float64)
    center = 1548.271 + phase * 0.13
    resonance = -12.0 * np.exp(-(((wavelengths - center) / 0.006) ** 2))
    rows = np.vstack(
        [
            -22.0 + row * 1.5 + 1.4 * np.sin(wavelengths * 0.19 + phase * 0.7 + row) + resonance * (1.0 - 0.08 * row)
            for row in range(len(detectors))
        ]
    )
    if nonfinite_pattern in {"nan", "mixed"}:
        for row in range(len(detectors)):
            rows[row, (row + 101) :: 20_003] = np.nan
    if nonfinite_pattern in {"inf", "mixed"}:
        for row in range(len(detectors)):
            rows[row, (row + 509) :: 37_001] = np.inf
    if nonfinite_pattern == "interval":
        gap_start = max(2, points // 3)
        rows[:, gap_start : min(points - 2, gap_start + max(10, points // 20))] = np.nan
    settings = ScanAcquisitionSettings(
        start_nm,
        stop_nm,
        1,
        "1",
        "5",
        "mW",
        5.0,
        LaserInput.LI_2,
        detectors,
    )
    return ScanMeasurement(
        settings,
        wavelengths,
        rows,
        detectors,
        None,
        CT400ScanResultKind.SUCCESS,
        0,
        "synthetic performance fixture",
        "hardware.dummy_ct400.DummyCT400",
        True,
        datetime.now(UTC),
    )


def build_synthetic_io_scan(
    points: int,
    detectors: tuple[Detector, ...],
    *,
    include_nonfinite: bool = False,
) -> ScanMeasurement:
    """Build a deterministic schema-v2 I/O benchmark scan with fixed UTC timestamp."""
    wavelengths = np.linspace(1520.0, 1580.0, points, dtype=np.float64)
    values = np.vstack([-20.0 + index + np.sin(wavelengths * 0.123 + index) for index in range(len(detectors))])
    if include_nonfinite:
        # Include representative nonfinite detector readings; the schema preserves them.
        values[0, points // 3] = np.nan
        values[-1, 2 * points // 3] = np.inf
    settings = ScanAcquisitionSettings(1520.0, 1580.0, 1, "5", "1", "mW", 1.0, LaserInput.LI_1, detectors)
    return ScanMeasurement(
        settings,
        wavelengths,
        values,
        detectors,
        None,
        CT400ScanResultKind.SUCCESS,
        0,
        "synthetic I/O benchmark",
        "synthetic.benchmark",
        True,
        datetime(2026, 10, 1, tzinfo=UTC),
    )
