from __future__ import annotations

from typing import Any, override

import numpy as np
import pyqtgraph as pg
import pyqtgraph.opengl as gl
import shiboken6
from PySide6.QtCore import Qt, Signal, Slot
from PySide6.QtGui import QCloseEvent, QSurfaceFormat, QVector3D
from PySide6.QtWidgets import QLabel, QVBoxLayout, QWidget

from ui.typography import plot_title_font


class Plot3DWidget(QWidget):
    """
    A widget for displaying a 3D surface plot, including a title, axes,
    and hooks for an external color bar.
    """

    # Signal to update the color bar: cmap object, min value, max value
    colormap_updated = Signal(object, float, float)

    # This factor scales the Z-axis to make height variations visible.
    # Tune this value to adjust the "peakiness" of the plot.
    Z_SCALE_FACTOR = 200.0
    _FLAT_Z_SPAN_THRESHOLD = 1e-9
    _FLAT_SURFACE_COLOR = (0.8, 0.8, 0.8, 1.0)
    _NONFINITE_CELL_COLOR = (0.5, 0.5, 0.5, 1.0)

    def __init__(self, parent=None):
        super().__init__(parent)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)

        self.title_label = QLabel("Power Map")
        self.title_label.setFont(plot_title_font())
        self.title_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(self.title_label)

        self.view = gl.GLViewWidget()
        surface_format = QSurfaceFormat()
        surface_format.setVersion(2, 1)
        surface_format.setProfile(QSurfaceFormat.OpenGLContextProfile.CompatibilityProfile)
        self.view.setFormat(surface_format)
        view_opts: dict[str, Any] = self.view.opts
        view_opts["distance"] = 40
        view_opts["elevation"] = 30
        view_opts["azimuth"] = -30
        layout.addWidget(self.view, stretch=1)

        # --- NEW: Initialize plot items that will be updated later ---
        self.surface_plot = None
        self.grid_item = gl.GLGridItem()
        self.x_axis = gl.GLLinePlotItem()
        self.y_axis = gl.GLLinePlotItem()
        self.z_axis = gl.GLLinePlotItem()
        self.x_label = gl.GLTextItem()
        self.y_label = gl.GLTextItem()
        self.z_label = gl.GLTextItem()

        # Add the items to the view once
        self.view.addItem(self.grid_item)
        self.view.addItem(self.x_axis)
        self.view.addItem(self.y_axis)
        self.view.addItem(self.z_axis)
        self.view.addItem(self.x_label)
        self.view.addItem(self.y_label)
        self.view.addItem(self.z_label)

    def _clear_surface_plot(self) -> None:
        """Remove any active surface item and clear the reference to avoid stale removals."""
        surface = self.surface_plot
        self.surface_plot = None
        view = getattr(self, "view", None)
        if surface is not None and view is not None and surface in getattr(view, "items", ()):
            view.removeItem(surface)

    def cleanup(self) -> None:
        """Release OpenGL scene items idempotently before widget teardown."""
        self._clear_surface_plot()
        view = getattr(self, "view", None)
        if view is not None and (not isinstance(view, QWidget) or shiboken6.isValid(view)):
            remove_item = getattr(view, "removeItem", None)
            if callable(remove_item):
                for item in list(getattr(view, "items", ())):
                    remove_item(item)

    @override
    def closeEvent(self, event: QCloseEvent) -> None:
        self.cleanup()
        super().closeEvent(event)

    @Slot(np.ndarray, np.ndarray, np.ndarray)
    def update_plot(self, x: np.ndarray, y: np.ndarray, z: np.ndarray):
        """
        Updates the plot with new data, including scaled axes and labels.
        x, y: 1D arrays of coordinates in micrometers.
        z: 2D array of power values in milliwatts.
        """
        if x is None or y is None or z is None or z.size == 0:
            self._clear_surface_plot()
            self.title_label.setText("Power Map (No Data)")
            self.colormap_updated.emit(None, 0.0, 0.0)
            return

        x_arr = np.asarray(x, dtype=float)
        y_arr = np.asarray(y, dtype=float)
        z_arr = np.asarray(z, dtype=float)

        expected_z_shape = (len(x_arr), len(y_arr))
        if x_arr.ndim != 1 or y_arr.ndim != 1 or z_arr.ndim != 2 or z_arr.shape != expected_z_shape:
            self._clear_surface_plot()
            raise ValueError(
                f"Mapping z shape {z_arr.shape} does not match expected {expected_z_shape} (len(x), len(y))"
            )

        if not (np.all(np.isfinite(x_arr)) and np.all(np.isfinite(y_arr))):
            self._clear_surface_plot()
            raise ValueError("Mapping x and y coordinates must be finite")

        finite_z_mask = np.isfinite(z_arr)
        if not np.any(finite_z_mask):
            self._clear_surface_plot()
            self.title_label.setText("Power Map (No Finite Data)")
            self.colormap_updated.emit(None, 0.0, 0.0)
            return

        self.title_label.setText("Power Map (mW)")

        x_min, x_max = float(np.min(x_arr)), float(np.max(x_arr))
        y_min, y_max = float(np.min(y_arr)), float(np.max(y_arr))
        finite_z = z_arr[finite_z_mask]
        z_min, z_max = float(np.nanmin(finite_z)), float(np.nanmax(finite_z))
        z_plot = np.where(finite_z_mask, z_arr, z_min)

        # --- 1. DYNAMIC Z-AXIS AUTO-SCALING ---
        axis_len_x = x_max - x_min
        axis_len_y = y_max - y_min
        xy_span = max(axis_len_x, axis_len_y)
        if xy_span == 0:
            xy_span = 1.0  # Avoid division by zero

        # Use one consistent overflow-safe flat-surface threshold for scaling,
        # coloring, and colorbar emission. Half-span avoids float64 overflow on
        # extreme finite ranges such as [-1e308, 1e308].
        z_half_span = (z_max / 2.0) - (z_min / 2.0)
        is_flat = not np.isfinite(z_half_span) or z_half_span <= self._FLAT_Z_SPAN_THRESHOLD / 2.0

        # Center the plot visually by shifting the data (half-sum avoids overflow).
        x_shifted = x_arr - ((x_max / 2.0) + (x_min / 2.0))
        y_shifted = y_arr - ((y_max / 2.0) + (y_min / 2.0))

        # --- 2. UPDATE OR REUSE THE PLOT SURFACE ---
        if is_flat:
            z_scaled_shifted = np.zeros_like(z_plot, dtype=float)
            cmap = None
            colors = np.empty((*z_arr.shape, 4), dtype=float)
            colors[:] = self._FLAT_SURFACE_COLOR
        else:
            desired_z_height = xy_span * 0.3
            normalized_z = np.clip(((z_plot / 2.0) - (z_min / 2.0)) / z_half_span, 0.0, 1.0)
            z_scaled_shifted = normalized_z * desired_z_height
            cmap = pg.colormap.get("viridis")
            assert cmap is not None
            colors = np.array(cmap.map(normalized_z, pg.ColorMap.FLOAT), dtype=float, copy=True)
        if not np.all(finite_z_mask):
            colors[~finite_z_mask] = self._NONFINITE_CELL_COLOR

        existing_surface = self.surface_plot
        if (
            existing_surface is not None
            and existing_surface in getattr(self.view, "items", ())
            and hasattr(existing_surface, "setData")
        ):
            existing_surface.setData(x=x_shifted, y=y_shifted, z=z_scaled_shifted, colors=colors)
        else:
            self._clear_surface_plot()
            self.surface_plot = gl.GLSurfacePlotItem(
                x=x_shifted, y=y_shifted, z=z_scaled_shifted, colors=colors, shader="shaded"
            )
            self.surface_plot.setGLOptions("opaque")
            self.view.addItem(self.surface_plot)

        # --- 3. CONFIGURE AXES AND GRID TO MATCH DATA ---
        # GLGridItem draws over [-size/2, +size/2], so full coordinate spans (not half-spans)
        # are required, with a strictly positive fallback for 1D and single-point (1x1) grids.
        fallback_span = max(axis_len_x, axis_len_y, 1.0)
        grid_size_x = axis_len_x if axis_len_x > 0.0 else fallback_span
        grid_size_y = axis_len_y if axis_len_y > 0.0 else fallback_span
        self.grid_item.resetTransform()
        self.grid_item.setSize(x=grid_size_x, y=grid_size_y)
        self.grid_item.setSpacing(x=grid_size_x / 5.0, y=grid_size_y / 5.0)

        # Configure the axis lines
        axis_len_z = float(np.max(z_scaled_shifted) - np.min(z_scaled_shifted))
        self.view.setCameraPosition(
            pos=QVector3D(0, 0, axis_len_z / 2), distance=max(xy_span * 2.5, axis_len_z * 2.5, 1.0)
        )

        # X-Axis Line and Label
        x_axis_points = np.array([[x_shifted.min(), y_shifted.min(), 0], [x_shifted.max(), y_shifted.min(), 0]])
        self.x_axis.setData(pos=x_axis_points, color=(1, 1, 1, 1), width=2)
        self.x_label.setData(pos=(x_shifted.max(), y_shifted.min() - axis_len_y * 0.2, 0), text="X (\u00b5m)")

        # Y-Axis Line and Label
        y_axis_points = np.array([[x_shifted.min(), y_shifted.min(), 0], [x_shifted.min(), y_shifted.max(), 0]])
        self.y_axis.setData(pos=y_axis_points, color=(1, 1, 1, 1), width=2)
        self.y_label.setData(
            pos=(x_shifted.min() - axis_len_x * 0.2, y_shifted.max() + axis_len_y * 0.5, 0), text="Y (\u00b5m)"
        )

        # Z-Axis Line and Label
        z_axis_points = np.array(
            [[x_shifted.min(), y_shifted.min(), 0], [x_shifted.min(), y_shifted.min(), axis_len_z]]
        )
        self.z_axis.setData(pos=z_axis_points, color=(1, 1, 1, 1), width=2)
        self.z_label.setData(pos=(x_shifted.min(), y_shifted.min(), axis_len_z * 1.05), text="Power (a.u.)")

        # --- 4. UPDATE THE COLOR BAR ---
        self.colormap_updated.emit(cmap, z_min, z_max)
