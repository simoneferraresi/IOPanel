"""Bounded display-only summaries for Power Monitor traces.

Raw acquisition arrays remain the source of truth. This helper tracks extrema
indices in progressively wider contiguous buckets, performing O(B) in-place
pair-merges whenever the bucket width doubles during incremental appends.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass

import numpy as np

type _RawChannelValues = Sequence[float] | np.ndarray

DEFAULT_DISPLAY_POINT_LIMIT = 4000
_RECENT_FULL_RESOLUTION_POINTS = 256


@dataclass(frozen=True, slots=True)
class DisplayHistoryRebuildStats:
    """Read-only telemetry describing rebuild work performed by ``PowerMonitorDisplayHistory``."""

    rebuild_count: int
    last_rebuild_bucket_ops: int
    last_rebuild_raw_reads: int


@dataclass(slots=True)
class _Bucket:
    start: int
    stop: int
    minima: list[int | None]
    maxima: list[int | None]
    min_vals: list[float]
    max_vals: list[float]
    nonfinite: list[int | None]

    @property
    def indices(self) -> list[list[int]]:
        """Compute per-channel sorted retained indices on demand (never in ``append()``)."""
        last = self.stop - 1
        result: list[list[int]] = []
        for ch in range(len(self.minima)):
            points = {self.start, last}
            lo = self.minima[ch]
            hi = self.maxima[ch]
            nf = self.nonfinite[ch]
            if lo is not None:
                points.add(lo)
            if hi is not None:
                points.add(hi)
            if nf is not None:
                points.add(nf)
            result.append(sorted(points))
        return result


def _merge_bucket_pair_in_place(target: _Bucket, right: _Bucket, channel_count: int) -> None:
    """Merge contiguous ``right`` bucket into ``target`` preserving first-occurrence ties."""
    target.stop = right.stop
    t_minima = target.minima
    t_maxima = target.maxima
    t_min_vals = target.min_vals
    t_max_vals = target.max_vals
    t_nonfinite = target.nonfinite
    r_minima = right.minima
    r_maxima = right.maxima
    r_min_vals = right.min_vals
    r_max_vals = right.max_vals
    r_nonfinite = right.nonfinite
    for ch in range(channel_count):
        r_min = r_minima[ch]
        if r_min is not None:
            r_min_v = r_min_vals[ch]
            if t_minima[ch] is None or r_min_v < t_min_vals[ch]:
                t_minima[ch] = r_min
                t_min_vals[ch] = r_min_v
        r_max = r_maxima[ch]
        if r_max is not None:
            r_max_v = r_max_vals[ch]
            if t_maxima[ch] is None or r_max_v > t_max_vals[ch]:
                t_maxima[ch] = r_max
                t_max_vals[ch] = r_max_v
        if t_nonfinite[ch] is None and r_nonfinite[ch] is not None:
            t_nonfinite[ch] = r_nonfinite[ch]


class PowerMonitorDisplayHistory:
    """Incremental min/max envelope indices, independently preserved per detector."""

    def __init__(self, detector_count: int, point_limit: int = DEFAULT_DISPLAY_POINT_LIMIT) -> None:
        if detector_count < 0 or point_limit < 5:
            raise ValueError("detector_count must be non-negative and point_limit at least five")
        self.detector_count = detector_count
        self.point_limit = point_limit
        self._recent_points = min(_RECENT_FULL_RESOLUTION_POINTS, max(0, point_limit - 5))
        self._bucket_limit = max(1, (point_limit - self._recent_points) // 5)
        self._bucket_width = 1
        self._count = 0
        self._buckets: list[_Bucket] = []
        self._values: list[_RawChannelValues] = [[] for _ in range(detector_count)]
        self._indices_cache: list[np.ndarray | None] = [None] * detector_count
        self._rebuild_count = 0
        self._last_rebuild_bucket_ops = 0
        self._last_rebuild_raw_reads = 0
        self._pending_append_sample: tuple[int, tuple[float, ...] | list[float]] | None = None

    @property
    def rebuild_stats(self) -> DisplayHistoryRebuildStats:
        """Return read-only telemetry for the most recent rebuild / pair-merge."""
        return DisplayHistoryRebuildStats(
            rebuild_count=self._rebuild_count,
            last_rebuild_bucket_ops=self._last_rebuild_bucket_ops,
            last_rebuild_raw_reads=self._last_rebuild_raw_reads,
        )

    def _invalidate_cache(self) -> None:
        for ch in range(self.detector_count):
            self._indices_cache[ch] = None

    def bind_raw_values(self, values: Sequence[_RawChannelValues]) -> None:
        """Use the authoritative channel sequences or arrays without copying their samples."""
        if len(values) != self.detector_count:
            raise ValueError("raw channel count does not match display history")
        self._values = list(values)
        self._invalidate_cache()

    def clear(self) -> None:
        self._bucket_width = 1
        self._count = 0
        self._buckets.clear()
        self._rebuild_count = 0
        self._last_rebuild_bucket_ops = 0
        self._last_rebuild_raw_reads = 0
        self._pending_append_sample = None
        self._invalidate_cache()

    def rebuild_from_raw(self) -> None:
        """Initialize display indices from an existing complete raw snapshot."""
        lengths = {len(channel) for channel in self._values}
        if len(lengths) > 1:
            raise ValueError("all raw detector channels must have matching sample counts")
        self._count = next(iter(lengths), 0)
        if self._count <= self._bucket_limit:
            self._bucket_width = 1
        else:
            needed = (self._count + self._bucket_limit - 1) // self._bucket_limit
            self._bucket_width = 1 << (needed - 1).bit_length()
        self._buckets.clear()
        self._pending_append_sample = None
        self._rebuild()
        self._invalidate_cache()

    def _create_bucket(self, index: int, values: tuple[float, ...] | list[float]) -> _Bucket:
        minima: list[int | None] = []
        maxima: list[int | None] = []
        min_vals: list[float] = []
        max_vals: list[float] = []
        nonfinite: list[int | None] = []
        for raw_value in values:
            val = float(raw_value)
            if math.isfinite(val):
                minima.append(index)
                maxima.append(index)
                min_vals.append(val)
                max_vals.append(val)
                nonfinite.append(None)
            else:
                minima.append(None)
                maxima.append(None)
                min_vals.append(0.0)
                max_vals.append(0.0)
                nonfinite.append(index)
        return _Bucket(index, index + 1, minima, maxima, min_vals, max_vals, nonfinite)

    def _insert_sample(self, index: int, values: tuple[float, ...] | list[float]) -> None:
        bucket_id = index // self._bucket_width
        if bucket_id == len(self._buckets):
            self._buckets.append(self._create_bucket(index, values))
            return
        bucket = self._buckets[bucket_id]
        bucket.stop = index + 1
        minima = bucket.minima
        maxima = bucket.maxima
        min_vals = bucket.min_vals
        max_vals = bucket.max_vals
        nonfinite = bucket.nonfinite
        for channel, raw_value in enumerate(values):
            val = float(raw_value)
            if math.isfinite(val):
                if minima[channel] is None or val < min_vals[channel]:
                    minima[channel] = index
                    min_vals[channel] = val
                if maxima[channel] is None or val > max_vals[channel]:
                    maxima[channel] = index
                    max_vals[channel] = val
            elif nonfinite[channel] is None:
                nonfinite[channel] = index

    def append(self, values: tuple[float, ...] | list[float]) -> None:
        if len(values) != self.detector_count:
            raise ValueError("one value is required for every active detector")
        index = self._count
        if any(len(channel_values) != index + 1 for channel_values in self._values):
            raise ValueError("append the sample to authoritative raw lists before updating display history")
        self._count += 1
        self._invalidate_cache()
        if index // self._bucket_width >= self._bucket_limit:
            self._bucket_width *= 2
            self._pending_append_sample = (index, values)
            try:
                self._rebuild()
            finally:
                self._pending_append_sample = None
            return
        self._insert_sample(index, values)

    def _merge_buckets_in_place(self, index: int, values: tuple[float, ...] | list[float]) -> int:
        buckets = self._buckets
        original_count = len(buckets)
        n_ch = self.detector_count
        out_idx = 0
        pos = 0
        while pos + 1 < original_count:
            _merge_bucket_pair_in_place(buckets[pos], buckets[pos + 1], n_ch)
            buckets[out_idx] = buckets[pos]
            out_idx += 1
            pos += 2
        if pos < original_count:
            buckets[out_idx] = buckets[pos]
            out_idx += 1
        del buckets[out_idx:]
        self._insert_sample(index, values)
        return original_count + 1

    def _rebuild_full_from_raw(self) -> None:
        self._buckets = []
        for start in range(0, self._count, self._bucket_width):
            stop = min(self._count, start + self._bucket_width)
            minima: list[int | None] = []
            maxima: list[int | None] = []
            min_vals: list[float] = []
            max_vals: list[float] = []
            nonfinite: list[int | None] = []
            for channel in range(self.detector_count):
                data = np.asarray(self._values[channel][start:stop], dtype=np.float64)
                finite_mask = np.isfinite(data)
                finite_indices = np.flatnonzero(finite_mask)
                if finite_indices.size:
                    finite_data = data[finite_indices]
                    min_pos = int(np.argmin(finite_data))
                    max_pos = int(np.argmax(finite_data))
                    minima.append(start + int(finite_indices[min_pos]))
                    maxima.append(start + int(finite_indices[max_pos]))
                    min_vals.append(float(finite_data[min_pos]))
                    max_vals.append(float(finite_data[max_pos]))
                else:
                    minima.append(None)
                    maxima.append(None)
                    min_vals.append(0.0)
                    max_vals.append(0.0)
                nonfinite_indices = np.flatnonzero(~finite_mask)
                nonfinite.append(start + int(nonfinite_indices[0]) if nonfinite_indices.size else None)
            self._buckets.append(_Bucket(start, stop, minima, maxima, min_vals, max_vals, nonfinite))

    def _rebuild(self) -> None:
        self._rebuild_count += 1
        pending = self._pending_append_sample
        if pending is not None and self._buckets:
            index, values = pending
            bucket_ops = self._merge_buckets_in_place(index, values)
            self._last_rebuild_bucket_ops = bucket_ops
            self._last_rebuild_raw_reads = 0
            return
        self._rebuild_full_from_raw()
        self._last_rebuild_bucket_ops = len(self._buckets)
        self._last_rebuild_raw_reads = self._count * self.detector_count

    def _compute_indices(self, channel: int) -> np.ndarray:
        if self._count <= self.point_limit:
            arr = np.arange(self._count, dtype=np.int64)
            arr.setflags(write=False)
            return arr
        recent_start = max(0, self._count - self._recent_points)
        retained: set[int] = set()
        for bucket in self._buckets:
            if bucket.start >= recent_start:
                break
            retained.add(bucket.start)
            last = bucket.stop - 1
            if last < recent_start:
                retained.add(last)
            for candidate in (bucket.minima[channel], bucket.maxima[channel], bucket.nonfinite[channel]):
                if candidate is not None and candidate < recent_start:
                    retained.add(candidate)
        retained.update(range(recent_start, self._count))
        arr = np.fromiter(sorted(retained), dtype=np.int64, count=len(retained))
        arr.setflags(write=False)
        return arr

    def indices(self, channel: int) -> np.ndarray:
        if channel < 0 or channel >= self.detector_count:
            raise IndexError(channel)
        cached = self._indices_cache[channel]
        if cached is not None:
            return cached
        computed = self._compute_indices(channel)
        self._indices_cache[channel] = computed
        return computed
