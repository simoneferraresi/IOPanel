"""Zero-Qt camera frame analysis, capabilities/ROI, exact-ID discovery, and PR-15 lab CLI guard tests."""

from __future__ import annotations

import gc
import json
import subprocess
import sys
import textwrap
import threading
import tracemalloc
from itertools import count
from pathlib import Path
from types import ModuleType, SimpleNamespace

import numpy as np
import pytest

from hardware.camera_analysis import analyze_frames, frame_timing_metrics
from hardware.camera_capabilities import (
    FEATURE_ALIASES,
    ROI,
    apply_roi,
    inspect_camera,
    inspect_feature,
    inspect_view_mode_geometry,
    read_roi,
    validate_roi,
)
from hardware.camera_discovery import (
    CameraDiscoveryCancelled,
    CameraNotFoundError,
    poll_camera_list,
    wait_for_camera_by_id,
    wait_for_cameras_by_id,
)
from tests.pure_helpers import CountingDevice, CountingFeature, FakeDevice, FakeFeature, VirtualClock
from tools import _vimba_stream_diagnostic as stream_diagnostic
from tools import camera_characterize as characterize
from tools import camera_lab_validate
from tools import vimba_b2_top_stream as vimba_top
from tools import vimba_b3_side_stream as vimba_side
from tools import vimba_b4_postrun_settings as vimba_postrun
from tools.camera_lab_validate import build_summary, run_baseline

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]


# =============================================================================
# 1. Frame Analysis, Bit-Depth Scaling, Centroid & Timing Metrics
# =============================================================================


def test_analyze_frames_vmbpy_mono8_3d_square_nonsquare_and_roi():
    """IOP-090 / NEW-002: (H, W, 1) VmbPy Mono8 frames normalize to 2D for square, non-square, and ROI centroids."""
    frame_2d = np.zeros((16, 16), dtype=np.uint8)
    frame_2d[2, 12] = 200  # asymmetric (x=12, y=2) catches 3D broadcasting bug
    result_2d = analyze_frames([frame_2d, frame_2d], centroid=True)
    result_3d = analyze_frames([frame_2d[:, :, np.newaxis], frame_2d[:, :, np.newaxis]], centroid=True)
    for key in ("centroid_mean_x", "centroid_mean_y", "mean_intensity", "integrated_signal_mean"):
        assert result_3d[key] == pytest.approx(result_2d[key])
    assert (result_3d["centroid_mean_x"], result_3d["centroid_mean_y"]) == (pytest.approx(12.0), pytest.approx(2.0))

    nonsquare = np.zeros((24, 36, 1), dtype=np.uint8)
    nonsquare[13, 19, 0] = 220
    for roi in (None, (10, 5, 14, 12), (10, 5, 12, 12)):
        res = analyze_frames([nonsquare], signal_roi=roi, centroid=True)
        assert (res["centroid_mean_x"], res["centroid_mean_y"]) == (pytest.approx(19.0), pytest.approx(13.0))


def test_analyze_frames_color_uint16_metrics_timing_and_invalid_inputs():
    """IOP-090 / IOP-029 / SCI-008: BGR8/BGRA8 alpha exclusion, uint16 saturation scaling, SNR, pacing & rejections."""
    bgr = np.zeros((16, 20, 3), dtype=np.uint8)
    bgr[3, 14, :] = (180, 120, 60)
    bgra = np.zeros((16, 20, 4), dtype=np.uint8)
    bgra[:, :, 3] = 255
    bgra[3, 14, :3] = (180, 120, 60)
    res_bgr, res_bgra = analyze_frames([bgr], centroid=True), analyze_frames([bgra], centroid=True)
    assert (res_bgr["centroid_mean_x"], res_bgr["centroid_mean_y"]) == (pytest.approx(14.0), pytest.approx(3.0))
    assert (res_bgra["centroid_mean_x"], res_bgra["centroid_mean_y"]) == (pytest.approx(14.0), pytest.approx(3.0))
    assert res_bgra["near_saturated_fraction"] == pytest.approx(0.0)

    mid_12, full_12, full_16 = (np.full((16, 16), v, dtype=np.uint16) for v in (1000, 4095, 65535))
    assert analyze_frames([mid_12])["near_saturated_fraction"] == pytest.approx(0.0)
    assert analyze_frames([full_12])["near_saturated_fraction"] == pytest.approx(0.0)
    assert analyze_frames([full_16])["near_saturated_fraction"] == pytest.approx(1.0)
    assert analyze_frames([mid_12], bit_depth=12)["near_saturated_fraction"] == pytest.approx(0.0)
    assert analyze_frames([full_12], bit_depth=12)["near_saturated_fraction"] == pytest.approx(1.0)

    # Synthetic image metrics, centroid sigma, and frame pacing.
    metrics = analyze_frames(
        [np.full((4, 4), v, dtype=np.uint8) for v in (10, 12, 14)], saturation_threshold=13, near_zero_threshold=1
    )
    assert metrics["mean_intensity"] == pytest.approx(12) and metrics["temporal_sigma"] == pytest.approx(
        1.633, abs=0.01
    )
    assert metrics["temporal_snr"] == pytest.approx(12 / 1.633, abs=0.01)
    assert metrics["near_saturated_fraction"] == pytest.approx(1 / 3)
    assert analyze_frames([np.zeros((2, 2), dtype=np.uint8)])["temporal_snr"] is None
    c_frames = [np.zeros((7, 7), dtype=np.uint8) for _ in range(3)]
    for f, cx in zip(c_frames, (2, 3, 4), strict=True):
        f[3, cx] = 100
    c_res = analyze_frames(c_frames, centroid=True)
    assert (c_res["centroid_mean_x"], c_res["centroid_mean_y"]) == (pytest.approx(3), pytest.approx(3))
    assert c_res["centroid_sigma_x"] == pytest.approx(np.std((2, 3, 4)))
    pacing = frame_timing_metrics((0, 0.1, 0.2, 0.4), (10, 11, 13, 14))
    assert pacing.measured_fps == pytest.approx(7.5) and pacing.median_interval_ms == pytest.approx(100)
    assert pacing.max_interval_ms == pytest.approx(200) and pacing.frame_id_gaps == 1

    # Invalid inputs: empty frames, unsupported channels, non-finite/bool thresholds & bit depth.
    with pytest.raises(ValueError, match="at least one non-empty 2D frame"):
        analyze_frames([])
    for ch_count in (2, 5):
        with pytest.raises(ValueError, match="Unsupported frame channel count"):
            analyze_frames([np.zeros((8, 8, ch_count), dtype=np.uint8)], centroid=True)
    frame = np.full((8, 8), 100, dtype=np.uint8)
    for bad in (float("nan"), float("inf"), float("-inf"), True, False):
        with pytest.raises(ValueError):
            analyze_frames([frame], saturation_threshold=bad)  # type: ignore[arg-type]
    for bad_bits in (0, -1, True):
        with pytest.raises(ValueError):
            analyze_frames([frame], bit_depth=bad_bits)  # type: ignore[arg-type]


