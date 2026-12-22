"""Zero-Qt CT400 ctypes ABI, contract, handle-guard, short-read, external sync, and DummyCT400 tests."""

from __future__ import annotations

import ctypes
import inspect
import sys
from ctypes import POINTER, c_char, c_double, c_int32, c_uint32, c_uint64

import numpy as np
import pytest

from hardware.ct400 import CT400, CT400CommunicationError, CT400InitializationError
from hardware.ct400_abi import CT400_FUNCTION_SIGNATURES
from hardware.ct400_types import (
    CT400LaserConfig,
    CT400ScanResultKind,
    Detector,
    Enable,
    LaserInput,
    LaserSource,
    Unit,
)
from hardware.dummy_ct400 import DummyCT400
from hardware.interfaces import AbstractCT400
from logic.scan_export import CSV_COLUMNS, CSV_COLUMNS_WITH_OUTPUT_POWER, build_scan_export_v2
from logic.scan_import import ScanImportError, load_scan
from tests.pure_helpers import make_scan_measurement, write_scan_csv

_FUNC_FACTORY = ctypes.WINFUNCTYPE if sys.platform == "win32" else ctypes.CFUNCTYPE
_EQ = np.testing.assert_array_equal


class _NativeCT400DLL:
    """In-process native-signature ctypes DLL harness for CT400 marshalling & ABI tests."""

    def __init__(self, *, has_sync: bool = True) -> None:
        self.calls: list[tuple[str, tuple[object, ...]]] = []
        self.check_connected_rc = 1
        self.nb_inputs_rc = 4
        self.nb_detectors_rc = 4
        self.ct400_type_rc = 0
        self.generic_rc = 0
        self.close_rc = 0
        self.sync_enable_rc = 0
        self.nb_points_resampled = 4
        self.wl_return_code: int | None = None
        self.wl_values: list[float] = [1510.0, 1511.0, 1512.0, 1513.0]
        self.wl_write_count: int | None = None
        self.det_return_codes: dict[int, int] = {}
        self.det_values: dict[int, list[float]] = {i: [-(10.0 * i) - j for j in range(4)] for i in (1, 2, 3, 4)}
        self.det_write_counts: dict[int, int] = {}
        self.power_return_code: int | None = None
        self.power_values: list[float] = [0.1, 0.2, 0.3, 0.4]
        self.sync_rc = 0
        self.sync_received_bytes: bytes | None = None
        self.sync_output_override: bytes | None = None
        self._callbacks: list[object] = []
        self._build_entrypoints(has_sync=has_sync)

    def _reg(self, name: str, restype, argtypes, impl) -> None:
        cb = _FUNC_FACTORY(restype, *argtypes)(impl)
        self._callbacks.append(cb)
        setattr(self, name, cb)

    def _build_entrypoints(self, *, has_sync: bool) -> None:
        self._reg("CT400_Init", c_uint64, [POINTER(c_int32)], lambda _err: 0x1234)
        for name, attr in (
            ("CT400_CheckConnected", "check_connected_rc"),
            ("CT400_GetNbInputs", "nb_inputs_rc"),
            ("CT400_GetNbDetectors", "nb_detectors_rc"),
            ("CT400_GetCT400Type", "ct400_type_rc"),
            ("CT400_GetNbDataPointsResampled", "nb_points_resampled"),
            ("CT400_Close", "close_rc"),
        ):
            self._reg(
                name, c_int32, [c_uint64], lambda h, n=name, a=attr: self.calls.append((n, (h,))) or getattr(self, a)
            )

        for name, argtypes in (
            ("CT400_SetLaser", [c_uint64, c_int32, c_int32, c_int32, c_int32, c_double, c_double, c_int32]),
            ("CT400_CmdLaser", [c_uint64, c_int32, c_int32, c_double, c_double]),
            ("CT400_SetSamplingResolution", [c_uint64, c_uint32]),
            ("CT400_SetDetectorArray", [c_uint64, c_int32, c_int32, c_int32, c_int32]),
            ("CT400_SetBNC", [c_uint64, c_int32, c_double, c_double, c_int32]),
            ("CT400_SetScan", [c_uint64, c_double, c_double, c_double]),
            ("CT400_ScanStart", [c_uint64]),
            ("CT400_ScanStop", [c_uint64]),
            ("CT400_GetNbDataPoints", [c_uint64, POINTER(c_int32), POINTER(c_int32)]),
        ):
            self._reg(name, c_int32, argtypes, lambda *args, n=name: self.calls.append((n, args)) or self.generic_rc)

        if has_sync:
            self._reg(
                "CT400_SetExternalSynchronization",
                c_int32,
                [c_uint64, c_int32],
                lambda *args: self.calls.append(("CT400_SetExternalSynchronization", args)) or self.sync_enable_rc,
            )

        def _read_powers(h, pout, p1, p2, p3, p4, vext):
            self.calls.append(("CT400_ReadPowerDetectors", (h,)))
            for ptr, val in zip((pout, p1, p2, p3, p4, vext), (-1.0, -10.0, -20.0, -30.0, -40.0, 0.0), strict=True):
                ptr[0] = val
            return self.generic_rc

        self._reg("CT400_ReadPowerDetectors", c_int32, [c_uint64, *(POINTER(c_double) for _ in range(6))], _read_powers)

        def _scan_wait_end(h, err_buf):
            self.calls.append(("CT400_ScanWaitEnd", (h,)))
            if self.generic_rc != 0:
                for idx, byte in enumerate(b"native error\x00"):
                    err_buf[idx] = bytes([byte])
            return self.generic_rc

        self._reg("CT400_ScanWaitEnd", c_int32, [c_uint64, c_char * CT400._ERROR_BUFFER_SIZE], _scan_wait_end)

        def _get_wl(h, buf, count):
            self.calls.append(("CT400_ScanGetWavelengthResampledArray", (h, count)))
            n_write = count if self.wl_write_count is None else self.wl_write_count
            for idx in range(min(n_write, len(self.wl_values), count)):
                buf[idx] = self.wl_values[idx]
            return count if self.wl_return_code is None else self.wl_return_code

        self._reg("CT400_ScanGetWavelengthResampledArray", c_int32, [c_uint64, POINTER(c_double), c_int32], _get_wl)

        def _get_det(h, det_id, buf, count):
            self.calls.append(("CT400_ScanGetDetectorResampledArray", (h, det_id, count)))
            vals = self.det_values.get(det_id, [])
            for idx in range(min(self.det_write_counts.get(det_id, count), len(vals), count)):
                buf[idx] = vals[idx]
            return self.det_return_codes.get(det_id, count)

        self._reg(
            "CT400_ScanGetDetectorResampledArray", c_int32, [c_uint64, c_int32, POINTER(c_double), c_int32], _get_det
        )

        def _get_power(h, buf, count):
            self.calls.append(("CT400_ScanGetPowerResampledArray", (h, count)))
            for idx in range(min(len(self.power_values), count)):
                buf[idx] = self.power_values[idx]
            return count if self.power_return_code is None else self.power_return_code

        self._reg("CT400_ScanGetPowerResampledArray", c_int32, [c_uint64, POINTER(c_double), c_int32], _get_power)

        def _save_sync(h, buf_ptr):
            raw = ctypes.string_at(buf_ptr)
            self.sync_received_bytes = raw
            self.calls.append(("CT400_ScanSaveWavelengthSyncFile", (h, raw)))
            if self.sync_output_override is not None:
                for idx, byte in enumerate(self.sync_output_override + b"\x00"):
                    buf_ptr[idx] = bytes([byte])
            return self.sync_rc

        self._reg("CT400_ScanSaveWavelengthSyncFile", c_int32, [c_uint64, POINTER(c_char)], _save_sync)


