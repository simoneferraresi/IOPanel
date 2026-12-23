"""Opt-in simulation smoke verification for source and frozen IOPanel builds.

Imported lazily from ``app.py`` only when ``--smoke-test`` is passed. Normal
GUI startup never imports this module.
"""

from __future__ import annotations

import importlib
import io
import logging
import struct
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from PySide6.QtCore import QObject, QSettings, QTimer
from PySide6.QtWidgets import QApplication

from ui.app_settings import AppSettings

if TYPE_CHECKING:
    from logic.config_model import AppConfig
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


def _pack_mat_v5_subelement(mdtype: int, payload: bytes, endian: str) -> bytes:
    pad = (-len(payload)) % 8
    return struct.pack(f"{endian}II", mdtype, len(payload)) + payload + (b"\x00" * pad)


def _build_miutf32_char_element(name: str, text: str, endian: str) -> bytes:
    """Build an uncompressed MAT-v5 ``mxCHAR_CLASS`` (4) element encoded as ``miUTF32`` (18)."""
    codec = "utf-32-le" if endian == "<" else "utf-32-be"
    body = (
        _pack_mat_v5_subelement(6, struct.pack(f"{endian}2I", 4, 0), endian)
        + _pack_mat_v5_subelement(5, struct.pack(f"{endian}2i", 1, len(text)), endian)
        + _pack_mat_v5_subelement(1, name.encode("latin1"), endian)
        + _pack_mat_v5_subelement(18, text.encode(codec), endian)
    )
    return struct.pack(f"{endian}II", 14, len(body)) + body


def _verify_direct_mat_roundtrip(fmt: Literal["4", "5"], *, do_compression: bool) -> None:
    import numpy as np
    from scipy.io import loadmat, savemat, whosmat

    expected_wl = np.array([1500.0, 1501.5, 1503.0], dtype=np.float64)
    expected_label = f"smoke-mat{fmt}"
    buf = io.BytesIO()
    payload = {"wl_nm": expected_wl, "label": expected_label}
    if fmt == "5":
        savemat(buf, payload, format="5", do_compression=do_compression)
    else:
        savemat(buf, payload, format="4")

    buf.seek(0)
    names = {name for name, _shape, _dtype in whosmat(buf)}
    if not {"wl_nm", "label"}.issubset(names):
        raise RuntimeError(f"MAT-v{fmt} whosmat missing expected variables: {sorted(names)}")

    buf.seek(0)
    loaded = loadmat(buf, squeeze_me=False, chars_as_strings=True)
    loaded_wl = np.asarray(loaded["wl_nm"], dtype=np.float64).reshape(-1)
    loaded_label = str(np.asarray(loaded["label"]).reshape(-1)[0])
    if not np.array_equal(loaded_wl, expected_wl) or loaded_label != expected_label:
        raise RuntimeError(f"MAT-v{fmt} loadmat round-trip mismatch: label={loaded_label!r}")


def _verify_miutf32_mat_fallback() -> None:
    import numpy as np
    from scipy.io import savemat

    from logic.io.mat_scan_reader import load_mat_scan
    from logic.io.schemas import DEFAULT_SCAN_IMPORT_LIMITS

    wl = np.array([1500.0, 1501.0, 1502.0], dtype=np.float64)
    det1 = np.array([-1.5, 0.25, 2.0], dtype=np.float64)
    inactive = np.array([np.nan, np.nan, np.nan], dtype=np.float64)
    expected_comment = "smoke utf32 caf\u00e9 \U0001f600"
    base_fields = {
        "schema_version": np.int32(2),
        "wl_nm": wl,
        "transfer_function_det_1_dB": det1,
        "transfer_function_det_2_dB": inactive,
        "transfer_function_det_3_dB": inactive,
        "transfer_function_det_4_dB": inactive,
        "active_detector_count": np.int32(1),
        "active_detector_ids": np.array([1], dtype=np.int32),
        "active_detector_mask": np.array([1, 0, 0, 0], dtype=np.int32),
        "completed_at_utc": "2026-10-01T12:30:00Z",
        "res_pm": np.int32(10),
        "speed_nms": "5",
        "lp_set": "1.0",
        "lp_unit": "mW",
        "laser_input": "LI_1",
        "backend": "smoke.scipy",
        "simulated": np.uint8(1),
        "result_kind": "SUCCESS",
        "raw_result_code": np.int32(0),
    }

    buf = io.BytesIO()
    savemat(buf, base_fields, format="5", do_compression=False)
    prefix = buf.getvalue()
    endian = "<" if prefix[126:128] == b"IM" else ">"
    mat_bytes = prefix + _build_miutf32_char_element("comment", expected_comment, endian)

    with tempfile.TemporaryDirectory(prefix="iopanel-smoke-mat-") as temp_dir:
        mat_path = Path(temp_dir) / "smoke_miutf32.mat"
        mat_path.write_bytes(mat_bytes)
        decoded = load_mat_scan(mat_path, limits=DEFAULT_SCAN_IMPORT_LIMITS)

    if (
        decoded["comment"] != expected_comment
        or not np.array_equal(decoded["wavelengths_nm"], wl)
        or not np.array_equal(decoded["detector_data"][0], det1)
    ):
        raise RuntimeError(f"miUTF32 MAT fallback decode mismatch: comment={decoded.get('comment')!r}")


def _verify_scipy_io(logger: logging.Logger) -> int | None:
    try:
        _verify_direct_mat_roundtrip("5", do_compression=True)
        _verify_direct_mat_roundtrip("4", do_compression=False)
        _verify_miutf32_mat_fallback()
    except Exception:
        logger.exception("Smoke SciPy I/O verification failed.")
        return 8
    logger.info("SMOKE_SCIPY_IO_OK formats=mat4,mat5,miUTF32")
    return None


def verify_smoke_environment(config_path: Path, logger: logging.Logger) -> int | None:
    """Run pre-window smoke checks for bundled resources, PyVISA, diagnostics, and SciPy I/O.

    Returns ``None`` when all checks succeed, or the non-zero smoke exit code.
    """
    for check_fn in (
        lambda: _verify_smoke_resources(logger),
        lambda: _verify_pyvisa_imports(logger),
        lambda: _verify_environment_diagnostics(config_path, logger),
        lambda: _verify_scipy_io(logger),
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
