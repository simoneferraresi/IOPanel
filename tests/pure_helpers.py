"""Strictly zero-Qt shared factories, fake hardware doubles, virtual clock, and thread gates.

Reusable catalog (import from ``tests.pure_helpers``; keep all imports lazy for heavy packages like ``scipy``):
- Config & scan fixtures: ``make_in_memory_config``, ``make_sim_camera_config``, ``make_scan_acquisition_settings``,
  ``make_scan_measurement``, ``make_imported_scan``, ``write_scan_csv``, ``mat_bytes_from_dict``, ``save_scan_fixture``.
- Power monitor fixtures: ``make_pm_acquisition_settings``, ``make_pm_recording``.
- Hardware doubles: ``FakeFeature``, ``RecordingFeature``, ``FakeDevice``, ``CountingFeature``, ``CountingDevice``,
  ``StreamingFakeCamera``, ``FakeTLPMX``, ``FakeAlignmentPiezo``, ``NonSubclassProtocolCT400``.
- Deterministic sync: ``VirtualClock``, ``make_gate``, ``gated_patch``.
"""

from __future__ import annotations

import io
import math
import threading
from collections.abc import Callable, Iterable, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Self, override

import numpy as np

from hardware.ct400_types import (
    CT400ScanResultKind,
    Detector,
    Enable,
    LaserInput,
    LaserSource,
    PowerData,
    ScanWaitResult,
)
from hardware.interfaces import AbstractCT400
from logic.power_monitor_recording import (
    PowerMonitorAcquisitionSettings,
    PowerMonitorRecording,
    PowerMonitorRecordingStopReason,
)
from logic.scan_export import ScanExportPayload, build_scan_export_v2
from logic.scan_import import ImportedScan
from logic.scan_measurement import ScanAcquisitionSettings, ScanMeasurement

if TYPE_CHECKING:
    from logic.config_model import AppConfig, CameraConfig


def make_in_memory_config(
    *,
    ct400_backend: Literal["physical", "simulation"] = "simulation",
    cameras: dict[str, dict[str, Any] | CameraConfig] | None = None,
    instruments_overrides: dict[str, Any] | None = None,
    scan_defaults_overrides: dict[str, Any] | None = None,
    histogram_defaults_overrides: dict[str, Any] | None = None,
    app_name: str = "IOPanel Test",
) -> AppConfig:
    from logic.config_model import AppConfig, CameraConfig, HistogramDefaults, InstrumentsConfig, ScanDefaults

    inst = {"ct400_backend": ct400_backend, **(instruments_overrides or {})}
    cams: dict[str, CameraConfig] = {}
    for key, val in (cameras or {}).items():
        if isinstance(val, CameraConfig):
            cams[val.identifier] = val
        else:
            cam_dict = {"identifier": key, "name": key, **val}
            cams[cam_dict["identifier"]] = CameraConfig(**cam_dict)
    return AppConfig(
        name=app_name,
        instruments=InstrumentsConfig(**inst),
        scandefaults=ScanDefaults(**(scan_defaults_overrides or {})),
        histogramdefaults=HistogramDefaults(**(histogram_defaults_overrides or {})),
        cameras=cams,
    )


def make_sim_camera_config(
    camera_count: int = 1,
    *,
    ct400_backend: Literal["physical", "simulation"] = "simulation",
    app_name: str = "IOPanel integration test",
) -> AppConfig:
    if camera_count not in (0, 1, 2):
        raise ValueError("camera_count must be 0, 1, or 2")
    cams: dict[str, dict[str, Any] | CameraConfig] = {
        ident: {
            "identifier": ident,
            "enabled": True,
            "name": label,
            "backend": "simulation",
            "simulation_width": 16,
            "simulation_height": 12,
        }
        for ident, label in (("simulated-top", "Top camera"), ("simulated-bottom", "Bottom camera"))[:camera_count]
    }
    return make_in_memory_config(
        ct400_backend=ct400_backend,
        instruments_overrides={"ct400_dll_path": "unavailable-in-test-environment.dll"},
        cameras=cams,
        app_name=app_name,
    )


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
    detector_unit: Any = None,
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
        detector_unit=detector_unit,
    )