def _driver(handle: int | None = 0x1234, *, has_sync: bool = True) -> tuple[CT400, _NativeCT400DLL]:
    dll = _NativeCT400DLL(has_sync=has_sync)
    device = CT400.__new__(CT400)
    device.dll = dll
    device.handle = handle
    if has_sync:
        device._configure_function_signatures()
    return device, dll


# =============================================================================
# 1. Abstract Contract, Handle Guards, Close Safety & Bounds Checks
# =============================================================================


@pytest.mark.parametrize(
    "method_name", ["set_laser", "cmd_laser", "set_detector_array", "set_external_synchronization"]
)
def test_concrete_laser_methods_match_abstract_signatures(method_name):
    expected = inspect.signature(getattr(AbstractCT400, method_name))
    expected_params = tuple(expected.parameters.values())[1:]
    for concrete in (CT400, DummyCT400):
        actual = inspect.signature(getattr(concrete, method_name))
        assert tuple(actual.parameters.values())[1:] == expected_params
        assert actual.return_annotation == expected.return_annotation


def test_all_17_ct400_methods_reject_uninitialized_or_closed_handle_without_dll_calls(tmp_path):
    device, dll = _driver(handle=0x1234)
    device.close()
    assert device.handle is None and device.is_connected() is False
    dll.calls.clear()

    invocations = (
        device.get_number_inputs,
        device.get_number_detectors,
        device.get_CT400_type,
        lambda: device.set_laser(LaserInput.LI_1, Enable.ENABLE, 1, LaserSource.LS_TunicsPlus, 1500.0, 1600.0, 10),
        lambda: device.cmd_laser(LaserInput.LI_1, Enable.ENABLE, 1550.0, 1.0),
        lambda: device.set_sampling_res(10),
        lambda: device.set_detector_array(Enable.ENABLE, Enable.DISABLE, Enable.DISABLE, Enable.DISABLE),
        lambda: device.set_bnc(Enable.DISABLE, 1.0, 0.0, Unit.Unit_mW),
        lambda: device.set_scan(1.0, 1500.0, 1600.0),
        device.start_scan,
        device.stop_scan,
        device.scan_wait_end,
        lambda: device.get_data_points([Detector.DE_1]),
        lambda: device.get_output_power_resampled(4),
        device.get_all_powers,
        lambda: device.save_scan_wavelength_sync_file(tmp_path / "sync.txt"),
        lambda: device.set_external_synchronization(Enable.ENABLE),
    )
    for call in invocations:
        with pytest.raises(CT400CommunicationError, match="without an initialized CT400 handle"):
            call()
    assert dll.calls == []


