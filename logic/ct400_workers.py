"""QtCore-only CT400 connection and power-monitor fetch workers (Layer 2B; zero QtGui/QtWidgets)."""

from __future__ import annotations

import logging
import sys
import threading
from typing import TYPE_CHECKING, Any, override

from PySide6.QtCore import QMutex, QMutexLocker, QObject, QRunnable, QThread, Signal, Slot

from config_model import AppConfig
from hardware.ct400_types import Enable, LaserInput, PowerData
from hardware.interfaces import AbstractCT400
from logic.ct400_panel_presenter import ScanRequest
from logic.laser_power import resolve_laser_source, resolve_safe_disable_parameters

if TYPE_CHECKING:
    from logic.ct400_scan_worker import ScanSafetyIssue, ScanWorker

logger = logging.getLogger("LabApp.control_panel")

__all__ = [
    "CT400ConnectionSignals",
    "CT400ConnectionWorker",
    "PowerFetchWorker",
    "ScanRequest",
    "ScanSafetyIssue",
    "ScanWorker",
]


def _ct400_error_types() -> tuple[type[Exception], ...]:
    ct400_mod = sys.modules.get("hardware.ct400")
    error_cls = getattr(ct400_mod, "CT400Error", None) if ct400_mod is not None else None
    return (error_cls,) if isinstance(error_cls, type) and issubclass(error_cls, Exception) else ()


class CT400ConnectionSignals(QObject):
    """Holds signals for ``CT400ConnectionWorker``."""

    connection_succeeded = Signal(str, object, int, object)
    connection_failed = Signal(str, int, object)
    disconnection_succeeded = Signal(str, int, object)
    disconnection_failed = Signal(str, int, object)
    finished = Signal(int, object)


class CT400ConnectionWorker(QRunnable):
    """``QRunnable`` handling CT400 laser connection and disconnection on the thread pool."""

    def __init__(
        self,
        ct400_device: AbstractCT400,
        config: AppConfig,
        connect: bool,
        laser_input: LaserInput | None = None,
        operation_token: int = 0,
        connect_speed_nm_s: int | None = None,
    ) -> None:
        super().__init__()
        self.connect_speed_nm_s = config.scan_defaults.speed_nm_s if connect_speed_nm_s is None else connect_speed_nm_s
        self.ct400 = ct400_device
        self.config = config
        self.is_connect_operation = connect
        self.laser_input = laser_input or LaserInput(config.scan_defaults.input_port)
        self.operation_token = operation_token
        self.signals = CT400ConnectionSignals()

    @override
    @Slot()
    def run(self) -> None:
        """Perform the configured CT400 connection or disconnection command."""
        try:
            if self.is_connect_operation:
                logger.info("ConnectionWorker (Runnable): Starting connection.")
                gpib = self.config.instruments.tunics_gpib_address
                laser_input = self.laser_input
                min_wl = self.config.scan_defaults.min_wavelength_nm
                max_wl = self.config.scan_defaults.max_wavelength_nm
                speed = self.connect_speed_nm_s
                laser_type_enum = resolve_laser_source(self.config.instruments.tunics_laser_type)
                self.ct400.set_laser(
                    laser_input=laser_input,
                    enable=Enable.ENABLE,
                    gpib_address=gpib,
                    laser_type=laser_type_enum,
                    min_wavelength=min_wl,
                    max_wavelength=max_wl,
                    speed=speed,
                )
                success_msg = f"CT400 Connected (Input {laser_input.value})"
                logger.info(f"ConnectionWorker: {success_msg}")
                self.signals.connection_succeeded.emit(success_msg, self.laser_input, self.operation_token, self.ct400)
            else:
                logger.info("ConnectionWorker (Runnable): Starting disconnection.")
                disable_params = resolve_safe_disable_parameters(self.config.scan_defaults)
                self.ct400.cmd_laser(
                    laser_input=self.laser_input,
                    enable=Enable.DISABLE,
                    wavelength=disable_params.wavelength_nm,
                    power=disable_params.power_mw,
                )
                success_msg = "CT400 Disconnected"
                logger.info(f"ConnectionWorker: {success_msg}")
                self.signals.disconnection_succeeded.emit(success_msg, self.operation_token, self.ct400)

        except Exception as exc:
            error_msg = f"Operation Failed: {exc}"
            logger.exception(f"ConnectionWorker: {error_msg}")
            if self.is_connect_operation:
                self.signals.connection_failed.emit(error_msg, self.operation_token, self.ct400)
            else:
                self.signals.disconnection_failed.emit(error_msg, self.operation_token, self.ct400)
        finally:
            self.signals.finished.emit(self.operation_token, self.ct400)


class PowerFetchWorker(QObject):
    """Background worker polling instantaneous CT400 detector powers with cooperative stop barrier."""

    data_ready = Signal(PowerData)
    error_occurred = Signal(str)
    stop_completed = Signal()

    def __init__(self, ct400_device: AbstractCT400 | None, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._ct400_lock = threading.RLock()
        self._ct400: AbstractCT400 | None = ct400_device
        self._is_running_lock = QMutex()
        self._is_actually_running = True
        self._is_busy = False
        self._busy_lock = QMutex()

    @property
    def ct400(self) -> AbstractCT400 | None:
        with self._ct400_lock:
            return self._ct400

    @ct400.setter
    def ct400(self, value: AbstractCT400 | None) -> None:
        with self._ct400_lock:
            self._ct400 = value

    @Slot(object)
    def set_instrument(self, ct400_device: AbstractCT400 | None) -> None:
        """Synchronized device reference update."""
        self.ct400 = ct400_device

    def is_worker_running(self) -> bool:
        with QMutexLocker(self._is_running_lock):
            return self._is_actually_running

    def mark_running(self) -> None:
        """Thread-safely mark the worker active before starting monitor polling."""
        with QMutexLocker(self._is_running_lock):
            self._is_actually_running = True

    @Slot()
    def fetch_power(self) -> None:
        with QMutexLocker(self._busy_lock):
            if self._is_busy:
                return
            self._is_busy = True

        try:
            if not self.is_worker_running() or QThread.currentThread().isInterruptionRequested():
                return

            ct400 = self.ct400
            if ct400 is None:
                if self.is_worker_running():
                    self.error_occurred.emit("CT400 device is not available in worker.")
                return

            power_data_tuple: PowerData = ct400.get_all_powers()
            if self.is_worker_running():
                self.data_ready.emit(power_data_tuple)
        except _ct400_error_types() as exc:
            if self.is_worker_running():
                self.error_occurred.emit(f"CT400 Error: {exc}")
        except Exception as exc:  # noqa: BLE001  # Preserve CT400 worker recovery and cleanup behavior.
            if self.is_worker_running():
                self.error_occurred.emit(f"Unexpected error: {exc}")
        finally:
            with QMutexLocker(self._busy_lock):
                self._is_busy = False

    def request_stop(self) -> None:
        """Thread-safe cancellation flag only; never touches Qt affinity or hardware."""
        with QMutexLocker(self._is_running_lock):
            self._is_actually_running = False

    @Slot()
    def acknowledge_stop(self) -> None:
        """Queued behind pending reads, proving native device access has ended."""
        self.stop_completed.emit()


def __getattr__(name: str) -> Any:
    if name in ("ScanSafetyIssue", "ScanWorker"):
        from logic import ct400_scan_worker

        value = getattr(ct400_scan_worker, name)
        globals()[name] = value
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
