"""Repeat simulated MainWindow construction and shutdown for Qt CI diagnostics."""

from __future__ import annotations

import json
import os
import sys
import time
import traceback
from pathlib import Path
from typing import Any, cast

import shiboken6
from PySide6.QtCore import QCoreApplication, QEvent, QSettings
from PySide6.QtWidgets import QApplication

import app
from hardware import ct400_init_worker
from hardware.dummy_ct400 import DummyCT400
from logic.config_model import AppConfig
from ui import main_window as main_window_module
from ui.app_settings import AppSettings
from ui.plots import matlab_fig_export
from ui.shell import camera_controller


def _config() -> AppConfig:
    config_path = Path(os.environ["IOPANEL_QT_STRESS_CONFIG"])
    return AppConfig.from_ini_dict(app.load_raw_config_from_ini(config_path))


CLOSE_DRAIN_TIMEOUT_S = 5.0


def _emit(event: str, **fields: object) -> None:
    print(json.dumps({"event": event, "monotonic": time.monotonic(), **fields}), flush=True)


def _has_active_init_tasks(window: Any) -> bool:
    """Return True if any still-valid init task worker QThread is running."""
    services = getattr(window, "services", None)
    init_tasks = getattr(services, "init_tasks", None)
    tasks = init_tasks.snapshot() if init_tasks is not None else ()
    for task in tasks:
        thread = getattr(task, "worker_thread", None)
        if thread is not None and shiboken6.isValid(thread) and thread.isRunning():
            return True
    return False


def _drain_window_close(window: Any, app_instance: Any, *, timeout_s: float = CLOSE_DRAIN_TIMEOUT_S) -> bool:
    """Close the window and pump Qt events until async workers and shutdown complete."""
    if not shiboken6.isValid(window):
        return True
    window.close()
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        app_instance.processEvents()
        if not shiboken6.isValid(window):
            return True
        if not _has_active_init_tasks(window) and window.is_shutdown_complete():
            return True
        time.sleep(0.01)
    app_instance.processEvents()
    if not shiboken6.isValid(window):
        return True
    return not _has_active_init_tasks(window) and bool(window.is_shutdown_complete())


def main() -> int:
    cycles = int(os.environ.get("IOPANEL_QT_STRESS_CYCLES", "20"))
    if cycles < 1:
        raise ValueError("IOPANEL_QT_STRESS_CYCLES must be positive")

    # The synthetic config is written by the supervisor. Never read the lab config.
    app_instance = QApplication.instance() or QApplication(sys.argv[:1])
    cast(Any, ct400_init_worker.CT400InitWorker)._find_dll = lambda _worker: None
    cast(Any, camera_controller.CameraLifecycleController).start_vimbasystem = lambda _ctrl: None
    matlab_fig_export.MATLAB_ENGINE_AVAILABLE = False

    for cycle in range(1, cycles + 1):
        _emit("cycle_started", cycle=cycle, cycles=cycles)
        window = None
        try:
            settings_path = Path(os.environ["IOPANEL_QT_STRESS_CONFIG"]).parent / f"settings-{cycle}.ini"
            settings = AppSettings(QSettings(str(settings_path), QSettings.Format.IniFormat))
            window = main_window_module.MainWindow(_config(), settings=settings)
            window.show()
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline and (
                len(window.cameras) != len(window.config.cameras)
                or any(not panel.has_rendered_frame() for panel in window.camera_panels.values())
                or not isinstance(window.ct400_device, DummyCT400)
            ):
                app_instance.processEvents()
                time.sleep(0.01)
            assert window.camera_panels, "simulated camera placeholder was not constructed"
            assert len(window.cameras) == len(window.config.cameras), "not every simulated camera initialized"
            assert all(panel.has_rendered_frame() for panel in window.camera_panels.values()), (
                "not every simulated camera displayed a converted frame"
            )
            assert isinstance(window.ct400_device, DummyCT400), "safe DummyCT400 initialization did not complete"
            assert window.piezo_left is None and window.piezo_right is None, "unexpected piezo initialization"
            assert not window.vmb_instance, "unexpected Vimba system initialization"
            _drain_window_close(window, app_instance, timeout_s=CLOSE_DRAIN_TIMEOUT_S)
            if _has_active_init_tasks(window):
                raise AssertionError("initialization task remained active after close")
            assert window.is_shutdown_complete(), "window did not finish asynchronous shutdown"
            window.deleteLater()
            QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
            assert not shiboken6.isValid(window), "native window survived its lifecycle cycle"
            _emit("cycle_completed", cycle=cycle)
        except Exception as exc:  # noqa: BLE001 - retain the failure and shut down this diagnostic cycle.
            _emit("cycle_failed", cycle=cycle, error=repr(exc), traceback=traceback.format_exc())
            if window is not None and shiboken6.isValid(window):
                try:
                    closed = _drain_window_close(window, app_instance, timeout_s=CLOSE_DRAIN_TIMEOUT_S)
                    if closed and shiboken6.isValid(window):
                        delete_later = getattr(window, "deleteLater", None)
                        if callable(delete_later):
                            delete_later()
                        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
                except Exception as cleanup_exc:  # noqa: BLE001 - preserve original failure exit code.
                    _emit("cycle_cleanup_failed", cycle=cycle, error=repr(cleanup_exc))
            return 1

    _emit("stress_completed", cycles=cycles)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