def test_ct400_close_context_exit_and_failure_logging_never_command_laser(caplog):
    for action in (lambda d: (d.close(), d.close()), lambda d: d.__exit__(None, None, None)):
        device, dll = _driver()
        action(device)
        assert dll.calls == [("CT400_Close", (0x1234,))] and device.handle is None

    device, dll = _driver()
    dll.close_rc = -2
    with caplog.at_level("WARNING", logger="LabApp.CT400"):
        device.close()
    assert device.handle is None and dll.calls == [("CT400_Close", (0x1234,))]
    assert any("CT400_Close failed with return code -2" in record.message for record in caplog.records)


@pytest.mark.parametrize(
    ("handle", "rc", "expected"),
    [(None, 1, False), (0x1234, -1, False), (0x1234, -2, False), (0x1234, 0, False), (0x1234, 1, True)],
)
def test_is_connected_handles_none_and_negative_error_codes(handle, rc, expected):
    device, dll = _driver(handle=handle)
    dll.check_connected_rc = rc
    assert device.is_connected() is expected


def test_ctypes_marshalling_bounds_checks_reject_invalid_arguments_before_dll_calls():
    device, dll = _driver()
    bad_calls = (
        (ValueError, "resolution_pm", lambda: device.set_sampling_res(0)),
        (ValueError, "resolution_pm", lambda: device.set_sampling_res(-1)),
        (ValueError, "resolution_pm", lambda: device.set_sampling_res(2**32)),
        (TypeError, "resolution_pm", lambda: device.set_sampling_res(True)),  # type: ignore[arg-type]
        (
            ValueError,
            "gpib_address",
            lambda: device.set_laser(LaserInput.LI_1, Enable.ENABLE, -1, LaserSource.LS_TunicsPlus, 1500.0, 1600.0, 10),
        ),
        (
            ValueError,
            "gpib_address",
            lambda: device.set_laser(
                LaserInput.LI_1, Enable.ENABLE, 2**31, LaserSource.LS_TunicsPlus, 1500.0, 1600.0, 10
            ),
        ),
        (
            ValueError,
            "speed",
            lambda: device.set_laser(LaserInput.LI_1, Enable.ENABLE, 1, LaserSource.LS_TunicsPlus, 1500.0, 1600.0, 0),
        ),
        (
            ValueError,
            "min_wavelength",
            lambda: device.set_laser(LaserInput.LI_1, Enable.ENABLE, 1, LaserSource.LS_TunicsPlus, 1600.0, 1500.0, 10),
        ),
        (
            ValueError,
            "min_wavelength",
            lambda: device.set_laser(
                LaserInput.LI_1, Enable.ENABLE, 1, LaserSource.LS_TunicsPlus, float("nan"), 1600.0, 10
            ),
        ),
        (ValueError, "wavelength", lambda: device.cmd_laser(LaserInput.LI_1, Enable.ENABLE, float("nan"), 1.0)),
        (ValueError, "power", lambda: device.cmd_laser(LaserInput.LI_1, Enable.ENABLE, 1550.0, -0.1)),
        (ValueError, "laser_power", lambda: device.set_scan(0.0, 1500.0, 1600.0)),
        (ValueError, "min_wavelength", lambda: device.set_scan(1.0, 1550.0, 1550.0)),
        (ValueError, "alpha", lambda: device.set_bnc(Enable.ENABLE, float("inf"), 0.0, Unit.Unit_mW)),
        (TypeError, "num_points", lambda: device.get_output_power_resampled(True)),  # type: ignore[arg-type]
        (ValueError, "non-negative", lambda: device.get_output_power_resampled(-1)),
        (ValueError, "num_points", lambda: device.get_output_power_resampled(2**31)),
    )
    for exc_type, match, call in bad_calls:
        with pytest.raises(exc_type, match=match):
            call()
    assert device.get_output_power_resampled(0).shape == (0,)
    assert dll.calls == []


