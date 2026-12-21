"""Pure zero-Qt tests for plot_geometry, matlab_fig_payload, app_paths, and hardware._validation."""

from __future__ import annotations

import json
import math
import sys
import tempfile
import tracemalloc
from pathlib import Path

import numpy as np
import pytest

from hardware._validation import (
    C_INT32_MAX,
    C_INT32_MIN,
    C_UINT32_MAX,
    require_c_int32,
    require_c_uint32,
    require_enum_choice,
    require_finite_positive,
    require_finite_real,
    require_non_negative_int,
    require_positive_int,
)
from hardware.ct400_types import Detector, Enable
from hardware.pm5020_types import PowerChannel
from logic.app_paths import (
    DEFAULT_CONFIG_FILE,
    DEFAULT_LOG_FILE,
    application_data_dir,
    bundle_root,
    executable_dir,
    frozen_output_dir,
    is_frozen_app,
    resolve_config_path,
    resolve_log_path,
    resolve_notice_candidates,
)
from logic.matlab_fig_payload import (
    DETECTOR_COLOR_BY_ID,
    PreparedMatlabFigPayload,
    build_matlab_fig_payload,
    build_prepared_matlab_fig_payload,
    derive_scan_export_targets,
)
from logic.plot_geometry import (
    NormalizedSurfaceGeometry,
    WavelengthLookup,
    build_wavelength_lookup,
    interpolate_nonfinite_x,
    mask_nonfinite_x_for_plot,
    nearest_wavelength_index,
    normalize_surface_geometry,
)
from tests.pure_helpers import make_scan_measurement

# =============================================================================
# 1. logic.plot_geometry (Wavelength lookup, non-finite X, 3D surface geometry)
# =============================================================================


@pytest.mark.parametrize(
    ("wavelengths", "target", "expected"),
    [
        ([1500.0, 1510.0, 1520.0], 1504.9, 0),
        ([1500.0, 1510.0, 1520.0], 1505.1, 1),
        ([1500.0, 1510.0, 1520.0], 1505.0, 0),  # Exact tie selects earliest original index.
        ([1500.0, 1510.0, 1510.0, 1520.0], 1510.0, 1),
        ([1520.0, 1510.0, 1500.0], 1512.0, 1),
        ([1520.0, 1510.0, 1510.0, 1500.0], 1510.0, 1),
        ([1510.0, 1500.0, 1520.0], 1518.0, 2),
        ([math.nan, 1500.0, math.inf, 1510.0], 1509.0, 3),
        ([1550.0], 1500.0, 0),
    ],
)
def test_wavelength_lookup_handles_ascending_descending_unsorted_and_nonfinite(
    wavelengths: list[float], target: float, expected: int
) -> None:
    lookup = build_wavelength_lookup(np.asarray(wavelengths, dtype=float))
    assert isinstance(lookup, WavelengthLookup)
    assert nearest_wavelength_index(lookup, target) == expected


def test_wavelength_lookup_empty_all_nan_and_descending_negation_cache() -> None:
    assert nearest_wavelength_index(build_wavelength_lookup(None), 1550.0) is None
    assert nearest_wavelength_index(build_wavelength_lookup(np.array([])), 1550.0) is None
    all_nan = build_wavelength_lookup(np.array([np.nan, np.inf, -np.inf]))
    assert all_nan.minimum is None and all_nan.maximum is None
    assert nearest_wavelength_index(all_nan, 1550.0) is None

    descending = np.linspace(1640.0, 1440.0, 2001)
    lookup = build_wavelength_lookup(descending)
    assert lookup.direction == -1
    assert lookup.minimum == pytest.approx(1440.0) and lookup.maximum == pytest.approx(1640.0)
    assert lookup.negated_wavelengths is not None and not lookup.negated_wavelengths.flags.writeable
    assert nearest_wavelength_index(lookup, 1700.0) == 0
    assert nearest_wavelength_index(lookup, 1400.0) == 2000
    assert nearest_wavelength_index(lookup, 1540.0) == 1000


