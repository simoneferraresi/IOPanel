"""OpenGL 3D power-map surface widget delegating geometry normalization to ``logic.plot_geometry``."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, override

import numpy as np
import pyqtgraph as pg
import shiboken6
from PySide6.QtCore import Qt, Signal, Slot
from PySide6.QtGui import QCloseEvent, QSurfaceFormat, QVector3D
from PySide6.QtWidgets import QLabel, QVBoxLayout, QWidget

from logic.plot_geometry import NormalizedSurfaceGeometry, normalize_surface_geometry
from ui.typography import plot_title_font


def _load_pyqtgraph_opengl() -> Any:
    """Disable PyOpenGL 4+ GL_KHR_debug callbacks before the first OpenGL.GL import."""
    import OpenGL

    # Pure-Python ctypes retains deterministic per-call glGetError() across Qt context
    # teardowns and retries without mutating QT_OPENGL backend policy.
    OpenGL.ERROR_DEBUG_OUTPUT = False
    import pyqtgraph.opengl as gl_module

    return gl_module


if TYPE_CHECKING:
    import pyqtgraph.opengl as gl
else:
    gl = _load_pyqtgraph_opengl()

_DEFAULT_COLORMAP_GET = pg.colormap.get
_CACHED_VIRIDIS_CMAP: Any | None = None


def _resolve_viridis_colormap() -> Any:
    """Cache the default viridis colormap while honoring runtime ``pg.colormap.get`` monkeypatches."""
    global _CACHED_VIRIDIS_CMAP
    if pg.colormap.get is not _DEFAULT_COLORMAP_GET:
        cmap = pg.colormap.get("viridis")
        assert cmap is not None
        return cmap
    if _CACHED_VIRIDIS_CMAP is None:
        _CACHED_VIRIDIS_CMAP = pg.colormap.get("viridis")
        assert _CACHED_VIRIDIS_CMAP is not None
    return _CACHED_VIRIDIS_CMAP


class Plot3DWidget(QWidget):
    """Widget for displaying a 3D surface plot, including title, axes, and external colorbar signal."""

    colormap_updated = Signal(object, float, float)

    _FLAT_Z_SPAN_THRESHOLD = 1e-9
    _FLAT_SURFACE_COLOR = (0.8, 0.8, 0.8, 1.0)
    _NONFINITE_CELL_COLOR = (0.5, 0.5, 0.5, 1.0)

    def __init__(self, parent: QWidget | None = None) -> None:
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

        self.surface_plot: Any | None = None
        self.grid_item = gl.GLGridItem()
        self.x_axis = gl.GLLinePlotItem()
        self.y_axis = gl.GLLinePlotItem()
        self.z_axis = gl.GLLinePlotItem()
        self.x_label = gl.GLTextItem()
        self.y_label = gl.GLTextItem()
        self.z_label = gl.GLTextItem()

        for item in (
            self.grid_item,
            self.x_axis,
            self.y_axis,
            self.z_axis,
            self.x_label,
            self.y_label,
            self.z_label,
        ):
            self.view.addItem(item)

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

    def _build_surface_colors(self, geometry: NormalizedSurfaceGeometry) -> tuple[Any | None, np.ndarray]:
        if geometry.is_flat:
            cmap = None
            colors = np.empty((*geometry.finite_z_mask.shape, 4), dtype=np.float32)
            colors[:] = self._FLAT_SURFACE_COLOR
        else:
            cmap = _resolve_viridis_colormap()
            colors = np.array(cmap.map(geometry.normalized_z, pg.ColorMap.FLOAT), dtype=np.float32, copy=True)
        if not np.all(geometry.finite_z_mask):
            colors[~geometry.finite_z_mask] = self._NONFINITE_CELL_COLOR
        return cmap, colors

    def _apply_surface_data(self, geometry: NormalizedSurfaceGeometry, colors: np.ndarray) -> None:
        existing_surface = self.surface_plot
        if (
            existing_surface is not None
            and existing_surface in getattr(self.view, "items", ())
            and hasattr(existing_surface, "setData")
        ):
            existing_surface.setData(
                x=geometry.x_shifted,
                y=geometry.y_shifted,
                z=geometry.z_scaled,
                colors=colors,
            )
            return
        self._clear_surface_plot()
        self.surface_plot = gl.GLSurfacePlotItem(
            x=geometry.x_shifted,
            y=geometry.y_shifted,
            z=geometry.z_scaled,
            colors=colors,
            shader="shaded",
        )
        self.surface_plot.setGLOptions("opaque")
        self.view.addItem(self.surface_plot)

    def _configure_axes_and_grid(self, geometry: NormalizedSurfaceGeometry) -> None:
        self.grid_item.resetTransform()
        self.grid_item.setSize(x=geometry.grid_size_x, y=geometry.grid_size_y)
        self.grid_item.setSpacing(x=geometry.grid_size_x / 5.0, y=geometry.grid_size_y / 5.0)
        self.view.setCameraPosition(
            pos=QVector3D(0, 0, geometry.axis_len_z / 2),
            distance=geometry.camera_distance,
        )

        x_min, x_max = float(geometry.x_shifted.min()), float(geometry.x_shifted.max())
        y_min, y_max = float(geometry.y_shifted.min()), float(geometry.y_shifted.max())
        self.x_axis.setData(pos=np.array([[x_min, y_min, 0], [x_max, y_min, 0]]), color=(1, 1, 1, 1), width=2)
        self.x_label.setData(pos=(x_max, y_min - geometry.axis_len_y * 0.2, 0), text="X (\u00b5m)")

        self.y_axis.setData(pos=np.array([[x_min, y_min, 0], [x_min, y_max, 0]]), color=(1, 1, 1, 1), width=2)
        self.y_label.setData(
            pos=(x_min - geometry.axis_len_x * 0.2, y_max + geometry.axis_len_y * 0.5, 0),
            text="Y (\u00b5m)",
        )

        self.z_axis.setData(
            pos=np.array([[x_min, y_min, 0], [x_min, y_min, geometry.axis_len_z]]),
            color=(1, 1, 1, 1),
            width=2,
        )
        self.z_label.setData(pos=(x_min, y_min, geometry.axis_len_z * 1.05), text="Power (a.u.)")

    @Slot(np.ndarray, np.ndarray, np.ndarray)
    def update_plot(self, x: np.ndarray, y: np.ndarray, z: np.ndarray) -> None:
        """Update the 3D surface plot, scaled axes, labels, and colorbar signal."""
        if x is None or y is None or z is None or np.asarray(z).size == 0:
            self._clear_surface_plot()
            self.title_label.setText("Power Map (No Data)")
            self.colormap_updated.emit(None, 0.0, 0.0)
            return

        try:
            geometry = normalize_surface_geometry(x, y, z, flat_threshold=self._FLAT_Z_SPAN_THRESHOLD)
        except ValueError:
            self._clear_surface_plot()
            raise

        if geometry is None:
            self._clear_surface_plot()
            self.title_label.setText("Power Map (No Finite Data)")
            self.colormap_updated.emit(None, 0.0, 0.0)
            return

        self.title_label.setText("Power Map (mW)")
        cmap, colors = self._build_surface_colors(geometry)
        self._apply_surface_data(geometry, colors)
        self._configure_axes_and_grid(geometry)
        self.colormap_updated.emit(cmap, geometry.z_min, geometry.z_max)
