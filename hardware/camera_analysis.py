"""Numerical analysis helpers for offline and operator-supervised camera tests."""

from __future__ import annotations

import math
from collections.abc import Iterable
from dataclasses import dataclass, replace
from typing import TypedDict, Unpack

import numpy as np

_HISTOGRAM_BINS: dict[type[np.generic], int] = {
    np.uint8: 256,
    np.uint16: 65536,
}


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
        if isinstance(bit_depth, (bool, np.bool_)) or not isinstance(bit_depth, int) or not 1 <= bit_depth <= 32:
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
            return view.mean(axis=2, dtype=np.float64)
        if channels == 4:
            return view[..., :3].mean(axis=2, dtype=np.float64)
    raise ValueError(f"Unsupported frame view shape for 2D intensity analysis: {view.shape}")


def _normalize_channel_view(frame: np.ndarray) -> np.ndarray:
    """Normalize supported 2D/3D channel layouts and enforce finiteness on non-integer frames."""
    if frame.ndim == 3:
        channels = frame.shape[2]
        if channels == 1:
            # Zero-copy view for VmbPy (H, W, 1) Mono8/Mono16 frames.
            view = frame[..., 0]
        elif channels == 4:
            # Exclude alpha channel from intensity, clipping, and centroid reductions.
            view = frame[..., :3]
        elif channels == 3:
            view = frame
        else:
            raise ValueError(f"Unsupported frame channel count: {channels}")
    else:
        view = frame
    if not np.issubdtype(view.dtype, np.integer) and not np.all(np.isfinite(view)):
        raise ValueError("frames must contain only finite values")
    return view


def _validate_first_frame(raw_frame: np.ndarray | None) -> tuple[tuple[int, ...], np.ndarray]:
    if raw_frame is None:
        raise ValueError("at least one non-empty 2D frame is required")
    arr = np.asarray(raw_frame)
    if arr.ndim not in (2, 3) or arr.size == 0:
        raise ValueError("at least one non-empty 2D frame is required")
    return arr.shape, _normalize_channel_view(arr)


def _validate_next_frame(raw_frame: np.ndarray, expected_shape: tuple[int, ...]) -> np.ndarray:
    arr = np.asarray(raw_frame)
    if arr.shape != expected_shape:
        raise ValueError(f"All frames must share the same shape; expected {expected_shape}, got {arr.shape}")
    return _normalize_channel_view(arr)


def _resolve_thresholds(
    dtype: np.dtype,
    saturation_threshold: float | None,
    near_zero_threshold: float,
    bit_depth: int | None,
) -> tuple[float, float]:
    effective_saturation = (
        _default_saturation_threshold(dtype, bit_depth) if saturation_threshold is None else float(saturation_threshold)
    )
    near_zero = float(near_zero_threshold)
    if (
        isinstance(saturation_threshold, (bool, np.bool_))
        or isinstance(near_zero_threshold, (bool, np.bool_))
        or not np.isfinite(effective_saturation)
        or not np.isfinite(near_zero)
    ):
        raise ValueError("intensity thresholds must be finite")
    return effective_saturation, near_zero


class _TemporalAccumulator:
    """One-pass shifted-sum accumulator for full-frame temporal mean and ddof=0 std."""

    __slots__ = ("_buf", "_ref", "_sum_d", "_sum_sq_d", "count")

    def __init__(self, first_view: np.ndarray) -> None:
        self._ref = first_view.copy()
        self._sum_d = np.zeros(first_view.shape, dtype=np.float64)
        self._sum_sq_d = np.zeros(first_view.shape, dtype=np.float64)
        self._buf = np.empty(first_view.shape, dtype=np.float64)
        self.count = 1

    def add(self, view: np.ndarray) -> None:
        np.subtract(view, self._ref, out=self._buf, dtype=np.float64)
        self._sum_d += self._buf
        np.multiply(self._buf, self._buf, out=self._buf)
        self._sum_sq_d += self._buf
        self.count += 1

    def finalize(self) -> tuple[np.ndarray, np.ndarray]:
        self._sum_d /= self.count
        self._sum_sq_d /= self.count
        np.square(self._sum_d, out=self._buf)
        self._sum_sq_d -= self._buf
        np.maximum(self._sum_sq_d, 0.0, out=self._sum_sq_d)
        np.sqrt(self._sum_sq_d, out=self._sum_sq_d)
        self._sum_d += self._ref
        return self._sum_d, self._sum_sq_d


