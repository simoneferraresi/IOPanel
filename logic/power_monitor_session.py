"""Zero-Qt growable contiguous float64 recording session for CT400 Power Monitor captures."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime

import numpy as np

from hardware.ct400_types import Detector, LaserInput, PowerData
from hardware.interfaces import AbstractCT400, CT400SafetyIssue, is_non_simulated_ct400, is_simulated_ct400
from logic.laser_power import parse_wavelength_nm
from logic.power_monitor_recording import (
    PowerMonitorAcquisitionSettings,
    PowerMonitorRecording,
    PowerMonitorRecordingSample,
    PowerMonitorRecordingStopReason,
)

DEFAULT_RECORDING_INITIAL_CAPACITY = 64
_MONITOR_DETECTORS: tuple[Detector, ...] = (Detector.DE_1, Detector.DE_2, Detector.DE_3, Detector.DE_4)


@dataclass(frozen=True)
class RecordingSettingsDraft:
    """Raw snapshot of Power Monitor UI inputs before constructing recording acquisition settings."""

    wavelength_text: str
    min_wavelength_nm: float
    max_wavelength_nm: float
    entered_laser_power: str
    entered_laser_power_unit: str
    laser_power_mw: float
    laser_input: LaserInput
    detector_flags: Sequence[bool]
    requested_poll_interval_ms: int


def build_recording_acquisition_settings(draft: RecordingSettingsDraft) -> PowerMonitorAcquisitionSettings:
    """Validate and assemble ``PowerMonitorAcquisitionSettings`` from a UI snapshot."""
    detectors = tuple(
        detector for detector, checked in zip(_MONITOR_DETECTORS, draft.detector_flags, strict=True) if checked
    )
    return PowerMonitorAcquisitionSettings(
        wavelength_nm=parse_wavelength_nm(
            draft.wavelength_text,
            min_wavelength_nm=draft.min_wavelength_nm,
            max_wavelength_nm=draft.max_wavelength_nm,
            field_name="Wavelength",
        ),
        entered_laser_power=draft.entered_laser_power,
        entered_laser_power_unit=draft.entered_laser_power_unit,
        laser_power_mw=draft.laser_power_mw,
        laser_input=draft.laser_input,
        detectors=detectors,
        requested_poll_interval_ms=draft.requested_poll_interval_ms,
    )


def build_monitor_disable_safety_issue(
    ct400: AbstractCT400,
    laser_input: LaserInput | None,
    error: Exception,
) -> CT400SafetyIssue | None:
    """Build a monitor ``CT400SafetyIssue`` for physical CT400 disable failures, or ``None`` for simulated."""
    if not is_non_simulated_ct400(ct400):
        return None
    return CT400SafetyIssue(
        device=ct400,
        laser_input=laser_input,
        reason=f"Power Monitor could not confirm completion of its final laser-disable command: {error}",
        failed_stages=("monitor_laser_disable",),
        cleanup_failed=True,
        source="monitor",
    )


def format_recording_elapsed(elapsed_seconds: float) -> str:
    """Format recording elapsed duration as ``Recording: MM:SS``."""
    total_seconds = int(max(0.0, float(elapsed_seconds)))
    minutes, seconds = divmod(total_seconds, 60)
    return f"Recording: {minutes:02d}:{seconds:02d}"


class PowerMonitorRecordingSession:
    """Contiguous growable ``np.float64`` sample buffer for live Power Monitor recordings."""

    def __init__(self) -> None:
        self._active = False
        self._started_monotonic: float | None = None
        self._started_at_utc: datetime | None = None
        self._settings: PowerMonitorAcquisitionSettings | None = None
        self._count = 0
        self._capacity = 0
        self._elapsed: np.ndarray = np.empty(0, dtype=np.float64)
        self._pout: np.ndarray = np.empty(0, dtype=np.float64)
        self._detectors: np.ndarray = np.empty((0, 0), dtype=np.float64)

    @property
    def active(self) -> bool:
        return self._active

    @property
    def settings(self) -> PowerMonitorAcquisitionSettings | None:
        return self._settings

    @property
    def started_monotonic(self) -> float | None:
        return self._started_monotonic

    @property
    def started_at_utc(self) -> datetime | None:
        return self._started_at_utc

    @property
    def sample_count(self) -> int:
        return self._count

    @property
    def capacity(self) -> int:
        return self._capacity

    def start(
        self,
        settings: PowerMonitorAcquisitionSettings,
        *,
        monotonic_now: float,
        started_at_utc: datetime,
        initial_capacity: int = DEFAULT_RECORDING_INITIAL_CAPACITY,
    ) -> None:
        """Start a fresh recording session backed by contiguous ``np.float64`` buffers."""
        if isinstance(initial_capacity, bool) or initial_capacity <= 0:
            raise ValueError("initial_capacity must be a positive integer")
        detector_count = len(settings.detectors)
        self._settings = settings
        self._started_monotonic = float(monotonic_now)
        self._started_at_utc = started_at_utc
        self._count = 0
        self._capacity = int(initial_capacity)
        self._elapsed = np.empty(self._capacity, dtype=np.float64)
        self._pout = np.empty(self._capacity, dtype=np.float64)
        self._detectors = np.empty((detector_count, self._capacity), dtype=np.float64)
        self._active = True

    def clear(self) -> None:
        """Reset session state and release contiguous sample buffers."""
        self._active = False
        self._started_monotonic = None
        self._started_at_utc = None
        self._settings = None
        self._count = 0
        self._capacity = 0
        self._elapsed = np.empty(0, dtype=np.float64)
        self._pout = np.empty(0, dtype=np.float64)
        self._detectors = np.empty((0, 0), dtype=np.float64)

    def _grow(self) -> None:
        new_capacity = max(1, self._capacity * 2)
        detector_count = self._detectors.shape[0]
        new_elapsed = np.empty(new_capacity, dtype=np.float64)
        new_pout = np.empty(new_capacity, dtype=np.float64)
        new_detectors = np.empty((detector_count, new_capacity), dtype=np.float64)
        if self._count > 0:
            new_elapsed[: self._count] = self._elapsed[: self._count]
            new_pout[: self._count] = self._pout[: self._count]
            if detector_count > 0:
                new_detectors[:, : self._count] = self._detectors[:, : self._count]
        self._elapsed = new_elapsed
        self._pout = new_pout
        self._detectors = new_detectors
        self._capacity = new_capacity

    def capture_sample(
        self,
        power_data: PowerData,
        *,
        monotonic_now: float,
    ) -> PowerMonitorRecordingSample | None:
        """Validate and append one sample atomically; malformed samples leave all buffers unchanged."""
        settings = self._settings
        started = self._started_monotonic
        if not self._active or settings is None or started is None:
            return None

        # Convert and validate ALL floats before mutating backing buffers or incrementing _count.
        elapsed = max(0.0, float(monotonic_now) - started)
        pout = float(power_data.pout)
        detectors_payload = power_data.detectors
        detector_values = tuple(float(detectors_payload.get(detector, float("nan"))) for detector in settings.detectors)
        sample = PowerMonitorRecordingSample(
            elapsed_s=elapsed,
            pout=pout,
            detectors=settings.detectors,
            detector_values=detector_values,
        )

        if self._count >= self._capacity:
            self._grow()
        idx = self._count
        self._elapsed[idx] = sample.elapsed_s
        self._pout[idx] = sample.pout
        if len(sample.detector_values) > 0:
            self._detectors[:, idx] = sample.detector_values
        self._count = idx + 1
        return sample

    def finalize(
        self,
        reason: PowerMonitorRecordingStopReason,
        *,
        ct400: AbstractCT400 | None,
        monotonic_now: float,
        completed_at_utc: datetime,
        recording_cls: Callable[..., PowerMonitorRecording] = PowerMonitorRecording,
    ) -> PowerMonitorRecording | None:
        """Build an immutable ``PowerMonitorRecording`` from the captured contiguous arrays."""
        if not self._active:
            return None
        started = self._started_monotonic
        started_utc = self._started_at_utc
        settings = self._settings
        if started is None or started_utc is None or settings is None:
            self.clear()
            return None

        elapsed = self._elapsed[: self._count].copy()
        pout_data = self._pout[: self._count].copy()
        detector_data = self._detectors[:, : self._count].copy()
        if ct400 is None:
            backend = "unknown"
            simulated = False
        else:
            backend = f"{type(ct400).__module__}.{type(ct400).__qualname__}"
            simulated = is_simulated_ct400(ct400)

        return recording_cls(
            settings=settings,
            elapsed_s=elapsed,
            pout_data=pout_data,
            detector_data=detector_data,
            detectors=settings.detectors,
            started_at_utc=started_utc,
            completed_at_utc=completed_at_utc,
            duration_s=max(0.0, float(monotonic_now) - started),
            backend=backend,
            simulated=simulated,
            stop_reason=reason,
            detector_unit="dBm",
            pout_unit="dBm",
        )

    def elapsed_list(self) -> list[float]:
        """Return captured elapsed timestamps as a Python ``list[float]``."""
        return self._elapsed[: self._count].tolist()

    def pout_list(self) -> list[float]:
        """Return captured output power values as a Python ``list[float]``."""
        return self._pout[: self._count].tolist()

    def detector_values_list(self) -> list[list[float]]:
        """Return captured detector rows as a Python ``list[list[float]]``."""
        return self._detectors[:, : self._count].tolist()
