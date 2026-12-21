"""Async CSV/MAT/FIG scan export orchestration and atomic plot-scene image export."""

from __future__ import annotations

import logging
import math
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast
from weakref import ReferenceType, ref

import shiboken6
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QFileDialog, QMessageBox

from hardware.ct400_types import Detector
from logic.export_file_io import derive_export_targets
from logic.export_task_lifecycle import ExportTaskLifecycle
from logic.matlab_engine_manager import MatlabEngineState
from logic.scan_export import ScanExportPayload, build_scan_export_v2
from logic.scan_export_worker import ScanExportOutcome, ScanExportWorker
from logic.scan_import import ImportedScan
from logic.scan_measurement import ScanMeasurement
from logic.task_runner import TaskRunner
from ui.plots.canvas import (
    DEFAULT_MEASUREMENT_DETECTOR_UNIT,
    export_plot_scene_image,
    resolve_plot_compat,
)
from ui.plots.matlab_fig_export import (
    MATLAB_ENGINE_AVAILABLE,
    PreparedMatlabFigPayload,
    build_prepared_matlab_fig_payload,
)
from ui.primitives.lifecycle import AsyncExportRunner, is_widget_shutting_down
from ui.scan_export_dialog import ScanExportDialog, ScanExportRequest
from ui.unsaved_prompts import confirm_discard_unsaved_acquisition

__all__ = [
    "ORIGINAL_BUILD_SCAN_EXPORT_V2",
    "ScanExportCoordinator",
    "ScanExportHooks",
    "derive_scan_export_targets",
    "measurement_is_exportable",
]

logger = logging.getLogger("LabApp.plot_widgets")
ORIGINAL_BUILD_SCAN_EXPORT_V2 = build_scan_export_v2


def measurement_is_exportable(measurement: ScanMeasurement | ImportedScan | None) -> bool:
    """Return True when ``measurement`` is an exportable schema-v2 CT400 scan."""
    return (
        isinstance(measurement, ScanMeasurement)
        and measurement.wavelengths_nm.size > 0
        and bool(measurement.detectors)
        and Detector.DE_5 not in measurement.detectors
    )


def derive_scan_export_targets(
    selected_path: str | Path,
    *,
    include_csv: bool,
    include_mat: bool,
    include_fig: bool,
) -> dict[str, Path]:
    """Return only explicitly selected targets for a logical base filename."""
    return derive_export_targets(
        selected_path,
        formats={"CSV": include_csv, "MAT": include_mat, "FIG": include_fig},
        recognized_suffixes=frozenset({".csv", ".mat", ".fig"}),
    )


@dataclass(frozen=True, slots=True)
class _ScanExportPlan:
    request: ScanExportRequest
    targets: dict[str, Path]
    confirmed_overwrites: frozenset[Path]


@dataclass(frozen=True, slots=True)
class ScanExportHooks:
    """Widget callbacks preserving test monkeypatch seams with zero private pokes."""

    set_matlab_status: Callable[[str], None]
    start_status_clear: Callable[[], None]
    queue_matlab_fig: Callable[[tuple[PreparedMatlabFigPayload | str, str, str, str, str]], None]
    check_all_saves_done: Callable[[], None]


