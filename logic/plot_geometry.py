"""Pure NumPy geometry helpers for 2D scan lookups and 3D power-map surfaces.

Zero Qt, pyqtgraph, or OpenGL dependencies.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np


@dataclass(frozen=True, slots=True)
class WavelengthLookup:
    """Precomputed finite wavelength index for O(log N) nearest-point queries."""

    finite_indices: np.ndarray
    finite_wavelengths: np.ndarray
    direction: int
    minimum: float | None
    maximum: float | None
    negated_wavelengths: np.ndarray | None = None


@dataclass(frozen=True, slots=True)
class NormalizedSurfaceGeometry:
    """Overflow-safe centered and normalized 3D surface geometry for power maps."""

    x_shifted: np.ndarray
    y_shifted: np.ndarray
    z_scaled: np.ndarray
    normalized_z: np.ndarray
    finite_z_mask: np.ndarray
    z_min: float
    z_max: float
    is_flat: bool
    axis_len_x: float
    axis_len_y: float
    axis_len_z: float
    xy_span: float
    grid_size_x: float
    grid_size_y: float
    camera_distance: float


def interpolate_nonfinite_x(x: np.ndarray, finite_mask: np.ndarray) -> np.ndarray:
    """Build monotonic interpolated X coordinates so clipToView stays valid across non-finite X."""
    x_arr = np.asarray(x, dtype=float)
    mask = np.asarray(finite_mask, dtype=bool)
    finite_indices = np.flatnonzero(mask)
    if finite_indices.size == 0:
        return np.empty(0, dtype=float)
    return np.interp(
        np.arange(x_arr.size, dtype=float),
        finite_indices.astype(float),
        x_arr[finite_indices],
    )


def mask_nonfinite_x_for_plot(
    x: np.ndarray,
    y: np.ndarray,
    finite_mask: np.ndarray,
) -> tuple[np.ndarray, np.ndarray]:
    """Preserve connect='finite' gaps and monotonic X for clipToView when X contains non-finite entries."""
    mask = np.asarray(finite_mask, dtype=bool)
    if np.all(mask):
        return x, y
    plot_x = interpolate_nonfinite_x(x, mask)
    if plot_x.size == 0:
        return plot_x, np.empty(0, dtype=float)
    return plot_x, np.where(mask, y, np.nan)


def _detect_monotonic_direction(finite: np.ndarray) -> int:
    if finite.size < 2:
        return 1
    differences = np.diff(finite)
    if np.all(differences >= 0):
        return 1
    if np.all(differences <= 0):
        return -1
    return 0


def build_wavelength_lookup(
    wavelengths: np.ndarray | None,
    *,
    finite_mask: np.ndarray | None = None,
) -> WavelengthLookup:
    """Index finite wavelengths and cache monotonic bounds / negated descending array."""
    if wavelengths is None or wavelengths.size == 0:
        return WavelengthLookup(np.array([], dtype=int), np.array([], dtype=float), 0, None, None, None)

    mask = np.isfinite(wavelengths) if finite_mask is None else np.asarray(finite_mask, dtype=bool)
    if np.all(mask):
        indices = np.arange(wavelengths.size, dtype=int)
        finite = wavelengths if not wavelengths.flags.writeable else wavelengths.copy()
    else:
        indices = np.flatnonzero(mask)
        finite = wavelengths[indices]

    direction = _detect_monotonic_direction(finite)
    if finite.size == 0:
        return WavelengthLookup(indices, finite, direction, None, None, None)
    if direction == 1:
        return WavelengthLookup(indices, finite, direction, float(finite[0]), float(finite[-1]), None)
    if direction == -1:
        negated = -finite
        negated.setflags(write=False)
        return WavelengthLookup(indices, finite, direction, float(finite[-1]), float(finite[0]), negated)
    return WavelengthLookup(indices, finite, direction, float(np.min(finite)), float(np.max(finite)), None)


def nearest_wavelength_index(lookup: WavelengthLookup, wavelength: float) -> int | None:
    """Return the original row index nearest to ``wavelength``."""
    values = lookup.finite_wavelengths
    indices = lookup.finite_indices
    if values.size == 0:
        return None
    if lookup.direction == 0:
        return int(indices[int(np.abs(values - wavelength).argmin())])

    if lookup.direction > 0:
        ordered = values
        target = wavelength
    else:
        ordered = lookup.negated_wavelengths if lookup.negated_wavelengths is not None else -values
        target = -wavelength

    position = int(np.searchsorted(ordered, target, side="left"))
    candidates: list[int] = []
    for candidate_position in (position - 1, position):
        if 0 <= candidate_position < len(ordered):
            value = ordered[candidate_position]
            first_position = int(np.searchsorted(ordered, value, side="left"))
            candidates.append(first_position)
    best_position = min(candidates, key=lambda i: (abs(float(values[i]) - wavelength), int(indices[i])))
    return int(indices[best_position])


def _validate_surface_inputs(
    x: np.ndarray,
    y: np.ndarray,
    z: np.ndarray,
    flat_threshold: float,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    if isinstance(flat_threshold, bool) or not isinstance(flat_threshold, (int, float)):
        raise TypeError("flat_threshold must be a finite non-negative number.")
    if not math.isfinite(flat_threshold) or flat_threshold < 0.0:
        raise ValueError("flat_threshold must be finite and non-negative.")
    x_arr = np.asarray(x, dtype=float)
    y_arr = np.asarray(y, dtype=float)
    z_arr = np.asarray(z, dtype=float)
    expected_z_shape = (len(x_arr), len(y_arr))
    if x_arr.ndim != 1 or y_arr.ndim != 1 or z_arr.ndim != 2 or z_arr.shape != expected_z_shape:
        raise ValueError(f"Mapping z shape {z_arr.shape} does not match expected {expected_z_shape} (len(x), len(y))")
    if not (np.all(np.isfinite(x_arr)) and np.all(np.isfinite(y_arr))):
        raise ValueError("Mapping x and y coordinates must be finite")
    return x_arr, y_arr, z_arr


def normalize_surface_geometry(
    x: np.ndarray | None,
    y: np.ndarray | None,
    z: np.ndarray | None,
    *,
    flat_threshold: float = 1e-9,
) -> NormalizedSurfaceGeometry | None:
    """Compute overflow-safe centered and normalized 3D surface geometry.

    Returns ``None`` when any input is ``None``, ``z`` is empty, or ``z``
    contains no finite values.
    """
    if x is None or y is None or z is None or np.asarray(z).size == 0:
        return None
    x_arr, y_arr, z_arr = _validate_surface_inputs(x, y, z, flat_threshold)

    finite_z_mask = np.isfinite(z_arr)
    if not np.any(finite_z_mask):
        return None

    x_min, x_max = float(np.min(x_arr)), float(np.max(x_arr))
    y_min, y_max = float(np.min(y_arr)), float(np.max(y_arr))
    finite_z = z_arr[finite_z_mask]
    z_min, z_max = float(np.min(finite_z)), float(np.max(finite_z))
    z_plot = np.where(finite_z_mask, z_arr, z_min)

    axis_len_x = x_max - x_min
    axis_len_y = y_max - y_min
    xy_span = max(axis_len_x, axis_len_y)
    if xy_span == 0.0:
        xy_span = 1.0

    z_half_span = (z_max / 2.0) - (z_min / 2.0)
    is_flat = (not math.isfinite(z_half_span)) or z_half_span <= flat_threshold / 2.0

    x_shifted = x_arr - ((x_max / 2.0) + (x_min / 2.0))
    y_shifted = y_arr - ((y_max / 2.0) + (y_min / 2.0))

    if is_flat:
        normalized_z = np.zeros_like(z_plot, dtype=float)
        z_scaled = np.zeros_like(z_plot, dtype=float)
    else:
        desired_z_height = xy_span * 0.3
        normalized_z = np.clip(((z_plot / 2.0) - (z_min / 2.0)) / z_half_span, 0.0, 1.0)
        z_scaled = normalized_z * desired_z_height

    fallback_span = max(axis_len_x, axis_len_y, 1.0)
    grid_size_x = axis_len_x if axis_len_x > 0.0 else fallback_span
    grid_size_y = axis_len_y if axis_len_y > 0.0 else fallback_span
    axis_len_z = float(np.max(z_scaled) - np.min(z_scaled))
    camera_distance = max(xy_span * 2.5, axis_len_z * 2.5, 1.0)

    return NormalizedSurfaceGeometry(
        x_shifted=x_shifted,
        y_shifted=y_shifted,
        z_scaled=z_scaled,
        normalized_z=normalized_z,
        finite_z_mask=finite_z_mask,
        z_min=z_min,
        z_max=z_max,
        is_flat=is_flat,
        axis_len_x=axis_len_x,
        axis_len_y=axis_len_y,
        axis_len_z=axis_len_z,
        xy_span=xy_span,
        grid_size_x=grid_size_x,
        grid_size_y=grid_size_y,
        camera_distance=camera_distance,
    )
