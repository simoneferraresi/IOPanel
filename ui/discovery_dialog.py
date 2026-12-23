import logging
import threading
from collections.abc import Callable
from typing import override

import shiboken6
from PySide6.QtCore import Qt, QTimer, Signal, Slot
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

from hardware.camera import VIMBA_AVAILABLE, VimbaCam
from logic.task_runner import BaseWorker, TaskRunner
from ui.assets import ui_icon
from ui.primitives.lifecycle import is_widget_shutting_down

logger = logging.getLogger("LabApp.DiscoveryDialog")


def _bind_cancel_on_destroy(cancel_event: threading.Event) -> Callable[..., None]:
    """Return a QObject-free callback that sets cancel_event if the dialog is destroyed directly."""

    def _cancel(*_args: object) -> None:
        cancel_event.set()

    return _cancel


class _CameraDiscoveryWorker(BaseWorker):
    """Run Vimba camera listing on a dedicated TaskRunner QThread."""

    updated = Signal(object)
    failed = Signal(str)

    def __init__(self, cancel_event: threading.Event, parent=None) -> None:
        super().__init__(parent)
        self.cancel_event = cancel_event

    @override
    @Slot()
    def run(self) -> None:
        try:
            VimbaCam.list_cameras(on_update=self.updated.emit, cancel_event=self.cancel_event)
        except Exception as exc:  # noqa: BLE001 - report unexpected worker errors in the dialog.
            self.failed.emit(str(exc))
        finally:
            self.finished.emit()


