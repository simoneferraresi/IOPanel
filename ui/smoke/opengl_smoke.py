"""Frozen-app OpenGL capability and alignment-viewer diagnostic.

Imported only by the explicit ``--smoke-opengl-test`` path. Normal GUI startup
must not initialize OpenGL contexts, display diagnostic windows, or generate
these screenshots. The wrapper in ``app.py`` keeps the supported invocation
stable.
"""

from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication, QTabWidget, QWidget

if TYPE_CHECKING:
    from ui.alignment_panel import AlignmentPanel

__all__ = ["run_frozen_opengl_smoke"]

_VIEWER_WAIT_TIMEOUT_S = 8.0
_EXPECTED_AXIS_LABELS = ("X (\u00b5m)", "Y (\u00b5m)", "Power (a.u.)")
_INITIAL_PEAK_TITLE = "Power Map (Peak: 24.000 mW at X=2.00, Y=2.00 \u00b5m)"
_UPDATED_PEAK_TITLE = "Power Map (Peak: 25.000 mW at X=2.00, Y=2.00 \u00b5m)"


def _decode_gl_string(raw: object) -> str:
    if isinstance(raw, (bytes, bytearray)):
        return raw.decode("ascii", errors="replace")
    return str(raw) if raw else "unknown"


def _acquire_offscreen_context(logger: logging.Logger) -> tuple[Any, Any] | None:
    from PySide6 import QtGui

    probe_surface = QtGui.QOffscreenSurface()
    probe_context = QtGui.QOpenGLContext()
    try:
        probe_surface.create()
        logger.info("SMOKE_OPENGL_PROBE surface_valid=%s", probe_surface.isValid())
        if not probe_surface.isValid():
            probe_surface.destroy()
            logger.info("SMOKE_OPENGL_UNAVAILABLE %s", {"reason": "Qt could not create an offscreen OpenGL surface"})
            return None
        context_created = probe_context.create()
        logger.info("SMOKE_OPENGL_PROBE context_created=%s", context_created)
        if not context_created or not probe_context.isValid():
            probe_surface.destroy()
            logger.info(
                "SMOKE_OPENGL_UNAVAILABLE %s",
                {"reason": "Qt could not create a valid offscreen OpenGL context"},
            )
            return None
        if not probe_context.makeCurrent(probe_surface):
            probe_surface.destroy()
            logger.info(
                "SMOKE_OPENGL_UNAVAILABLE %s",
                {"reason": "Qt could not make the offscreen OpenGL context current"},
            )
            return None
        return probe_surface, probe_context
    except BaseException:
        probe_surface.destroy()
        raise


def _probe_offscreen_opengl(logger: logging.Logger) -> dict[str, object] | None:
    """Verify offscreen OpenGL 2.0+ capability without mutating backend policy."""
    import OpenGL

    # Disable PyOpenGL 4+ GL_KHR_debug callbacks before the first OpenGL.GL import
    # so pure-Python ctypes retains deterministic per-call glGetError() across Qt
    # offscreen-probe and viewer context lifecycles.
    OpenGL.ERROR_DEBUG_OUTPUT = False
    from OpenGL import GL
    from OpenGL.error import GLError

    acquired = _acquire_offscreen_context(logger)
    if acquired is None:
        return None
    probe_surface, probe_context = acquired
    try:
        probe_vendor = GL.glGetString(GL.GL_VENDOR)
        probe_renderer = GL.glGetString(GL.GL_RENDERER)
        probe_version = GL.glGetString(GL.GL_VERSION)
        probe_format = probe_context.format()
    except GLError as exc:
        probe_context.doneCurrent()
        probe_surface.destroy()
        logger.info(
            "SMOKE_OPENGL_UNAVAILABLE %s",
            {"reason": "OpenGL context rejected its basic capability query", "error": repr(exc)},
        )
        return None
    except Exception:
        logger.exception("OpenGL capability probe setup failed")
        probe_context.doneCurrent()
        probe_surface.destroy()
        raise

    probe_details: dict[str, object] = {
        "vendor": _decode_gl_string(probe_vendor),
        "renderer": _decode_gl_string(probe_renderer),
        "version": _decode_gl_string(probe_version),
        "major": probe_format.majorVersion(),
        "minor": probe_format.minorVersion(),
        "profile": str(probe_format.profile()),
    }
    try:
        GL.glClearColor(0.0, 0.0, 0.0, 1.0)
        GL.glFinish()
    except GLError as exc:
        probe_context.doneCurrent()
        probe_surface.destroy()
        logger.info("SMOKE_OPENGL_UNAVAILABLE %s", {**probe_details, "reason": repr(exc)})
        return None

    probe_context.doneCurrent()
    probe_surface.destroy()
    logger.info("SMOKE_OPENGL_CAPABILITY %s", probe_details)
    if probe_format.majorVersion() < 2:
        logger.info(
            "SMOKE_OPENGL_UNAVAILABLE %s",
            {**probe_details, "reason": "PyQtGraph 3D requires an OpenGL 2.0 capable context"},
        )
        return None
    return probe_details