@pytest.mark.parametrize("rc", [-1, -2, -1000])
def test_check_rc_defensively_rejects_any_negative_return_code(rc):
    device, dll = _driver()
    dll.generic_rc = rc
    with pytest.raises(CT400CommunicationError, match=f"return code: {rc}"):
        device.start_scan()


# =============================================================================
# 2. Resampled Arrays (Q1-D), NaN Buffer Isolation, Sync Path & External Sync
# =============================================================================


@pytest.mark.parametrize("rc_mode", [0, 4], ids=["rc-zero-success", "rc-count-copied"])
def test_get_data_points_and_power_accept_zero_or_exact_count_and_own_copies(rc_mode):
    device, dll = _driver()
    dll.nb_points_resampled = 4
    dll.wl_return_code = rc_mode
    dll.det_return_codes = {1: rc_mode, 3: rc_mode}
    dll.power_values = [-1.5, -2.5, -3.5, -4.5]
    dll.power_return_code = rc_mode

    wavelengths, det_pows = device.get_data_points([Detector.DE_1, Detector.DE_3])
    assert wavelengths.flags.owndata
    _EQ(wavelengths, [1510.0, 1511.0, 1512.0, 1513.0])
    _EQ(det_pows[0], [-10.0, -11.0, -12.0, -13.0])
    _EQ(det_pows[1], [-30.0, -31.0, -32.0, -33.0])

    power_fn = dll.CT400_ScanGetPowerResampledArray
    assert power_fn.argtypes == [c_uint64, POINTER(c_double), c_int32] and power_fn.restype is c_int32
    first = device.get_output_power_resampled(4)
    np.testing.assert_allclose(first, [-1.5, -2.5, -3.5, -4.5])
    first[0] = 123.0
    np.testing.assert_allclose(device.get_output_power_resampled(4), [-1.5, -2.5, -3.5, -4.5])


