"""Pure MATLAB FIG payload preparation and scan export target derivation.

Zero Qt, pyqtgraph, or MATLAB Engine imports.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from hardware.ct400_types import Detector
from logic.export_file_io import derive_export_targets
from logic.scan_measurement import ScanMeasurement

DETECTOR_COLOR_BY_ID: dict[Detector, str] = {
    Detector.DE_1: "#1b9e77",
    Detector.DE_2: "#d95f02",
    Detector.DE_3: "#7570b3",
    Detector.DE_4: "#e7298a",
    Detector.DE_5: "#6a3d9a",
}

_SUPPORTED_FIG_DETECTORS: tuple[Detector, ...] = (
    Detector.DE_1,
    Detector.DE_2,
    Detector.DE_3,
    Detector.DE_4,
)


@dataclass(frozen=True, slots=True)
class PreparedMatlabFigTrace:
    """Single detector trace view and RGB color prepared for MATLAB FIG rendering."""

    label: str
    values: np.ndarray
    rgb: tuple[float, float, float]


@dataclass(frozen=True, slots=True)
class PreparedMatlabFigPayload:
    """References only the existing read-only, owned ScanMeasurement arrays."""

    wavelengths_nm: np.ndarray
    traces: tuple[PreparedMatlabFigTrace, ...]
    comment: str = ""
    simulated: bool = False
    laser_output_power_dbm: np.ndarray | None = None


def derive_scan_export_targets(
    selected_path: str | Path,
    *,
    include_csv: bool,
    include_mat: bool,
    include_fig: bool,
) -> dict[str, Path]:
    """Return only explicitly selected targets for a logical base filename."""
    return derive_export_targets(
        selected_path,
        formats={"CSV": include_csv, "MAT": include_mat, "FIG": include_fig},
        recognized_suffixes=frozenset({".csv", ".mat", ".fig"}),
    )


def build_matlab_fig_payload(measurement: ScanMeasurement) -> str:
    """Serialize acquired detector rows with their identity for the MATLAB worker."""
    traces = []
    for row, detector in enumerate(measurement.detectors):
        if detector not in _SUPPORTED_FIG_DETECTORS:
            raise ValueError(f"MATLAB FIG export does not support {detector.name}.")
        traces.append(
            {
                "detector_id": int(detector),
                "label": f"Det {int(detector)}",
                "values": measurement.detector_data[row].tolist(),
                "color": DETECTOR_COLOR_BY_ID[detector],
            }
        )
    return json.dumps({"wavelengths_nm": measurement.wavelengths_nm.tolist(), "traces": traces})


def build_prepared_matlab_fig_payload(
    measurement: ScanMeasurement,
    *,
    comment: str = "",
) -> PreparedMatlabFigPayload:
    """Prepare FIG metadata without materializing JSON or Python lists."""
    if measurement.wavelengths_nm.size == 0 or not measurement.detectors:
        raise ValueError("FIG export requires wavelength data and at least one detector.")
    traces = []
    for row, detector in enumerate(measurement.detectors):
        if detector not in _SUPPORTED_FIG_DETECTORS:
            raise ValueError(f"MATLAB FIG export does not support {detector.name}.")
        color = DETECTOR_COLOR_BY_ID[detector]
        rgb = (
            int(color[1:3], 16) / 255,
            int(color[3:5], 16) / 255,
            int(color[5:7], 16) / 255,
        )
        traces.append(PreparedMatlabFigTrace(f"Det {int(detector)}", measurement.detector_data[row], rgb))
    normalized_comment = comment.replace("\r\n", "\n").replace("\r", "\n")
    return PreparedMatlabFigPayload(
        measurement.wavelengths_nm,
        tuple(traces),
        comment=normalized_comment,
        simulated=measurement.simulated,
        laser_output_power_dbm=measurement.laser_output_power_dbm,
    )