def make_imported_scan(
    path: Path | str,
    wavelengths: Any = (1.0, 2.0),
    detectors: Iterable[Detector] = (Detector.DE_1,),
    values: Any = None,
    *,
    resolution_pm: int = 20,
    speed_nm_s: float = 1.0,
    laser_power: float = 2.0,
    laser_power_unit: str = "mW",
    laser_input: LaserInput = LaserInput.LI_2,
    comment: str = "fixture",
    backend: str = "hardware.dummy_ct400.DummyCT400",
    simulated: bool = True,
    final_pout: float | None = None,
) -> ImportedScan:
    wl_arr = np.asarray(wavelengths, dtype=float)
    det_tuple = tuple(detectors)
    arr = (
        np.asarray([[float(i) for i in range(len(wl_arr))] for _ in det_tuple])
        if values is None
        else np.asarray(values)
    )
    return ImportedScan(
        wl_arr,
        arr,
        det_tuple,
        Path(path),
        "CSV",
        2,
        datetime(2026, 9, 29, 12, 34, 56, tzinfo=UTC),
        resolution_pm,
        speed_nm_s,
        laser_power,
        laser_power_unit,
        laser_input,
        comment,
        backend,
        simulated,
        CT400ScanResultKind.SUCCESS,
        0,
        final_pout,
    )


def write_scan_csv(path: Path, payload: ScanExportPayload) -> Path:
    assert payload.csv_data is not None
    buf = io.StringIO()
    np.savetxt(buf, payload.csv_data, delimiter=",", header=payload.csv_header, comments="", fmt="%.6f")
    path.write_text(buf.getvalue(), encoding="utf-8")
    return path


def mat_bytes_from_dict(data: dict[str, Any], *, do_compression: bool = True) -> bytes:
    from scipy.io import savemat

    buf = io.BytesIO()
    savemat(buf, data, do_compression=do_compression)
    return buf.getvalue()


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
    from scipy.io import savemat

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


class RecordingFeature(FakeFeature):
    """FakeFeature recording writes into an optional event log with optional dynamic range / on-set hooks."""

    def __init__(
        self,
        name: str,
        value: Any,
        events: list[tuple[object, ...]] | None = None,
        bounds: tuple[Any, Any] | None = None,
        increment: Any = None,
        writable: bool = True,
        readable: bool = True,
        unit: str | None = None,
        entries: tuple[Any, ...] = (),
        *,
        fail_write: bool = False,
        on_set: Callable[[str, Any, RecordingFeature], None] | None = None,
        dynamic_range: Callable[[], tuple[Any, Any]] | None = None,
    ) -> None:
        super().__init__(
            value,
            bounds=bounds,
            increment=increment,
            writable=writable,
            readable=readable,
            unit=unit,
            entries=entries,
            fail_write=fail_write,
        )
        self.name = name
        self.events: list[tuple[object, ...]] = events if events is not None else []
        self.values: list[Any] = []
        self._on_set = on_set
        self._dynamic_range = dynamic_range

    @override
    def get_range(self) -> tuple[Any, Any]:
        if self._dynamic_range is not None:
            return self._dynamic_range()
        return super().get_range()

    @override
    def set(self, value: Any) -> None:
        self.events.append(("write", self.name, value))
        if self._on_set is not None:
            self._on_set(self.name, value, self)
        super().set(value)
        self.values.append(self.value)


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