def _exact_histogram_stats(
    hist: np.ndarray,
    near_zero_threshold: float,
    saturation_threshold: float,
) -> tuple[float, float, float]:
    total = int(hist.sum())
    cdf = np.cumsum(hist)
    lo = int(np.searchsorted(cdf, (total - 1) // 2 + 1, side="left"))
    hi = int(np.searchsorted(cdf, total // 2 + 1, side="left"))
    median = 0.5 * (lo + hi)
    max_bin = hist.size - 1
    nz_cut = min(max_bin, math.floor(near_zero_threshold))
    near_zero_frac = float(int(hist[: nz_cut + 1].sum()) / total) if nz_cut >= 0 else 0.0
    sat_cut = max(0, math.ceil(saturation_threshold))
    near_sat_frac = float(int(hist[sat_cut:].sum()) / total) if sat_cut <= max_bin else 0.0
    return median, near_zero_frac, near_sat_frac


def _fallback_signal_stats(
    chunks: list[np.ndarray],
    near_zero_threshold: float,
    saturation_threshold: float,
) -> tuple[float, float, float]:
    values = chunks[0] if len(chunks) == 1 else np.concatenate(chunks)
    median = float(np.median(values))
    near_zero_frac = float(np.mean(values <= near_zero_threshold))
    near_sat_frac = float(np.mean(values >= saturation_threshold))
    return median, near_zero_frac, near_sat_frac


class _SignalStatsAccumulator:
    """One-pass exact signal median and clipping accumulator with seamless dtype-change fallback."""

    __slots__ = ("_chunks", "_hist", "_hist_dtype_type", "promoted_dtype")

    def __init__(self, first_signal: np.ndarray) -> None:
        self.promoted_dtype: np.dtype = first_signal.dtype
        bins = _HISTOGRAM_BINS.get(first_signal.dtype.type)
        if bins is not None:
            self._hist: np.ndarray | None = np.bincount(first_signal.ravel(), minlength=bins).astype(
                np.int64, copy=False
            )
            self._hist_dtype_type: type[np.generic] | None = first_signal.dtype.type
            self._chunks: list[np.ndarray] | None = None
        else:
            self._hist = None
            self._hist_dtype_type = None
            self._chunks = [first_signal.copy().ravel()]

    def add(self, signal_view: np.ndarray) -> None:
        if signal_view.dtype != self.promoted_dtype:
            self.promoted_dtype = np.result_type(self.promoted_dtype, signal_view.dtype)
        if self._hist is not None and signal_view.dtype.type == self._hist_dtype_type:
            self._hist += np.bincount(signal_view.ravel(), minlength=self._hist.size)
            return
        if self._hist is not None:
            prior = np.repeat(np.arange(self._hist.size, dtype=self.promoted_dtype), self._hist)
            self._chunks = [prior, signal_view.copy().ravel()]
            self._hist = None
            self._hist_dtype_type = None
            return
        assert self._chunks is not None
        self._chunks.append(signal_view.copy().ravel())

    def finalize(self, near_zero_threshold: float, saturation_threshold: float) -> tuple[float, float, float]:
        if self._hist is not None:
            return _exact_histogram_stats(self._hist, near_zero_threshold, saturation_threshold)
        assert self._chunks is not None
        return _fallback_signal_stats(self._chunks, near_zero_threshold, saturation_threshold)


def _compute_frame_centroid(
    signal_view: np.ndarray,
    x_coords: np.ndarray,
    y_coords: np.ndarray,
) -> tuple[float, float | None, float | None]:
    view_2d = _to_2d_intensity(signal_view)
    expected_shape = (y_coords.size, x_coords.size)
    if view_2d.shape != expected_shape:
        raise ValueError(
            f"Normalized 2D centroid view shape {view_2d.shape} does not match grid shape {expected_shape}"
        )
    if np.issubdtype(view_2d.dtype, np.integer) and view_2d.dtype.itemsize <= 4:
        v_min = int(view_2d.min())
        col_raw = view_2d.sum(axis=0, dtype=np.int64)
        row_raw = view_2d.sum(axis=1, dtype=np.int64)
        integrated = float(int(col_raw.sum()))
        col_w = col_raw - np.int64(v_min) * np.int64(view_2d.shape[0])
        row_w = row_raw - np.int64(v_min) * np.int64(view_2d.shape[1])
        total_i = int(col_w.sum())
        if total_i <= 0:
            return integrated, None, None
        total = float(total_i)
        return integrated, float(np.dot(x_coords, col_w) / total), float(np.dot(y_coords, row_w) / total)
    v_min_f = float(view_2d.min())
    integrated = float(view_2d.sum(dtype=np.float64))
    if not np.shares_memory(view_2d, signal_view) and view_2d.dtype == np.float64:
        view_2d -= v_min_f
        np.maximum(view_2d, 0.0, out=view_2d)
        weights = view_2d
    else:
        weights = np.subtract(view_2d, v_min_f, dtype=np.float64)
        np.maximum(weights, 0.0, out=weights)
    col_wf = weights.sum(axis=0, dtype=np.float64)
    row_wf = weights.sum(axis=1, dtype=np.float64)
    total_f = float(col_wf.sum())
    if total_f <= 0.0:
        return integrated, None, None
    return integrated, float(np.dot(x_coords, col_wf) / total_f), float(np.dot(y_coords, row_wf) / total_f)


class _CentroidAccumulator:
    """Streaming 1D-marginal centroid and integrated-signal accumulator."""

    __slots__ = ("_cx", "_cy", "_integrated", "_x_coords", "_y_coords")

    def __init__(self, sy: slice, sx: slice) -> None:
        self._x_coords = np.arange(sx.start, sx.stop, dtype=np.float64)
        self._y_coords = np.arange(sy.start, sy.stop, dtype=np.float64)
        self._cx: list[float] = []
        self._cy: list[float] = []
        self._integrated: list[float] = []

    def add(self, signal_view: np.ndarray) -> None:
        integrated, cx, cy = _compute_frame_centroid(signal_view, self._x_coords, self._y_coords)
        self._integrated.append(integrated)
        if cx is not None and cy is not None:
            self._cx.append(cx)
            self._cy.append(cy)

    def to_metrics(self) -> dict[str, float | int | None]:
        has_valid = bool(self._cx)
        return {
            "centroid_mean_x": float(np.mean(self._cx)) if has_valid else None,
            "centroid_mean_y": float(np.mean(self._cy)) if has_valid else None,
            "centroid_sigma_x": float(np.std(self._cx)) if has_valid else None,
            "centroid_sigma_y": float(np.std(self._cy)) if has_valid else None,
            "integrated_signal_mean": float(np.mean(self._integrated)),
            "integrated_signal_sigma": float(np.std(self._integrated)),
        }


def _accumulate_stream(
    frames: Iterable[np.ndarray],
    signal_roi: tuple[int, int, int, int] | None,
    centroid: bool,
) -> tuple[
    tuple[slice, slice],
    _TemporalAccumulator,
    _SignalStatsAccumulator,
    _CentroidAccumulator | None,
]:
    it = iter(frames)
    expected_shape, first_view = _validate_first_frame(next(it, None))
    sy, sx = _region(first_view.shape, signal_roi)
    first_sig = first_view[sy, sx]
    temporal = _TemporalAccumulator(first_view)
    signal_stats = _SignalStatsAccumulator(first_sig)
    centroid_acc = _CentroidAccumulator(sy, sx) if centroid else None
    if centroid_acc is not None:
        centroid_acc.add(first_sig)
    for raw_frame in it:
        view = _validate_next_frame(raw_frame, expected_shape)
        temporal.add(view)
        sig = view[sy, sx]
        signal_stats.add(sig)
        if centroid_acc is not None:
            centroid_acc.add(sig)
    return (sy, sx), temporal, signal_stats, centroid_acc


def _background_metrics(
    mean_map: np.ndarray,
    std_map: np.ndarray,
    background_roi: tuple[int, int, int, int],
    mean_img: float,
) -> dict[str, float | int | None]:
    by, bx = _region(mean_map.shape, background_roi)
    bg_mean = float(mean_map[by, bx].mean())
    bg_sigma = float(std_map[by, bx].mean())
    return {
        "background_mean": bg_mean,
        "background_temporal_sigma": bg_sigma,
        "signal_background_contrast": mean_img - bg_mean,
        "signal_background_ratio": mean_img / bg_mean if bg_mean != 0 else None,
    }


_ANALYSIS_OPTION_FIELDS = frozenset(
    {"signal_roi", "background_roi", "saturation_threshold", "near_zero_threshold", "centroid", "bit_depth"}
)


@dataclass(frozen=True)
class FrameAnalysisOptions:
    """Optional ROI, clipping threshold, centroid, and bit-depth settings for ``analyze_frames``."""

    signal_roi: tuple[int, int, int, int] | None = None
    background_roi: tuple[int, int, int, int] | None = None
    saturation_threshold: float | None = None
    near_zero_threshold: float = 2.0
    centroid: bool = False
    bit_depth: int | None = None


class _FrameAnalysisKwargs(TypedDict, total=False):
    signal_roi: tuple[int, int, int, int] | None
    background_roi: tuple[int, int, int, int] | None
    saturation_threshold: float | None
    near_zero_threshold: float
    centroid: bool
    bit_depth: int | None


def _resolve_analysis_options(
    options: FrameAnalysisOptions | None,
    kwargs: _FrameAnalysisKwargs,
) -> FrameAnalysisOptions:
    unknown = set(kwargs) - _ANALYSIS_OPTION_FIELDS
    if unknown:
        unexpected = ", ".join(sorted(unknown))
        raise TypeError(f"analyze_frames() got unexpected keyword argument(s): {unexpected}")
    base = options if options is not None else FrameAnalysisOptions()
    return replace(base, **kwargs) if kwargs else base


def analyze_frames(
    frames: Iterable[np.ndarray],
    *,
    options: FrameAnalysisOptions | None = None,
    **kwargs: Unpack[_FrameAnalysisKwargs],
) -> dict[str, float | int | None]:
    """Compute temporal intensity/noise, clipping, contrast, and optional centroid metrics."""
    opts = _resolve_analysis_options(options, kwargs)
    (sy, sx), temporal, signal_stats, centroid_acc = _accumulate_stream(frames, opts.signal_roi, opts.centroid)
    effective_saturation, near_zero = _resolve_thresholds(
        signal_stats.promoted_dtype, opts.saturation_threshold, opts.near_zero_threshold, opts.bit_depth
    )
    mean_map, std_map = temporal.finalize()
    mean_img = float(mean_map[sy, sx].mean())
    sigma_img = float(std_map[sy, sx].mean())
    full_sigma = sigma_img if opts.signal_roi is None else float(std_map.mean())
    median_img, near_zero_frac, near_sat_frac = signal_stats.finalize(near_zero, effective_saturation)
    result: dict[str, float | int | None] = {
        "frame_count": temporal.count,
        "mean_intensity": mean_img,
        "median_intensity": median_img,
        "temporal_sigma": sigma_img,
        "coefficient_of_variation": sigma_img / abs(mean_img) if mean_img else None,
        "temporal_snr": mean_img / sigma_img if sigma_img > 0 else None,
        "near_zero_fraction": near_zero_frac,
        "near_saturated_fraction": near_sat_frac,
        "full_frame_temporal_sigma": full_sigma,
    }
    if opts.background_roi is not None:
        result.update(_background_metrics(mean_map, std_map, opts.background_roi, mean_img))
    if centroid_acc is not None:
        result.update(centroid_acc.to_metrics())
    return result
