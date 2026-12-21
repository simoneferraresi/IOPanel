"""QtCore-only QRunnable worker for connecting and disconnecting a piezo controller."""

from __future__ import annotations

import logging
from typing import override

from PySide6.QtCore import QObject, QRunnable, Signal, Slot

from hardware.interfaces import AbstractPiezo

logger = logging.getLogger("LabApp.PiezoConnection")

__all__ = ["PiezoConnectionSignals", "PiezoConnectionWorker"]


class PiezoConnectionSignals(QObject):
    """Signals for the PiezoConnectionWorker."""

    connection_succeeded = Signal(str)  # side: "left" or "right"
    disconnection_succeeded = Signal(str)  # side
    connection_failed = Signal(str, str)  # side, error_message


class PiezoConnectionWorker(QRunnable):
    """A QRunnable to handle connecting/disconnecting a Piezo in the thread pool."""

    def __init__(self, piezo: AbstractPiezo, side: str, port: str, connect: bool, usb_serial: str = "") -> None:
        super().__init__()
        self.piezo = piezo
        self.side = side
        self.port = port
        self.do_connect = connect
        self.usb_serial = usb_serial
        self.signals = PiezoConnectionSignals()

    def _verify_usb_identity(self) -> None:
        """Re-verify USB serial to COM port binding right before opening."""
        if not self.usb_serial:
            return
        from hardware.piezo_ports import enumerate_piezo_ports, resolve_piezo_port

        resolved = resolve_piezo_port(enumerate_piezo_ports(), usb_serial=self.usb_serial)
        if resolved is None or resolved.casefold() != self.port.casefold():
            raise RuntimeError(
                f"{self.side.capitalize()} piezo USB identity changed since discovery. "
                "Refresh Instruments before connecting."
            )

    @Slot()
    @override
    def run(self) -> None:
        try:
            if self.do_connect:
                self._verify_usb_identity()
                self.piezo.connect(self.port)
                self.signals.connection_succeeded.emit(self.side)
            else:
                self.piezo.disconnect()
                self.signals.disconnection_succeeded.emit(self.side)
        except Exception as exc:
            logger.exception("Piezo %s operation failed", self.side)
            self.signals.connection_failed.emit(self.side, str(exc))