def _reference_analyze_frames(
    frames: list[np.ndarray],
    *,
    signal_roi: tuple[int, int, int, int] | None = None,
    background_roi: tuple[int, int, int, int] | None = None,
    saturation_threshold: float | None = None,
    near_zero_threshold: float = 2.0,
    centroid: bool = False,
    bit_depth: int | None = None,
    centered_std: bool = False,
) -> dict[str, float | int | None]:
    """Independent reference implementation using full-stack NumPy reductions and 2D mgrid."""
    stack = np.asarray(tuple(np.asarray(f) for f in frames))
    if stack.ndim == 4:
        if stack.shape[3] == 1:
            stack = stack[..., 0]
        elif stack.shape[3] == 4:
            stack = stack[..., :3]
    if saturation_threshold is None:
        if bit_depth is not None:
            eff_sat = 250.0 if bit_depth == 8 else float((1 << bit_depth) - 1) * (250.0 / 255.0)
        elif stack.dtype == np.uint8:
            eff_sat = 250.0
        elif np.issubdtype(stack.dtype, np.integer):
            eff_sat = float(np.iinfo(stack.dtype).max) * (250.0 / 255.0)
        else:
            eff_sat = 250.0
    else:
        eff_sat = float(saturation_threshold)

    height, width = stack.shape[1], stack.shape[2]
    sy, sx = (
        (slice(0, height), slice(0, width))
        if signal_roi is None
        else (slice(signal_roi[1], signal_roi[1] + signal_roi[3]), slice(signal_roi[0], signal_roi[0] + signal_roi[2]))
    )
    signal = stack[:, sy, sx]
    stack_f = stack.astype(np.float64, copy=False)
    sig_f = stack_f[:, sy, sx]
    mean_img = float(sig_f.mean())
    if centered_std:
        sigma_img = float((sig_f - sig_f[0]).std(axis=0, ddof=0).mean())
        full_sigma = float((stack_f - stack_f[0]).std(axis=0, ddof=0).mean())
    else:
        sigma_img = float(sig_f.std(axis=0, ddof=0).mean())
        full_sigma = float(stack_f.std(axis=0, ddof=0).mean())
    res: dict[str, float | int | None] = {
        "frame_count": int(stack.shape[0]),
        "mean_intensity": mean_img,
        "median_intensity": float(np.median(signal)),
        "temporal_sigma": sigma_img,
        "coefficient_of_variation": sigma_img / abs(mean_img) if mean_img else None,
        "temporal_snr": mean_img / sigma_img if sigma_img > 0 else None,
        "near_zero_fraction": float(np.mean(signal <= near_zero_threshold)),
        "near_saturated_fraction": float(np.mean(signal >= eff_sat)),
        "full_frame_temporal_sigma": full_sigma,
    }
    if background_roi is not None:
        by = slice(background_roi[1], background_roi[1] + background_roi[3])
        bx = slice(background_roi[0], background_roi[0] + background_roi[2])
        bg_f = stack_f[:, by, bx]
        bg_mean = float(bg_f.mean())
        bg_sigma = float(
            (bg_f - bg_f[0]).std(axis=0, ddof=0).mean() if centered_std else bg_f.std(axis=0, ddof=0).mean()
        )
        res["background_mean"] = bg_mean
        res["background_temporal_sigma"] = bg_sigma
        res["signal_background_contrast"] = mean_img - bg_mean
        res["signal_background_ratio"] = mean_img / bg_mean if bg_mean != 0 else None
    if centroid:
        yy, xx = np.mgrid[sy, sx]
        cx_vals: list[float] = []
        cy_vals: list[float] = []
        integ: list[float] = []
        for frame in stack:
            sig_view = frame[sy, sx]
            v2d = sig_view if sig_view.ndim == 2 else sig_view.mean(axis=2, dtype=np.float64)
            v2d_f = v2d.astype(np.float64, copy=False)
            weights = np.maximum(v2d_f - float(v2d_f.min()), 0.0)
            total = float(weights.sum())
            integ.append(float(v2d_f.sum()))
            if total > 0.0:
                cx_vals.append(float((xx * weights).sum() / total))
                cy_vals.append(float((yy * weights).sum() / total))
        res["centroid_mean_x"] = float(np.mean(cx_vals)) if cx_vals else None
        res["centroid_mean_y"] = float(np.mean(cy_vals)) if cy_vals else None
        res["centroid_sigma_x"] = float(np.std(cx_vals)) if cx_vals else None
        res["centroid_sigma_y"] = float(np.std(cy_vals)) if cy_vals else None
        res["integrated_signal_mean"] = float(np.mean(integ))
        res["integrated_signal_sigma"] = float(np.std(integ))
    return res


def _assert_metrics_parity(
    actual: dict[str, float | int | None],
    expected: dict[str, float | int | None],
    *,
    exact_keys: tuple[str, ...] = ("frame_count", "median_intensity", "near_zero_fraction", "near_saturated_fraction"),
    rel: float = 1e-12,
    abs_tol: float = 1e-12,
) -> None:
    assert set(actual) == set(expected)
    for key, exp_val in expected.items():
        act_val = actual[key]
        if exp_val is None or key in exact_keys:
            assert act_val == exp_val, f"{key}: {act_val!r} != {exp_val!r}"
        else:
            assert act_val == pytest.approx(exp_val, rel=rel, abs=abs_tol), f"{key}: {act_val!r} != {exp_val!r}"


def test_analyze_frames_streaming_memory_ceiling_perf_a2():
    """PERF-A2 CI gate: streaming 30x 1280x1024 Mono8 analysis with centroid stays <= 95.0 MiB peak."""
    rng = np.random.default_rng(99)
    frames = [rng.integers(10, 240, size=(1024, 1280), dtype=np.uint8) for _ in range(30)]
    gc.collect()
    tracemalloc.start()
    try:
        result = analyze_frames(frames, centroid=True)
        _, peak_bytes = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    peak_mib = peak_bytes / (1024 * 1024)
    assert peak_mib <= 95.0, f"PERF-A2 regression: peak traced memory {peak_mib:.2f} MiB exceeded 95.0 MiB ceiling"
    assert result["frame_count"] == 30
    for key, val in result.items():
        if key != "frame_count":
            assert val is not None and np.isfinite(val), f"Non-finite {key}: {val!r}"


