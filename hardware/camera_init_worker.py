"""Background Qt worker initializing either a simulated or physical camera instance."""

from __future__ import annotations

import logging
import threading
from typing import Any, override

from PySide6.QtCore import QCoreApplication, QThread, Signal, Slot

from hardware.camera import VimbaCam
from hardware.simulated_camera import SimulatedCamera
from logic.config_model import CameraConfig
from logic.task_runner import BaseWorker

logger = logging.getLogger("LabApp.CameraInit")


class CameraInitWorker(BaseWorker):
    """A worker that initializes a single camera in a separate thread."""

    # Signal: Emits the identifier, successfully opened camera object (or None), and original config.
    camera_initialized = Signal(str, object, CameraConfig)

    def __init__(self, identifier: str, cam_config: CameraConfig, parent=None):
        super().__init__(parent)
        self.identifier = identifier
        self.cam_config = cam_config
        self._is_running = True
        self._cancel_event = threading.Event()

    def cancel(self) -> None:
        """Cancel initialization promptly if it is waiting for discovery."""
        self._is_running = False
        self._cancel_event.set()

    def _move_to_app_thread(self, cam_instance: Any) -> None:
        app = QCoreApplication.instance()
        if app is not None and QThread.currentThread() is not app.thread():
            cam_instance.moveToThread(app.thread())

    def _init_simulated_camera(self) -> None:
        cam_instance = SimulatedCamera(
            identifier=self.identifier,
            camera_name=f"{self.cam_config.name} [SIMULATED]",
            flip_horizontal=self.cam_config.flip_horizontal,
            width=self.cam_config.simulation_width,
            height=self.cam_config.simulation_height,
        )
        self._move_to_app_thread(cam_instance)
        # The GUI thread opens the simulator after receiving it so QObject ownership stays on GUI thread.
        self.camera_initialized.emit(self.identifier, cam_instance, self.cam_config)

    def _init_physical_camera(self) -> None:
        cam_instance = VimbaCam(
            identifier=self.identifier,
            camera_name=self.cam_config.name,
            flip_horizontal=self.cam_config.flip_horizontal,
        )
        # Failed/cancelled cameras never reach MainWindow. Keep native objects under the worker so
        # retirement moves and destroys them on the GUI thread, including traceback references.
        cam_instance.setParent(self)
        set_cancel_event = getattr(cam_instance, "set_discovery_cancel_event", None)
        if callable(set_cancel_event):
            set_cancel_event(self._cancel_event)
        try:
            if self._cancel_event.is_set():
                cam_instance.close()
                return
            if cam_instance.open():
                if self._cancel_event.is_set():
                    cam_instance.close()
                    return
                logger.info("Worker successfully opened camera: %s", self.cam_config.name)
                cam_instance.setParent(None)
                self._move_to_app_thread(cam_instance)
                self.camera_initialized.emit(self.identifier, cam_instance, self.cam_config)
            else:
                logger.error("Worker failed to open camera: %s", self.cam_config.name)
                cam_instance.close()
                if not self._cancel_event.is_set():
                    self.camera_initialized.emit(self.identifier, None, self.cam_config)
        except Exception:
            cam_instance.close()
            raise

    @override
    @Slot()
    def run(self) -> None:
        """Create and open the configured camera instance."""
        if not self._is_running:
            self.finished.emit()
            return
        logger.info("Worker starting initialization for: %s (ID: %s)", self.cam_config.name, self.identifier)
        try:
            if self.cam_config.backend == "simulation":
                self._init_simulated_camera()
            else:
                self._init_physical_camera()
        except Exception:
            logger.exception("Exception in camera init worker for %s", self.cam_config.name)
            if not self._cancel_event.is_set():
                self.camera_initialized.emit(self.identifier, None, self.cam_config)
        finally:
            self.finished.emit()