@pytest.mark.parametrize("target", ["wavelength", "detector", "power"])
@pytest.mark.parametrize("bad_rc", [-1, 2, 5])
def test_resampled_arrays_reject_negative_short_read_and_overcount(target, bad_rc):
    device, dll = _driver()
    dll.nb_points_resampled = 4
    if target == "wavelength":
        dll.wl_return_code = bad_rc
        with pytest.raises(CT400CommunicationError):
            device.get_data_points([Detector.DE_1])
    elif target == "detector":
        dll.wl_return_code = 4
        dll.det_return_codes = {1: 4, 2: bad_rc}
        with pytest.raises(CT400CommunicationError):
            device.get_data_points([Detector.DE_1, Detector.DE_2])
    else:
        dll.power_return_code = bad_rc
        with pytest.raises(CT400CommunicationError):
            device.get_output_power_resampled(4)


def test_get_data_points_uses_fresh_nan_buffers_preventing_zero_or_cross_channel_leakage():
    device, dll = _driver()
    dll.nb_points_resampled = 4
    dll.wl_return_code = 0
    dll.wl_write_count = 2
    dll.det_return_codes = {1: 0, 2: 0}
    dll.det_write_counts = {1: 4, 2: 2}

    wavelengths, det_pows = device.get_data_points([Detector.DE_1, Detector.DE_2])
    _EQ(wavelengths[:2], [1510.0, 1511.0])
    assert np.all(np.isnan(wavelengths[2:]))
    _EQ(det_pows[0], [-10.0, -11.0, -12.0, -13.0])
    _EQ(det_pows[1, :2], [-20.0, -21.0])
    assert np.all(np.isnan(det_pows[1, 2:]))


def test_sync_file_path_reserves_nul_terminator_byte_in_512_byte_buffer(tmp_path):
    device, dll = _driver()
    prefix_len = len(str(tmp_path.resolve()).encode("utf-8")) + 1
    too_long = tmp_path / ("a" * max(1, 512 - prefix_len))
    assert len(str(too_long.resolve()).encode("utf-8")) == 512
    with pytest.raises(ValueError, match="511-byte buffer limit"):
        device.save_scan_wavelength_sync_file(too_long)
    assert dll.calls == []

    ok_path = tmp_path / ("b" * max(1, 511 - prefix_len))
    assert len(str(ok_path.resolve()).encode("utf-8")) == 511
    assert device.save_scan_wavelength_sync_file(ok_path) == ok_path.resolve()
    assert dll.sync_received_bytes == str(ok_path.resolve()).encode("utf-8")


def test_external_sync_signature_export_validation_and_nonzero_checks():
    assert len(CT400_FUNCTION_SIGNATURES) == 23
    assert CT400_FUNCTION_SIGNATURES[-1][0] == "CT400_SetExternalSynchronization"

    missing_dev, missing_dll = _driver(has_sync=False)
    with pytest.raises(CT400InitializationError, match="required entry point CT400_SetExternalSynchronization"):
        missing_dev._configure_function_signatures()
    assert missing_dll.CT400_SetScan.argtypes is not None and missing_dll.calls == []

    device, dll = _driver()
    sync_fn = dll.CT400_SetExternalSynchronization
    assert sync_fn.restype is c_int32 and sync_fn.argtypes == [c_uint64, c_int32]
    device.set_external_synchronization(Enable.ENABLE)
    device.set_external_synchronization(Enable.DISABLE)
    assert dll.calls == [
        ("CT400_SetExternalSynchronization", (0x1234, 1)),
        ("CT400_SetExternalSynchronization", (0x1234, 0)),
    ]

    dll.calls.clear()
    for bad_arg in (0, 1, False, True, "ENABLE", None):
        with pytest.raises(TypeError, match="Enable"):
            device.set_external_synchronization(bad_arg)  # type: ignore[arg-type]
    assert dll.calls == []

    for vendor_result in (-1, 1, 99):
        dll.sync_enable_rc = vendor_result
        with pytest.raises(CT400CommunicationError, match=f"raw return code: {vendor_result}"):
            device.set_external_synchronization(Enable.ENABLE)