def test_analyze_frames_exact_median_shifted_std_and_fallback_parity():
    """Differential parity for exact even/odd bincount median, shifted-sum std, 1D centroids, fallbacks & errors."""
    rng = np.random.default_rng(12345)

    # 1. Bimodal / gapped even-N uint8 & uint16 medians (exact 0.0 diff across empty interior bins).
    u8_bimodal = [np.zeros((8, 8), dtype=np.uint8), np.full((8, 8), 255, dtype=np.uint8)]
    res_u8_bi = analyze_frames(u8_bimodal, centroid=True)
    _assert_metrics_parity(res_u8_bi, _reference_analyze_frames(u8_bimodal, centroid=True))
    assert res_u8_bi["median_intensity"] == 127.5

    u16_bimodal = [np.full((8, 8), 10, dtype=np.uint16), np.full((8, 8), 65000, dtype=np.uint16)]
    res_u16_bi = analyze_frames(u16_bimodal, centroid=True)
    _assert_metrics_parity(res_u16_bi, _reference_analyze_frames(u16_bimodal, centroid=True))
    assert res_u16_bi["median_intensity"] == 32505.0

    # 2. Odd-N total pixels (53 vs 52 -> 255.0, 52 vs 53 -> 0.0, and random uint16).
    for hi_count, expected_med in ((53, 255.0), (52, 0.0)):
        flat = np.zeros(105, dtype=np.uint8)
        flat[:hi_count] = 255
        odd_frames = [flat.reshape(3, 5, 7)[i] for i in range(3)]
        res_odd = analyze_frames(odd_frames)
        _assert_metrics_parity(res_odd, _reference_analyze_frames(odd_frames))
        assert res_odd["median_intensity"] == expected_med

    odd_u16 = [rng.integers(0, 65536, size=(5, 7), dtype=np.uint16) for _ in range(3)]
    _assert_metrics_parity(
        analyze_frames(odd_u16, centroid=True),
        _reference_analyze_frames(odd_u16, centroid=True),
    )

    # 3. Histogram threshold boundary precision on uint8.
    ramp_u8 = [np.arange(256, dtype=np.uint8).reshape(16, 16)]
    for nz, sat in ((-0.5, 255.5), (0.0, 255.0), (2.5, 250.1), (255.5, -0.5)):
        _assert_metrics_parity(
            analyze_frames(ramp_u8, near_zero_threshold=nz, saturation_threshold=sat),
            _reference_analyze_frames(ramp_u8, near_zero_threshold=nz, saturation_threshold=sat),
        )

    # 4. N=1 & constant frames (uint8, uint16, float64(0.3), float64(1e12)).
    for const_frame in (
        np.zeros((10, 10), dtype=np.uint8),
        np.full((10, 10), 42, dtype=np.uint8),
        np.full((10, 10), 65000, dtype=np.uint16),
        np.full((100, 100), 0.3, dtype=np.float64),
        np.full((16, 16), 1e12, dtype=np.float64),
    ):
        for n_rep in (1, 3):
            seq = [const_frame.copy() for _ in range(n_rep)]
            res_c = analyze_frames(seq, centroid=True)
            assert res_c["temporal_sigma"] == 0.0
            assert res_c["full_frame_temporal_sigma"] == 0.0
            assert res_c["temporal_snr"] is None
            assert res_c["centroid_mean_x"] is None and res_c["centroid_mean_y"] is None
            assert res_c["centroid_sigma_x"] is None and res_c["centroid_sigma_y"] is None
            assert res_c["integrated_signal_sigma"] == 0.0
            if float(const_frame[0, 0]) == 0.0:
                assert res_c["coefficient_of_variation"] is None
            else:
                assert res_c["coefficient_of_variation"] == 0.0

    # 5. Large DC + small noise (uint16 65000+{0,1,2}, float64 1e9+1e-3, float64 1e12+10.0 spot centroid).
    dc_u16 = [np.full((8, 8), 65000 + d, dtype=np.uint16) for d in (0, 1, 2)]
    _assert_metrics_parity(
        analyze_frames(dc_u16, centroid=True),
        _reference_analyze_frames(dc_u16, centroid=True),
        rel=1e-13,
        abs_tol=1e-13,
    )

    dc_f64 = [1e9 + rng.normal(0.0, 1e-3, size=(8, 8)) for _ in range(12)]
    _assert_metrics_parity(
        analyze_frames(dc_f64),
        _reference_analyze_frames(dc_f64, centered_std=True),
        rel=1e-12,
        abs_tol=1e-14,
    )

    spot_hi = np.full((12, 16), 1e12, dtype=np.float64)
    spot_hi[7, 11] += 10.0
    res_spot_hi = analyze_frames([spot_hi], signal_roi=(4, 2, 10, 8), centroid=True)
    assert res_spot_hi["centroid_mean_x"] == 11.0
    assert res_spot_hi["centroid_mean_y"] == 7.0

    # 6. Signed ints (int8, int16, int32 with negatives), uint32, int64, bool.
    for dtype, lo, hi in (
        (np.int8, -100, 100),
        (np.int16, -20000, 20000),
        (np.int32, -1_000_000, 1_000_000),
        (np.uint32, 0, 1_000_000),
        (np.int64, -100_000, 100_000),
    ):
        signed_frames = [rng.integers(lo, hi, size=(10, 12), dtype=dtype) for _ in range(4)]
        _assert_metrics_parity(
            analyze_frames(signed_frames, signal_roi=(2, 1, 8, 6), background_roi=(0, 0, 2, 2), centroid=True),
            _reference_analyze_frames(
                signed_frames, signal_roi=(2, 1, 8, 6), background_roi=(0, 0, 2, 2), centroid=True
            ),
        )
    bool_frames = [rng.integers(0, 2, size=(8, 8), dtype=np.uint8).astype(np.bool_) for _ in range(3)]
    _assert_metrics_parity(
        analyze_frames(bool_frames, centroid=True),
        _reference_analyze_frames(bool_frames, centroid=True),
    )

    # 7. Floats (float32, float64 with negatives + late-frame NaN/Inf rejection).
    for fdt in (np.float32, np.float64):
        f_frames = [rng.normal(-5.0, 25.0, size=(10, 12)).astype(fdt) for _ in range(5)]
        _assert_metrics_parity(
            analyze_frames(f_frames, signal_roi=(1, 2, 8, 6), centroid=True),
            _reference_analyze_frames(f_frames, signal_roi=(1, 2, 8, 6), centroid=True),
        )
    for bad_val in (float("nan"), float("inf"), float("-inf")):
        bad_late = np.zeros((6, 6), dtype=np.float64)
        bad_late[3, 3] = bad_val
        with pytest.raises(ValueError, match="finite"):
            analyze_frames([np.zeros((6, 6), dtype=np.float64), bad_late])
        with pytest.raises(ValueError, match="finite"):
            analyze_frames([np.zeros((6, 6), dtype=np.uint8), bad_late])

    # 8. Mixed dtypes ([u8, u16], [u8, i8], [u8, f64]) & promoted default saturation threshold.
    mixed_cases = (
        [np.full((6, 6), 255, dtype=np.uint8), np.full((6, 6), 300, dtype=np.uint16)],
        [np.full((6, 6), 200, dtype=np.uint8), np.full((6, 6), -10, dtype=np.int8)],
        [np.full((6, 6), 200, dtype=np.uint8), np.full((6, 6), 252.0, dtype=np.float64)],
    )
    for mixed in mixed_cases:
        res_mix = analyze_frames(mixed, centroid=True)
        _assert_metrics_parity(res_mix, _reference_analyze_frames(mixed, centroid=True))
    assert analyze_frames(mixed_cases[0])["near_saturated_fraction"] == 0.0
    assert analyze_frames(mixed_cases[2])["near_saturated_fraction"] == 0.5

    # 9. Single-pass generator input (uniform uint8 histogram path & mixed fallback path).
    gen_src = [rng.integers(0, 256, size=(10, 12), dtype=np.uint8) for _ in range(5)]
    res_list = analyze_frames(gen_src, signal_roi=(2, 2, 6, 6), background_roi=(0, 0, 2, 2), centroid=True)
    res_gen = analyze_frames((f for f in gen_src), signal_roi=(2, 2, 6, 6), background_roi=(0, 0, 2, 2), centroid=True)
    assert res_gen == res_list
    assert analyze_frames(f for f in mixed_cases[0]) == analyze_frames(mixed_cases[0])

    # 10. background_roi with bg_mean == 0 -> signal_background_ratio is None.
    bg_zero_frames = []
    for v in (40, 50, 60):
        arr = np.zeros((12, 12), dtype=np.uint8)
        arr[6:10, 6:10] = v
        bg_zero_frames.append(arr)
    res_bg0 = analyze_frames(bg_zero_frames, signal_roi=(6, 6, 4, 4), background_roi=(0, 0, 4, 4))
    _assert_metrics_parity(
        res_bg0,
        _reference_analyze_frames(bg_zero_frames, signal_roi=(6, 6, 4, 4), background_roi=(0, 0, 4, 4)),
    )
    assert res_bg0["background_mean"] == 0.0
    assert res_bg0["signal_background_ratio"] is None
    assert res_bg0["signal_background_contrast"] == res_bg0["mean_intensity"]

    # 11. BGR8 / BGRA8 + ROI + background + centroid + alpha exclusion (including float alpha NaN).
    bgr_seq = [rng.integers(0, 256, size=(16, 20, 3), dtype=np.uint8) for _ in range(4)]
    bgra_seq = [np.concatenate([f, rng.integers(0, 256, size=(16, 20, 1), dtype=np.uint8)], axis=2) for f in bgr_seq]
    res_bgr = analyze_frames(bgr_seq, signal_roi=(4, 3, 10, 8), background_roi=(0, 0, 3, 3), centroid=True)
    res_bgra = analyze_frames(bgra_seq, signal_roi=(4, 3, 10, 8), background_roi=(0, 0, 3, 3), centroid=True)
    assert res_bgra == res_bgr
    _assert_metrics_parity(
        res_bgr,
        _reference_analyze_frames(bgr_seq, signal_roi=(4, 3, 10, 8), background_roi=(0, 0, 3, 3), centroid=True),
    )
    float_bgra = np.zeros((6, 6, 4), dtype=np.float64)
    float_bgra[:, :, :3] = 10.0
    float_bgra[:, :, 3] = float("nan")
    assert analyze_frames([float_bgra])["mean_intensity"] == 10.0

    # 12. Partial-zero centroid (mix of constant frame and spotted frames).
    f_flat = np.full((8, 8), 50, dtype=np.uint8)
    f_spot1 = np.full((8, 8), 50, dtype=np.uint8)
    f_spot1[2, 5] = 200
    f_spot2 = np.full((8, 8), 50, dtype=np.uint8)
    f_spot2[6, 3] = 200
    partial_seq = [f_flat, f_spot1, f_spot2]
    _assert_metrics_parity(
        analyze_frames(partial_seq, centroid=True),
        _reference_analyze_frames(partial_seq, centroid=True),
    )

    # 13. Shape/ndim mismatch, empty spatial/channel (0, 4)/(4, 4, 0), and np.bool_ rejections.
    for empty_arr in (
        np.empty((0, 4), dtype=np.uint8),
        np.empty((4, 0), dtype=np.uint8),
        np.empty((4, 4, 0), dtype=np.uint8),
        np.zeros((8,), dtype=np.uint8),
        np.zeros((2, 4, 4, 3), dtype=np.uint8),
    ):
        with pytest.raises(ValueError, match="at least one non-empty 2D frame"):
            analyze_frames([empty_arr])
    with pytest.raises(ValueError, match="at least one non-empty 2D frame"):
        analyze_frames(iter(()))

    for mismatch in (
        [np.zeros((8, 8), dtype=np.uint8), np.zeros((8, 9), dtype=np.uint8)],
        [np.zeros((8, 8), dtype=np.uint8), np.zeros((8, 8, 1), dtype=np.uint8)],
        [np.zeros((8, 8, 1), dtype=np.uint8), np.zeros((8, 8), dtype=np.uint8)],
    ):
        with pytest.raises(ValueError):
            analyze_frames(mismatch)

    sample = np.full((4, 4), 10, dtype=np.uint8)
    for bad_nz in (float("nan"), float("inf"), float("-inf"), True, False, np.bool_(True)):
        with pytest.raises(ValueError, match="finite"):
            analyze_frames([sample], near_zero_threshold=bad_nz)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="finite"):
        analyze_frames([sample], saturation_threshold=np.bool_(True))  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="bit_depth"):
        analyze_frames([sample], bit_depth=np.bool_(True))  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="outside frame bounds"):
        analyze_frames([sample], signal_roi=(0, 0, 5, 4))
    with pytest.raises(ValueError, match="outside frame bounds"):
        analyze_frames([sample], background_roi=(0, 0, 4, 5))


