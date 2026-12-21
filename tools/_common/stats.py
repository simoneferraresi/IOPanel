"""Pure-stdlib percentile, frame-cadence, and duration summary statistics for CLI tools."""

from __future__ import annotations

import math
import statistics
from collections.abc import Sequence
from itertools import pairwise
from typing import Any


def nearest_rank_percentile(values: Sequence[float], percentile: float) -> float:
    """Nearest-rank percentile in ``[0, 1]``; defined even for a single sample."""
    ordered = sorted(values)
    return ordered[max(0, math.ceil(percentile * len(ordered)) - 1)]


def linear_percentile(values: Sequence[float], q: float) -> float:
    """Linear-interpolation percentile for ``q`` in ``[0, 100]`` matching NumPy default."""
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    pos = (q / 100.0) * (len(ordered) - 1)
    lo = math.floor(pos)
    hi = math.ceil(pos)
    if lo == hi:
        return float(ordered[lo])
    return float(ordered[lo] + (ordered[hi] - ordered[lo]) * (pos - lo))


def timing_stats(samples: Sequence[float]) -> dict[str, float | int | None]:
    """Summarize intervals between monotonic event timestamps in seconds."""
    intervals = [b - a for a, b in pairwise(samples) if b >= a]
    if not intervals:
        return {
            "count": len(samples),
            "mean_seconds": None,
            "median_seconds": None,
            "p95_seconds": None,
            "p99_seconds": None,
            "max_seconds": None,
        }
    return {
        "count": len(samples),
        "mean_seconds": statistics.fmean(intervals),
        "median_seconds": statistics.median(intervals),
        "p95_seconds": linear_percentile(intervals, 95.0),
        "p99_seconds": linear_percentile(intervals, 99.0),
        "max_seconds": max(intervals),
    }


def duration_summary_ms(samples: Sequence[float]) -> dict[str, Any]:
    """Summarize per-operation duration samples (seconds) in milliseconds."""
    if not samples:
        return {"count": 0, "median_ms": None, "p95_ms": None, "max_ms": None, "samples_ms": []}
    return {
        "count": len(samples),
        "median_ms": statistics.median(samples) * 1000.0,
        "p95_ms": linear_percentile(samples, 95.0) * 1000.0,
        "max_ms": max(samples) * 1000.0,
        "samples_ms": [sample * 1000.0 for sample in samples],
    }


def rate_fps(samples: Sequence[float]) -> float:
    """Compute effective event rate (Hz) across the active timestamp span."""
    return (len(samples) - 1) / (samples[-1] - samples[0]) if len(samples) > 1 and samples[-1] > samples[0] else 0.0


def counter_delta(before: int, after: int) -> int:
    """Non-negative difference between monotonic counters."""
    return max(0, after - before)


def coalescing_fraction(coalesced: int, submitted: int) -> float:
    """Fraction of submitted items coalesced, or ``0.0`` if none submitted."""
    return coalesced / submitted if submitted else 0.0
