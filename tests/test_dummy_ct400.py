"""Widget-free DummyCT400 and wavelength-resolved output-power export/import tests."""

from __future__ import annotations

import numpy as np
import pytest
from scipy.io import savemat

from hardware.ct400_types import CT400ScanResultKind, Detector, Enable, LaserInput
from hardware.dummy_ct400 import DummyCT400
from logic.scan_export import CSV_COLUMNS, CSV_COLUMNS_WITH_OUTPUT_POWER, build_scan_export_v2
from logic.scan_import import ScanImportError, load_scan
from tests.pure_helpers import make_scan_measurement, write_scan_csv

_EQ = np.testing.assert_array_equal


def test_dummy_scan_data_honors_range_and_resolution_deterministically():
    d = DummyCT400(scan_duration=0)
    d.set_scan(1.0, 1500.0, 1501.0)
    d.set_sampling_res(100)
    wl, pw = d.get_data_points([Detector.DE_1, Detector.DE_2])
    rep_wl, rep_pw = d.get_data_points([Detector.DE_1, Detector.DE_2])
    rev_wl, rev_pw = d.get_data_points([Detector.DE_2, Detector.DE_1])
    np.testing.assert_allclose(wl, np.linspace(1500.0, 1501.0, 11))
    _EQ(wl, rep_wl)
    _EQ(wl, rev_wl)
    _EQ(pw, rep_pw)
    assert pw.shape == (2, 11) and not np.array_equal(pw[0], pw[1])
    _EQ(rev_pw, pw[::-1])
    assert d.get_all_powers() == d.get_all_powers()


def test_dummy_scan_includes_endpoint_for_decimal_wavelength_range():
    device = DummyCT400(scan_duration=0)
    device.set_scan(1.0, 1550.0, 1550.004)
    device.set_sampling_res(1)
    wl, pw = device.get_data_points([Detector.DE_1])
    np.testing.assert_allclose(wl, [1550.0, 1550.001, 1550.002, 1550.003, 1550.004])
    assert pw.shape == (1, 5)


def test_dummy_scan_waits_once_for_completion_or_returns_documented_scan_error():
    for code, msg, kind in (
        (0, "", CT400ScanResultKind.SUCCESS),
        (2, "simulated scan failure", CT400ScanResultKind.FATAL_ERROR),
    ):
        dev = DummyCT400(scan_duration=0, scan_error=msg or None, scan_result_code=code)
        dev.start_scan()
        res = dev.scan_wait_end()
        assert (res.raw_code, res.error_message, res.kind) == (code, msg, kind)


def test_dummy_rejects_invalid_scan_duration():
    with pytest.raises(ValueError, match="non-negative"):
        DummyCT400(scan_duration=-1)


def test_dummy_close_stops_active_scan_and_disables_laser():
    device = DummyCT400()
    device.cmd_laser(LaserInput.LI_1, Enable.ENABLE, 1550.0, 1.0)
    device.start_scan()
    device.close()
    assert not device.is_connected() and not device._is_scanning and not device._laser_enabled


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
    write_scan_csv(path, payload) if fmt == "csv" else savemat(path, payload.mat_data)
    return load_scan(path)


@pytest.mark.parametrize("fmt", ["csv", "mat"])
def test_power_trace_round_trip_is_wavelength_aligned_and_distinct_from_final_pout(tmp_path, fmt):
    m = _power_measurement(np.array([0.12, -0.34, 0.56]))
    p = build_scan_export_v2(m)
    assert p.csv_data.shape == (3, 6)
    assert p.csv_header.endswith("# " + ", ".join(CSV_COLUMNS_WITH_OUTPUT_POWER))
    _EQ(p.csv_data[:, 5], [0.12, -0.34, 0.56])
    _EQ(p.mat_data["laser_output_power_dBm"], [0.12, -0.34, 0.56])
    assert p.mat_data["pout_dBm"] == -0.1
    imp = _write_and_load(tmp_path, fmt, "power", p)
    _EQ(imp.laser_output_power_dbm, [0.12, -0.34, 0.56])
    _EQ(imp.detector_data, m.detector_data)
    assert imp.final_pout == -0.1 and not imp.laser_output_power_dbm.flags.writeable


@pytest.mark.parametrize("fmt", ["csv", "mat"])
def test_legacy_five_column_export_still_loads_without_power_trace(tmp_path, fmt):
    payload = build_scan_export_v2(_power_measurement(None))
    assert payload.csv_data.shape == (3, 5) and payload.csv_header.endswith("# " + ", ".join(CSV_COLUMNS))
    assert "laser_output_power_dBm" not in payload.mat_data
    assert _write_and_load(tmp_path, fmt, "legacy", payload).laser_output_power_dbm is None


def test_power_trace_measurement_is_defensively_copied_and_shape_checked():
    raw = np.array([1.0, 2.0, 3.0])
    m = _power_measurement(raw)
    raw[0] = 900
    _EQ(m.laser_output_power_dbm, [1, 2, 3])
    with pytest.raises(ValueError):
        m.laser_output_power_dbm[0] = 5
    with pytest.raises(ValueError, match="laser_output_power_dbm must have shape"):
        _power_measurement([1, 2])


@pytest.mark.parametrize("fmt", ["csv", "mat"])
def test_malformed_extended_export_is_rejected(tmp_path, fmt):
    payload, path = build_scan_export_v2(_power_measurement([1.0, 2.0, 3.0])), tmp_path / f"bad.{fmt}"
    if fmt == "csv":
        path.write_text(payload.csv_header + "\n1500,1,2,3,4\n", encoding="utf-8")
        match = "unexpected number of columns"
    else:
        payload.mat_data["laser_output_power_dBm"] = np.array([1.0, 2.0])
        savemat(path, payload.mat_data)
        match = "Output power must contain exactly one sample"
    with pytest.raises(ScanImportError, match=match):
        load_scan(path)