# =============================================================================
# 3. DummyCT400 Contract & Wavelength-Resolved Output-Power Export/Import
# =============================================================================


def test_dummy_ct400_contract_scan_determinism_sync_and_close():
    device = DummyCT400(scan_duration=0)
    cfg = CT400LaserConfig(
        laser_input=LaserInput.LI_1,
        enable=Enable.ENABLE,
        gpib_address=1,
        laser_type=LaserSource.LS_TunicsT100s_HP,
        min_wavelength=1500.0,
        max_wavelength=1600.0,
        speed=1,
    )
    device.set_laser(config=cfg)
    device.set_laser(cfg)
    device.set_laser(LaserInput.LI_1, Enable.ENABLE, 1, LaserSource.LS_TunicsT100s_HP, 1500.0, 1600.0, 1)
    assert device.is_connected() and len(device.set_laser_calls) == 3
    device.cmd_laser(LaserInput.LI_1, Enable.ENABLE, 1550.0, 1.0)
    assert device.laser_enabled
    device.cmd_laser(laser_input=LaserInput.LI_1, enable=Enable.DISABLE, wavelength=1550.0, power=1.0)
    assert device.is_connected() and not device.laser_enabled
    assert device.cmd_laser_calls == [
        ((), {"laser_input": LaserInput.LI_1, "enable": Enable.ENABLE, "wavelength": 1550.0, "power": 1.0}),
        ((), {"laser_input": LaserInput.LI_1, "enable": Enable.DISABLE, "wavelength": 1550.0, "power": 1.0}),
    ]
    device.set_detector_array(Enable.ENABLE, Enable.DISABLE, Enable.ENABLE, Enable.DISABLE)

    device.set_scan(1.0, 1500.0, 1501.0)
    device.set_sampling_res(100)
    wl, pw = device.get_data_points([Detector.DE_1, Detector.DE_2])
    rep_wl, rep_pw = device.get_data_points([Detector.DE_1, Detector.DE_2])
    rev_wl, rev_pw = device.get_data_points([Detector.DE_2, Detector.DE_1])
    np.testing.assert_allclose(wl, np.linspace(1500.0, 1501.0, 11))
    _EQ(wl, rep_wl)
    _EQ(wl, rev_wl)
    _EQ(pw, rep_pw)
    assert pw.shape == (2, 11) and not np.array_equal(pw[0], pw[1])
    _EQ(rev_pw, pw[::-1])
    assert device.get_all_powers() == device.get_all_powers()

    device.set_scan(1.0, 1550.0, 1550.004)
    device.set_sampling_res(1)
    dec_wl, dec_pw = device.get_data_points([Detector.DE_1])
    np.testing.assert_allclose(dec_wl, [1550.0, 1550.001, 1550.002, 1550.003, 1550.004])
    assert dec_pw.shape == (1, 5)

    for code, msg, kind in (
        (0, "", CT400ScanResultKind.SUCCESS),
        (2, "simulated scan failure", CT400ScanResultKind.FATAL_ERROR),
    ):
        sim = DummyCT400(scan_duration=0, scan_error=msg or None, scan_result_code=code)
        sim.start_scan()
        res = sim.scan_wait_end()
        assert (res.raw_code, res.error_message, res.kind) == (code, msg, kind)

    with pytest.raises(ValueError, match="non-negative"):
        DummyCT400(scan_duration=-1)

    sync_dev = DummyCT400()
    sync_dev.set_external_synchronization(Enable.ENABLE)
    sync_dev.set_external_synchronization(Enable.DISABLE)
    assert sync_dev.external_synchronization_calls == [Enable.ENABLE, Enable.DISABLE]
    assert not sync_dev.external_synchronization_enabled and not sync_dev.is_scanning and sync_dev.cmd_laser_calls == []
    with pytest.raises(TypeError, match="Enable"):
        sync_dev.set_external_synchronization(1)  # type: ignore[arg-type]

    sync_dev.cmd_laser(LaserInput.LI_1, Enable.ENABLE, 1550.0, 1.0)
    sync_dev.start_scan()
    sync_dev.close()
    assert not sync_dev.is_connected() and not sync_dev.is_scanning and sync_dev.laser_enabled
    sync_dev.cmd_laser(LaserInput.LI_1, Enable.DISABLE, 1550.0, 1.0)
    assert not sync_dev.laser_enabled