class ScanExportCoordinator:
    """Coordinate scan CSV/MAT/FIG async export and atomic plot-scene PNG/JPG captures."""

    def __init__(self, owner: Any, hooks: ScanExportHooks) -> None:
        self._owner = owner
        self._hooks = hooks
        self.saved_measurement_ref: ReferenceType[ScanMeasurement] | None = None
        self.export_measurement: ScanMeasurement | None = None
        self.completion_reported = False
        self.pending_export_close = False
        self.closing_for_export = False
        self._runner = AsyncExportRunner[ScanExportOutcome](owner)
        self._runner.completed.connect(self.on_export_completed)
        self._runner.became_idle.connect(self.on_export_idle)

    def has_unsaved_acquisition(self) -> bool:
        measurement = self._owner.current_measurement
        if not measurement_is_exportable(measurement):
            return False
        saved = self.saved_measurement_ref() if self.saved_measurement_ref is not None else None
        return saved is not measurement

    def confirm_clear_unsaved(self) -> bool:
        """Confirm discarding an unsaved acquisition before clearing; return False if cancelled or destroyed."""
        if not self.has_unsaved_acquisition():
            return True
        if not confirm_discard_unsaved_acquisition(
            self._owner,
            title="Clear Unsaved Scan?",
            message=(
                "The current acquired wavelength scan has not been saved.\n\n"
                "Clear the plot and discard the unsaved scan?"
            ),
            context="PlotWidget.clear_plot",
            message_box_cls=resolve_plot_compat("QMessageBox", QMessageBox),
        ):
            return False
        return shiboken6.isValid(self._owner) and not self._owner.plot_state.cleaned_up

    def mark_measurement_saved(self, measurement: ScanMeasurement) -> None:
        self.saved_measurement_ref = ref(measurement)

    def update_save_button_state(self) -> None:
        self._owner.save_btn.setEnabled(
            measurement_is_exportable(self._owner.current_measurement)
            and self._owner.pending_saves == 0
            and not self.busy
        )

    @property
    def lifecycle(self) -> ExportTaskLifecycle[ScanExportOutcome]:
        return self._runner.lifecycle

    @property
    def active_task(self) -> TaskRunner | None:
        return self._runner.active_task

    @property
    def owned_tasks(self) -> dict[int, TaskRunner]:
        return self._runner.owned_tasks

    @property
    def busy(self) -> bool:
        return self._runner.busy

    def is_shutting_down(self) -> bool:
        return is_widget_shutting_down(
            self._owner,
            self._owner.plot_state.cleaned_up,
            self.closing_for_export,
            self._owner.plot_state.matlab_shutdown_requested,
        )

    def export_plot_image(self) -> None:
        if self.is_shutting_down():
            return
        measurement = self._owner.current_measurement
        imported = self._owner.current_imported_scan
        is_simulated = (measurement is not None and bool(measurement.simulated)) or (
            imported is not None and bool(imported.simulated)
        )
        default_stem = "[SIMULATED]_plot_capture.png" if is_simulated else "plot_capture.png"
        default_name = self._owner.last_plot_image_dir / default_stem

        file_dialog_cls = resolve_plot_compat("QFileDialog", QFileDialog)
        shiboken_mod = resolve_plot_compat("shiboken6", shiboken6)
        file_path, _ = file_dialog_cls.getSaveFileName(
            self._owner, "Save Plot Image", str(default_name), "PNG Image (*.png);;JPG Image (*.jpg)"
        )
        if not shiboken_mod.isValid(self._owner) or self.is_shutting_down() or not file_path:
            return

        canvas = self._owner.plot_widget
        if not shiboken_mod.isValid(canvas):
            return
        dest = Path(file_path)
        try:
            export_plot_scene_image(
                canvas,
                dest,
                is_simulated=is_simulated,
                set_title=lambda title: (
                    self._owner.set_plot_title(title) if shiboken_mod.isValid(self._owner) else None
                ),
                shiboken_module=shiboken_mod,
            )
            self._owner.last_plot_image_dir = dest.parent
            if self._owner.settings is not None:
                self._owner.settings.set_plot_image_directory(dest.parent)
            logger.info("Plot image saved to: %s", file_path)
        except Exception as exc:  # noqa: BLE001  # Preserve image export UI fallback.
            logger.error("Failed to export image: %s", exc)
            if shiboken_mod.isValid(self._owner) and not self.is_shutting_down():
                message_box_cls = resolve_plot_compat("QMessageBox", QMessageBox)
                message_box_cls.warning(self._owner, "Export Error", f"Could not save image:\n{exc}")

    def _validate_measurement(self, message_box_cls: Any) -> ScanMeasurement | None:
        measurement = self._owner.current_measurement
        if isinstance(measurement, ImportedScan):
            message_box_cls.information(
                self._owner,
                "Imported Scan",
                "Imported files do not contain all acquisition fields needed to export a scan measurement.",
            )
            return None
        if measurement is None or self._owner.current_wavelengths is None or self._owner.current_powers is None:
            message_box_cls.warning(self._owner, "No Data", "No scan data available to save.")
            return None
        if Detector.DE_5 in measurement.detectors:
            message_box_cls.warning(
                self._owner,
                "External Detector Export Not Supported",
                "Exporting external/BNC detector data is not yet supported because its unit and SetBNC "
                "configuration are not preserved in the measurement snapshot.",
            )
            return None
        if not measurement.detectors:
            message_box_cls.warning(
                self._owner, "No Detector Data", "Cannot export a scan with no wavelength-resolved detector data."
            )
            return None
        if measurement.wavelengths_nm.size == 0:
            message_box_cls.warning(self._owner, "No Data", "Cannot export a scan with no wavelength samples.")
            return None
        return measurement

    def _collect_export_plan(self, measurement: ScanMeasurement, message_box_cls: Any) -> _ScanExportPlan | None:
        wavelengths = measurement.wavelengths_nm
        logger.info("Saving scan data. Points: %d. Pout: %s", len(wavelengths), measurement.final_pout)
        default_filename = f"scan_{wavelengths[0]:.0f}nm_{wavelengths[-1]:.0f}nm"
        settings = self._owner.settings
        saved_formats = settings.scan_export_formats() if settings is not None else (True, True, False)
        formats = (
            saved_formats[0],
            saved_formats[1],
            self._owner.matlab_engine_manager.state is MatlabEngineState.READY,
        )
        dialog_cls = resolve_plot_compat("ScanExportDialog", ScanExportDialog)
        matlab_available = resolve_plot_compat("MATLAB_ENGINE_AVAILABLE", MATLAB_ENGINE_AVAILABLE)
        dialog = dialog_cls(self._owner.last_scan_save_dir, default_filename, formats, matlab_available, self._owner)
        if dialog.exec() != dialog.DialogCode.Accepted:
            logger.info("Save Scan dialog cancelled by user.")
            return None
        if self.is_shutting_down() or self._owner.pending_saves or self.busy:
            logger.info("Aborting scan export after dialog because shutdown or another export is active.")
            return None
        request = cast(ScanExportRequest | None, dialog.export_request)
        if request is None or not (request.csv or request.mat or request.fig):
            return None
        targets = derive_scan_export_targets(
            request.directory / request.base_name,
            include_csv=request.csv,
            include_mat=request.mat,
            include_fig=request.fig,
        )
        if not targets:
            return None

        self._owner.last_scan_save_dir = request.directory
        if settings is not None:
            settings.set_scan_export_directory(request.directory)
            settings.set_scan_export_formats(csv=request.csv, mat=request.mat, fig=request.fig_preference)
            settings.sync()

        confirmed = self._confirm_overwrites(targets, message_box_cls)
        if confirmed is None:
            return None
        return _ScanExportPlan(request=request, targets=targets, confirmed_overwrites=confirmed)

    def _confirm_overwrites(self, targets: dict[str, Path], message_box_cls: Any) -> frozenset[Path] | None:
        conflicts = [path for path in targets.values() if path.exists()]
        if not conflicts:
            return frozenset()
        conflict_list = "\n".join(str(path) for path in conflicts)
        answer = message_box_cls.question(
            self._owner,
            "Overwrite Existing Files?",
            f"The following export targets already exist:\n{conflict_list}\n\nOverwrite all listed files?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            logger.info("Scan export cancelled because overwrite was declined.")
            return None
        if self.is_shutting_down() or self._owner.pending_saves or self.busy:
            logger.info("Aborting scan export after overwrite prompt because shutdown or another export is active.")
            return None
        return frozenset(conflicts)

    def _launch_csv_mat_export(self, measurement: ScanMeasurement, plan: _ScanExportPlan) -> None:
        data_targets = {name: path for name, path in plan.targets.items() if name in ("CSV", "MAT")}
        include_csv = "CSV" in data_targets
        include_mat = "MAT" in data_targets
        builder = resolve_plot_compat("build_scan_export_v2", build_scan_export_v2)
        original_builder = resolve_plot_compat("_ORIGINAL_BUILD_SCAN_EXPORT_V2", ORIGINAL_BUILD_SCAN_EXPORT_V2)
        export_comment = plan.request.comment

        def _build_export_payload() -> ScanExportPayload:
            if builder is original_builder:
                return builder(
                    measurement,
                    comment=export_comment,
                    include_csv=include_csv,
                    include_mat=include_mat,
                )
            return builder(measurement, comment=export_comment)

        worker = ScanExportWorker(
            None,
            data_targets,
            plan.confirmed_overwrites,
            payload_builder=_build_export_payload,
        )
        self._owner.pending_saves += 1
        self._runner.start(worker)

    def _launch_matlab_export(self, measurement: ScanMeasurement, plan: _ScanExportPlan) -> None:
        wavelengths = measurement.wavelengths_nm
        pout = measurement.final_pout
        fig_path = plan.targets["FIG"]
        title_str = f"Scan {wavelengths[0]:.1f} - {wavelengths[-1]:.1f} nm"
        if measurement.simulated:
            title_str = f"[SIMULATED] {title_str}"
        if pout is not None and math.isfinite(pout):
            title_str += f" (Pout: {pout:.2f} dBm)"
        fig_unit = measurement.detector_unit or DEFAULT_MEASUREMENT_DETECTOR_UNIT
        self._hooks.queue_matlab_fig(
            (
                build_prepared_matlab_fig_payload(measurement, comment=plan.request.comment),
                str(fig_path.resolve()),
                title_str,
                "Wavelength (nm)",
                f"Transfer function ({fig_unit})",
            )
        )

    def save_scan_data(self) -> None:
        if self._owner.pending_saves or self.busy or self.is_shutting_down():
            return
        message_box_cls = resolve_plot_compat("QMessageBox", QMessageBox)
        measurement = self._validate_measurement(message_box_cls)
        if measurement is None:
            return

        self._owner.save_btn.setEnabled(False)
        self._hooks.set_matlab_status("")
        plan = self._collect_export_plan(measurement, message_box_cls)
        if plan is None:
            self.update_save_button_state()
            return

        self._owner.saved_files_list = []
        self._owner.error_list = []
        self._owner.pending_saves = 0
        self.export_measurement = measurement
        self.completion_reported = False

        if plan.request.csv or plan.request.mat:
            self._launch_csv_mat_export(measurement, plan)
        if plan.request.fig:
            self._launch_matlab_export(measurement, plan)
        if self._owner.pending_saves == 0:
            self._hooks.check_all_saves_done()

    def on_export_completed(self, result: object) -> None:
        if not shiboken6.isValid(self._owner):
            return
        outcome = cast(ScanExportOutcome, result)
        self._owner.saved_files_list.extend(outcome.saved)
        self._owner.error_list.extend(outcome.errors)
        if outcome.saved and self.export_measurement is not None:
            self.mark_measurement_saved(self.export_measurement)
        self._owner.pending_saves -= 1
        self._hooks.check_all_saves_done()

    def on_export_idle(self) -> None:
        if not shiboken6.isValid(self._owner):
            return
        self.update_save_button_state()
        self._owner.scan_export_idle.emit()
        if self.pending_export_close:
            self.pending_export_close = False
            QTimer.singleShot(0, self._owner, self._owner.close)

    def check_all_saves_done(self) -> None:
        if self._owner.pending_saves != 0:
            return
        self.update_save_button_state()
        self.export_measurement = None
        status_text = self._owner.matlab_status_label.text()
        if not self._owner.plot_state.matlab_shutdown_requested and (not status_text or "Saving" not in status_text):
            self._hooks.start_status_clear()
        if self.completion_reported:
            return
        self.completion_reported = True
        if self.closing_for_export or self._owner.plot_state.cleaned_up:
            self._owner.saved_files_list = []
            self._owner.error_list = []
            return

        message_box_cls = resolve_plot_compat("QMessageBox", QMessageBox)
        saved_files_str_list = [str(path) for path in self._owner.saved_files_list]
        errors = self._owner.error_list
        if not errors and saved_files_str_list:
            message_box_cls.information(
                self._owner,
                "Save Successful",
                "Scan data saved successfully to:\n" + "\n".join(saved_files_str_list),
            )
        elif errors:
            message_box_cls.warning(
                self._owner,
                "Save Issues",
                "Some files may have saved:\n"
                + "\n".join(saved_files_str_list)
                + "\n\nErrors occurred:\n"
                + "\n".join(errors),
            )
        self._owner.saved_files_list = []
        self._owner.error_list = []