@pytest.mark.parametrize(
    ("wavelengths", "target", "expected"),
    [
        ([1.0, 2.0, 3.0], 2.0, 1),
        ([1.0, 2.0, 3.0], 2.6, 2),
        ([1.0, 2.0, 3.0], -2.0, 0),
        ([1.0, 2.0, 3.0], 9.0, 2),
        ([3.0, 2.0, 1.0], 2.6, 0),
        ([2.0], 5.0, 0),
        ([float("nan"), 2.0, float("inf")], 1.0, 1),
        ([3.0, 1.0, 2.0], 2.2, 2),
    ],
)
def test_nearest_wavelength_lookup_returns_original_row(wavelengths: list[float], target: float, expected: int) -> None:
    lookup = build_wavelength_lookup(np.asarray(wavelengths))
    assert nearest_wavelength_index(lookup, target) == expected
    assert nearest_wavelength_index(build_wavelength_lookup(np.array([])), target) is None


def test_wavelength_lookup_caches_negated_descending_array_and_avoids_hover_allocations() -> None:
    descending = np.linspace(1640.0, 1440.0, 5_000)
    descending.setflags(write=False)
    desc_lookup = build_wavelength_lookup(descending)
    assert desc_lookup.direction == -1 and desc_lookup.negated_wavelengths is not None
    assert not desc_lookup.negated_wavelengths.flags.writeable
    assert desc_lookup.minimum == pytest.approx(1440.0) and desc_lookup.maximum == pytest.approx(1640.0)
    assert np.shares_memory(desc_lookup.finite_wavelengths, descending)
    assert nearest_wavelength_index(desc_lookup, 1640.0) == 0
    assert nearest_wavelength_index(desc_lookup, 1440.0) == 4_999
    assert nearest_wavelength_index(desc_lookup, 1540.0) == int(np.abs(descending - 1540.0).argmin())
    assert nearest_wavelength_index(desc_lookup, 1700.0) == 0
    assert nearest_wavelength_index(desc_lookup, 1400.0) == 4_999

    tracemalloc.start()
    try:
        for step in range(25):
            nearest_wavelength_index(desc_lookup, 1450.0 + step * 5.0)
        _current, peak_bytes = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak_bytes < 32 * 1024

    ascending = np.linspace(1440.0, 1640.0, 500)
    ascending.setflags(write=False)
    asc_lookup = build_wavelength_lookup(ascending)
    assert asc_lookup.direction == 1 and asc_lookup.negated_wavelengths is None
    assert np.shares_memory(asc_lookup.finite_wavelengths, ascending)


def test_nonfinite_x_interpolation_and_plot_masking() -> None:
    x_clean = np.array([1500.0, 1501.0, 1502.0])
    y_clean = np.array([-10.0, -11.0, -12.0])
    out_x, out_y = mask_nonfinite_x_for_plot(x_clean, y_clean, np.isfinite(x_clean))
    assert out_x is x_clean and out_y is y_clean

    x_gapped = np.array([np.nan, 1500.0, np.inf, 1502.0, -np.inf])
    y_gapped = np.array([-1.0, -2.0, -3.0, -4.0, -5.0])
    mask = np.isfinite(x_gapped)
    interp = interpolate_nonfinite_x(x_gapped, mask)
    np.testing.assert_allclose(interp, [1500.0, 1500.0, 1501.0, 1502.0, 1502.0])
    assert np.all(np.diff(interp) >= 0.0)

    masked_x, masked_y = mask_nonfinite_x_for_plot(x_gapped, y_gapped, mask)
    np.testing.assert_allclose(masked_x, interp)
    assert np.isnan(masked_y[0]) and np.isnan(masked_y[2]) and np.isnan(masked_y[4])
    np.testing.assert_allclose(masked_y[[1, 3]], [-2.0, -4.0])

    empty_x, empty_y = mask_nonfinite_x_for_plot(
        np.array([np.nan, np.inf]), np.array([1.0, 2.0]), np.array([False, False])
    )
    assert empty_x.size == 0 and empty_y.size == 0