def _verify_viewer_gl_context(viewer: Any, logger: logging.Logger) -> dict[str, str] | None:
    """Validate the viewer widget's OpenGL context and perform a clean clear/finish check."""
    from OpenGL import GL

    context = viewer.view.context()
    if context is None or not context.isValid():
        return None
    viewer.view.makeCurrent()
    try:
        vendor = _decode_gl_string(GL.glGetString(GL.GL_VENDOR))
        renderer = _decode_gl_string(GL.glGetString(GL.GL_RENDERER))
        version = _decode_gl_string(GL.glGetString(GL.GL_VERSION))
        context_format = context.format()
        logger.info(
            "SMOKE_OPENGL_CONTEXT vendor=%s renderer=%s version=%s requested=%d.%d profile=%s actual=%d.%d",
            vendor,
            renderer,
            version,
            viewer.view.format().majorVersion(),
            viewer.view.format().minorVersion(),
            str(viewer.view.format().profile()),
            context_format.majorVersion(),
            context_format.minorVersion(),
        )
        prior_error = GL.glGetError()
        GL.glClearColor(0.05, 0.05, 0.05, 1.0)
        GL.glFinish()
        clear_error = GL.glGetError()
    finally:
        viewer.view.doneCurrent()
    if prior_error != GL.GL_NO_ERROR or clear_error != GL.GL_NO_ERROR:
        raise RuntimeError(f"OpenGL error before/after glClearColor: {prior_error:#x}/{clear_error:#x}")
    return {
        "vendor": vendor,
        "renderer": renderer,
        "version": version,
        "profile": str(context_format.profile()),
    }


def _verify_initial_viewer_state(panel: AlignmentPanel, viewer: Any) -> None:
    """Assert pending map replay populated the surface, axes, labels, title, and colorbar."""
    if viewer.title_label.text() != _INITIAL_PEAK_TITLE:
        raise AssertionError(f"pending map title mismatch: {viewer.title_label.text()!r}")
    required_items = (
        viewer.grid_item,
        viewer.x_axis,
        viewer.y_axis,
        viewer.z_axis,
        viewer.x_label,
        viewer.y_label,
        viewer.z_label,
    )
    if viewer.surface_plot is None or any(item not in viewer.view.items for item in required_items):
        raise AssertionError("surface, grid, axis lines, or axis labels are missing")
    actual_labels = (viewer.x_label.text, viewer.y_label.text, viewer.z_label.text)
    if actual_labels != _EXPECTED_AXIS_LABELS:
        raise AssertionError("3D axis labels are missing or malformed")
    if panel.colorbar_widget.min_label.text() != "0.000 mW":
        raise AssertionError("first-view colorbar minimum was not restored")
    if panel.colorbar_widget.max_label.text() != "24.000 mW":
        raise AssertionError("first-view colorbar maximum was not restored")


def _verify_update_and_capture(
    app: QApplication,
    panel: AlignmentPanel,
    viewer: Any,
    grid: tuple[Any, Any, Any],
    log_file: Path,
) -> dict[str, str]:
    """Apply a follow-up map update, capture framebuffer/widget/colorbar PNGs, and check labels."""
    x, y, z = grid
    panel.on_mapping_finished(x, y, z + 1.0)
    app.processEvents()

    framebuffer = viewer.view.grabFramebuffer()
    if framebuffer.isNull() or framebuffer.width() < 1 or framebuffer.height() < 1:
        raise AssertionError("OpenGL viewer returned an empty framebuffer")
    framebuffer_path = log_file.parent / "smoke-opengl-framebuffer.png"
    if not framebuffer.save(str(framebuffer_path)):
        raise AssertionError("could not save the rendered OpenGL framebuffer")
    screenshot = log_file.parent / "smoke-opengl.png"
    if not viewer.grab().save(str(screenshot)):
        raise AssertionError("could not save the full rendered viewer")
    colorbar_screenshot = log_file.parent / "smoke-opengl-colorbar.png"
    if not panel.colorbar_widget.grab().save(str(colorbar_screenshot)):
        raise AssertionError("could not save the rendered colorbar")

    if viewer.title_label.text() != _UPDATED_PEAK_TITLE:
        raise AssertionError("viewer title did not update after the next power map")
    min_text = panel.colorbar_widget.min_label.text()
    max_text = panel.colorbar_widget.max_label.text()
    if min_text != "1.000 mW" or max_text != "25.000 mW":
        raise AssertionError("colorbar did not update after the next power map")
    return {
        "screenshot": str(screenshot),
        "framebuffer": str(framebuffer_path),
        "colorbar": str(colorbar_screenshot),
    }


