"""Zero-OpenGL lazy host container for ``Plot3DWidget`` (R-16 alignment panel contract).

This module deliberately performs zero top-level ``OpenGL``, ``pyqtgraph``, or
``ui.plot_3d_widget`` imports and never mutates ``os.environ["QT_OPENGL"]``.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

import numpy as np
import shiboken6
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QLabel, QSizePolicy, QVBoxLayout, QWidget

if TYPE_CHECKING:
    from ui.alignment_colorbar import ColorBarWidget

__all__ = ["LazyPlot3DHost"]

logger = logging.getLogger("LabApp.alignment_3d_host")

_DEFAULT_PLACEHOLDER_TEXT = "Select Auto Alignment to initialize the 3D viewer"


def _default_viewer_factory(host: QWidget) -> Any:
    """Lazily import and construct ``Plot3DWidget`` strictly on demand."""
    from ui.plot_3d_widget import Plot3DWidget

    return Plot3DWidget(host)


class LazyPlot3DHost(QWidget):
    """Host widget deferring OpenGL 3D viewer creation until first needed or shown."""

    def __init__(
        self,
        *,
        colorbar_widget: ColorBarWidget | None = None,
        viewer_factory: Callable[[QWidget], Any] | None = None,
        placeholder_text: str = _DEFAULT_PLACEHOLDER_TEXT,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        # The 3D visualizer yields vertical space before the alignment controls.
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Ignored)

        self._default_placeholder_text = placeholder_text
        self._colorbar_widget = colorbar_widget
        self._viewer_factory = viewer_factory
        self._viewer: Any | None = None
        self._is_initializing = False
        self._pending_mapping: tuple[np.ndarray, np.ndarray, np.ndarray, str] | None = None

        self.host_layout = QVBoxLayout(self)
        self.host_layout.setContentsMargins(0, 0, 0, 0)

        self.placeholder = QLabel(placeholder_text, self)
        self.placeholder.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.host_layout.addWidget(self.placeholder)

    @property
    def viewer(self) -> Any | None:
        """Return the initialized 3D viewer without triggering lazy construction."""
        return self._viewer

    @viewer.setter
    def viewer(self, value: Any | None) -> None:
        self._viewer = value

    @property
    def is_initializing(self) -> bool:
        """Whether ``ensure_viewer()`` is currently in progress."""
        return self._is_initializing

    @is_initializing.setter
    def is_initializing(self, value: bool) -> None:
        self._is_initializing = bool(value)

    @property
    def pending_mapping(self) -> tuple[np.ndarray, np.ndarray, np.ndarray, str] | None:
        """Buffered ``(x, y, z, title)`` mapping snapshot awaiting viewer replay."""
        return self._pending_mapping

    @pending_mapping.setter
    def pending_mapping(self, value: tuple[np.ndarray, np.ndarray, np.ndarray, str] | None) -> None:
        self._pending_mapping = value

    def _restore_placeholder(self) -> None:
        if self.host_layout.indexOf(self.placeholder) < 0:
            self.host_layout.addWidget(self.placeholder)
        self.placeholder.show()

    def ensure_viewer(self) -> Any | None:
        """Create and retain the 3D viewer on the GUI thread, replaying any pending map."""
        if self._viewer is not None:
            return self._viewer
        if self._is_initializing:
            return None

        widget: Any = None
        self._is_initializing = True
        self.placeholder.setText(self._default_placeholder_text)
        try:
            factory = self._viewer_factory if self._viewer_factory is not None else _default_viewer_factory
            widget = factory(self)
            assert widget is not None
            if self._colorbar_widget is not None:
                widget.colormap_updated.connect(self._colorbar_widget.update_colormap)
            if self._pending_mapping is not None:
                x_coords, y_coords, z_grid, title = self._pending_mapping
                widget.update_plot(x_coords, y_coords, z_grid)
                widget.title_label.setText(title)
            self.host_layout.removeWidget(self.placeholder)
            self.placeholder.hide()
            self._viewer = widget
            self.host_layout.addWidget(widget)
            if self._pending_mapping is not None:
                self._pending_mapping = None
        except Exception:
            if self._viewer is widget:
                self._viewer = None
            self._dispose_failed_viewer(widget)
            self._restore_placeholder()
            raise
        finally:
            self._is_initializing = False
        return self._viewer

    def _dispose_failed_viewer(self, widget: Any) -> None:
        if widget is None or not shiboken6.isValid(widget):
            return
        cleanup_fn = getattr(widget, "cleanup", None)
        if callable(cleanup_fn):
            try:
                cleanup_fn()
            except Exception:
                logger.debug("Cleanup of failed 3D viewer raised", exc_info=True)
        self.host_layout.removeWidget(widget)
        widget.setParent(None)
        widget.deleteLater()

    def set_mapping_result(self, x: Any, y: Any, z: Any, title: str = "Power Map") -> bool:
        """Buffer or render a deep-copied mapping snapshot, rolling back on render failure."""
        snapshot = (
            np.array(x, copy=True),
            np.array(y, copy=True),
            np.array(z, copy=True),
            title,
        )
        self._pending_mapping = snapshot
        viewer = self._viewer
        if viewer is None:
            return True
        try:
            viewer.update_plot(*snapshot[:3])
            viewer.title_label.setText(title)
            self._pending_mapping = None
            return True
        except Exception as exc:  # Retain power map and recover on OpenGL failure.
            logger.exception("Could not render the completed power map")
            self.discard_viewer()
            self.placeholder.setText(
                f"Power map retained; 3D viewer unavailable: {exc}. Select Auto Alignment to retry."
            )
            return False

    def handle_show_event(self) -> bool:
        """Lazily initialize the viewer on show, degrading cleanly to placeholder text on failure."""
        try:
            self.ensure_viewer()
            return True
        except Exception as exc:  # Preserve graceful placeholder fallback on GL failure.
            logger.exception("Could not initialize the 3D power map")
            self.discard_viewer()
            self.placeholder.setText(f"3D viewer unavailable: {exc}. Select Auto Alignment to retry.")
            return False

    def discard_viewer(self) -> None:
        """Clean up, detach, and schedule deletion of any active viewer, restoring the placeholder."""
        widget = self._viewer
        if widget is not None:
            if shiboken6.isValid(widget):
                cleanup_fn = getattr(widget, "cleanup", None)
                if callable(cleanup_fn):
                    cleanup_fn()
                self.host_layout.removeWidget(widget)
                widget.setParent(None)
                widget.deleteLater()
            self._viewer = None
        self._restore_placeholder()

    def cleanup(self) -> None:
        """Release viewer OpenGL resources idempotently without clearing ``self._viewer``."""
        widget = self._viewer
        if widget is not None and shiboken6.isValid(widget):
            cleanup_fn = getattr(widget, "cleanup", None)
            if callable(cleanup_fn):
                cleanup_fn()

    def reset_for_reuse(self) -> None:
        """Reset host state, placeholder text, pending snapshot, and colorbar for fixture reuse."""
        self.discard_viewer()
        self._is_initializing = False
        self._pending_mapping = None
        self.placeholder.setText(self._default_placeholder_text)
        if self._colorbar_widget is not None:
            self._colorbar_widget.update_colormap(None, 0.0, 0.0)