def test_analyze_frames_reused_mutable_buffer_generator():
    """Streaming analysis yields exact mean/median/sigma when a generator reuses a single mutable frame buffer."""

    def _yield_reused(values: tuple[int | float, ...], dtype: np.dtype):
        buf = np.empty((6, 8), dtype=dtype)
        for val in values:
            buf.fill(val)
            yield buf

    for values, dtype in (
        ((10, 20, 30), np.dtype(np.uint8)),
        ((10.0, 20.0, 30.0), np.dtype(np.float64)),
    ):
        fresh = [np.full((6, 8), val, dtype=dtype) for val in values]
        res_reused = analyze_frames(_yield_reused(values, dtype), centroid=True)
        res_fresh = analyze_frames(fresh, centroid=True)
        _assert_metrics_parity(res_reused, res_fresh)
        assert res_reused["mean_intensity"] == pytest.approx(20.0)
        assert res_reused["median_intensity"] == 20.0
        assert res_reused["temporal_sigma"] == pytest.approx(float(np.std(values, ddof=0)))


# =============================================================================
# 2. Capabilities, ROI Inspection & Bounded SDK Calls
# =============================================================================


def test_feature_inspection_capability_reports_roi_and_sdk_call_budget():
    """IOP-021: Targeted view-mode/ROI helpers stay <=30 SDK calls; reports never write and handle native enums."""
    device = FakeDevice(
        {
            "GainRaw": FakeFeature(12, (0, 255), 1, writable=False),
            "ExposureTime": FakeFeature(1000.0, (10.0, 100000.0), 2.0, unit="us"),
            "ExposureAuto": FakeFeature("Off", entries=("Off", "Once")),
            "Hidden": FakeFeature(3, (0, 5), readable=False),
        }
    )
    gain = inspect_feature(device, FEATURE_ALIASES["gain"])
    assert (gain.name, gain.value, gain.minimum, gain.maximum, gain.increment) == ("GainRaw", 12, 0, 255, 1)
    assert gain.readable and not gain.writable and gain.value_type == "integer"
    assert inspect_feature(device, FEATURE_ALIASES["exposure"]).name == "ExposureTime"
    assert inspect_feature(device, ("Missing",)).available is False
    auto = inspect_feature(device, ("ExposureAuto",))
    assert auto.values == ("Off", "Once") and auto.value_type == "enum"
    assert inspect_feature(device, ("Hidden",)).readable is False

    feat = FakeFeature(24, (0, 30), 0.1)
    report = inspect_camera(FakeDevice({"Gain": feat}))
    assert (
        report["features"]["gain"]["value"] == 24
        and feat.value == 24
        and report["features"]["width"]["available"] is False
    )

    class NativeEnum:
        name = "Continuous"

        def __deepcopy__(self, _memo):
            raise ValueError("ctypes objects containing pointers cannot be pickled")

    enum_val = NativeEnum()
    enum_rep = inspect_camera(FakeDevice({"AcquisitionMode": FakeFeature(enum_val, entries=(enum_val,))}))
    assert json.dumps(enum_rep) and enum_rep["features"]["acquisition_mode"]["value"] == "Continuous"
    assert enum_rep["features"]["acquisition_mode"]["values"] == ["Continuous"]
    num = inspect_camera(FakeDevice({"Gain": FakeFeature(12.5, (0.0, 24.0), 0.1)}))["features"]["gain"]
    assert (num["value"], num["minimum"], num["maximum"], num["increment"]) == (12.5, 0.0, 24.0, 0.1)

    specs = (
        ("width", "Width", 1280, (16, 1296), 8),
        ("height", "Height", 480, (8, 968), 8),
        ("offset_x", "OffsetX", 0, (0, 1280), 8),
        ("offset_y", "OffsetY", 0, (0, 960), 4),
        ("width_max", "WidthMax", 1296, None, None),
        ("height_max", "HeightMax", 968, None, None),
    )
    caps = {k: inspect_feature(FakeDevice({f: FakeFeature(v, b, i)}), (f,)) for k, f, v, b, i in specs}
    validate_roi(ROI(1280, 480, 8, 240), caps)
    with pytest.raises(ValueError, match="increment"):
        validate_roi(ROI(1279, 480, 8, 240), caps)
    roi_dev = FakeDevice({f: FakeFeature(v, b, i) for _k, f, v, b, i in specs})
    roi_dev.features["Height"].set(960)
    requested = ROI(1280, 480, 0, 240)
    original = apply_roi(roi_dev, requested)
    assert read_roi(roi_dev) == requested
    apply_roi(roi_dev, original)
    assert read_roi(roi_dev) == ROI(1280, 960, 0, 0)

    counted = CountingDevice(
        {
            "Width": CountingFeature(1292, (1, 1292), 1),
            "Height": CountingFeature(964, (1, 964), 1),
            "OffsetX": CountingFeature(0, (0, 1292), 1),
            "OffsetY": CountingFeature(0, (0, 964), 1),
            "WidthMax": CountingFeature(1292),
            "HeightMax": CountingFeature(964),
        }
    )
    roi = read_roi(counted)
    geom = inspect_view_mode_geometry(counted)
    assert roi == ROI(1292, 964, 0, 0) and geom["width_max"]["value"] == 1292 and geom["height_max"]["value"] == 964
    assert geom["offset_x"]["minimum"] == 0 and geom["offset_y"]["increment"] == 1 and counted.sdk_calls <= 30


# =============================================================================
# 3. Bounded Exact-ID Camera Discovery
# =============================================================================


class _DiscoveryCam:
    def __init__(self, camera_id: str) -> None:
        self.camera_id, self.enter_calls = camera_id, 0

    def get_id(self) -> str:
        return self.camera_id

    def __enter__(self):
        self.enter_calls += 1
        return self


class _SeqSystem:
    def __init__(self, snapshots) -> None:
        self.snapshots, self.polls = list(snapshots), 0

    def get_all_cameras(self):
        self.polls += 1
        return self.snapshots[min(self.polls - 1, len(self.snapshots) - 1)]


def test_discovery_exact_id_matching_shared_deadline_timeouts_and_list_polling():
    top, side = _DiscoveryCam("DEV_000F315B9CE1"), _DiscoveryCam("DEV_000F315BA8F9")
    sims = [_DiscoveryCam(f"DEV_Cam{i}") for i in (1, 2, 3)]

    # Immediate and delayed single-camera exact match + simulator non-substitution.
    for snaps, kw, polls, sleeps in (
        ([[top]], {}, 1, []),
        ([[], [], [top]], {"timeout_s": 2, "poll_interval_s": 0.25}, 3, [0.25, 0.25]),
        ([sims, sims, [*sims, top]], {"timeout_s": 2}, 3, [0.25, 0.25]),
    ):
        sys_obj, clock = _SeqSystem(snaps), VirtualClock()
        assert wait_for_camera_by_id(sys_obj, top.camera_id, **kw, **clock.as_kwargs()) is top
        assert sys_obj.polls == polls and clock.sleeps == sleeps
    assert all(c.enter_calls == 0 for c in sims)

    # Single-camera timeout reports missing + visible IDs without opening any camera.
    sys_to = _SeqSystem([sims])
    with pytest.raises(CameraNotFoundError) as caught:
        wait_for_camera_by_id(sys_to, top.camera_id, timeout_s=0.5, poll_interval_s=0.25, **VirtualClock().as_kwargs())
    msg = str(caught.value)
    assert top.camera_id in msg and "0.5s" in msg and "DEV_Cam1" in msg
    assert sys_to.polls == 3 and all(c.enter_calls == 0 for c in sims)

    # Two-camera shared deadline success and partial-missing timeout.
    sys_dual, clock = _SeqSystem([[sims[0]], [sims[0], top], [sims[0], top, side]]), VirtualClock()
    res = wait_for_cameras_by_id(
        sys_dual, [top.camera_id, side.camera_id], timeout_s=1, poll_interval_s=0.25, **clock.as_kwargs()
    )
    assert res == {top.camera_id: top, side.camera_id: side} and sys_dual.polls == 3 and clock.now == 0.5
    assert sims[0].enter_calls == top.enter_calls == side.enter_calls == 0

    sys_miss, clock2 = _SeqSystem([[sims[0]], [sims[0], top]]), VirtualClock()
    with pytest.raises(CameraNotFoundError) as caught2:
        wait_for_cameras_by_id(
            sys_miss, [top.camera_id, side.camera_id], timeout_s=0.5, poll_interval_s=0.25, **clock2.as_kwargs()
        )
    assert caught2.value.missing_ids == (side.camera_id,) and clock2.now == 0.5 and sys_miss.polls == 3

    # Manual list polling publishes arrivals incrementally.
    updates: list[list[str]] = []
    polled = poll_camera_list(
        _SeqSystem([[], [sims[0]], [sims[0], top]]),
        timeout_s=0.5,
        poll_interval_s=0.25,
        on_update=lambda cams: updates.append([c.get_id() for c in cams]),
        **VirtualClock().as_kwargs(),
    )
    assert updates == [[], ["DEV_Cam1"], ["DEV_Cam1", top.camera_id]]
    assert [c.get_id() for c in polled] == ["DEV_Cam1", top.camera_id]