class _OpenGLSmokeController:
    """Coordinate synthetic alignment-panel OpenGL rendering checks and clean exit."""

    def __init__(self, app: QApplication, log_file: Path, logger: logging.Logger) -> None:
        import numpy as np

        from ui.alignment_panel import AlignmentPanel

        self._app = app
        self._log_file = log_file
        self._logger = logger
        self._completed = False
        self._started = 0.0

        x = np.linspace(-2.0, 2.0, 5)
        y = np.linspace(-2.0, 2.0, 5)
        z = np.arange(25, dtype=float).reshape(5, 5)
        self._grid = (x, y, z)
        self._panel = AlignmentPanel(None, None, None, suppress_modals=True)
        self._tabs = QTabWidget()
        self._tabs.addTab(QWidget(), "Power Monitor")
        self._tabs.addTab(self._panel, "Auto Alignment")
        self._panel.on_mapping_finished(x, y, z)

    def start(self) -> None:
        self._tabs.resize(1100, 700)
        self._tabs.show()
        self._started = time.monotonic()
        QTimer.singleShot(0, lambda: self._tabs.setCurrentIndex(1))
        QTimer.singleShot(100, self._inspect_first_view)

    def _finish(self, code: int, event: str, **fields: object) -> None:
        if self._completed:
            return
        self._completed = True
        self._logger.info("%s %s", event, fields)
        self._tabs.close()
        self._app.exit(code)

    def _ready_viewer(self) -> Any | None:
        viewer = self._panel.plot_3d_widget
        if viewer is None:
            placeholder_text = self._panel.plot_placeholder.text()
            if "3D viewer unavailable:" in placeholder_text:
                self._finish(6, "SMOKE_OPENGL_FAILED", reason=placeholder_text)
            elif time.monotonic() - self._started < _VIEWER_WAIT_TIMEOUT_S:
                QTimer.singleShot(100, self._inspect_first_view)
            else:
                self._finish(6, "SMOKE_OPENGL_FAILED", reason="alignment viewer did not initialize")
            return None
        if not viewer.view.isValid():
            if time.monotonic() - self._started < _VIEWER_WAIT_TIMEOUT_S:
                QTimer.singleShot(100, self._inspect_first_view)
            else:
                self._finish(0, "SMOKE_OPENGL_UNAVAILABLE", reason="QOpenGLWidget has no valid context")
            return None
        return viewer

    def _verify_tab_reuse(self, viewer_identity: int) -> None:
        self._tabs.setCurrentIndex(0)
        self._app.processEvents()
        self._tabs.setCurrentIndex(1)
        self._app.processEvents()
        if self._tabs.currentIndex() != 1 or id(self._panel.plot_3d_widget) != viewer_identity:
            raise AssertionError("returning to Auto Alignment recreated or failed to restore the viewer")

    def _inspect_first_view(self) -> None:
        try:
            viewer = self._ready_viewer()
            if viewer is None:
                return
            context_info = _verify_viewer_gl_context(viewer, self._logger)
            if context_info is None:
                self._finish(0, "SMOKE_OPENGL_UNAVAILABLE", reason="Qt could not make the viewer context current")
                return
            _verify_initial_viewer_state(self._panel, viewer)
            captures = _verify_update_and_capture(self._app, self._panel, viewer, self._grid, self._log_file)
            self._verify_tab_reuse(id(viewer))
            self._finish(0, "SMOKE_OPENGL_VIEWER_OK", **context_info, **captures)
        except Exception as exc:
            self._logger.exception("Safe packaged OpenGL viewer smoke failed")
            self._finish(6, "SMOKE_OPENGL_FAILED", error=repr(exc))


def run_frozen_opengl_smoke(app: QApplication, log_file: Path, logger: logging.Logger) -> int:
    """Exercise the first real alignment viewer without constructing MainWindow or hardware workers."""
    if _probe_offscreen_opengl(logger) is None:
        return 0
    controller = _OpenGLSmokeController(app, log_file, logger)
    controller.start()
    result = app.exec()
    logger.info("SMOKE_OPENGL_EXIT code=%d", result)
    return result