def test_normalize_surface_geometry_scaling_flatness_overflow_and_validation() -> None:
    assert normalize_surface_geometry(None, np.array([0.0]), np.zeros((1, 1))) is None
    assert normalize_surface_geometry(np.array([]), np.array([]), np.zeros((0, 0))) is None
    assert normalize_surface_geometry(np.array([0.0, 1.0]), np.array([0.0]), np.array([[np.nan], [np.inf]])) is None

    with pytest.raises(ValueError, match="does not match expected"):
        normalize_surface_geometry(np.array([0.0, 1.0]), np.array([0.0, 1.0]), np.zeros((1, 2)))
    with pytest.raises(ValueError, match="must be finite"):
        normalize_surface_geometry(np.array([0.0, np.nan]), np.array([0.0]), np.zeros((2, 1)))
    with pytest.raises(TypeError, match="flat_threshold"):
        normalize_surface_geometry(np.array([0.0]), np.array([0.0]), np.zeros((1, 1)), flat_threshold=True)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="flat_threshold"):
        normalize_surface_geometry(np.array([0.0]), np.array([0.0]), np.zeros((1, 1)), flat_threshold=-1e-9)

    # Normal surface with one non-finite Z cell.
    x = np.array([10.0, 20.0, 30.0])
    y = np.array([0.0, 10.0])
    z = np.array([[1.0, 3.0], [5.0, np.nan], [9.0, 5.0]])
    geom = normalize_surface_geometry(x, y, z)
    assert isinstance(geom, NormalizedSurfaceGeometry)
    assert not geom.is_flat
    assert (geom.z_min, geom.z_max) == (1.0, 9.0)
    np.testing.assert_allclose(geom.x_shifted, [-10.0, 0.0, 10.0])
    np.testing.assert_allclose(geom.y_shifted, [-5.0, 5.0])
    assert geom.xy_span == pytest.approx(20.0)
    assert geom.axis_len_z == pytest.approx(6.0)
    assert geom.grid_size_x == pytest.approx(20.0) and geom.grid_size_y == pytest.approx(10.0)
    assert geom.normalized_z[1, 1] == pytest.approx(0.0) and not geom.finite_z_mask[1, 1]
    assert geom.camera_distance == pytest.approx(50.0)

    # Flat surface (1x1 fallback span and constant Z).
    flat = normalize_surface_geometry(np.array([5.0]), np.array([7.0]), np.array([[3.5]]))
    assert flat is not None and flat.is_flat
    assert flat.xy_span == 1.0 and flat.grid_size_x == 1.0 and flat.grid_size_y == 1.0
    assert float(flat.z_scaled[0, 0]) == 0.0 and flat.axis_len_z == 0.0

    # Extreme float64 range [-1e308, 1e308] remains finite via half-span normalization.
    extreme = normalize_surface_geometry(
        np.array([0.0, 10.0]),
        np.array([0.0, 10.0]),
        np.array([[-1e308, 0.0], [0.0, 1e308]]),
    )
    assert extreme is not None and not extreme.is_flat
    assert np.all(np.isfinite(extreme.normalized_z)) and np.all(np.isfinite(extreme.z_scaled))
    assert float(extreme.normalized_z[0, 0]) == pytest.approx(0.0)
    assert float(extreme.normalized_z[1, 1]) == pytest.approx(1.0)


# =============================================================================
# 2. logic.matlab_fig_payload
# =============================================================================


def test_matlab_fig_payloads_and_export_targets(tmp_path: Path) -> None:
    targets = derive_scan_export_targets(tmp_path / "scan.MAT", include_csv=True, include_mat=False, include_fig=True)
    assert targets == {"CSV": tmp_path / "scan.csv", "FIG": tmp_path / "scan.fig"}
    assert derive_scan_export_targets(tmp_path / "scan.v2", include_csv=True, include_mat=True, include_fig=False) == {
        "CSV": tmp_path / "scan.v2.csv",
        "MAT": tmp_path / "scan.v2.mat",
    }

    meas = make_scan_measurement(
        [1550.0, 1551.0, 1552.0],
        [[-10.0, -11.0, -12.0], [-20.0, -21.0, -22.0]],
        (Detector.DE_3, Detector.DE_1),
        laser_output_power_dbm=[0.1, 0.2, 0.3],
        simulated=False,
    )
    raw_json = json.loads(build_matlab_fig_payload(meas))
    assert raw_json["wavelengths_nm"] == [1550.0, 1551.0, 1552.0]
    assert [t["detector_id"] for t in raw_json["traces"]] == [3, 1]
    assert [t["label"] for t in raw_json["traces"]] == ["Det 3", "Det 1"]
    assert raw_json["traces"][0]["color"] == DETECTOR_COLOR_BY_ID[Detector.DE_3]

    prepared = build_prepared_matlab_fig_payload(meas, comment="line1\r\nline2\rline3")
    assert isinstance(prepared, PreparedMatlabFigPayload)
    assert prepared.wavelengths_nm is meas.wavelengths_nm
    assert prepared.laser_output_power_dbm is meas.laser_output_power_dbm
    assert prepared.comment == "line1\nline2\nline3" and prepared.simulated is False
    assert [t.label for t in prepared.traces] == ["Det 3", "Det 1"]
    assert np.shares_memory(prepared.traces[0].values, meas.detector_data)
    assert all(0.0 <= channel <= 1.0 for channel in prepared.traces[1].rgb)

    unsupported = make_scan_measurement([1550.0], [[-10.0]], (Detector.DE_5,))
    with pytest.raises(ValueError, match="DE_5"):
        build_matlab_fig_payload(unsupported)
    with pytest.raises(ValueError, match="DE_5"):
        build_prepared_matlab_fig_payload(unsupported)

    empty_meas = make_scan_measurement([], np.empty((1, 0)), (Detector.DE_1,))
    with pytest.raises(ValueError, match="requires wavelength data"):
        build_prepared_matlab_fig_payload(empty_meas)


