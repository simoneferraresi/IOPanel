"""Driver-level ctypes ABI, handle-guard, short-read, and zero-sample CT400 regressions."""

from __future__ import annotations

import ctypes
import sys
from ctypes import POINTER, c_char, c_double, c_int32, c_uint32, c_uint64

import numpy as np
import pytest

from hardware.ct400 import CT400, CT400CommunicationError
from hardware.ct400_types import (
    CT400ScanResultKind,
    Detector,
    Enable,
    LaserInput,
    LaserSource,
    ScanWaitResult,
    Unit,
)
from hardware.interfaces import AbstractCT400
from logic.scan_measurement import ScanAcquisitionSettings
from ui.control_panel import ScanWorker

_FUNC_FACTORY = ctypes.WINFUNCTYPE if sys.platform == "win32" else ctypes.CFUNCTYPE


class _NativeCT400DLL:
    """In-process native-signature ctypes DLL harness for testing CT400 marshalling."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[object, ...]]] = []
        self.check_connected_rc = 1
        self.nb_inputs_rc = 4
        self.nb_detectors_rc = 4
        self.ct400_type_rc = 0
        self.generic_rc = 0
        self.close_rc = 0
        self.nb_points_resampled = 4
        self.wl_return_code: int | None = None
        self.wl_values: list[float] = [1510.0, 1511.0, 1512.0, 1513.0]
        self.wl_write_count: int | None = None
        self.det_return_codes: dict[int, int] = {}
        self.det_values: dict[int, list[float]] = {
            1: [-10.0, -11.0, -12.0, -13.0],
            2: [-20.0, -21.0, -22.0, -23.0],
            3: [-30.0, -31.0, -32.0, -33.0],
            4: [-40.0, -41.0, -42.0, -43.0],
        }
        self.det_write_counts: dict[int, int] = {}
        self.power_return_code: int | None = None
        self.power_values: list[float] = [0.1, 0.2, 0.3, 0.4]
        self.sync_rc = 0
        self.sync_received_bytes: bytes | None = None
        self.sync_output_override: bytes | None = None
        self._callbacks: list[object] = []
        self._build_entrypoints()

    def _register(self, name: str, restype, argtypes, impl) -> None:
        cb_type = _FUNC_FACTORY(restype, *argtypes)
        cb = cb_type(impl)
        self._callbacks.append(cb)
        setattr(self, name, cb)

    def _build_entrypoints(self) -> None:
        self._register("CT400_Init", c_uint64, [POINTER(c_int32)], lambda _err: 0x1234)
        self._register(
            "CT400_CheckConnected",
            c_int32,
            [c_uint64],
            lambda h: self.calls.append(("CT400_CheckConnected", (h,))) or self.check_connected_rc,
        )
        self._register(
            "CT400_GetNbInputs",
            c_int32,
            [c_uint64],
            lambda h: self.calls.append(("CT400_GetNbInputs", (h,))) or self.nb_inputs_rc,
        )
        self._register(
            "CT400_GetNbDetectors",
            c_int32,
            [c_uint64],
            lambda h: self.calls.append(("CT400_GetNbDetectors", (h,))) or self.nb_detectors_rc,
        )
        self._register(
            "CT400_GetCT400Type",
            c_int32,
            [c_uint64],
            lambda h: self.calls.append(("CT400_GetCT400Type", (h,))) or self.ct400_type_rc,
        )

        def _read_powers(h, pout, p1, p2, p3, p4, vext):
            self.calls.append(("CT400_ReadPowerDetectors", (h,)))
            pout[0] = -1.0
            p1[0] = -10.0
            p2[0] = -20.0
            p3[0] = -30.0
            p4[0] = -40.0
            vext[0] = 0.0
            return self.generic_rc

        self._register(
            "CT400_ReadPowerDetectors",
            c_int32,
            [c_uint64, *(POINTER(c_double) for _ in range(6))],
            _read_powers,
        )
        self._register(
            "CT400_SetLaser",
            c_int32,
            [c_uint64, c_int32, c_int32, c_int32, c_int32, c_double, c_double, c_int32],
            lambda *args: self.calls.append(("CT400_SetLaser", args)) or self.generic_rc,
        )
        self._register(
            "CT400_CmdLaser",
            c_int32,
            [c_uint64, c_int32, c_int32, c_double, c_double],
            lambda *args: self.calls.append(("CT400_CmdLaser", args)) or self.generic_rc,
        )
        self._register(
            "CT400_SetSamplingResolution",
            c_int32,
            [c_uint64, c_uint32],
            lambda *args: self.calls.append(("CT400_SetSamplingResolution", args)) or self.generic_rc,
        )
        self._register(
            "CT400_SetDetectorArray",
            c_int32,
            [c_uint64, c_int32, c_int32, c_int32, c_int32],
            lambda *args: self.calls.append(("CT400_SetDetectorArray", args)) or self.generic_rc,
        )
        self._register(
            "CT400_SetBNC",
            c_int32,
            [c_uint64, c_int32, c_double, c_double, c_int32],
            lambda *args: self.calls.append(("CT400_SetBNC", args)) or self.generic_rc,
        )
        self._register(
            "CT400_SetScan",
            c_int32,
            [c_uint64, c_double, c_double, c_double],
            lambda *args: self.calls.append(("CT400_SetScan", args)) or self.generic_rc,
        )
        self._register(
            "CT400_ScanStart",
            c_int32,
            [c_uint64],
            lambda h: self.calls.append(("CT400_ScanStart", (h,))) or self.generic_rc,
        )
        self._register(
            "CT400_ScanStop",
            c_int32,
            [c_uint64],
            lambda h: self.calls.append(("CT400_ScanStop", (h,))) or self.generic_rc,
        )

        def _scan_wait_end(h, err_buf):
            self.calls.append(("CT400_ScanWaitEnd", (h,)))
            if self.generic_rc != 0:
                msg = b"native error\x00"
                for idx, byte in enumerate(msg):
                    err_buf[idx] = bytes([byte])
            return self.generic_rc

        self._register(
            "CT400_ScanWaitEnd",
            c_int32,
            [c_uint64, c_char * CT400._ERROR_BUFFER_SIZE],
            _scan_wait_end,
        )
        self._register(
            "CT400_GetNbDataPoints",
            c_int32,
            [c_uint64, POINTER(c_int32), POINTER(c_int32)],
            lambda h, _a, _b: self.calls.append(("CT400_GetNbDataPoints", (h,))) or self.generic_rc,
        )
        self._register(
            "CT400_GetNbDataPointsResampled",
            c_int32,
            [c_uint64],
            lambda h: self.calls.append(("CT400_GetNbDataPointsResampled", (h,))) or self.nb_points_resampled,
        )

        def _get_wl(h, buf, count):
            self.calls.append(("CT400_ScanGetWavelengthResampledArray", (h, count)))
            n_write = count if self.wl_write_count is None else self.wl_write_count
            for idx in range(min(n_write, len(self.wl_values), count)):
                buf[idx] = self.wl_values[idx]
            return count if self.wl_return_code is None else self.wl_return_code

        self._register(
            "CT400_ScanGetWavelengthResampledArray",
            c_int32,
            [c_uint64, POINTER(c_double), c_int32],
            _get_wl,
        )

        def _get_det(h, det_id, buf, count):
            self.calls.append(("CT400_ScanGetDetectorResampledArray", (h, det_id, count)))
            vals = self.det_values.get(det_id, [])
            n_write = self.det_write_counts.get(det_id, count)
            for idx in range(min(n_write, len(vals), count)):
                buf[idx] = vals[idx]
            return self.det_return_codes.get(det_id, count)

        self._register(
            "CT400_ScanGetDetectorResampledArray",
            c_int32,
            [c_uint64, c_int32, POINTER(c_double), c_int32],
            _get_det,
        )

        def _get_power(h, buf, count):
            self.calls.append(("CT400_ScanGetPowerResampledArray", (h, count)))
            for idx in range(min(len(self.power_values), count)):
                buf[idx] = self.power_values[idx]
            return count if self.power_return_code is None else self.power_return_code

        self._register(
            "CT400_ScanGetPowerResampledArray",
            c_int32,
            [c_uint64, POINTER(c_double), c_int32],
            _get_power,
        )
        self._register(
            "CT400_Close",
            c_int32,
            [c_uint64],
            lambda h: self.calls.append(("CT400_Close", (h,))) or self.close_rc,
        )

        def _save_sync(h, buf_ptr):
            raw = ctypes.string_at(buf_ptr)
            self.sync_received_bytes = raw
            self.calls.append(("CT400_ScanSaveWavelengthSyncFile", (h, raw)))
            if self.sync_output_override is not None:
                for idx, byte in enumerate(self.sync_output_override + b"\x00"):
                    buf_ptr[idx] = bytes([byte])
            return self.sync_rc

        self._register(
            "CT400_ScanSaveWavelengthSyncFile",
            c_int32,
            [c_uint64, POINTER(c_char)],
            _save_sync,
        )
        self._register(
            "CT400_SetExternalSynchronization",
            c_int32,
            [c_uint64, c_int32],
            lambda *args: self.calls.append(("CT400_SetExternalSynchronization", args)) or self.generic_rc,
        )


def _driver(handle: int | None = 0x1234) -> tuple[CT400, _NativeCT400DLL]:
    dll = _NativeCT400DLL()
    device = CT400.__new__(CT400)
    device.dll = dll
    device.handle = handle
    device._configure_function_signatures()
    return device, dll


def test_all_17_ct400_methods_reject_uninitialized_or_closed_handle_without_dll_calls(tmp_path):
    device, dll = _driver(handle=0x1234)
    device.close()
    assert device.handle is None
    assert device.is_connected() is False
    dll.calls.clear()

    invocations = [
        lambda: device.get_number_inputs(),
        lambda: device.get_number_detectors(),
        lambda: device.get_CT400_type(),
        lambda: device.set_laser(LaserInput.LI_1, Enable.ENABLE, 1, LaserSource.LS_TunicsPlus, 1500.0, 1600.0, 10),
        lambda: device.cmd_laser(LaserInput.LI_1, Enable.ENABLE, 1550.0, 1.0),
        lambda: device.set_sampling_res(10),
        lambda: device.set_detector_array(Enable.ENABLE, Enable.DISABLE, Enable.DISABLE, Enable.DISABLE),
        lambda: device.set_bnc(Enable.DISABLE, 1.0, 0.0, Unit.Unit_mW),
        lambda: device.set_scan(1.0, 1500.0, 1600.0),
        lambda: device.start_scan(),
        lambda: device.stop_scan(),
        lambda: device.scan_wait_end(),
        lambda: device.get_data_points([Detector.DE_1]),
        lambda: device.get_output_power_resampled(4),
        lambda: device.get_all_powers(),
        lambda: device.save_scan_wavelength_sync_file(tmp_path / "sync.txt"),
        lambda: device.set_external_synchronization(Enable.ENABLE),
    ]

    for call in invocations:
        with pytest.raises(CT400CommunicationError, match="without an initialized CT400 handle"):
            call()
    assert dll.calls == []


@pytest.mark.parametrize(
    ("handle", "rc", "expected"),
    [
        (None, 1, False),
        (0x1234, -1, False),
        (0x1234, -2, False),
        (0x1234, 0, False),
        (0x1234, 1, True),
    ],
)
def test_is_connected_handles_none_and_negative_error_codes(handle, rc, expected):
    device, dll = _driver(handle=handle)
    dll.check_connected_rc = rc
    assert device.is_connected() is expected


def test_ctypes_marshalling_bounds_checks_reject_invalid_arguments_before_dll_calls():
    device, dll = _driver()

    with pytest.raises(ValueError, match="resolution_pm"):
        device.set_sampling_res(0)
    with pytest.raises(ValueError, match="resolution_pm"):
        device.set_sampling_res(-1)
    with pytest.raises(ValueError, match="resolution_pm"):
        device.set_sampling_res(2**32)
    with pytest.raises(TypeError, match="resolution_pm"):
        device.set_sampling_res(True)  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="gpib_address"):
        device.set_laser(LaserInput.LI_1, Enable.ENABLE, -1, LaserSource.LS_TunicsPlus, 1500.0, 1600.0, 10)
    with pytest.raises(ValueError, match="gpib_address"):
        device.set_laser(LaserInput.LI_1, Enable.ENABLE, 2**31, LaserSource.LS_TunicsPlus, 1500.0, 1600.0, 10)
    with pytest.raises(ValueError, match="speed"):
        device.set_laser(LaserInput.LI_1, Enable.ENABLE, 1, LaserSource.LS_TunicsPlus, 1500.0, 1600.0, 0)
    with pytest.raises(ValueError, match="min_wavelength"):
        device.set_laser(LaserInput.LI_1, Enable.ENABLE, 1, LaserSource.LS_TunicsPlus, 1600.0, 1500.0, 10)
    with pytest.raises(ValueError, match="min_wavelength"):
        device.set_laser(LaserInput.LI_1, Enable.ENABLE, 1, LaserSource.LS_TunicsPlus, float("nan"), 1600.0, 10)

    with pytest.raises(ValueError, match="wavelength"):
        device.cmd_laser(LaserInput.LI_1, Enable.ENABLE, float("nan"), 1.0)
    with pytest.raises(ValueError, match="power"):
        device.cmd_laser(LaserInput.LI_1, Enable.ENABLE, 1550.0, -0.1)

    with pytest.raises(ValueError, match="laser_power"):
        device.set_scan(0.0, 1500.0, 1600.0)
    with pytest.raises(ValueError, match="min_wavelength"):
        device.set_scan(1.0, 1550.0, 1550.0)

    with pytest.raises(ValueError, match="alpha"):
        device.set_bnc(Enable.ENABLE, float("inf"), 0.0, Unit.Unit_mW)

    with pytest.raises(TypeError, match="num_points"):
        device.get_output_power_resampled(True)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="num_points"):
        device.get_output_power_resampled(2**31)

    assert dll.calls == []


@pytest.mark.parametrize("rc", [-1, -2, -1000])
def test_check_rc_defensively_rejects_any_negative_return_code(rc):
    device, dll = _driver()
    dll.generic_rc = rc
    with pytest.raises(CT400CommunicationError, match=f"return code: {rc}"):
        device.start_scan()


@pytest.mark.parametrize("rc_mode", [0, 4], ids=["rc-zero-success", "rc-count-copied"])
def test_get_data_points_accepts_zero_or_num_points_pending_q1d_and_owns_wavelength_copy(rc_mode):
    device, dll = _driver()
    dll.nb_points_resampled = 4
    dll.wl_return_code = rc_mode
    dll.det_return_codes = {1: rc_mode, 3: rc_mode}

    wavelengths, det_pows = device.get_data_points([Detector.DE_1, Detector.DE_3])

    assert wavelengths.flags.owndata
    np.testing.assert_array_equal(wavelengths, [1510.0, 1511.0, 1512.0, 1513.0])
    np.testing.assert_array_equal(det_pows[0], [-10.0, -11.0, -12.0, -13.0])
    np.testing.assert_array_equal(det_pows[1], [-30.0, -31.0, -32.0, -33.0])


@pytest.mark.parametrize("bad_wl_rc", [-1, 2, 5])
def test_get_data_points_rejects_wavelength_negative_short_read_and_overcount(bad_wl_rc):
    device, dll = _driver()
    dll.nb_points_resampled = 4
    dll.wl_return_code = bad_wl_rc

    with pytest.raises(CT400CommunicationError):
        device.get_data_points([Detector.DE_1])


@pytest.mark.parametrize("bad_det_rc", [-1, 2, 5])
def test_get_data_points_rejects_detector_negative_short_read_and_overcount(bad_det_rc):
    device, dll = _driver()
    dll.nb_points_resampled = 4
    dll.wl_return_code = 4
    dll.det_return_codes = {1: 4, 2: bad_det_rc}

    with pytest.raises(CT400CommunicationError):
        device.get_data_points([Detector.DE_1, Detector.DE_2])


def test_get_data_points_uses_fresh_nan_buffers_preventing_zero_or_cross_channel_leakage():
    device, dll = _driver()
    dll.nb_points_resampled = 4
    # Simulate a DLL returning rc=0 after only partially writing channel 2:
    # fresh NaN buffers ensure unwritten tail is NaN, NEVER channel 1's values or 0.0!
    dll.wl_return_code = 0
    dll.wl_write_count = 2
    dll.det_return_codes = {1: 0, 2: 0}
    dll.det_write_counts = {1: 4, 2: 2}

    wavelengths, det_pows = device.get_data_points([Detector.DE_1, Detector.DE_2])

    np.testing.assert_array_equal(wavelengths[:2], [1510.0, 1511.0])
    assert np.all(np.isnan(wavelengths[2:]))
    np.testing.assert_array_equal(det_pows[0], [-10.0, -11.0, -12.0, -13.0])
    np.testing.assert_array_equal(det_pows[1, :2], [-20.0, -21.0])
    assert np.all(np.isnan(det_pows[1, 2:]))


def test_sync_file_path_reserves_nul_terminator_byte_in_512_byte_buffer(tmp_path):
    device, dll = _driver()

    # Exactly 512 bytes encoded leaves no room for trailing NUL and must raise before DLL call.
    prefix_len = len(str(tmp_path.resolve()).encode("utf-8")) + 1
    exact_512_name = "a" * max(1, 512 - prefix_len)
    too_long = tmp_path / exact_512_name
    assert len(str(too_long.resolve()).encode("utf-8")) == 512
    with pytest.raises(ValueError, match="511-byte buffer limit"):
        device.save_scan_wavelength_sync_file(too_long)
    assert dll.calls == []

    # 511 bytes fits cleanly with the trailing NUL terminator.
    ok_path = tmp_path / ("b" * max(1, 511 - prefix_len))
    assert len(str(ok_path.resolve()).encode("utf-8")) == 511
    saved = device.save_scan_wavelength_sync_file(ok_path)
    assert saved == ok_path.resolve()
    assert dll.sync_received_bytes == str(ok_path.resolve()).encode("utf-8")


def test_close_logs_negative_rc_and_still_clears_handle(caplog):
    device, dll = _driver()
    dll.close_rc = -2
    with caplog.at_level("WARNING", logger="LabApp.CT400"):
        device.close()
    assert device.handle is None
    assert any("CT400_Close failed with return code -2" in record.message for record in caplog.records)


class _ZeroSampleCT400(AbstractCT400):
    def __init__(self) -> None:
        self.cmd_laser_calls: list[dict[str, object]] = []

    def is_connected(self) -> bool:
        return True

    def set_laser(self, *_args, **_kwargs) -> None:
        pass

    def cmd_laser(self, laser_input, enable, wavelength, power) -> None:
        self.cmd_laser_calls.append(
            {"laser_input": laser_input, "enable": enable, "wavelength": wavelength, "power": power}
        )

    def set_sampling_res(self, _resolution_pm: int) -> None:
        pass

    def set_detector_array(self, *_args, **_kwargs) -> None:
        pass

    def set_scan(self, *_args, **_kwargs) -> None:
        pass

    def start_scan(self) -> None:
        pass

    def stop_scan(self) -> None:
        pass

    def scan_wait_end(self) -> ScanWaitResult:
        return ScanWaitResult(raw_code=0, error_message="")

    def get_data_points(self, dets_used: list[Detector]) -> tuple[np.ndarray, np.ndarray]:
        return np.empty(0, dtype=float), np.empty((len(dets_used), 0), dtype=float)

    def get_all_powers(self):
        raise NotImplementedError

    def set_external_synchronization(self, _enable: Enable) -> None:
        pass

    def close(self) -> None:
        pass


def test_scan_worker_rejects_zero_sample_scan_and_disables_laser(qapp):
    ct = _ZeroSampleCT400()
    settings = ScanAcquisitionSettings(1510.0, 1520.0, 25, "5", "1", "mW", 1.0, LaserInput.LI_1, (Detector.DE_1,))
    worker = ScanWorker(
        ct,
        1510.0,
        1520.0,
        25,
        1.0,
        LaserInput.LI_1,
        acquisition_settings=settings,
        configured_speed_nm_s=5.0,
    )
    measurements = []
    errors = []
    worker.measurement_ready.connect(measurements.append)
    worker.error_signal.connect(errors.append)

    worker.do_scan()

    assert measurements == []
    assert len(errors) == 1
    assert "0 resampled data points" in errors[0].message
    assert worker.final_kind is CT400ScanResultKind.FATAL_ERROR
    assert worker.recovery_required is True
    assert ct.cmd_laser_calls[-1]["enable"] is Enable.DISABLE


@pytest.mark.parametrize("return_code", [0, 4])
def test_get_output_power_resampled_accepts_zero_and_exact_count_pending_q1d(return_code):
    """W2-08: Q1-D parity with get_data_points() accepts rc == 0 or rc == count."""
    device, dll = _driver()
    dll.power_values = [-1.5, -2.5, -3.5, -4.5]
    dll.power_return_code = return_code

    values = device.get_output_power_resampled(4)
    np.testing.assert_allclose(values, [-1.5, -2.5, -3.5, -4.5])


@pytest.mark.parametrize("bad_return_code", [-1, 2, 5])
def test_get_output_power_resampled_rejects_negative_short_read_and_overcount(bad_return_code):
    """W2-08: reject negative return codes, short reads (0 < rc < count), and overcounts."""
    device, dll = _driver()
    dll.power_values = [-1.5, -2.5, -3.5, -4.5]
    dll.power_return_code = bad_return_code

    with pytest.raises(CT400CommunicationError):
        device.get_output_power_resampled(4)
