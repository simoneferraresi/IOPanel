"""Strictly zero-Qt shared factories, fake GenICam devices, virtual clock, and thread gates."""

from __future__ import annotations

import io
import threading
from collections.abc import Callable, Iterable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
from scipy.io import savemat

from hardware.ct400_types import CT400ScanResultKind, Detector, LaserInput
from logic.power_monitor_recording import (
    PowerMonitorAcquisitionSettings,
    PowerMonitorRecording,
    PowerMonitorRecordingStopReason,
)
from logic.scan_export import ScanExportPayload, build_scan_export_v2
from logic.scan_measurement import ScanAcquisitionSettings, ScanMeasurement


def make_scan_acquisition_settings(
    detectors: Iterable[Detector] = (Detector.DE_1,),
    *,
    start_wavelength_nm: float = 1510.0,
    end_wavelength_nm: float = 1520.0,
    resolution_pm: int = 25,
    speed_nm_s: str = "7",
    entered_laser_power: str = "3",
    entered_laser_power_unit: str = "dBm",
    laser_power_mw: float | None = None,
    laser_input: LaserInput = LaserInput.LI_2,
) -> ScanAcquisitionSettings:
    if laser_power_mw is None:
        try:
            numeric = float(entered_laser_power)
            resolved_mw = 10.0 ** (numeric / 10.0) if entered_laser_power_unit == "dBm" else numeric
        except ValueError:
            resolved_mw = 1.0
    else:
        resolved_mw = laser_power_mw
    return ScanAcquisitionSettings(
        start_wavelength_nm,
        end_wavelength_nm,
        resolution_pm,
        speed_nm_s,
        entered_laser_power,
        entered_laser_power_unit,
        resolved_mw,
        laser_input,
        tuple(detectors),
    )


def make_scan_measurement(
    wavelengths: Any = None,
    detector_data: Any = None,
    detectors: Iterable[Detector] | None = None,
    *,
    settings: ScanAcquisitionSettings | None = None,
    final_pout: float | None = None,
    laser_output_power_dbm: Any = None,
    simulated: bool = True,
    completed_at_utc: datetime | None = None,
    result_kind: CT400ScanResultKind = CT400ScanResultKind.SUCCESS,
    raw_result_code: int = 0,
    result_message: str = "",
    backend: str = "test.Backend",
    **settings_overrides: Any,
) -> ScanMeasurement:
    if settings is None:
        eff_det = tuple(detectors) if detectors is not None else (Detector.DE_1,)
        settings = make_scan_acquisition_settings(eff_det, **settings_overrides)
    else:
        eff_det = settings.detectors if detectors is None else tuple(detectors)
    wl = np.array([1510.0, 1515.0, 1520.0]) if wavelengths is None else np.asarray(wavelengths)
    if detector_data is None:
        n_wl = wl.shape[0] if wl.ndim == 1 else 1
        data = np.arange(len(eff_det) * n_wl, dtype=float).reshape((len(eff_det), n_wl))
    else:
        data = np.asarray(detector_data)
    return ScanMeasurement(
        settings=settings,
        wavelengths_nm=wl,
        detector_data=data,
        detectors=eff_det,
        final_pout=final_pout,
        result_kind=result_kind,
        raw_result_code=raw_result_code,
        result_message=result_message,
        backend=backend,
        simulated=simulated,
        completed_at_utc=completed_at_utc or datetime(2026, 9, 29, 12, 34, 56, tzinfo=UTC),
        laser_output_power_dbm=None if laser_output_power_dbm is None else np.asarray(laser_output_power_dbm),
    )


def write_scan_csv(path: Path, payload: ScanExportPayload) -> Path:
    buf = io.StringIO()
    np.savetxt(buf, payload.csv_data, delimiter=",", header=payload.csv_header, comments="", fmt="%.6f")
    path.write_text(buf.getvalue(), encoding="utf-8")
    return path


def save_scan_fixture(
    tmp_path: Path, name: str, measurement: ScanMeasurement, kind: str = "csv", *, comment: str = ""
) -> Path:
    norm = kind.lower()
    if norm not in {"csv", "mat"}:
        raise ValueError(f"Unsupported scan fixture kind: {kind!r}")
    payload = build_scan_export_v2(measurement, comment=comment)
    target = tmp_path / (name if Path(name).suffix.lower() in {".csv", ".mat"} else f"{name}.{norm}")
    if norm == "csv":
        return write_scan_csv(target, payload)
    savemat(target, payload.mat_data, do_compression=True)
    return target


def make_pm_acquisition_settings(
    detectors: Iterable[Detector] = (Detector.DE_1, Detector.DE_3),
    *,
    wavelength_nm: float = 1550.0,
    entered_laser_power: str = "1.0",
    entered_laser_power_unit: str = "mW",
    laser_power_mw: float = 1.0,
    laser_input: LaserInput = LaserInput.LI_1,
    requested_poll_interval_ms: int = 250,
) -> PowerMonitorAcquisitionSettings:
    return PowerMonitorAcquisitionSettings(
        wavelength_nm,
        entered_laser_power,
        entered_laser_power_unit,
        laser_power_mw,
        laser_input,
        tuple(detectors),
        requested_poll_interval_ms,
    )