def test_matlab_fig_payloads_preserve_identity_nonfinite_and_readonly_views() -> None:
    m = make_scan_measurement(
        [1510.0, 1520.0], [[30.0, float("inf")], [-10.0, float("nan")]], (Detector.DE_3, Detector.DE_1)
    )
    payload = json.loads(build_matlab_fig_payload(m))
    assert payload["wavelengths_nm"] == [1510.0, 1520.0]
    assert [t["detector_id"] for t in payload["traces"]] == [3, 1]
    assert [t["label"] for t in payload["traces"]] == ["Det 3", "Det 1"]
    assert payload["traces"][0]["values"][1] == float("inf") and np.isnan(payload["traces"][1]["values"][1])
    prep = build_prepared_matlab_fig_payload(m)
    assert prep.wavelengths_nm is m.wavelengths_nm and not prep.wavelengths_nm.flags.writeable
    assert [t.label for t in prep.traces] == ["Det 3", "Det 1"]
    assert prep.traces[0].rgb == pytest.approx((117 / 255, 112 / 255, 179 / 255))
    assert prep.traces[1].rgb == pytest.approx((27 / 255, 158 / 255, 119 / 255))
    for i, t in enumerate(prep.traces):
        assert np.shares_memory(t.values, m.detector_data) and not t.values.flags.writeable
        np.testing.assert_array_equal(t.values, m.detector_data[i])


# =============================================================================
# 3. logic.app_paths
# =============================================================================


def test_app_paths_source_frozen_and_fallback_behavior(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delattr(sys, "frozen", raising=False)
    assert not is_frozen_app()
    assert executable_dir() == Path(sys.executable).resolve().parent
    assert bundle_root() == Path(__file__).resolve().parents[1]
    assert resolve_config_path() == DEFAULT_CONFIG_FILE
    assert resolve_config_path("  ") == DEFAULT_CONFIG_FILE
    assert resolve_config_path(Path("custom.ini")) == Path("custom.ini")
    assert resolve_log_path() == DEFAULT_LOG_FILE
    assert resolve_log_path("custom.log") == Path("custom.log")

    fake_exe = tmp_path / "dist" / "IOPanel.exe"
    fake_meipass = tmp_path / "dist" / "_internal"
    assert bundle_root(frozen=True, executable=fake_exe, meipass="") == fake_exe.resolve().parent
    assert bundle_root(frozen=True, executable=fake_exe, meipass=fake_meipass) == fake_meipass.resolve()

    candidates = resolve_notice_candidates(
        ("licenses/OFL.txt", "packaging/licenses/OFL.txt"),
        frozen=True,
        executable=fake_exe,
        meipass=fake_meipass,
    )
    assert candidates[0] == fake_exe.resolve().parent / "licenses/OFL.txt"
    assert candidates[2] == fake_meipass.resolve() / "licenses/OFL.txt"
    assert len(candidates) == len(set(candidates))
    assert resolve_notice_candidates("LICENSE", frozen=False) == (Path(__file__).resolve().parents[1] / "LICENSE",)

    # Frozen win32 & POSIX data/output directories + OSError fallback to tempdir.
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(fake_exe))
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "LocalAppData"))
    assert is_frozen_app()
    assert resolve_config_path() == fake_exe.resolve().parent / "config.ini"
    assert resolve_config_path(tmp_path / "abs.ini") == tmp_path / "abs.ini"
    assert resolve_log_path() == tmp_path / "LocalAppData" / "IOPanel" / "lab_app.log"
    assert resolve_log_path(tmp_path / "abs.log") == tmp_path / "abs.log"
    out_dir = frozen_output_dir()
    assert out_dir == tmp_path / "LocalAppData" / "IOPanel" / "output" and out_dir.is_dir()

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg_state"))
    assert application_data_dir() == tmp_path / "xdg_state" / "IOPanel"

    blocked_root = tmp_path / "blocked_file"
    blocked_root.write_text("not a dir", encoding="utf-8")
    monkeypatch.setenv("XDG_STATE_HOME", str(blocked_root))
    fallback_tmp = tmp_path / "fallback_tmp"
    fallback_tmp.mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(fallback_tmp))
    assert application_data_dir() == fallback_tmp / "IOPanel"
    assert frozen_output_dir() == fallback_tmp / "IOPanel" / "output"