def test_discovery_cancellation_and_parameter_validation():
    """IOP-084 / GAP-001: Pre-set & mid-poll cancel exit cleanly; invalid timeout/interval fail before polling."""
    pre_set = threading.Event()
    pre_set.set()
    sys_zero = _SeqSystem([[]])
    with pytest.raises(CameraDiscoveryCancelled):
        wait_for_camera_by_id(sys_zero, "DEV_000F315B9CE1", cancel_event=pre_set)
    assert sys_zero.polls == 0

    for bad_timeout in (float("nan"), float("inf"), float("-inf"), -0.1, True, False):
        with pytest.raises(ValueError, match="timeout_s"):
            wait_for_cameras_by_id(sys_zero, ["DEV_1"], timeout_s=bad_timeout)  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="timeout_s"):
            poll_camera_list(sys_zero, timeout_s=bad_timeout)  # type: ignore[arg-type]
    for bad_interval in (float("nan"), float("inf"), float("-inf"), 0.0, -0.5, True, False):
        with pytest.raises(ValueError, match="poll_interval_s"):
            wait_for_camera_by_id(sys_zero, "DEV_1", poll_interval_s=bad_interval)  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="poll_interval_s"):
            poll_camera_list(sys_zero, poll_interval_s=bad_interval)  # type: ignore[arg-type]
    assert sys_zero.polls == 0

    event, waiting, sys_wait, caught = threading.Event(), threading.Event(), _SeqSystem([[], []]), []

    class _NotifyingCancel:
        def is_set(self):
            return event.is_set()

        def wait(self, timeout):
            waiting.set()
            return event.wait(timeout)

    def _run():
        try:
            wait_for_camera_by_id(
                sys_wait, "DEV_000F315B9CE1", timeout_s=10, poll_interval_s=1, cancel_event=_NotifyingCancel()
            )
        except CameraDiscoveryCancelled as exc:
            caught.append(exc)

    worker = threading.Thread(target=_run, daemon=True)
    worker.start()
    try:
        assert waiting.wait(timeout=5)
        event.set()
        worker.join(timeout=5)
        assert not worker.is_alive() and len(caught) == 1 and sys_wait.polls == 1
    finally:
        event.set()
        worker.join(timeout=5)


# =============================================================================
# 4. PR-15 Lab CLI Guards, Camera Characterize, Lab Validate & Import Boundaries
# =============================================================================

_SYNTHETIC_TOP_ID = "DEV_SYNTHETIC_TOP"
_SYNTHETIC_SIDE_ID = "DEV_SYNTHETIC_SIDE"


class _NativeEnum:
    def __init__(self, name: str) -> None:
        self.name = name


class _CharFeature(FakeFeature):
    def __init__(self, value, *, minimum=0, maximum=100, increment=1, entries=("Off", "Once", "Continuous")) -> None:
        super().__init__(value, (minimum, maximum), increment, unit="us", entries=entries)

    def get(self):
        return _NativeEnum(self.value) if isinstance(self.value, str) and self.value in {"Off", "Once"} else self.value

    def set(self, value) -> None:
        self.value = value.name if isinstance(value, _NativeEnum) else value


class _DynamicOffsetFeature(_CharFeature):
    def __init__(self, cam, dim_name: str, max_name: str, value: int = 0, *, minimum: int = 0, increment: int = 1):
        super().__init__(value, minimum=minimum, maximum=0, increment=increment)
        self.camera, self.dim_name, self.max_name = cam, dim_name, max_name

    def get_range(self):
        hi = max(
            self.bounds[0],
            int(self.camera.features[self.max_name].value) - int(self.camera.features[self.dim_name].value),
        )
        return self.bounds[0], hi

    def set(self, value) -> None:
        lo, hi = self.get_range()
        if not lo <= int(value) <= hi:
            raise ValueError(f"offset {value} outside dynamic range [{lo}, {hi}]")
        self.value = int(value)


class _CharCamera(FakeDevice):
    def __init__(
        self,
        *,
        with_roi: bool = False,
        width_max: int = 640,
        height_max: int = 480,
        width: int | None = None,
        height: int | None = None,
        offset_x: int = 0,
        offset_y: int = 0,
        increment: int = 1,
        offset_min: int = 0,
    ) -> None:
        feats: dict[str, FakeFeature] = {
            "AcquisitionMode": _CharFeature("Continuous"),
            "TriggerMode": _CharFeature("Off"),
            "Gain": _CharFeature(4.0, minimum=0, maximum=10, increment=1),
            "ExposureTime": _CharFeature(2000.0, minimum=100, maximum=10000, increment=100),
            "GainAuto": _CharFeature("Continuous"),
            "ExposureAuto": _CharFeature("Once"),
            "AcquisitionFrameRate": _CharFeature(30.0),
        }
        super().__init__(feats, device_id="FAKE-CAMERA")
        if with_roi:
            w = width_max if width is None else width
            h = height_max if height is None else height
            self.features.update(
                {
                    "Width": _CharFeature(w, minimum=increment, maximum=width_max, increment=increment),
                    "Height": _CharFeature(h, minimum=increment, maximum=height_max, increment=increment),
                    "WidthMax": _CharFeature(width_max),
                    "HeightMax": _CharFeature(height_max),
                    "BinningHorizontal": _CharFeature(1),
                    "BinningVertical": _CharFeature(1),
                    "AcquisitionFrameRateEnable": _CharFeature("Off", entries=("Off", "On")),
                }
            )
            self.features["OffsetX"] = _DynamicOffsetFeature(
                self, "Width", "WidthMax", offset_x, minimum=offset_min, increment=increment
            )
            self.features["OffsetY"] = _DynamicOffsetFeature(
                self, "Height", "HeightMax", offset_y, minimum=offset_min, increment=increment
            )
            rate = _CharFeature(30.0, minimum=1.0, maximum=120.0, increment=1.0)
            rate.get_range = lambda: (1.0, 60.0 if self.features["Height"].value > 240 else 120.0)  # type: ignore[method-assign]
            self.features["AcquisitionFrameRate"] = rate

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return None

    def get_model(self) -> str:
        return "Fake"


class _FakeVmbCtx:
    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return None

    @classmethod
    def get_instance(cls):
        return cls()


def _bind_char_cam(monkeypatch, cam: _CharCamera) -> _CharCamera:
    monkeypatch.setitem(sys.modules, "vmbpy", SimpleNamespace(VmbSystem=_FakeVmbCtx))
    monkeypatch.setattr(characterize, "wait_for_cameras_by_id", lambda *_a, **_k: {"FAKE-CAMERA": cam})
    return cam


def test_no_private_lab_camera_ids_are_hardcoded_in_vimba_tools():
    assert vimba_top.APPROVED_CAMERA_ID is None and vimba_side.APPROVED_CAMERA_ID is None
    for module in (vimba_top, vimba_side, vimba_postrun, characterize, camera_lab_validate):
        assert "DEV_000F" not in Path(module.__file__).read_text(encoding="utf-8")


