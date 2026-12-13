"""Numerical analysis helpers for offline and operator-supervised camera tests."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

import numpy as np


@dataclass(frozen=True)
class FrameTimingMetrics:
    count: int
    measured_fps: float | None
    mean_interval_ms: float | None
    std_interval_ms: float | None
    median_interval_ms: float | None
    p95_interval_ms: float | None
    p99_interval_ms: float | None
    max_interval_ms: float | None
    frame_id_gaps: int | None


def frame_timing_metrics(timestamps_s: Iterable[float], frame_ids: Iterable[int] | None = None) -> FrameTimingMetrics:
    timestamps = np.asarray(tuple(timestamps_s), dtype=np.float64)
    if timestamps.size < 2:
        return FrameTimingMetrics(int(timestamps.size), None, None, None, None, None, None, None, None)
    intervals = np.diff(timestamps) * 1000.0
    if np.any(~np.isfinite(intervals)) or np.any(intervals < 0):
        raise ValueError("timestamps must be finite and nondecreasing")
    gaps = None
    if frame_ids is not None:
        ids = np.asarray(tuple(frame_ids), dtype=np.int64)
        if ids.size != timestamps.size:
            raise ValueError("frame_ids and timestamps must have equal lengths")
        gaps = int(np.maximum(np.diff(ids) - 1, 0).sum())
    mean = float(intervals.mean())
    return FrameTimingMetrics(
        count=int(timestamps.size),
        measured_fps=(1000.0 / mean if mean > 0 else None),
        mean_interval_ms=mean,
        std_interval_ms=float(intervals.std()),
        median_interval_ms=float(np.median(intervals)),
        p95_interval_ms=float(np.percentile(intervals, 95)),
        p99_interval_ms=float(np.percentile(intervals, 99)),
        max_interval_ms=float(intervals.max()),
        frame_id_gaps=gaps,
    )


def _region(frame_shape: tuple[int, ...], region: tuple[int, int, int, int] | None) -> tuple[slice, slice]:
    if len(frame_shape) < 2:
        raise ValueError("frames must have at least two dimensions")
    height, width = frame_shape[:2]
    if region is None:
        return slice(0, height), slice(0, width)
    x, y, w, h = region
    if x < 0 or y < 0 or w <= 0 or h <= 0 or x + w > width or y + h > height:
        raise ValueError(f"ROI {region} is outside frame bounds {width}x{height}")
    return slice(y, y + h), slice(x, x + w)


def _default_saturation_threshold(dtype: np.dtype, bit_depth: int | None) -> float:
    if bit_depth is not None:
        if isinstance(bit_depth, bool) or not isinstance(bit_depth, int) or not 1 <= bit_depth <= 32:
            raise ValueError("bit_depth must be an integer between 1 and 32")
        if bit_depth == 8:
            return 250.0
        return float((1 << bit_depth) - 1) * (250.0 / 255.0)
    if dtype == np.uint8:
        return 250.0
    if np.issubdtype(dtype, np.integer):
        return float(np.iinfo(dtype).max) * (250.0 / 255.0)
    return 250.0


def _to_2d_intensity(view: np.ndarray) -> np.ndarray:
    """Normalize a 2D or 3D (single/color channel) ROI view to a 2D scalar array."""
    if view.ndim == 2:
        return view
    if view.ndim == 3:
        channels = view.shape[2]
        if channels == 1:
            return view[..., 0]
        if channels == 3:
            return view.astype(np.float64, copy=False).mean(axis=2)
        if channels == 4:
            return view[..., :3].astype(np.float64, copy=False).mean(axis=2)
    raise ValueError(f"Unsupported frame view shape for 2D intensity analysis: {view.shape}")


def analyze_frames(
    frames: Iterable[np.ndarray],
    *,
    signal_roi: tuple[int, int, int, int] | None = None,
    background_roi: tuple[int, int, int, int] | None = None,
    saturation_threshold: float | None = None,
    near_zero_threshold: float = 2.0,
    centroid: bool = False,
    bit_depth: int | None = None,
) -> dict[str, float | int | None]:
    """Compute temporal intensity/noise, clipping, contrast, and optional centroid metrics."""
    # Retain source frame dtype to keep a 200–500 frame Mono8 run bounded in
    # memory; NumPy performs reductions in floating point without a full-size
    # float64 copy of the entire acquisition stack.
    stack = np.asarray(tuple(np.asarray(frame) for frame in frames))
    if stack.ndim not in (3, 4) or stack.shape[0] == 0 or stack.size == 0:
        raise ValueError("at least one non-empty 2D frame is required")
    if stack.ndim == 4:
        channels = stack.shape[3]
        if channels == 1:
            # Zero-copy view for VmbPy (H, W, 1) Mono8/Mono16 frames.
            stack = stack[..., 0]
        elif channels == 4:
            # Exclude alpha channel from intensity/saturation reductions.
            stack = stack[..., :3]
        elif channels != 3:
            raise ValueError(f"Unsupported frame channel count: {channels}")
    if np.any(~np.isfinite(stack)):
        raise ValueError("frames must contain only finite values")
    effective_saturation = (
        _default_saturation_threshold(stack.dtype, bit_depth)
        if saturation_threshold is None
        else float(saturation_threshold)
    )
    if (
        isinstance(saturation_threshold, bool)
        or isinstance(near_zero_threshold, bool)
        or not np.isfinite(effective_saturation)
        or not np.isfinite(near_zero_threshold)
    ):
        raise ValueError("intensity thresholds must be finite")
    sy, sx = _region(stack.shape[1:], signal_roi)
    signal = stack[:, sy, sx]
    mean_img = float(signal.mean())
    sigma_img = float(signal.std(axis=0, ddof=0).mean())
    temporal_snr = mean_img / sigma_img if sigma_img > 0 else None
    result: dict[str, float | int | None] = {
        "frame_count": int(stack.shape[0]),
        "mean_intensity": mean_img,
        "median_intensity": float(np.median(signal)),
        "temporal_sigma": sigma_img,
        "coefficient_of_variation": sigma_img / abs(mean_img) if mean_img else None,
        "temporal_snr": temporal_snr,
        "near_zero_fraction": float(np.mean(signal <= near_zero_threshold)),
        "near_saturated_fraction": float(np.mean(signal >= effective_saturation)),
        "full_frame_temporal_sigma": float(stack.std(axis=0, ddof=0).mean()),
    }
    if background_roi is not None:
        by, bx = _region(stack.shape[1:], background_roi)
        background = stack[:, by, bx]
        bg_mean = float(background.mean())
        bg_sigma = float(background.std(axis=0, ddof=0).mean())
        result["background_mean"] = bg_mean
        result["background_temporal_sigma"] = bg_sigma
        result["signal_background_contrast"] = mean_img - bg_mean
        result["signal_background_ratio"] = mean_img / bg_mean if bg_mean != 0 else None
    if centroid:
        centroids = []
        integrated = []
        yy, xx = np.mgrid[sy, sx]
        for frame in stack:
            view_2d = _to_2d_intensity(frame[sy, sx])
            if view_2d.shape != xx.shape or view_2d.shape != yy.shape:
                raise ValueError(
                    f"Normalized 2D centroid view shape {view_2d.shape} does not match grid shape {xx.shape}"
                )
            weights = np.maximum(view_2d - float(view_2d.min()), 0.0)
            total = float(weights.sum())
            integrated.append(float(view_2d.sum()))
            centroids.append(
                (None, None)
                if total == 0
                else (float((xx * weights).sum() / total), float((yy * weights).sum() / total))
            )
        valid = np.asarray([c for c in centroids if c[0] is not None], dtype=np.float64)
        result["centroid_mean_x"] = float(valid[:, 0].mean()) if valid.size else None
        result["centroid_mean_y"] = float(valid[:, 1].mean()) if valid.size else None
        result["centroid_sigma_x"] = float(valid[:, 0].std()) if valid.size else None
        result["centroid_sigma_y"] = float(valid[:, 1].std()) if valid.size else None
        result["integrated_signal_mean"] = float(np.mean(integrated))
        result["integrated_signal_sigma"] = float(np.std(integrated))
    return result