def make_pm_recording(
    *,
    settings: PowerMonitorAcquisitionSettings | None = None,
    detectors: Iterable[Detector] | None = None,
    elapsed_s: Any = None,
    pout_data: Any = None,
    detector_data: Any = None,
    started_at_utc: datetime | None = None,
    completed_at_utc: datetime | None = None,
    duration_s: float | None = None,
    backend: str = "test.Backend",
    simulated: bool = True,
    stop_reason: PowerMonitorRecordingStopReason = PowerMonitorRecordingStopReason.USER_STOPPED,
    detector_unit: Any = "dBm",
    pout_unit: Any = "dBm",
) -> PowerMonitorRecording:
    if settings is None:
        det_tuple = tuple(detectors) if detectors is not None else (Detector.DE_1, Detector.DE_3)
        settings = make_pm_acquisition_settings(det_tuple)
    else:
        det_tuple = settings.detectors if detectors is None else tuple(detectors)
    elapsed_arr = np.asarray([0.25, 0.63] if elapsed_s is None else elapsed_s, dtype=float)
    pout_arr = np.asarray([1.0, 2.0] if pout_data is None else pout_data, dtype=float)
    if detector_data is None:
        n_samp = len(elapsed_arr) if elapsed_arr.ndim == 1 else 1
        data_arr = (
            np.array([[3.0, 4.0], [5.0, 6.0]])
            if len(det_tuple) == 2 and n_samp == 2
            else np.zeros((len(det_tuple), n_samp), dtype=float)
        )
    else:
        data_arr = np.asarray(detector_data, dtype=float)
    started = started_at_utc or datetime(2026, 10, 5, 13, 20, 15, tzinfo=UTC)
    completed = completed_at_utc or started + timedelta(seconds=1)
    dur = (
        duration_s
        if duration_s is not None
        else max(1.0, float(elapsed_arr[-1]) if elapsed_arr.ndim == 1 and len(elapsed_arr) else 0.0)
    )
    return PowerMonitorRecording(
        settings,
        elapsed_arr,
        pout_arr,
        data_arr,
        det_tuple,
        started,
        completed,
        dur,
        backend,
        simulated,
        stop_reason,
        detector_unit=detector_unit,
        pout_unit=pout_unit,
    )


class FakeFeature:
    def __init__(
        self,
        value: Any,
        bounds: tuple[Any, Any] | None = None,
        increment: Any = None,
        writable: bool = True,
        readable: bool = True,
        unit: str | None = None,
        entries: tuple[Any, ...] = (),
        *,
        fail_write: bool = False,
    ) -> None:
        self.value, self.bounds, self.increment = value, bounds, increment
        self.writable, self.readable, self.unit, self.entries = writable, readable, unit, entries
        self.fail_write, self.set_calls = fail_write, 0

    def get(self) -> Any:
        if not self.readable:
            raise RuntimeError("read denied")
        return self.value

    def set(self, value: Any) -> None:
        self.set_calls += 1
        if not self.writable:
            raise RuntimeError("write denied")
        if self.fail_write:
            raise RuntimeError("feature write failed")
        self.value = value

    def is_readable(self) -> bool:
        return self.readable

    def is_writeable(self) -> bool:
        return self.writable

    def get_range(self) -> tuple[Any, Any]:
        if self.bounds is None:
            raise RuntimeError("no numeric range")
        return self.bounds

    def get_increment(self) -> Any:
        return self.increment

    def get_unit(self) -> str | None:
        return self.unit

    def get_available_entries(self) -> tuple[Any, ...]:
        return self.entries


class FakeDevice:
    def __init__(self, features: dict[str, FakeFeature], *, device_id: str = "fake") -> None:
        self.features = features
        self.device_id = device_id

    def get_feature_by_name(self, name: str) -> FakeFeature:
        if name not in self.features:
            raise KeyError(name)
        return self.features[name]

    def get_id(self) -> str:
        return self.device_id


class VirtualClock:
    def __init__(self) -> None:
        self.wait_ms: int = 0
        self.now: float = 0.0
        self.sleeps: list[float] = []

    def sleep_ms(self, milliseconds: int) -> None:
        self.wait_ms += milliseconds
        delay_s = milliseconds / 1000.0
        self.now += delay_s
        self.sleeps.append(delay_s)

    def monotonic(self) -> float:
        return self.now

    def sleep(self, delay: float) -> None:
        self.sleeps.append(delay)
        self.now += delay
        self.wait_ms += round(delay * 1000)

    def as_kwargs(self) -> dict[str, Any]:
        return {"clock": self.monotonic, "sleeper": self.sleep}


def make_gate() -> tuple[threading.Event, threading.Event]:
    return threading.Event(), threading.Event()


def gated_patch(
    monkeypatch: Any,
    target: Any,
    attr: str,
    *,
    timeout: float = 5.0,
    wrap_original: bool = True,
    return_value: Any = None,
    before_wait: Callable[..., Any] | None = None,
) -> tuple[threading.Event, threading.Event]:
    entered, release = make_gate()
    original = getattr(target, attr, None)

    def _gated(*args: Any, **kwargs: Any) -> Any:
        if before_wait is not None:
            before_wait(*args, **kwargs)
        entered.set()
        if not release.wait(timeout):
            raise TimeoutError(f"test did not release gate for {attr}")
        if wrap_original and callable(original):
            return original(*args, **kwargs)
        return return_value(*args, **kwargs) if callable(return_value) else return_value

    monkeypatch.setattr(target, attr, _gated)
    return entered, release