def test_centered_roi_sub_roi_dynamic_offsets_and_nonzero_minimum():
    # Sub-ROI with and without WidthMax/HeightMax never computes negative offsets.
    for with_max in (True, False):
        feats = {
            "BinningHorizontal": _CharFeature(1, minimum=1, maximum=4),
            "BinningVertical": _CharFeature(1, minimum=1, maximum=4),
            "OffsetX": _CharFeature(100, minimum=0, maximum=1276, increment=2),
            "OffsetY": _CharFeature(50, minimum=0, maximum=948, increment=2),
        }
        if with_max:
            feats["WidthMax"], feats["HeightMax"] = _CharFeature(1292), _CharFeature(964)
        cam = FakeDevice(feats)
        roi = characterize._centered_roi(cam, ROI(640, 480, 100, 50), 1292, 480)
        if with_max:
            assert roi == ROI(1292, 480, 0, 242)
            with pytest.raises(ValueError, match="exceeds sensor width"):
                characterize._centered_roi(cam, ROI(640, 480, 100, 50), 2000, 480)
        else:
            assert roi.offset_x >= 0 and roi.offset_y >= 0

    # Dynamic GenICam SFNC offset ranges [min, DimMax - Dim] from full, partial, and nonzero-min sensors.
    cam_full = _CharCamera(with_roi=True, width_max=1292, height_max=964, increment=2)
    assert cam_full.features["OffsetX"].get_range() == (0, 0) and cam_full.features["OffsetY"].get_range() == (0, 0)
    for target, expected in ((ROI(1292, 480, 0, 242), ROI(1292, 480, 0, 242)),):
        roi_strip = characterize._centered_roi(cam_full, read_roi(cam_full), target.width, target.height)
        assert roi_strip == expected
        apply_roi(cam_full, roi_strip)
        assert read_roi(cam_full) == expected
    apply_roi(cam_full, ROI(1292, 964, 0, 0))
    roi_center = characterize._centered_roi(cam_full, read_roi(cam_full), 640, 480)
    assert roi_center == ROI(640, 480, 326, 242)
    apply_roi(cam_full, roi_center)
    assert read_roi(cam_full) == roi_center

    cam_partial = _CharCamera(
        with_roi=True, width_max=1292, height_max=964, width=1292, height=720, offset_y=122, increment=2
    )
    assert cam_partial.features["OffsetY"].get_range() == (0, 244)
    roi_narrow = characterize._centered_roi(cam_partial, read_roi(cam_partial), 1292, 240)
    assert roi_narrow == ROI(1292, 240, 0, 362)
    apply_roi(cam_partial, roi_narrow)
    assert read_roi(cam_partial) == roi_narrow

    cam_min = _CharCamera(with_roi=True, width_max=100, height_max=100, increment=2, offset_min=4)
    assert characterize._centered_roi(cam_min, read_roi(cam_min), 48, 48) == ROI(48, 48, 26, 26)


def test_auto_once_disables_auto_before_manual_restore_and_simultaneous_stop_resilience(monkeypatch):
    # 1. ExposureAuto='Off' must precede restoring ExposureTime on locked GenICam cameras.
    cam = _CharCamera()
    cam.features["ExposureAuto"] = _CharFeature("Off")
    cam.features["GainAuto"] = _CharFeature("Off")
    write_order: list[tuple[str, object]] = []
    for name in ("ExposureAuto", "GainAuto", "ExposureTime", "Gain"):
        feat = cam.features[name]
        orig_set = feat.set

        def _guarded(val, _n=name, _orig=orig_set):
            if _n == "ExposureTime" and cam.features["ExposureAuto"].value != "Off":
                raise RuntimeError("ExposureTime locked while ExposureAuto active")
            if _n == "Gain" and cam.features["GainAuto"].value != "Off":
                raise RuntimeError("Gain locked while GainAuto active")
            write_order.append((_n, val))
            _orig(val)

        feat.set = _guarded  # type: ignore[method-assign]

    _bind_char_cam(monkeypatch, cam)
    monkeypatch.setattr(
        characterize, "_capture", lambda *_a, **_k: ([np.zeros((2, 2), dtype=np.uint8)], [0.0, 0.1], [1, 2], 0)
    )
    monkeypatch.setattr(characterize, "analyze_frames", lambda *_a, **_k: {})
    monkeypatch.setattr(characterize, "frame_timing_metrics", lambda *_a: SimpleNamespace(__dict__={}))
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "camera_characterize",
            "--camera-id",
            "FAKE-CAMERA",
            "--auto-once",
            "exposure",
            "--authorize-settings-changes",
            "--frames",
            "1",
        ],
    )
    assert characterize.main() == 0
    assert cam.features["ExposureAuto"].value == "Off" and cam.features["ExposureTime"].value == 2000.0
    after_once = write_order[write_order.index(("ExposureAuto", "Once")) + 1 :]
    assert after_once.index(("ExposureAuto", "Off")) < after_once.index(("ExposureTime", 2000.0))

    # 2. _capture_simultaneous stops cam1 even if stopping cam2 raises.
    class _DualCam:
        def __init__(self, cid: str, *, fail_stop: bool = False):
            self._id, self.fail_stop, self.stopped = cid, fail_stop, False

        def get_id(self) -> str:
            return self._id

        def start_streaming(self, _handler, buffer_count=5):
            pass

        def stop_streaming(self):
            self.stopped = True
            if self.fail_stop:
                raise RuntimeError("cam2 stop_streaming failed")

    c1, c2 = _DualCam("CAM1"), _DualCam("CAM2", fail_stop=True)
    monkeypatch.setitem(sys.modules, "vmbpy", SimpleNamespace(FrameStatus=SimpleNamespace(Complete=0)))
    monkeypatch.setattr(characterize.threading.Event, "wait", lambda _s, _t=None: True)
    with pytest.raises(RuntimeError, match="cam2 stop_streaming failed"):
        characterize._capture_simultaneous([c1, c2], 0.01)
    assert c1.stopped and c2.stopped


def test_characterize_roi_error_uint16_autoscaling_nested_output_and_nonfinite_rejection(monkeypatch, tmp_path):
    # 1. Enum FrameRateEnable restored and error JSON written when ROI stream capture raises.
    roi_cam = _bind_char_cam(monkeypatch, _CharCamera(with_roi=True))
    monkeypatch.setattr(characterize, "_capture", lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("stream boom")))
    roi_out = tmp_path / "roi.json"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "camera_characterize",
            "--camera-id",
            "FAKE-CAMERA",
            "--stream-test",
            "--roi",
            "320x240",
            "--authorize-settings-changes",
            "--maximize-frame-rate-for-roi",
            "--output",
            str(roi_out),
        ],
    )
    with pytest.raises(RuntimeError, match="stream boom"):
        characterize.main()
    assert roi_cam.features["AcquisitionFrameRateEnable"].value == "Off"
    assert "stream boom" in json.loads(roi_out.read_text(encoding="utf-8"))["error"]

    # 2. Saturation threshold defaults to None and autoscales uint16 + nested output path created on read-only success.
    _bind_char_cam(monkeypatch, _CharCamera())
    observed: list[float | None] = []
    real_analyze = characterize.analyze_frames
    monkeypatch.setattr(
        characterize,
        "analyze_frames",
        lambda *a, **kw: (observed.append(kw.get("saturation_threshold")), real_analyze(*a, **kw))[1],
    )
    u16 = [np.full((4, 4), 300, dtype=np.uint16), np.full((4, 4), 300, dtype=np.uint16)]
    monkeypatch.setattr(characterize, "_capture", lambda *_a, **_k: (u16, [0.0, 0.1], [1, 2], 0))
    u16_out = tmp_path / "uint16-sweep.json"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "camera_characterize",
            "--camera-id",
            "FAKE-CAMERA",
            "--quality-sweep",
            "--authorize-settings-changes",
            "--gain-values",
            "5",
            "--exposure-values-us",
            "2100",
            "--frames",
            "2",
            "--output",
            str(u16_out),
        ],
    )
    assert characterize.main() == 0 and observed == [None]
    assert json.loads(u16_out.read_text(encoding="utf-8"))["measurements"][0]["image"]["near_saturated_fraction"] == 0.0

    nested = tmp_path / "nested" / "subdir" / "readonly-report.json"
    monkeypatch.setattr(sys, "argv", ["camera_characterize", "--camera-id", "FAKE-CAMERA", "--output", str(nested)])
    assert characterize.main() == 0 and nested.is_file()
    saved = json.loads(nested.read_text(encoding="utf-8"))
    assert saved["mode"] == "read-only" and saved["acquisition_started"] is False

    # 3. Non-finite CLI thresholds rejected upfront before touching VmbSystem or discovery.
    monkeypatch.setitem(
        sys.modules,
        "vmbpy",
        SimpleNamespace(
            VmbSystem=SimpleNamespace(get_instance=lambda: (_ for _ in ()).throw(AssertionError("opened VmbSystem")))
        ),
    )
    monkeypatch.setattr(
        characterize, "wait_for_cameras_by_id", lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("ran discovery"))
    )
    for flag in ("--saturation-threshold", "--near-zero-threshold"):
        for raw_val in ("nan", "inf", "-inf"):
            monkeypatch.setattr(sys, "argv", ["camera_characterize", "--camera-id", "FAKE-CAMERA", flag, raw_val])
            with pytest.raises(SystemExit) as exc:
                characterize.main()
            assert exc.value.code == 2


