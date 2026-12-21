"""Zero-Qt camera frame analysis, capabilities/ROI, and exact-ID discovery tests."""

from __future__ import annotations

import gc
import json
import threading
import tracemalloc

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