class CameraDiscoveryDialog(QDialog):
    """
    A dialog that discovers and displays all available Vimba cameras.
    """

    discovery_finished = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._discovery_cancel_event = threading.Event()
        self._cancel_on_destroy: Callable[..., None] | None = None
        self._discovery_runner: TaskRunner | None = None
        self._closing = False
        self._pending_done_result: int | None = None
        self._pending_close = False
        self.setWindowTitle("Camera Discovery")
        self.setMinimumSize(600, 300)

        # Main layout
        layout = QVBoxLayout(self)
        layout.setSpacing(10)

        # Informational label
        info_label = QLabel(
            "The following Vimba-compatible cameras were detected on your system.\n"
            "You can select and copy (Ctrl+C) the 'Identifier' to use in your config.ini file."
        )
        info_label.setWordWrap(True)
        layout.addWidget(info_label)

        # Table to display camera info
        self.table = QTableWidget()
        self.table.setColumnCount(4)
        self.table.setHorizontalHeaderLabels(["Name", "Model", "Serial Number", "Identifier (ID)"])
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)  # Read-only
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.verticalHeader().setVisible(False)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        layout.addWidget(self.table)

        # Buttons layout
        button_layout = QHBoxLayout()
        self.refresh_button = QPushButton("Refresh List")
        self.refresh_button.setIcon(ui_icon("refresh.svg"))
        self.refresh_button.setToolTip("Refresh the detected camera list")
        self.refresh_button.setAccessibleName("Refresh camera discovery list")
        self.refresh_button.clicked.connect(self.populate_table)
        button_layout.addWidget(self.refresh_button)
        button_layout.addStretch()

        # Standard dialog buttons (e.g., Close)
        button_box = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        button_box.rejected.connect(self.reject)
        button_layout.addWidget(button_box)
        layout.addLayout(button_layout)

        # Initial population of the table
        self.populate_table()

    @property
    def discovery_active(self) -> bool:
        return self._discovery_runner is not None

    @Slot()
    def populate_table(self) -> None:
        """
        Starts camera discovery on a managed TaskRunner thread so GigE settling
        does not block the GUI thread and worker QObjects retire on the GUI thread.
        """
        if is_widget_shutting_down(self.parentWidget()):
            self._closing = True
            self.refresh_button.setEnabled(False)
            return
        if self._closing or self._discovery_runner is not None:
            return
        self.table.clearSpans()
        self.table.setRowCount(0)  # Clear existing rows
        self.refresh_button.setEnabled(False)
        self.setCursor(Qt.CursorShape.WaitCursor)
        if not VIMBA_AVAILABLE:
            self._show_message("Vimba driver unavailable. Install the lab dependencies and Allied Vision Vimba X SDK.")
            self._finish_discovery()
            return

        cancel_event = threading.Event()
        self._discovery_cancel_event = cancel_event
        worker = _CameraDiscoveryWorker(cancel_event)
        runner = TaskRunner(worker)
        runner.worker_thread.setObjectName("CameraDiscovery")
        cancel_on_destroy = _bind_cancel_on_destroy(cancel_event)
        self._cancel_on_destroy = cancel_on_destroy
        self.destroyed.connect(cancel_on_destroy)
        worker.updated.connect(self._show_cameras, Qt.ConnectionType.QueuedConnection)
        worker.failed.connect(self._show_error, Qt.ConnectionType.QueuedConnection)
        runner.stopped.connect(self._on_discovery_runner_stopped)
        self._discovery_runner = runner
        runner.start()

    @Slot(object)
    def _show_cameras(self, cameras_info) -> None:
        if self._closing:
            return
        if not cameras_info:
            self._show_message("No Vimba cameras found on this system.")
            return
        self.table.clearSpans()
        self.table.setRowCount(len(cameras_info))
        for row, cam_info in enumerate(cameras_info):
            values = (
                cam_info.get("name", "N/A"),
                cam_info.get("model", "N/A"),
                cam_info.get("serial", "N/A"),
                cam_info.get("id", "N/A"),
            )
            for column, value in enumerate(values):
                item = QTableWidgetItem(str(value))
                if column == 3:
                    font = item.font()
                    font.setBold(True)
                    item.setFont(font)
                self.table.setItem(row, column, item)
        self.table.resizeColumnsToContents()
        self.table.horizontalHeader().setStretchLastSection(True)

    def _show_message(self, message: str) -> None:
        self.table.clearSpans()
        self.table.setRowCount(1)
        item = QTableWidgetItem(message)
        item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
        self.table.setItem(0, 0, item)
        self.table.setSpan(0, 0, 1, 4)

    @Slot(str)
    def _show_error(self, error: str) -> None:
        if self._closing:
            return
        logger.error("Error during camera discovery: %s", error)
        self._show_message(f"Camera discovery failed: {error}")

    def _finish_discovery(self) -> None:
        cancel_on_destroy = self._cancel_on_destroy
        self._cancel_on_destroy = None
        if cancel_on_destroy is not None and shiboken6.isValid(self):
            try:
                self.destroyed.disconnect(cancel_on_destroy)
            except (RuntimeError, TypeError):
                pass
        self.unsetCursor()
        self._discovery_runner = None
        if not self._closing:
            self.refresh_button.setEnabled(True)
        self.discovery_finished.emit()

    @Slot()
    def _on_discovery_runner_stopped(self) -> None:
        self._finish_discovery()
        if not shiboken6.isValid(self):
            return
        if self._pending_done_result is not None:
            result = self._pending_done_result
            self._pending_done_result = None
            self._pending_close = False
            super().done(result)
        elif self._pending_close:
            self._pending_close = False
            QTimer.singleShot(0, self, self.close)

    def request_shutdown(self) -> None:
        """Cancel active discovery and close once the worker thread has retired."""
        self._closing = True
        self._discovery_cancel_event.set()
        self.refresh_button.setEnabled(False)
        if self.discovery_active:
            self._pending_done_result = QDialog.DialogCode.Rejected
            self._pending_close = True
            return
        if self.isVisible():
            super().done(QDialog.DialogCode.Rejected)

    @override
    def reject(self) -> None:
        self.done(QDialog.DialogCode.Rejected)

    @override
    def done(self, result: int) -> None:
        self._closing = True
        self._discovery_cancel_event.set()
        self.refresh_button.setEnabled(False)
        if self.discovery_active:
            self._pending_done_result = result
            self._show_message("Cancelling camera discovery…")
            return
        super().done(result)

    @override
    def closeEvent(self, event: QCloseEvent) -> None:
        self._closing = True
        self._discovery_cancel_event.set()
        self.refresh_button.setEnabled(False)
        if self.discovery_active:
            self._pending_close = True
            self._show_message("Cancelling camera discovery…")
            event.ignore()
            return
        super().closeEvent(event)
