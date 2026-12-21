"""Power Monitor live recording trace widget with contiguous float64 buffers and async export."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from pathlib import Path
from typing import Any, cast, overload, override
from weakref import ReferenceType, ref

import numpy as np
import pyqtgraph as pg
import shiboken6
from PySide6 import QtGui
from PySide6.QtCore import Qt, QTimer, Signal, Slot
from PySide6.QtWidgets import QLabel, QMessageBox, QSizePolicy, QToolButton, QVBoxLayout, QWidget

from app_settings import AppSettings
from hardware.ct400_types import Detector
from logic.export_task_lifecycle import ExportTaskLifecycle
from logic.power_monitor_display import DEFAULT_DISPLAY_POINT_LIMIT, PowerMonitorDisplayHistory
from logic.power_monitor_export import (
    build_power_monitor_export_v1,
    default_power_monitor_export_name,
    derive_power_monitor_export_targets,
)
from logic.power_monitor_export_worker import PowerMonitorExportOutcome, PowerMonitorExportWorker
from logic.power_monitor_recording import (
    PowerMonitorAcquisitionSettings,
    PowerMonitorRecording,
    PowerMonitorRecordingSample,
)
from logic.task_runner import TaskRunner
from ui.assets import ui_icon
from ui.plots.canvas import (
    POWER_MONITOR_DETECTOR_BORDER_COLOR_BY_ID,
    PlotCanvasHost,
    attach_clipped_curve,
    configure_plot_axes,
    configure_plot_legend,
    create_plot_legend,
    resolve_plot_compat,
    update_plot_legend_hidden_state,
)
from ui.power_monitor_export_dialog import PowerMonitorExportDialog, PowerMonitorExportRequest
from ui.primitives.lifecycle import AsyncExportRunner, is_widget_shutting_down
from ui.typography import pyqtgraph_title_style

logger = logging.getLogger("LabApp.plot_widgets")


class _GrowableFloatBuffer(Sequence[float]):
    """Doubling contiguous ``float64`` buffer exposing zero-copy active slice views."""

    __slots__ = ("_array", "_count")

    def __init__(
        self,
        initial_capacity: int = 256,
        *,
        initial_values: np.ndarray | Sequence[float] | None = None,
    ) -> None:
        if initial_values is not None:
            arr = np.asarray(initial_values, dtype=np.float64)
            capacity = max(initial_capacity, int(arr.size) * 2) if arr.size else max(1, initial_capacity)
            self._array = np.empty(capacity, dtype=np.float64)
            if arr.size:
                self._array[: arr.size] = arr
            self._count = int(arr.size)
        else:
            self._array = np.empty(max(1, initial_capacity), dtype=np.float64)
            self._count = 0

    @classmethod
    def from_values(cls, values: np.ndarray | Sequence[float]) -> _GrowableFloatBuffer:
        return cls(initial_values=values)

    def append(self, value: float) -> None:
        if self._count == self._array.size:
            grown = np.empty(self._array.size * 2, dtype=np.float64)
            grown[: self._count] = self._array
            self._array = grown
        self._array[self._count] = float(value)
        self._count += 1

    def active_view(self) -> np.ndarray:
        return self._array[: self._count]

    @override
    def __len__(self) -> int:
        return self._count

    @overload
    def __getitem__(self, index: int) -> float: ...

    @overload
    def __getitem__(self, index: slice) -> Sequence[float]: ...

    @override
    def __getitem__(self, index: int | slice) -> Any:
        return self._array[: self._count][index]


class PowerMonitorTraceWidget(QWidget):
    """Live selected-detector trace driven only by accepted M1 recording samples."""

    export_idle = Signal()

    def __init__(self, settings: AppSettings | None = None, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        # The trace must never dictate the minimum height of the camera splitter.
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Ignored)
        self.app_settings = settings
        self.settings: PowerMonitorAcquisitionSettings | None = None
        self.current_recording: PowerMonitorRecording | None = None
        self._saved_recording_ref: ReferenceType[PowerMonitorRecording] | None = None
        self._export_recording: PowerMonitorRecording | None = None
        self.recording_active = False
        self._user_hidden = False
        self._export_runner = AsyncExportRunner[PowerMonitorExportOutcome](self)
        self._export_runner.completed.connect(self._on_power_monitor_export_completed)
        self._export_runner.became_idle.connect(self._on_power_monitor_export_idle)
        self._pending_power_monitor_export_close = False
        self._closing_for_power_monitor_export = False

        self._elapsed_buffer: _GrowableFloatBuffer | None = None
        self._detector_buffers: dict[Detector, _GrowableFloatBuffer] = {}
        self._completed_elapsed: np.ndarray | list[float] = np.empty(0, dtype=np.float64)
        self._completed_detectors: dict[Detector, np.ndarray | list[float]] = {}
        self.display_history: PowerMonitorDisplayHistory | None = None
        self.curve_items: dict[Detector, pg.PlotDataItem] = {}
        self.legend: pg.LegendItem | None = None
        self._legend_signal_connected_to: pg.LegendItem | None = None

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        self.status_label = QLabel()
        self.status_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.status_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)

        self.save_recording_button = QToolButton()
        self.save_recording_button.setIcon(ui_icon("save.svg"))
        self.save_recording_button.setToolTip("Save Power Monitor recording")
        self.save_recording_button.setAccessibleName("Save Power Monitor recording")
        self.save_recording_button.setObjectName("powerMonitorTraceSaveButton")
        self.save_recording_button.setAutoRaise(True)
        self.save_recording_button.setFixedSize(28, 28)
        self.save_recording_button.setEnabled(False)
        self.save_recording_button.clicked.connect(self.save_recording)

        self.close_trace_button = QToolButton()
        self.close_trace_button.setText("×")
        self.close_trace_button.setToolTip("Close Power Monitor trace")
        self.close_trace_button.setAccessibleName("Close Power Monitor trace")
        self.close_trace_button.setObjectName("powerMonitorTraceCloseButton")
        self.close_trace_button.setAutoRaise(True)
        self.close_trace_button.setFixedSize(28, 28)
        self.close_trace_button.clicked.connect(self._hide_by_user)

        self.plot_container = PlotCanvasHost(self, controls_margins=(4, 4, 4, 4), controls_spacing=2)
        self.plot_widget = self.plot_container.plot_widget
        self.overlay_controls = self.plot_container.overlay_controls
        configure_plot_axes(self.plot_widget, bottom_label="Elapsed time (s)", show_x_grid=True)
        self.plot_widget.setTitle("Power Monitor Recording", **pyqtgraph_title_style())
        self.plot_container.add_overlay_control(self.save_recording_button)
        self.plot_container.add_overlay_control(self.close_trace_button)
        self.plot_container.add_overlay_widget(
            self.status_label,
            Qt.AlignmentFlag.AlignBottom | Qt.AlignmentFlag.AlignLeft,
        )
        layout.addWidget(self.plot_container, stretch=1)
        self._set_status("")

    @property
    def _elapsed_source(self) -> np.ndarray | list[float]:
        if self._elapsed_buffer is not None:
            return self._elapsed_buffer.active_view()
        return self._completed_elapsed

    @_elapsed_source.setter
    def _elapsed_source(self, values: list[float] | np.ndarray) -> None:
        self._elapsed_buffer = None
        self._completed_elapsed = values

    @property
    def _detector_sources(self) -> dict[Detector, np.ndarray | list[float]]:
        if self._detector_buffers:
            return {detector: buf.active_view() for detector, buf in self._detector_buffers.items()}
        return self._completed_detectors

    @_detector_sources.setter
    def _detector_sources(self, values: dict[Detector, list[float] | np.ndarray]) -> None:
        self._detector_buffers = {}
        self._completed_detectors = values

    @property
    def raw_elapsed_values(self) -> np.ndarray:
        """Zero-copy active float64 view of sample timestamps."""
        source = self._elapsed_source
        return source if isinstance(source, np.ndarray) else np.asarray(source, dtype=np.float64)

    @property
    def raw_detector_values(self) -> dict[Detector, np.ndarray]:
        """Zero-copy active float64 views of detector samples."""
        return {
            detector: values if isinstance(values, np.ndarray) else np.asarray(values, dtype=np.float64)
            for detector, values in self._detector_sources.items()
        }

    @property
    def elapsed_values(self) -> list[float]:
        """Full-resolution sample timestamps as a Python list for compatibility."""
        source = self._elapsed_source
        return source.tolist() if isinstance(source, np.ndarray) else list(source)

    @elapsed_values.setter
    def elapsed_values(self, values: list[float] | np.ndarray) -> None:
        self._elapsed_source = values

    @property
    def detector_values(self) -> dict[Detector, list[float]]:
        """Full-resolution detector samples as Python lists for compatibility."""
        return {
            detector: values.tolist() if isinstance(values, np.ndarray) else list(values)
            for detector, values in self._detector_sources.items()
        }

    @detector_values.setter
    def detector_values(self, values: dict[Detector, list[float] | np.ndarray]) -> None:
        self._detector_sources = values

    @property
    def user_hidden(self) -> bool:
        """Whether the operator manually closed the trace panel for the current recording."""
        return self._user_hidden

    def reset_for_test_reuse(self) -> None:
        """Reset transient recording and export-close flags for module-scoped test reuse."""
        self.discard_recording()
        self._user_hidden = False
        self._closing_for_power_monitor_export = False
        self._pending_power_monitor_export_close = False

    def has_unsaved_acquisition(self) -> bool:
        """Whether the completed non-empty recording lacks a successful export."""
        recording = self.current_recording
        if recording is None or len(recording.elapsed_s) == 0:
            return False
        saved = self._saved_recording_ref() if self._saved_recording_ref is not None else None
        return saved is not recording

    def _mark_recording_saved(self, recording: PowerMonitorRecording) -> None:
        self._saved_recording_ref = ref(recording)

    def start_recording(self, settings: PowerMonitorAcquisitionSettings) -> None:
        self._user_hidden = False
        self._reset_trace(settings)
        self.show()

    @Slot(object)
    def _on_legend_sample_clicked(self, item: pg.PlotDataItem) -> None:
        if self.legend is not None:
            updater = resolve_plot_compat("_update_plot_legend_hidden_state", update_plot_legend_hidden_state)
            updater(self.legend, item)

    def _reset_trace(self, settings: PowerMonitorAcquisitionSettings) -> None:
        self.current_recording = None
        self._saved_recording_ref = None
        self.save_recording_button.setEnabled(False)
        self.settings = settings
        self.recording_active = True
        self._elapsed_buffer = _GrowableFloatBuffer()
        self._detector_buffers = {detector: _GrowableFloatBuffer() for detector in settings.detectors}
        self._completed_elapsed = np.empty(0, dtype=np.float64)
        self._completed_detectors = {}
        self.display_history = PowerMonitorDisplayHistory(len(settings.detectors), DEFAULT_DISPLAY_POINT_LIMIT)
        self.display_history.bind_raw_values([self._detector_buffers[detector] for detector in settings.detectors])

        self.plot_widget.clear()
        self.legend = create_plot_legend(self.plot_widget)
        if self._legend_signal_connected_to is not self.legend:
            self.legend.sigSampleClicked.connect(self._on_legend_sample_clicked)
            self._legend_signal_connected_to = self.legend

        self.curve_items = {}
        for detector in settings.detectors:
            curve = attach_clipped_curve(
                self.plot_widget,
                pen=pg.mkPen(POWER_MONITOR_DETECTOR_BORDER_COLOR_BY_ID[detector], width=2),
                name=f"Det {detector.value}",
                optimize_display=False,
            )
            self.curve_items[detector] = curve
        configure_plot_legend(self.legend)
        self._set_status("No detector channels selected" if not settings.detectors else "Waiting for recorded samples")

    def _ensure_mutable_buffers(self, detectors: tuple[Detector, ...]) -> None:
        if self._elapsed_buffer is not None and len(self._detector_buffers) == len(detectors):
            return
        existing_elapsed = self.raw_elapsed_values
        existing_detectors = self.raw_detector_values
        self._elapsed_buffer = _GrowableFloatBuffer.from_values(existing_elapsed)
        self._detector_buffers = {
            detector: _GrowableFloatBuffer.from_values(existing_detectors.get(detector, ())) for detector in detectors
        }
        self._completed_elapsed = np.empty(0, dtype=np.float64)
        self._completed_detectors = {}
        if self.display_history is not None:
            self.display_history.bind_raw_values([self._detector_buffers[detector] for detector in detectors])

    def append_sample(self, sample: PowerMonitorRecordingSample) -> None:
        if self.settings is None:
            return
        if sample.detectors != self.settings.detectors:
            raise ValueError("recording sample detector identities must match the active trace settings")
        elapsed_val = float(sample.elapsed_s)
        detector_pairs = [
            (detector, float(value)) for detector, value in zip(sample.detectors, sample.detector_values, strict=True)
        ]
        self._ensure_mutable_buffers(sample.detectors)
        assert self._elapsed_buffer is not None
        self._elapsed_buffer.append(elapsed_val)
        for detector, value in detector_pairs:
            self._detector_buffers[detector].append(value)
        if self.display_history is not None:
            self.display_history.append(tuple(value for _, value in detector_pairs))
        if self.isVisible():
            self._render_display_history()
        self._set_status("No detector channels selected" if not sample.detectors else "")

    def _render_display_history(self) -> None:
        display = self.display_history
        if display is None:
            return
        elapsed_arr = self.raw_elapsed_values
        det_arrays = self.raw_detector_values
        for channel, (detector, curve) in enumerate(self.curve_items.items()):
            indices = display.indices(channel)
            curve.setData(elapsed_arr[indices], det_arrays[detector][indices], connect="finite")

    def set_completed_recording(self, recording: PowerMonitorRecording) -> None:
        self._reset_trace(recording.settings)
        self.recording_active = False
        self.current_recording = recording
        self.save_recording_button.setEnabled(len(recording.elapsed_s) > 0 and not self.power_monitor_export_busy)
        # Retain direct read-only NumPy views without duplicating Python lists.
        self._elapsed_buffer = None
        self._detector_buffers = {}
        self._completed_elapsed = recording.elapsed_s
        self._completed_detectors = {
            detector: recording.detector_data[row] for row, detector in enumerate(recording.detectors)
        }
        self.display_history = PowerMonitorDisplayHistory(len(recording.detectors), DEFAULT_DISPLAY_POINT_LIMIT)
        self.display_history.bind_raw_values([self._completed_detectors[detector] for detector in recording.detectors])
        self.display_history.rebuild_from_raw()
        if self.isVisible():
            self._render_display_history()
        if not recording.detectors:
            self._set_status("No detector channels selected")
        elif not len(recording.elapsed_s):
            self._set_status("No samples captured")
        elif recording.wall_clock_step_detected:
            self._set_status("Note: System wall clock stepped backward; monotonic elapsed time preserved")
        else:
            self._set_status("")

    def discard_recording(self) -> None:
        self.settings = None
        self.current_recording = None
        self._saved_recording_ref = None
        self._export_recording = None
        self.save_recording_button.setEnabled(False)
        self.recording_active = False
        self._elapsed_buffer = None
        self._detector_buffers = {}
        self._completed_elapsed = np.empty(0, dtype=np.float64)
        self._completed_detectors = {}
        self.display_history = None
        self.curve_items = {}
        self.legend = None
        self.plot_widget.clear()
        self._set_status("")
        self.hide()

    @override
    def showEvent(self, event: QtGui.QShowEvent) -> None:
        super().showEvent(event)
        self._render_display_history()

    def _hide_by_user(self) -> None:
        self._user_hidden = True
        self.hide()

    def _is_power_monitor_export_shutting_down(self) -> bool:
        return is_widget_shutting_down(
            self,
            self._closing_for_power_monitor_export,
            self._pending_power_monitor_export_close,
        )

    def _validate_recording_for_export(self, message_box_cls: Any) -> PowerMonitorRecording | None:
        recording = self.current_recording
        if recording is None:
            message_box_cls.warning(self, "No Recording", "There is no completed recording to save.")
            return None
        if len(recording.elapsed_s) == 0:
            message_box_cls.warning(
                self,
                "No Samples",
                "This recording contains no captured samples and cannot be exported.",
            )
            return None
        if self.app_settings is None:
            message_box_cls.warning(self, "Save Recording", "Power Monitor export preferences are unavailable.")
            return None
        return recording

    def _prompt_export_request(self, recording: PowerMonitorRecording) -> PowerMonitorExportRequest | None:
        assert self.app_settings is not None
        directory = self.app_settings.power_monitor_export_directory()
        formats = self.app_settings.power_monitor_export_formats()
        default_name = default_power_monitor_export_name(recording)
        dialog_cls = resolve_plot_compat("PowerMonitorExportDialog", PowerMonitorExportDialog)
        dialog = dialog_cls(directory, default_name, formats, self)
        if dialog.exec() != dialog.DialogCode.Accepted:
            return None
        if self._is_power_monitor_export_shutting_down() or self.power_monitor_export_busy:
            logger.info(
                "Aborting Power Monitor recording export after dialog because shutdown or another export is active."
            )
            return None
        request = cast(PowerMonitorExportRequest | None, dialog.export_request)
        if request is None or not (request.csv or request.mat):
            return None
        self.app_settings.set_power_monitor_export_directory(request.directory)
        self.app_settings.set_power_monitor_export_formats(csv=request.csv, mat=request.mat)
        self.app_settings.sync()
        return request

    def _confirm_export_overwrites(
        self,
        targets: dict[str, Path],
        message_box_cls: Any,
    ) -> frozenset[Path] | None:
        conflicts = [path for path in targets.values() if path.exists()]
        if not conflicts:
            return frozenset()
        conflict_list = "\n".join(str(path) for path in conflicts)
        answer = message_box_cls.question(
            self,
            "Overwrite Existing Files?",
            f"The following export targets already exist:\n{conflict_list}\n\nOverwrite all listed files?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return None
        if self._is_power_monitor_export_shutting_down() or self.power_monitor_export_busy:
            logger.info(
                "Aborting Power Monitor recording export after overwrite prompt because shutdown or another export is active."
            )
            return None
        return frozenset(conflicts)

    @Slot()
    def save_recording(self) -> None:
        if self.power_monitor_export_busy or self._is_power_monitor_export_shutting_down():
            return
        message_box_cls = resolve_plot_compat("QMessageBox", QMessageBox)
        recording = self._validate_recording_for_export(message_box_cls)
        if recording is None:
            return
        request = self._prompt_export_request(recording)
        if request is None:
            return
        targets = derive_power_monitor_export_targets(
            request.directory / request.base_name,
            include_csv=request.csv,
            include_mat=request.mat,
        )
        confirmed_overwrites = self._confirm_export_overwrites(targets, message_box_cls)
        if confirmed_overwrites is None:
            return

        builder = resolve_plot_compat("build_power_monitor_export_v1", build_power_monitor_export_v1)
        try:
            payload = builder(recording, comment=request.comment)
        except (TypeError, ValueError) as error:
            if not self._is_power_monitor_export_shutting_down():
                message_box_cls.warning(self, "Power Monitor Export Not Supported", str(error))
            return

        worker = PowerMonitorExportWorker(payload, targets, confirmed_overwrites)
        self._export_recording = recording
        self.save_recording_button.setEnabled(False)
        self._set_status("Saving Power Monitor recording…")
        self._export_runner.start(worker)

    @property
    def _power_monitor_export_lifecycle(self) -> ExportTaskLifecycle[PowerMonitorExportOutcome]:
        return self._export_runner.lifecycle

    @property
    def _power_monitor_export_task(self) -> TaskRunner | None:
        return self._export_runner.active_task

    @property
    def _owned_power_monitor_export_tasks(self) -> dict[int, TaskRunner]:
        return self._export_runner.owned_tasks

    @property
    def power_monitor_export_busy(self) -> bool:
        return self._export_runner.busy

    def request_power_monitor_export_close(self) -> None:
        """Suppress completion dialogs and new exports while MainWindow defers shutdown."""
        self._closing_for_power_monitor_export = True
        self.save_recording_button.setEnabled(False)

    @Slot(object)
    def _on_power_monitor_export_completed(self, result: object) -> None:
        if not shiboken6.isValid(self):
            return
        outcome = cast(PowerMonitorExportOutcome, result)
        exported_recording = self._export_recording
        self._export_recording = None
        if outcome.saved and exported_recording is not None:
            self._mark_recording_saved(exported_recording)
        if self._closing_for_power_monitor_export:
            return
        message_box_cls = resolve_plot_compat("QMessageBox", QMessageBox)
        saved_paths = "\n".join(str(path) for path in outcome.saved)
        if outcome.errors:
            self._set_status("Power Monitor save encountered errors")
            message_box_cls.warning(
                self,
                "Save Issues",
                "Some files may have saved:\n" + saved_paths + "\n\nErrors occurred:\n" + "\n".join(outcome.errors),
            )
        elif outcome.saved:
            self._set_status("Power Monitor recording saved")
            message_box_cls.information(
                self, "Save Successful", "Power Monitor data saved successfully to:\n" + saved_paths
            )

    @Slot()
    def _on_power_monitor_export_idle(self) -> None:
        if not shiboken6.isValid(self):
            return
        self.save_recording_button.setEnabled(
            not self._is_power_monitor_export_shutting_down()
            and self.current_recording is not None
            and bool(len(self.current_recording.elapsed_s))
            and not self.recording_active
        )
        self.export_idle.emit()
        if self._pending_power_monitor_export_close:
            self._pending_power_monitor_export_close = False
            QTimer.singleShot(0, self, self.close)

    @override
    def closeEvent(self, event: QtGui.QCloseEvent) -> None:
        self._closing_for_power_monitor_export = True
        self.save_recording_button.setEnabled(False)
        if self.power_monitor_export_busy:
            self._pending_power_monitor_export_close = True
            event.ignore()
            return
        super().closeEvent(event)

    def _set_status(self, message: str) -> None:
        self.status_label.setText(message)
        self.status_label.setVisible(bool(message))