def _power_measurement(power_trace):
    return make_scan_measurement(
        [1500.0, 1501.0, 1502.0],
        [[-30.0, -31.0, -32.0], [-10.0, -11.0, -12.0]],
        (Detector.DE_3, Detector.DE_1),
        final_pout=-0.1,
        laser_output_power_dbm=power_trace,
        backend="test.backend",
        start_wavelength_nm=1500.0,
        end_wavelength_nm=1502.0,
        resolution_pm=10,
        speed_nm_s="5",
        entered_laser_power="1",
        entered_laser_power_unit="mW",
        laser_input=LaserInput.LI_1,
    )


def _write_and_load(tmp_path, fmt, stem, payload):
    path = tmp_path / f"{stem}.{fmt}"
    if fmt == "csv":
        write_scan_csv(path, payload)
    else:
        from scipy.io import savemat

        savemat(path, payload.mat_data)
    return load_scan(path)


@pytest.mark.parametrize("fmt", ["csv", "mat"])
def test_power_trace_round_trip_legacy_and_malformed_rejection(tmp_path, fmt):
    raw = np.array([0.12, -0.34, 0.56])
    m = _power_measurement(raw)
    raw[0] = 900.0
    _EQ(m.laser_output_power_dbm, [0.12, -0.34, 0.56])
    with pytest.raises(ValueError):
        m.laser_output_power_dbm[0] = 5.0
    with pytest.raises(ValueError, match="laser_output_power_dbm must have shape"):
        _power_measurement([1.0, 2.0])

    p = build_scan_export_v2(m)
    assert p.csv_data.shape == (3, 6) and p.csv_header.endswith("# " + ", ".join(CSV_COLUMNS_WITH_OUTPUT_POWER))
    _EQ(p.csv_data[:, 5], [0.12, -0.34, 0.56])
    _EQ(p.mat_data["laser_output_power_dBm"], [0.12, -0.34, 0.56])
    assert p.mat_data["pout_dBm"] == -0.1
    imp = _write_and_load(tmp_path, fmt, "power", p)
    _EQ(imp.laser_output_power_dbm, [0.12, -0.34, 0.56])
    _EQ(imp.detector_data, m.detector_data)
    assert imp.final_pout == -0.1 and not imp.laser_output_power_dbm.flags.writeable

    legacy_payload = build_scan_export_v2(_power_measurement(None))
    assert legacy_payload.csv_data.shape == (3, 5) and legacy_payload.csv_header.endswith("# " + ", ".join(CSV_COLUMNS))
    assert "laser_output_power_dBm" not in legacy_payload.mat_data
    assert _write_and_load(tmp_path, fmt, "legacy", legacy_payload).laser_output_power_dbm is None

    bad_path = tmp_path / f"bad.{fmt}"
    if fmt == "csv":
        bad_path.write_text(p.csv_header + "\n1500,1,2,3,4\n", encoding="utf-8")
        match = "unexpected number of columns"
    else:
        from scipy.io import savemat

        p.mat_data["laser_output_power_dBm"] = np.array([1.0, 2.0])
        savemat(bad_path, p.mat_data)
        match = "Output power must contain exactly one sample"
    with pytest.raises(ScanImportError, match=match):
        load_scan(bad_path)
