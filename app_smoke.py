"""Opt-in simulation smoke verification for source and frozen IOPanel builds.

Imported lazily from ``app.py`` only when ``--smoke-test`` is passed. Normal
GUI startup never imports this module.
"""

from __future__ import annotations

import importlib
import logging
from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtCore import QObject, QSettings, QTimer
from PySide6.QtWidgets import QApplication

from app_settings import AppSettings

if TYPE_CHECKING:
    from config_model import AppConfig
    from ui.main_window import MainWindow

__all__ = [
    "create_smoke_settings",
    "schedule_smoke_shutdown",
    "verify_smoke_environment",
]


def create_smoke_settings(log_file: Path) -> AppSettings:
    """Return an isolated INI-backed ``AppSettings`` beside the smoke log."""
    # LOCALAPPDATA redirects smoke logs, but Windows NativeFormat settings
    # still use the operator's registry. Keep diagnostic preferences beside
    # its log instead; never restore or overwrite the operator's UI state.
    backend = QSettings(str(log_file.with_name("smoke-settings.ini")), QSettings.Format.IniFormat)
    return AppSettings(backend)


def _verify_smoke_resources(logger: logging.Logger) -> int | None:
    from ui.application_icons import application_icon
    from ui.typography import loaded_font_families

    icon = application_icon("optical_burst")
    sans_font, mono_font = loaded_font_families()
    if icon.isNull() or not sans_font or not mono_font:
        logger.error("Smoke resource verification failed: bundled icon or fonts unavailable.")
        return 3
    logger.info("SMOKE_RESOURCES_OK icon=optical_burst fonts=%s,%s", sans_font, mono_font)
    return None


def _verify_pyvisa_imports(logger: logging.Logger) -> int | None:
    try:
        importlib.import_module("pyvisa.ctwrapper")
        importlib.import_module("pyvisa.resources.gpib")
    except Exception:
        logger.exception("Smoke PyVISA import verification failed.")
        return 6
    logger.info("SMOKE_PYVISA_OK modules=pyvisa.ctwrapper,pyvisa.resources.gpib")
    return None


def _verify_environment_diagnostics(config_path: Path, logger: logging.Logger) -> int | None:
    from logic.environment_diagnostics import Status, collect_diagnostics

    diagnostics_report = collect_diagnostics(config_path)
    checks = diagnostics_report.get("checks", [])
    misconfigured = [check["id"] for check in checks if check.get("status") == Status.MISCONFIGURED]
    if misconfigured:
        logger.error("Smoke diagnostics reported MISCONFIGURED checks: %s", ", ".join(misconfigured))
        return 7
    logger.info("SMOKE_DIAGNOSTICS_OK checks=%d misconfigured=0", len(checks))
    return None


def verify_smoke_environment(config_path: Path, logger: logging.Logger) -> int | None:
    """Run pre-window smoke checks for bundled resources, PyVISA, and diagnostics.

    Returns ``None`` when all checks succeed, or the non-zero smoke exit code.
    """
    for check_fn in (
        lambda: _verify_smoke_resources(logger),
        lambda: _verify_pyvisa_imports(logger),
        lambda: _verify_environment_diagnostics(config_path, logger),
    ):
        failure_code = check_fn()
        if failure_code is not None:
            return failure_code
    return None


class _SmokeShutdownMonitor(QObject):
    """Poll deferred startup and rendered camera frames before closing the smoke window."""

    def __init__(
        self,
        app: QApplication,
        window: MainWindow,
        app_config: AppConfig,
        log_file_path: Path,
        logger: logging.Logger,
    ) -> None:
        super().__init__(window)
        self._app = app
        self._window = window
        self._app_config = app_config
        self._log_file_path = log_file_path
        self._logger = logger

    def start(self) -> None:
        self._schedule_next_poll()

    def _schedule_next_poll(self) -> None:
        # Closure holds a strong reference to ``self`` across the QTimer.singleShot hop
        # while the QObject context cancels delivery if ``window`` is destroyed first.
        def _tick() -> None:
            self._poll()

        QTimer.singleShot(100, self, _tick)

    def _close_with_code(self, code: int) -> None:
        # app.exit() must follow accepted asynchronous window close;
        # otherwise its event loop abandons worker retirement callbacks.
        app = self._app
        if self._window.is_shutdown_complete():
            QTimer.singleShot(0, lambda: app.exit(code))
            return
        app.setQuitOnLastWindowClosed(False)
        self._window.shutdown_complete.connect(lambda: QTimer.singleShot(0, lambda: app.exit(code)))
        self._window.close()

    def _verify_and_save_camera_frame(self) -> bool:
        panels = list(self._window.camera_panels.values())
        if not panels or any(not panel.has_rendered_frame() for panel in panels):
            self._schedule_next_poll()
            return False
        image_path = Path(self._log_file_path).parent / "smoke-camera.png"
        if panels[0].save_latest_frame(image_path):
            self._logger.info("SMOKE_CAMERA_FRAME_OK screenshot=%s", image_path)
            return True
        self._logger.error("Smoke camera frame could not be saved.")
        self._close_with_code(5)
        return False

    def _poll(self) -> None:
        if self._window.is_shutdown_requested() or self._window.is_shutdown_complete():
            return
        if not self._window.is_lazy_init_complete():
            self._schedule_next_poll()
            return
        expected_cameras = sum(cam.enabled for cam in self._app_config.cameras.values())
        actual_cameras = len(self._window.cameras)
        self._logger.info("SMOKE_SIMULATION_READY cameras=%d/%d", actual_cameras, expected_cameras)
        if actual_cameras != expected_cameras:
            self._logger.error("Smoke camera initialization incomplete.")
            self._close_with_code(4)
            return
        if expected_cameras and not self._verify_and_save_camera_frame():
            return
        self._window.close()


def schedule_smoke_shutdown(
    app: QApplication,
    window: MainWindow,
    app_config: AppConfig,
    log_file_path: Path,
    logger: logging.Logger,
) -> None:
    """Schedule readiness verification, camera screenshot capture, and graceful close."""
    monitor = _SmokeShutdownMonitor(app, window, app_config, log_file_path, logger)
    monitor.start()