def test_lab_validate_summary_and_vmbsystem_exit_truthfulness(tmp_path: Path, monkeypatch):
    base_rep = {
        "timestamp": "2026-12-05T00:00:00Z",
        "repository_sha": "deadbeef",
        "requested_cameras": [{"id": "CAM_A", "label": "Top"}],
        "stages": {"characterization": {"status": "PASS", "exit_code": 0}},
        "resources": {"camera_closes": {}, "vmbsystem_exit": "PASS"},
        "settings_modified": True,
        "exit_code": 0,
    }
    md_mod = build_summary(base_rep)
    assert (
        "No camera feature settings were modified" not in md_mod and "Camera feature settings were modified" in md_mod
    )
    assert "No camera feature settings were modified by the baseline." in build_summary(
        {**base_rep, "settings_modified": False}
    )

    # 1. Failing VmbSystem.__exit__ marks vmbsystem_exit as FAIL:.
    class _FailExitSys:
        def __enter__(self):
            return self

        def __exit__(self, *_a):
            raise RuntimeError("simulated VmbSystem.__exit__ failure")

        def get_all_cameras(self):
            return []

    out1 = tmp_path / "fail_exit"
    out1.mkdir()
    monkeypatch.setattr(
        camera_lab_validate,
        "wait_for_cameras_by_id",
        lambda *_a, **_k: (_ for _ in ()).throw(CameraNotFoundError(("MISSING_CAM",), 0.0, ())),
    )
    with pytest.raises(RuntimeError, match="VmbSystem.__exit__"):
        run_baseline(
            [("MISSING_CAM", "Top")],
            out1,
            1.0,
            environment_reporter=lambda: {"python": "3.12.8", "vmbpy": "1.2.2"},
            vmb_system_factory=_FailExitSys,
        )
    s1 = json.loads((out1 / "summary.json").read_text(encoding="utf-8"))
    assert s1["resources"]["vmbsystem_exit"].startswith("FAIL:") and s1["exit_code"] == 1

    # 2. Body exception with healthy VmbSystem.__exit__ preserves vmbsystem_exit == PASS.
    class _HealthyExitSys:
        exited = False

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            self.exited = True
            return False

        def get_all_cameras(self):
            return []

    out2, healthy = tmp_path / "body_err", _HealthyExitSys()
    out2.mkdir()
    real_write = camera_lab_validate._write_json
    monkeypatch.setattr(
        camera_lab_validate,
        "discover_exact",
        lambda _s, req: {
            "status": "FAIL",
            "requested_ids": req,
            "time_to_discovery_seconds": {},
            "visible_ids": [],
            "missing_ids": req,
            "elapsed_seconds": 0.0,
            "cameras": {},
        },
    )
    monkeypatch.setattr(
        camera_lab_validate,
        "_write_json",
        lambda p, d: (
            (_ for _ in ()).throw(OSError("simulated discovery.json write failure"))
            if p.name == "discovery.json"
            else real_write(p, d)
        ),
    )
    with pytest.raises(OSError, match="simulated discovery.json write failure"):
        run_baseline(
            [("MISSING_CAM", "Top")],
            out2,
            1.0,
            environment_reporter=lambda: {"python": "3.12.8", "vmbpy": "1.2.2"},
            vmb_system_factory=lambda: healthy,
        )
    s2 = json.loads((out2 / "summary.json").read_text(encoding="utf-8"))
    assert healthy.exited and s2["resources"]["vmbsystem_exit"] == "PASS" and s2["exit_code"] == 1
    assert "simulated discovery.json write failure" in s2["error"]


class _DiagCamera:
    def __init__(
        self,
        camera_id: str,
        *,
        mode: str = "Continuous",
        trigger: str = "Off",
        frame_count: int = 10,
        fail_start: bool = False,
        fail_metadata: bool = False,
        fail_requeue: bool = False,
        fail_exit: bool = False,
        postrun_features: dict[str, object] | None = None,
    ) -> None:
        self.camera_id, self.mode, self.trigger, self.frame_count = camera_id, mode, trigger, frame_count
        self.fail_start, self.fail_metadata, self.fail_requeue, self.fail_exit = (
            fail_start,
            fail_metadata,
            fail_requeue,
            fail_exit,
        )
        self._postrun = postrun_features
        self.entered = self.exited = False
        self.start_calls = self.stop_calls = 0
        self.requeued: list[int] = []
        self.buffer_counts: list[int] = []

    def __enter__(self):
        self.entered = True
        return self

    def __exit__(self, *_a):
        self.exited = True
        if self.fail_exit:
            raise RuntimeError("camera close failed")
        return False

    def get_id(self) -> str:
        return self.camera_id

    def get_model(self) -> str:
        return "Fake Mako"

    def get_feature_by_name(self, name: str) -> FakeFeature:
        if self._postrun is not None:
            if name not in self._postrun:
                raise KeyError(name)
            return FakeFeature(self._postrun[name], bounds=(0.4, 2.4), writable=True)
        return FakeFeature(self.mode if name == "AcquisitionMode" else self.trigger if name == "TriggerMode" else "10")

    def start_streaming(self, *, handler, buffer_count: int) -> None:
        self.start_calls += 1
        self.buffer_counts.append(buffer_count)
        if self.fail_start:
            raise RuntimeError("stream start failed")
        for idx in range(self.frame_count):
            frame = SimpleNamespace(
                index=idx,
                get_status=lambda: "Complete",
                get_width=(
                    (lambda: (_ for _ in ()).throw(RuntimeError("frame metadata unavailable")))
                    if self.fail_metadata
                    else (lambda: 8)
                ),
                get_height=lambda: 8,
                get_pixel_format=lambda: "Mono8",
                get_id=lambda _i=idx: _i,
                get_timestamp=lambda _i=idx: _i * 1000,
                as_numpy_ndarray=lambda: np.arange(64, dtype=np.uint8).reshape(8, 8),
            )
            handler(self, None, frame)

    def stop_streaming(self) -> None:
        self.stop_calls += 1

    def queue_frame(self, frame) -> None:
        self.requeued.append(frame.index)
        if self.fail_requeue:
            raise RuntimeError("frame requeue failed")


class _DiagSystem:
    def __init__(self, cam: _DiagCamera | None) -> None:
        self.camera, self.entered, self.exited, self.requested_ids = cam, False, False, []

    def __enter__(self):
        self.entered = True
        return self

    def __exit__(self, *_a):
        self.exited = True
        return False

    def get_version(self) -> str:
        return "fake-vmbc"

    def get_camera_by_id(self, camera_id: str) -> _DiagCamera:
        self.requested_ids.append(camera_id)
        if self.camera is None:
            raise RuntimeError("approved camera unavailable")
        return self.camera


def _install_diag_sdk(monkeypatch, cam: _DiagCamera | None) -> _DiagSystem:
    system = _DiagSystem(cam)
    sdk = ModuleType("vmbpy")
    sdk.FrameStatus = SimpleNamespace(Complete="Complete")  # type: ignore[attr-defined]
    sdk.VmbSystem = SimpleNamespace(get_instance=lambda: system)  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "vmbpy", sdk)
    monkeypatch.setattr(stream_diagnostic, "version", lambda _n: "fake-vmbpy")
    ticks = count()
    monkeypatch.setattr(
        stream_diagnostic, "time", SimpleNamespace(monotonic=lambda: next(ticks) / 1000, sleep=lambda _s: None)
    )
    return system