class CountingFeature(FakeFeature):
    def __init__(self, *args: Any, counter: list[int] | None = None, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._counter = counter if counter is not None else [0]

    def _bump(self) -> None:
        self._counter[0] += 1

    @override
    def get(self) -> Any:
        self._bump()
        return super().get()

    @override
    def is_readable(self) -> bool:
        self._bump()
        return super().is_readable()

    @override
    def is_writeable(self) -> bool:
        self._bump()
        return super().is_writeable()

    @override
    def get_range(self) -> tuple[Any, Any]:
        self._bump()
        return super().get_range()

    @override
    def get_increment(self) -> Any:
        self._bump()
        return super().get_increment()

    @override
    def get_unit(self) -> str | None:
        self._bump()
        return super().get_unit()

    @override
    def get_available_entries(self) -> tuple[Any, ...]:
        self._bump()
        return super().get_available_entries()


class CountingDevice(FakeDevice):
    def __init__(self, features: dict[str, FakeFeature], *, device_id: str = "fake") -> None:
        super().__init__(features, device_id=device_id)
        self._counter: list[int] = [0]
        for feat in features.values():
            if isinstance(feat, CountingFeature):
                feat._counter = self._counter

    @property
    def sdk_calls(self) -> int:
        return self._counter[0]

    @sdk_calls.setter
    def sdk_calls(self, value: int) -> None:
        self._counter[0] = int(value)

    def reset_sdk_calls(self) -> None:
        self._counter[0] = 0

    @override
    def get_feature_by_name(self, name: str) -> FakeFeature:
        self._counter[0] += 1
        return super().get_feature_by_name(name)


class StreamingFakeCamera(FakeDevice):
    """Configurable zero-Qt Vimba-like streaming device double for lifecycle and view-mode tests."""

    def __init__(
        self,
        features: dict[str, FakeFeature] | None = None,
        *,
        device_id: str = "fake-camera",
        events: list[tuple[object, ...]] | None = None,
        enter_error: BaseException | None = None,
        start_error: BaseException | None = None,
        stop_error: BaseException | None = None,
        exit_error: BaseException | None = None,
        stop_event: threading.Event | None = None,
    ) -> None:
        super().__init__(features if features is not None else {}, device_id=device_id)
        self.events = events
        self.enter_error = enter_error
        self.start_error = start_error
        self.stop_error = stop_error
        self.exit_error = exit_error
        self.stop_event = stop_event
        self.enter_calls = 0
        self.exit_calls = 0
        self.start_calls = 0
        self.stop_calls = 0
        self.stopped = False

    def __enter__(self) -> Self:
        self.enter_calls += 1
        if self.enter_error is not None:
            raise self.enter_error
        return self

    def __exit__(self, *_args: object) -> bool:
        self.exit_calls += 1
        if self.exit_error is not None:
            raise self.exit_error
        return False

    def start_streaming(self, *_args: Any, **_kwargs: Any) -> None:
        self.start_calls += 1
        if self.events is not None:
            self.events.append(("start",))
        if self.start_error is not None:
            raise self.start_error

    def stop_streaming(self) -> None:
        self.stop_calls += 1
        self.stopped = True
        if self.events is not None:
            self.events.append(("stop",))
        if self.stop_event is not None:
            self.stop_event.set()
        if self.stop_error is not None:
            raise self.stop_error


class FakeTLPMX:
    """Configurable zero-Qt TLPMX vendor-wrapper double with fast slice-filled burst buffers."""

    _PASSTHROUGH = frozenset(
        (
            "setFreqMode",
            "setPowerAutoRange",
            "setPowerRange",
            "setWavelength",
            "setInputFilterState",
            "confBurstArrayMeasPowerChannel",
            "confBurstArrayMeasTrigger",
            "startBurstArrayMeasurement",
        )
    )

    def __init__(
        self,
        *,
        sample_count: int = 205,
        fail_open: bool = False,
        fail_operation: str | None = None,
        fail_close: bool | BaseException = False,
        fail_close_once: bool = False,
        status_error_method: str | None = None,
        status_error_code: int = -1073807339,
        power_reading: float | Callable[[int], float] | None = None,
        timestamps: Sequence[int] | None = None,
    ) -> None:
        self.sample_count = sample_count
        self.fail_open = fail_open
        self.fail_operation = fail_operation
        self.fail_close = fail_close
        self.fail_close_once = fail_close_once
        self.status_error_method = status_error_method
        self.status_error_code = status_error_code
        self.power_reading = power_reading
        self._timestamps = tuple(timestamps) if timestamps is not None else None
        self.calls: list[tuple[Any, ...]] = []
        self.close_calls = 0

    def _record(self, name: str, *args: Any) -> int:
        self.calls.append((name, *args))
        if self.fail_operation == name:
            raise RuntimeError(f"{name} failed")
        return self.status_error_code if self.status_error_method == name else 0

    def open(self, resource: Any = None, query: Any = None, reset: Any = None) -> int:
        rc = self._record("open", resource, query, reset)
        if self.fail_open:
            raise RuntimeError("device unavailable")
        return rc

    def close(self) -> int:
        self.close_calls += 1
        rc = self._record("close")
        if self.fail_close or (self.fail_close_once and self.close_calls == 1):
            raise self.fail_close if isinstance(self.fail_close, BaseException) else OSError("VI_ERROR_CONN_LOST")
        return rc

    def __getattr__(self, name: str) -> Any:
        if name in self._PASSTHROUGH:
            return lambda *args: self._record(name, *args)
        raise AttributeError(name)

    def measPower(self, output: Any, channel: Any) -> int:
        rc = self._record("measPower", channel)
        ch = channel.value if hasattr(channel, "value") else int(channel)
        if callable(self.power_reading):
            val = self.power_reading(ch)
        elif self.power_reading is not None:
            val = self.power_reading
        else:
            val = 0.02 if ch == 1 else 8e-7
        output._obj.value = val
        return rc

    def getBurstArraySamplesCount(self, output: Any) -> int:
        rc = self._record("getBurstArraySamplesCount")
        output._obj.value = len(self._timestamps) if self._timestamps is not None else self.sample_count
        return rc

    def getBurstArraySamples(self, start: Any, count: Any, timestamps: Any, ch1: Any, ch2: Any) -> int:
        s, n = int(start.value), int(count.value)
        rc = self._record("getBurstArraySamples", s, n, len(timestamps))
        if self._timestamps is not None:
            chunk = self._timestamps[s : s + n]
            m = len(chunk)
            timestamps[:m] = list(chunk)
            ch1[:m] = [1e-3] * m
            ch2[:m] = [1e-6] * m
        else:
            timestamps[:n] = list(range(1000 + s, 1000 + s + n))
            ch1[:n] = [i / 1000.0 for i in range(s, s + n)]
            ch2[:n] = [i / 1_000_000.0 for i in range(s, s + n)]
        return rc


class FakeAlignmentPiezo:
    VOLTS_PER_NM = 0.001

    def __init__(
        self,
        port: str = "fake-piezo",
        *,
        connected: bool = True,
        min_voltage: float = -100.0,
        max_voltage: float = 100.0,
        initial_voltage: float = 0.0,
        x: float | None = None,
        y: float | None = None,
        z: float | None = None,
        volts_per_nm: float | None = None,
        validate_finite: bool = False,
        fail_disconnect: bool | BaseException = False,
        on_disconnect: Callable[[], None] | None = None,
    ) -> None:
        self.port, self._connected = port, connected
        self._min_voltage, self._max_voltage, self._initial_voltage = (
            float(min_voltage),
            float(max_voltage),
            float(initial_voltage),
        )
        self._voltages: dict[Any, float] = {
            "x": float(initial_voltage if x is None else x),
            "y": float(initial_voltage if y is None else y),
            "z": float(initial_voltage if z is None else z),
        }
        self.v = self._voltages
        if volts_per_nm is not None:
            self.VOLTS_PER_NM = float(volts_per_nm)
        self.volts_per_nm = self.VOLTS_PER_NM
        self._validate_finite = validate_finite
        self._fail_disconnect = fail_disconnect
        self._on_disconnect = on_disconnect
        self.disconnect_calls = 0
        self.writes: list[tuple[Any, float]] = []

    @property
    def connected(self) -> bool:
        return self._connected

    @connected.setter
    def connected(self, value: bool) -> None:
        self._connected = bool(value)

    def is_connected(self) -> bool:
        return self._connected

    def disconnect(self) -> None:
        self.disconnect_calls += 1
        if self._on_disconnect is not None:
            self._on_disconnect()
        if self._fail_disconnect:
            raise (
                self._fail_disconnect
                if isinstance(self._fail_disconnect, BaseException)
                else RuntimeError("fake piezo disconnect failed")
            )
        self._connected = False

    def get_voltage(self, axis: Any) -> float:
        return self._voltages.get(axis, self._initial_voltage)

    def set_voltage(self, axis: Any, value: float) -> None:
        numeric = float(value)
        if self._validate_finite and not math.isfinite(numeric):
            raise ValueError(f"Non-finite voltage {value!r}")
        clamped = max(self._min_voltage, min(self._max_voltage, numeric))
        self._voltages[axis] = clamped
        self.writes.append((axis, clamped))

    def move_nm(self, axis: Any, distance: Any) -> None:
        self.set_voltage(axis, self.get_voltage(axis) + float(distance) * self.VOLTS_PER_NM)

    def get_min_voltage(self, _axis: Any) -> float:
        return self._min_voltage

    def get_max_voltage(self, _axis: Any) -> float:
        return self._max_voltage


class NonSubclassProtocolCT400(AbstractCT400):
    """Strict zero-Qt AbstractCT400 test double (NOT a CT400 subclass and NOT DummyCT400)."""

    def __init__(
        self,
        *,
        fail_disable: bool = False,
        fail_disable_on_call: int | None = None,
        fail_disable_from_call: int | None = None,
        disable_error: BaseException | Callable[[], BaseException] | None = None,
        fail_on: dict[str, BaseException] | None = None,
        scan_result: ScanWaitResult | None = None,
        events: list[str] | None = None,
        simulated: bool = False,
        connected: bool = True,
    ) -> None:
        self.fail_disable = fail_disable
        self.fail_disable_on_call = fail_disable_on_call
        self.fail_disable_from_call = fail_disable_from_call
        self._disable_error = disable_error
        self.fail_on: dict[str, BaseException] = dict(fail_on or {})
        self.scan_result = scan_result if scan_result is not None else ScanWaitResult(0, "")
        self.events: list[str] = events if events is not None else []
        self._simulated, self._connected = simulated, connected
        self.disable_attempts = self.stop_scan_calls = self.close_calls = 0
        self.cmd_laser_calls: list[tuple[LaserInput, Enable, float, float]] = []
        self.set_detector_array_calls: list[tuple[Enable, Enable, Enable, Enable]] = []
        self.set_laser_calls: list[dict[str, object]] = []

    def _check_fail_on(self, method: str) -> None:
        exc = self.fail_on.get(method)
        if exc is not None:
            raise exc

    def _raise_disable_error(self, default_message: str) -> None:
        if self._disable_error is not None:
            raise self._disable_error() if callable(self._disable_error) else self._disable_error
        from hardware.ct400 import CT400CommunicationError

        raise CT400CommunicationError(default_message)

    @property
    @override
    def is_simulated(self) -> bool:
        return self._simulated

    @property
    def connected(self) -> bool:
        return self._connected

    @connected.setter
    def connected(self, value: bool) -> None:
        self._connected = bool(value)

    @override
    def is_connected(self) -> bool:
        return self._connected

    @override
    def set_laser(
        self,
        laser_input: LaserInput,
        enable: Enable,
        gpib_address: int,
        laser_type: LaserSource,
        min_wavelength: float,
        max_wavelength: float,
        speed: int,
    ) -> None:
        self.events.append("set_laser")
        self.set_laser_calls.append(
            {
                "laser_input": laser_input,
                "enable": enable,
                "gpib_address": gpib_address,
                "laser_type": laser_type,
                "min_wavelength": min_wavelength,
                "max_wavelength": max_wavelength,
                "speed": speed,
            }
        )
        self._check_fail_on("set_laser")

    @override
    def cmd_laser(self, laser_input: LaserInput, enable: Enable, wavelength: float, power: float) -> None:
        self.events.append(f"cmd_laser({enable.name})")
        self.cmd_laser_calls.append((laser_input, enable, wavelength, power))
        self._check_fail_on("cmd_laser")
        if enable is Enable.DISABLE:
            self.disable_attempts += 1
            if self.fail_disable_on_call is not None:
                if self.disable_attempts == self.fail_disable_on_call:
                    self._raise_disable_error("simulated targeted CmdLaser(DISABLE) failure")
            elif self.fail_disable_from_call is not None:
                if self.disable_attempts >= self.fail_disable_from_call:
                    self._raise_disable_error("simulated CmdLaser(DISABLE) failure")
            elif self.fail_disable:
                self._raise_disable_error("simulated CmdLaser(DISABLE) failure")

    @override
    def set_sampling_res(self, resolution_pm: int) -> None:
        self.events.append("set_sampling_res")
        self._check_fail_on("set_sampling_res")

    @override
    def set_detector_array(self, det2: Enable, det3: Enable, det4: Enable, ext: Enable) -> None:
        self.events.append("set_detector_array")
        self.set_detector_array_calls.append((det2, det3, det4, ext))
        self._check_fail_on("set_detector_array")

    @override
    def set_external_synchronization(self, enable: Enable) -> None:
        self.events.append(f"set_external_synchronization({enable.name})")
        self._check_fail_on("set_external_synchronization")

    @override
    def set_scan(self, laser_power: float, min_wavelength: float, max_wavelength: float) -> None:
        self.events.append("set_scan")
        self._check_fail_on("set_scan")

    @override
    def start_scan(self) -> None:
        self.events.append("start_scan")
        self._check_fail_on("start_scan")

    @override
    def stop_scan(self) -> None:
        self.events.append("stop_scan")
        self.stop_scan_calls += 1
        self._check_fail_on("stop_scan")

    @override
    def scan_wait_end(self) -> ScanWaitResult:
        self.events.append("scan_wait_end")
        self._check_fail_on("scan_wait_end")
        return self.scan_result

    @override
    def get_data_points(self, dets_used: list[Detector]) -> tuple[Any, Any]:
        self.events.append("get_data_points")
        self._check_fail_on("get_data_points")
        wl = np.array([1550.0, 1550.5, 1551.0])
        return wl, np.full((len(dets_used), len(wl)), -25.0)

    @override
    def get_all_powers(self) -> PowerData:
        self.events.append("get_all_powers")
        self._check_fail_on("get_all_powers")
        return PowerData(
            -20.0, {Detector.DE_1: -30.0, Detector.DE_2: -40.0, Detector.DE_3: -50.0, Detector.DE_4: -60.0}
        )

    @override
    def close(self) -> None:
        self.events.append("close")
        self.close_calls += 1
        self._check_fail_on("close")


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