# =============================================================================
# 4. hardware._validation
# =============================================================================


def test_hardware_validation_primitives_and_strict_bool_rejection() -> None:
    assert require_finite_real(0, "x") == 0.0
    assert require_finite_real(np.float64(2.5), "x", min_value=0.0, max_value=5.0) == 2.5
    assert require_finite_positive(1e-6, "p", max_value=1.0) == pytest.approx(1e-6)
    assert require_positive_int(np.int64(4), "n", max_value=10) == 4
    assert require_non_negative_int(0, "k", max_value=5) == 0
    assert require_c_int32(C_INT32_MIN, "i32") == C_INT32_MIN
    assert require_c_int32(np.int32(C_INT32_MAX), "i32") == C_INT32_MAX
    assert require_c_uint32(0, "u32") == 0
    assert require_c_uint32(np.uint32(C_UINT32_MAX), "u32") == C_UINT32_MAX
    assert require_enum_choice(Enable.ENABLE, Enable, "enable") is Enable.ENABLE
    assert require_enum_choice(np.int64(2), PowerChannel, "ch", allow_coerce=True) is PowerChannel.CH2

    for flag in (True, False, np.bool_(True), np.bool_(False)):
        for call in (
            lambda f=flag: require_finite_real(f, "v"),
            lambda f=flag: require_finite_positive(f, "v"),
            lambda f=flag: require_positive_int(f, "v"),
            lambda f=flag: require_non_negative_int(f, "v"),
            lambda f=flag: require_c_int32(f, "v"),
            lambda f=flag: require_c_uint32(f, "v"),
            lambda f=flag: require_enum_choice(f, Enable, "v"),
            lambda f=flag: require_enum_choice(f, PowerChannel, "v", allow_coerce=True),
        ):
            with pytest.raises(TypeError):
                call()

    for bad_val_call in (
        lambda: require_finite_real(math.nan, "v"),
        lambda: require_finite_real(math.inf, "v"),
        lambda: require_finite_real(-1.0, "v", min_value=0.0),
        lambda: require_finite_real(6.0, "v", max_value=5.0),
        lambda: require_finite_positive(0.0, "v"),
        lambda: require_finite_positive(-1.0, "v"),
        lambda: require_positive_int(0, "v"),
        lambda: require_positive_int(11, "v", max_value=10),
        lambda: require_non_negative_int(-1, "v"),
        lambda: require_non_negative_int(6, "v", max_value=5),
        lambda: require_c_int32(C_INT32_MIN - 1, "v"),
        lambda: require_c_int32(C_INT32_MAX + 1, "v"),
        lambda: require_c_uint32(-1, "v"),
        lambda: require_c_uint32(C_UINT32_MAX + 1, "v"),
        lambda: require_enum_choice(99, PowerChannel, "ch", allow_coerce=True),
    ):
        with pytest.raises(ValueError):
            bad_val_call()

    for bad_type_call in (
        lambda: require_finite_real("1.0", "v"),
        lambda: require_positive_int(1.5, "v"),
        lambda: require_non_negative_int(0.0, "v"),
        lambda: require_c_int32(1.0, "v"),
        lambda: require_c_uint32("1", "v"),
        lambda: require_enum_choice(1, Enable, "enable"),
    ):
        with pytest.raises(TypeError):
            bad_type_call()