def test_vimba_stream_diagnostics_approved_id_nonpassive_failures_deadline_and_postrun(monkeypatch, capsys):
    def _run(launcher, cid: str) -> int:
        monkeypatch.setattr(sys, "argv", ["camera-diagnostic", "--camera-id", cid])
        return launcher.main()

    # 1. Approved camera streams cleanly; wrong ID fails with exit 2 before importing vmbpy; SDK mismatch/missing fail cleanly.
    for launcher, cid, label, wrong in (
        (vimba_top, _SYNTHETIC_TOP_ID, "Top", _SYNTHETIC_SIDE_ID),
        (vimba_side, _SYNTHETIC_SIDE_ID, "Side", _SYNTHETIC_TOP_ID),
    ):
        monkeypatch.setattr(launcher, "APPROVED_CAMERA_ID", cid)
        cam = _DiagCamera(cid)
        sys_ok = _install_diag_sdk(monkeypatch, cam)
        assert _run(launcher, cid) == 0 and sys_ok.requested_ids == [cid]
        assert sys_ok.entered and sys_ok.exited and cam.entered and cam.exited
        assert cam.start_calls == 1 and cam.stop_calls == 1
        assert cam.buffer_counts == [stream_diagnostic.FRAME_BUFFER_COUNT]
        assert cam.requeued == list(range(stream_diagnostic.TARGET_COMPLETE_FRAMES))
        assert f"RESULT: PASS — {label} camera streaming path only" in capsys.readouterr().out

        monkeypatch.delitem(sys.modules, "vmbpy", raising=False)
        with pytest.raises(SystemExit) as err:
            _run(launcher, wrong)
        assert err.value.code == 2 and "vmbpy" not in sys.modules

        bad_cam = _DiagCamera("different-sdk-camera-id")
        sys_mis = _install_diag_sdk(monkeypatch, bad_cam)
        assert _run(launcher, cid) == 1 and sys_mis.exited and not bad_cam.entered and bad_cam.start_calls == 0
        sys_none = _install_diag_sdk(monkeypatch, None)
        assert _run(launcher, cid) == 1 and sys_none.requested_ids == [cid] and sys_none.exited

    # 2. Non-passive settings refuse streaming (exit 2); start/callback/requeue/close errors & deadline stop cleanly.
    for mode, trigger in (("SingleFrame", "Off"), ("Continuous", "On")):
        cam = _DiagCamera(_SYNTHETIC_TOP_ID, mode=mode, trigger=trigger)
        sys_np = _install_diag_sdk(monkeypatch, cam)
        assert _run(vimba_top, _SYNTHETIC_TOP_ID) == 2 and sys_np.exited and cam.exited and cam.start_calls == 0
        assert "RESULT: NOT RUN" in capsys.readouterr().out

    for failure in ("start", "callback", "requeue", "close"):
        cam = _DiagCamera(
            _SYNTHETIC_TOP_ID,
            fail_start=failure == "start",
            fail_metadata=failure == "callback",
            fail_requeue=failure == "requeue",
            fail_exit=failure == "close",
        )
        sys_f = _install_diag_sdk(monkeypatch, cam)
        assert _run(vimba_top, _SYNTHETIC_TOP_ID) == 1 and sys_f.exited and cam.exited and cam.stop_calls == 1
        assert "RESULT: FAIL" in capsys.readouterr().out

    cam_empty = _DiagCamera(_SYNTHETIC_SIDE_ID, frame_count=0)
    sys_dl = _install_diag_sdk(monkeypatch, cam_empty)
    with monkeypatch.context() as mp:
        mp.setattr(stream_diagnostic, "MAX_ACQUISITION_SECONDS", 0.0)
        assert (
            _run(vimba_side, _SYNTHETIC_SIDE_ID) == 1
            and cam_empty.stop_calls == 1
            and cam_empty.exited
            and sys_dl.exited
        )

    with monkeypatch.context() as mp:
        mp.delitem(sys.modules, "vmbpy", raising=False)
        mp.setattr(stream_diagnostic, "MAX_ACQUISITION_SECONDS", float("nan"))
        with pytest.raises(ValueError, match="MAX_ACQUISITION_SECONDS"):
            _run(vimba_top, _SYNTHETIC_TOP_ID)
        assert "vmbpy" not in sys.modules

    # 3. b4 postrun runs read-only with fake SDK and prints MATCH comparison.
    post_cam = _DiagCamera(
        _SYNTHETIC_TOP_ID,
        postrun_features={
            "AcquisitionMode": "Continuous",
            "TriggerMode": "Off",
            "ExposureTime": 16955.0,
            "Gain": 30.0,
            "PixelFormat": "Mono8",
            "Width": 1292,
            "Height": 964,
            "AcquisitionFrameRate": 30.335204,
            "ExposureAuto": "Off",
            "GainAuto": "Off",
            "Gamma": 1.0,
        },
    )
    post_sys = _install_diag_sdk(monkeypatch, post_cam)
    monkeypatch.setattr(vimba_postrun, "version", lambda _n: "fake-vmbpy")
    monkeypatch.setattr(vimba_postrun.time, "sleep", lambda _s: None)
    assert vimba_postrun.main(["--camera-id", f"{_SYNTHETIC_TOP_ID}=Top", "--discovery-wait", "0"]) == 0
    out = capsys.readouterr().out
    assert f"Top ({_SYNTHETIC_TOP_ID})" in out and "comparison=MATCH" in out
    assert post_sys.entered and post_sys.exited and post_cam.entered and post_cam.exited


def test_cli_launchers_and_vmbpy_adapter_import_boundaries_in_single_batched_subprocess() -> None:
    """Single pure subprocess checking CLI launcher import/--help guards AND hardware.camera VmbPy adapter boundaries."""
    script = textwrap.dedent(
        """
        import contextlib, importlib, importlib.abc, importlib.util, io, runpy, sys, types
        from pathlib import Path

        # Phase 1: CLI launchers must not import vmbpy or numpy on import / --help / missing --camera-id.
        import tools.vimba_b2_top_stream
        import tools.vimba_b3_side_stream
        import tools.vimba_b4_postrun_settings
        import tools._vimba_stream_diagnostic
        assert "vmbpy" not in sys.modules and "numpy" not in sys.modules

        tools_dir = Path("tools").resolve()
        if str(tools_dir) not in sys.path:
            sys.path.insert(0, str(tools_dir))

        def run_cli(fn, argv):
            out, err, old = io.StringIO(), io.StringIO(), sys.argv[:]
            sys.argv = argv
            try:
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    try:
                        fn()
                    except SystemExit as exc:
                        return exc.code, out.getvalue(), err.getvalue()
            finally:
                sys.argv = old
            raise AssertionError(f"Expected SystemExit for {argv!r}")

        b4 = str(tools_dir / "vimba_b4_postrun_settings.py")
        code, _o, err = run_cli(lambda: runpy.run_path(b4, run_name="__main__"), [b4])
        assert code == 2 and "--camera-id" in err, (code, err)

        for mod_name, flag in (
            ("tools.vimba_b2_top_stream", "--camera-id"),
            ("tools.vimba_b3_side_stream", "--camera-id"),
            ("tools.vimba_b4_postrun_settings", "--camera-id"),
            ("tools.camera_characterize", "--camera-id"),
            ("tools.camera_lab_validate", "--camera"),
        ):
            sp = str(tools_dir / f"{mod_name.split('.', 1)[1]}.py")
            for mode_fn, arg0 in (
                (lambda p=sp: runpy.run_path(p, run_name="__main__"), sp),
                (lambda m=mod_name: runpy.run_module(m, run_name="__main__"), mod_name),
            ):
                code, out, _e = run_cli(mode_fn, [arg0, "--help"])
                assert code == 0 and flag in out, (mod_name, code, out)
        assert "vmbpy" not in sys.modules

        # Phase 2: hardware.camera VmbPy adapter import boundaries (present / VmbSystemError / ImportError / unexpected).
        base_meta = list(sys.meta_path)

        def reset():
            sys.meta_path[:] = base_meta
            for mod in ("hardware.camera", "vmbpy", "vmbpy.error"):
                sys.modules.pop(mod, None)

        reset()
        vmbpy = types.ModuleType("vmbpy")
        names = "COLOR_PIXEL_FORMATS MONO_PIXEL_FORMATS OPENCV_PIXEL_FORMATS Camera Frame FrameStatus PixelFormat Stream VmbCameraError VmbSystem VmbSystemError intersect_pixel_formats".split()
        for name in names:
            setattr(vmbpy, name, () if name.endswith("FORMATS") else type(name, (), {}))
        sys.modules["vmbpy"] = vmbpy
        mod = importlib.import_module("hardware.camera")
        assert mod.VIMBA_AVAILABLE and mod.VmbSystem is vmbpy.VmbSystem

        def install_vmbpy_error(exc):
            reset()
            class Loader:
                def create_module(self, spec): return None
                def exec_module(self, module): raise exc
            class Finder(importlib.abc.MetaPathFinder):
                def find_spec(self, fullname, path=None, target=None):
                    return importlib.util.spec_from_loader(fullname, Loader()) if fullname == "vmbpy" else None
            sys.meta_path.insert(0, Finder())

        class VmbSystemError(Exception): pass
        VmbSystemError.__module__ = "vmbpy.error"
        err_mod = types.ModuleType("vmbpy.error")
        err_mod.VmbSystemError = VmbSystemError
        for exc in (VmbSystemError("matching VmbC runtime unavailable"), ImportError("VmbPy is not installed")):
            install_vmbpy_error(exc)
            sys.modules["vmbpy.error"] = err_mod
            mod = importlib.import_module("hardware.camera")
            assert not mod.VIMBA_AVAILABLE and isinstance(mod.VIMBA_IMPORT_ERROR, type(exc))

        install_vmbpy_error(RuntimeError("unexpected adapter import defect"))
        try:
            importlib.import_module("hardware.camera")
        except RuntimeError as error:
            assert str(error) == "unexpected adapter import defect"
        else:
            raise AssertionError("Unexpected VmbPy import error was suppressed")
        """
    )
    result = subprocess.run(
        [sys.executable, "-c", script], cwd=REPOSITORY_ROOT, capture_output=True, text=True, timeout=30, check=False
    )
    assert result.returncode == 0, f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
