"""Lightweight MATLAB Engine discovery, FIG payload builders, worker, and export controller."""

from __future__ import annotations

import importlib
import importlib.util
import json
import logging
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import numpy as np
import shiboken6
from PySide6.QtCore import Q_ARG, QMetaObject, QObject, Qt, QThread, Signal, Slot

from hardware.ct400_types import Detector
from logic.io.atomic_io import staged_external_file
from logic.matlab_deferred_start import start_matlab_with_deferred_import
from logic.matlab_engine_manager import MatlabEngineManager, MatlabEngineState
from logic.qt_worker_lifecycle import retire_worker_on_thread_finish
from logic.scan_measurement import ScanMeasurement
from ui.plots.canvas import DETECTOR_COLOR_BY_ID, resolve_plot_compat

__all__ = [
    "MATLAB_ENGINE_AVAILABLE",
    "MatlabFigExportController",
    "MatlabFigHooks",
    "MatlabSaveWorker",
    "PreparedMatlabFigPayload",
    "PreparedMatlabFigTrace",
    "build_matlab_fig_payload",
    "build_prepared_matlab_fig_payload",
    "create_matlab_engine_manager",
    "matlab",
    "resolve_matlab_startup",
    "start_matlab_for_plot",
]

logger = logging.getLogger("LabApp.plot_widgets")

try:
    MATLAB_ENGINE_AVAILABLE = importlib.util.find_spec("matlab.engine") is not None
except (ImportError, AttributeError, ValueError) as error:
    logging.getLogger("LabApp.gui_panels").warning("MATLAB Engine discovery failed: %s", error)
    MATLAB_ENGINE_AVAILABLE = False

# Existing tests inject an in-memory MATLAB module here. Production only loads
# the real package in the dedicated startup worker or an already-ready FIG worker.
matlab: Any | None = None

_MATLAB_STATUS_TIMEOUT_MS = 2000


def start_matlab_for_plot(**kwargs: Any) -> Any:
    """Never import MATLAB on the Qt thread when running with the real SDK."""
    matlab_pkg = resolve_plot_compat("matlab", matlab)
    if matlab_pkg is not None:
        return matlab_pkg.engine.start_matlab(**kwargs)
    return start_matlab_with_deferred_import(**kwargs)


def resolve_matlab_startup() -> tuple[bool, Callable[..., Any] | None]:
    """Read runtime MATLAB capability from ``ui.plot_widgets`` only if already loaded."""
    facade = sys.modules.get("ui.plot_widgets")
    if facade is not None:
        available = bool(getattr(facade, "MATLAB_ENGINE_AVAILABLE", MATLAB_ENGINE_AVAILABLE))
        starter = resolve_plot_compat("_start_matlab_for_plot", start_matlab_for_plot)
    else:
        available = MATLAB_ENGINE_AVAILABLE
        starter = start_matlab_for_plot
    return available, (starter if available else None)


def create_matlab_engine_manager(parent: QObject | None = None) -> MatlabEngineManager:
    """Build a ``MatlabEngineManager`` honoring runtime ``ui.plot_widgets`` overrides if loaded."""
    available, start_engine = resolve_matlab_startup()
    return MatlabEngineManager(available=available, start_engine=start_engine, parent=parent)


def _is_numeric_list(values: list[object]) -> bool:
    return all(isinstance(value, int | float) and not isinstance(value, bool) for value in values)


def build_matlab_fig_payload(measurement: ScanMeasurement) -> str:
    """Serialize acquired detector rows with their identity for the MATLAB worker."""
    traces = []
    for row, detector in enumerate(measurement.detectors):
        if detector not in (Detector.DE_1, Detector.DE_2, Detector.DE_3, Detector.DE_4):
            raise ValueError(f"MATLAB FIG export does not support {detector.name}.")
        traces.append(
            {
                "detector_id": int(detector),
                "label": f"Det {int(detector)}",
                "values": measurement.detector_data[row].tolist(),
                "color": DETECTOR_COLOR_BY_ID[detector],
            }
        )
    return json.dumps({"wavelengths_nm": measurement.wavelengths_nm.tolist(), "traces": traces})


@dataclass(frozen=True)
class PreparedMatlabFigTrace:
    label: str
    values: np.ndarray
    rgb: tuple[float, float, float]


@dataclass(frozen=True)
class PreparedMatlabFigPayload:
    """References only the existing read-only, owned ScanMeasurement arrays."""

    wavelengths_nm: np.ndarray
    traces: tuple[PreparedMatlabFigTrace, ...]
    comment: str = ""
    simulated: bool = False
    laser_output_power_dbm: np.ndarray | None = None


def build_prepared_matlab_fig_payload(measurement: ScanMeasurement, *, comment: str = "") -> PreparedMatlabFigPayload:
    """Prepare FIG metadata on the GUI thread without materializing JSON/lists."""
    if measurement.wavelengths_nm.size == 0 or not measurement.detectors:
        raise ValueError("FIG export requires wavelength data and at least one detector.")
    traces = []
    for row, detector in enumerate(measurement.detectors):
        if detector not in (Detector.DE_1, Detector.DE_2, Detector.DE_3, Detector.DE_4):
            raise ValueError(f"MATLAB FIG export does not support {detector.name}.")
        color = DETECTOR_COLOR_BY_ID[detector]
        rgb = (int(color[1:3], 16) / 255, int(color[3:5], 16) / 255, int(color[5:7], 16) / 255)
        traces.append(PreparedMatlabFigTrace(f"Det {int(detector)}", measurement.detector_data[row], rgb))
    normalized_comment = comment.replace("\r\n", "\n").replace("\r", "\n")
    return PreparedMatlabFigPayload(
        measurement.wavelengths_nm,
        tuple(traces),
        comment=normalized_comment,
        simulated=measurement.simulated,
        laser_output_power_dbm=measurement.laser_output_power_dbm,
    )


@dataclass(frozen=True, slots=True)
class _MatlabFigureRenderRequest:
    wavelengths: list[float]
    traces: list[tuple[str, list[float], list[float]]]
    fig_filename: str
    title: str
    xlabel: str
    ylabel: str
    comment: str = ""
    simulated: bool = False
    laser_output_power_dbm: list[float] | None = None


def _parse_hex_rgb(index: int, color: object) -> list[float]:
    if not isinstance(color, str) or len(color) != 7 or not color.startswith("#"):
        raise ValueError(f"Trace {index} color must be a #RRGGBB value.")
    try:
        return [int(color[offset : offset + 2], 16) / 255 for offset in (1, 3, 5)]
    except ValueError as error:
        raise ValueError(f"Trace {index} color must be a #RRGGBB value.") from error


def _parse_single_fig_trace(
    index: int,
    raw_trace: object,
    expected_len: int,
    detector_ids: set[int],
) -> tuple[str, list[float], list[float]]:
    if not isinstance(raw_trace, dict):
        raise ValueError(f"Trace {index} must be an object.")  # noqa: TRY004 - invalid JSON payload keeps ValueError API
    detector_id = raw_trace.get("detector_id")
    if isinstance(detector_id, bool) or not isinstance(detector_id, int) or detector_id not in range(1, 5):
        raise ValueError(f"Trace {index} detector_id must identify DE1-DE4.")
    if detector_id in detector_ids:
        raise ValueError(f"Duplicate detector_id {detector_id}.")
    detector_ids.add(detector_id)
    label = raw_trace.get("label")
    if not isinstance(label, str) or not label:
        raise ValueError(f"Trace {index} label must be a non-empty string.")
    values = raw_trace.get("values")
    if not isinstance(values, list) or not _is_numeric_list(values):
        raise ValueError(f"Trace {index} values must be a numeric list.")
    if len(values) != expected_len:
        raise ValueError(f"Trace {index} values length must match wavelengths_nm.")
    return label, cast(list[float], values), _parse_hex_rgb(index, raw_trace.get("color"))


def _parse_fig_json_payload(payload_json_str: str) -> tuple[list[float], list[tuple[str, list[float], list[float]]]]:
    payload = json.loads(payload_json_str)
    if not isinstance(payload, dict):
        raise ValueError("Payload must be an object.")  # noqa: TRY004 - invalid JSON payload keeps ValueError API
    wavelengths = payload.get("wavelengths_nm")
    raw_traces = payload.get("traces")
    if not isinstance(wavelengths, list) or not wavelengths or not _is_numeric_list(wavelengths):
        raise ValueError("wavelengths_nm must be a non-empty numeric list.")
    if not isinstance(raw_traces, list) or not raw_traces:
        raise ValueError("traces must be a non-empty list.")
    detector_ids: set[int] = set()
    traces = [
        _parse_single_fig_trace(idx, raw_trace, len(wavelengths), detector_ids)
        for idx, raw_trace in enumerate(raw_traces)
    ]
    return cast(list[float], wavelengths), traces


def _close_matlab_figure_quietly(eng: Any, h_fig: Any) -> None:
    if h_fig is None:
        return
    try:
        eng.close(h_fig, nargout=0)
        logger.info("MatlabSaveWorker: MATLAB figure closed.")
    except Exception as e_close:  # noqa: BLE001  # Preserve optional MATLAB cleanup fallback.
        logger.warning("MatlabSaveWorker: Could not close MATLAB figure: %s", e_close)


def _populate_matlab_figure(eng: Any, matlab_package: Any, h_fig: Any, req: _MatlabFigureRenderRequest) -> None:
    wavelengths_mat = matlab_package.double(req.wavelengths)
    title = f"[SIMULATED] {req.title}" if req.simulated and not req.title.startswith("[SIMULATED]") else req.title
    eng.hold("on", nargout=0)
    for label, values, rgb in req.traces:
        eng.plot(
            wavelengths_mat,
            matlab_package.double(values),
            "Color",
            matlab_package.double(rgb),
            "DisplayName",
            label,
            nargout=0,
        )
    eng.hold("off", nargout=0)
    eng.xlabel(req.xlabel, nargout=0)
    eng.ylabel(req.ylabel, nargout=0)
    eng.title(title, nargout=0)
    if req.comment.strip():
        if hasattr(eng, "subtitle"):
            eng.subtitle(req.comment, "Interpreter", "none", nargout=0)
        if hasattr(eng, "set"):
            eng.set(h_fig, "UserData", req.comment, nargout=0)
    if req.laser_output_power_dbm is not None and hasattr(eng, "yyaxis"):
        pout_rgb = [180 / 255, 85 / 255, 25 / 255]
        eng.yyaxis("right", nargout=0)
        eng.plot(
            wavelengths_mat,
            matlab_package.double(req.laser_output_power_dbm),
            "--",
            "Color",
            matlab_package.double(pout_rgb),
            "DisplayName",
            "Laser output (dBm, provisional)",
            nargout=0,
        )
        eng.ylabel("Laser output power (dBm, provisional)", nargout=0)
        eng.yyaxis("left", nargout=0)
    eng.grid("on", nargout=0)
    eng.legend(nargout=0)


class MatlabSaveWorker(QObject):
    """Worker QObject to save scan data to a ``.fig`` file using MATLAB Engine in a separate thread."""

    finished_saving = Signal(str, bool, str)
    engine_unhealthy = Signal(str)

    def __init__(
        self,
        shared_engine: object | None = None,
        parent: QObject | None = None,
        *,
        prepared_payload: PreparedMatlabFigPayload | None = None,
    ) -> None:
        super().__init__(parent)
        self._shared_engine = shared_engine
        self._prepared_payload = prepared_payload

    @Slot(str, str, str, str, str)
    def save_matlab_fig(
        self, payload_json_str: str, fig_filename: str, title_str: str, xlabel_str: str, ylabel_str: str
    ) -> None:
        if not resolve_plot_compat("MATLAB_ENGINE_AVAILABLE", MATLAB_ENGINE_AVAILABLE):
            logger.warning("MatlabSaveWorker: MATLAB Engine not available. Cannot save .fig.")
            self.finished_saving.emit("fig", False, "MATLAB Engine not available.")
            return
        try:
            wavelengths_list, traces = _parse_fig_json_payload(payload_json_str)
        except (json.JSONDecodeError, ValueError, TypeError) as exc:
            error_msg = f"FIG: Error decoding or validating JSON data: {exc}"
            logger.error(error_msg)
            self.finished_saving.emit("fig", False, error_msg)
            return
        self._render_matlab_figure(
            _MatlabFigureRenderRequest(wavelengths_list, traces, fig_filename, title_str, xlabel_str, ylabel_str)
        )

    @Slot(str, str, str, str)
    def save_prepared_matlab_fig(self, fig_filename: str, title_str: str, xlabel_str: str, ylabel_str: str) -> None:
        """Render a detached scan snapshot, converting to MATLAB lists on this worker thread."""
        if not resolve_plot_compat("MATLAB_ENGINE_AVAILABLE", MATLAB_ENGINE_AVAILABLE):
            self.finished_saving.emit("fig", False, "MATLAB Engine not available.")
            return
        payload = self._prepared_payload
        if payload is None:
            self.finished_saving.emit("fig", False, "FIG: Prepared scan data missing.")
            return
        pout_list = payload.laser_output_power_dbm.tolist() if payload.laser_output_power_dbm is not None else None
        self._render_matlab_figure(
            _MatlabFigureRenderRequest(
                wavelengths=payload.wavelengths_nm.tolist(),
                traces=[(t.label, t.values.tolist(), list(t.rgb)) for t in payload.traces],
                fig_filename=fig_filename,
                title=title_str,
                xlabel=xlabel_str,
                ylabel=ylabel_str,
                comment=payload.comment,
                simulated=payload.simulated,
                laser_output_power_dbm=pout_list,
            )
        )

    def _render_matlab_figure(self, request: _MatlabFigureRenderRequest) -> None:
        eng_to_use: Any | None = cast(Any, self._shared_engine)
        try:
            if eng_to_use is None:
                raise RuntimeError("Shared MATLAB Engine is not ready; refusing to start a second Engine.")
            try:
                eng_to_use.eval("1;", nargout=0)
            except Exception as error:  # noqa: BLE001 - MATLAB Engine reports health failures through varied exceptions.
                self.engine_unhealthy.emit(str(error))
                return

            matlab_mod = resolve_plot_compat("matlab", matlab)
            matlab_package = matlab_mod if matlab_mod is not None else importlib.import_module("matlab")
            with staged_external_file(
                Path(request.fig_filename), prefix=".iopanel-fig-", suffix=".fig", overwrite_confirmed=True
            ) as stage:
                h_fig = None
                try:
                    h_fig = eng_to_use.figure(nargout=1)
                    _populate_matlab_figure(eng_to_use, matlab_package, h_fig, request)
                    eng_to_use.savefig(h_fig, str(stage), nargout=0)
                finally:
                    _close_matlab_figure_quietly(eng_to_use, h_fig)

            logger.info("MatlabSaveWorker: Saved plot to FIG: %s", request.fig_filename)
            self.finished_saving.emit("fig", True, request.fig_filename)
        except ImportError:
            error_msg = "FIG: MATLAB Engine for Python not installed or found (runtime check)."
            logger.error(error_msg)
            self.finished_saving.emit("fig", False, error_msg)
        except Exception as exc:
            error_msg = f"FIG: MATLAB export failed: {exc}"
            logger.exception(error_msg)
            self.finished_saving.emit("fig", False, error_msg)


@dataclass(frozen=True, slots=True)
class MatlabFigHooks:
    """Widget callbacks preserving test monkeypatch seams with zero private pokes."""

    set_status: Callable[[str, bool], None]
    start_status_clear: Callable[[int], None]
    stop_status_clear: Callable[[], None]
    invoke_start_pending: Callable[[], None]
    finish_cleanup_if_ready: Callable[[], None]
    check_all_saves_done: Callable[[], None]


class MatlabFigExportController(QObject):
    """Coordinate queued MATLAB Engine startup, FIG worker thread leases, retries, and cleanup."""

    save_thread_finished = Signal(object, object)

    def __init__(self, owner: Any, engine_manager: MatlabEngineManager, hooks: MatlabFigHooks) -> None:
        super().__init__(owner)
        self._owner = owner
        self.engine_manager = engine_manager
        self._hooks = hooks
        self.fig_engine_lease: QThread | None = None
        self.thread_contexts: dict[int, tuple[QThread, MatlabSaveWorker]] = {}
        self.pending_fig: tuple[PreparedMatlabFigPayload | str, str, str, str, str] | None = None
        self.retry_count = 0
        self.save_thread_finished.connect(self.handle_thread_finished, Qt.ConnectionType.QueuedConnection)
        engine_manager.ready.connect(self.on_engine_ready)
        engine_manager.startup_failed.connect(self.on_engine_startup_failed)
        engine_manager.state_changed.connect(self.on_engine_state_changed)

    @property
    def shutdown_requested(self) -> bool:
        return self._owner.plot_state.matlab_shutdown_requested

    @shutdown_requested.setter
    def shutdown_requested(self, value: bool) -> None:
        self._owner.plot_state.matlab_shutdown_requested = bool(value)

    def schedule_prewarm(self) -> None:
        if not self.shutdown_requested:
            self.engine_manager.schedule_prewarm()

    @Slot(object)
    def on_engine_state_changed(self, state: MatlabEngineState) -> None:
        if not self.shutdown_requested and state is MatlabEngineState.STARTING and self.pending_fig is None:
            self._hooks.set_status("MATLAB Starting…", True)

    @Slot()
    def on_engine_ready(self) -> None:
        if self.shutdown_requested:
            return
        self._hooks.set_status("MATLAB Ready", False)
        self._hooks.start_status_clear(_MATLAB_STATUS_TIMEOUT_MS)
        if self.pending_fig is not None:
            self._hooks.invoke_start_pending()

    @Slot(str)
    def on_engine_startup_failed(self, error: str) -> None:
        logger.warning("MATLAB background startup failed: %s", error)
        if self.shutdown_requested:
            return
        if self.pending_fig is None:
            self._hooks.set_status("MATLAB Start Failed", False)
            self._hooks.start_status_clear(_MATLAB_STATUS_TIMEOUT_MS)
            return
        self.finish_pending_failure(f"FIG: Could not start MATLAB Engine: {error}")

    def start_pending(self) -> None:
        request = self.pending_fig
        if self.shutdown_requested or request is None or self.engine_manager.state is not MatlabEngineState.READY:
            return
        previous_thread = self._owner.matlab_save_thread
        if previous_thread is not None and shiboken6.isValid(previous_thread) and previous_thread.isRunning():
            return
        engine = self.engine_manager.acquire_engine()
        if engine is None:
            return

        payload, fig_path, title, xlabel, ylabel = request
        self._hooks.set_status(f"Saving {Path(fig_path).name}…", False)
        thread_cls = resolve_plot_compat("QThread", QThread)
        worker_cls = resolve_plot_compat("MatlabSaveWorker", MatlabSaveWorker)
        retire_fn = resolve_plot_compat("retire_worker_on_thread_finish", retire_worker_on_thread_finish)
        meta_obj = resolve_plot_compat("QMetaObject", QMetaObject)

        thread = thread_cls(self._owner)
        worker = worker_cls(
            shared_engine=engine,
            prepared_payload=payload if isinstance(payload, PreparedMatlabFigPayload) else None,
        )
        self._owner.matlab_save_thread = thread
        self._owner.matlab_save_worker = worker
        self.fig_engine_lease = thread
        worker.moveToThread(thread)
        worker.finished_saving.connect(self.handle_save_finished)
        worker.engine_unhealthy.connect(self.handle_engine_unhealthy)
        retire_fn(thread, worker)
        worker.finished_saving.connect(thread.quit)
        worker.engine_unhealthy.connect(thread.quit)
        thread.started.connect(lambda: logger.info("MATLAB save worker thread started for FIG."))
        self.thread_contexts[id(thread)] = (thread, worker)
        thread.finished.connect(self.on_worker_thread_finished)
        thread.finished.connect(thread.deleteLater)
        thread.start()

        slot_name = "save_prepared_matlab_fig" if isinstance(payload, PreparedMatlabFigPayload) else "save_matlab_fig"
        str_args = (fig_path, title, xlabel, ylabel) if isinstance(payload, PreparedMatlabFigPayload) else request
        meta_obj.invokeMethod(
            worker, slot_name, Qt.ConnectionType.QueuedConnection, *(Q_ARG(str, str(arg)) for arg in str_args)
        )

    @Slot()
    def on_worker_thread_finished(self) -> None:
        sender = self.sender()
        context = self.thread_contexts.pop(id(sender), None) if sender is not None else None
        if context is not None:
            self.save_thread_finished.emit(*context)

    @Slot(object, object)
    def handle_thread_finished(self, thread: QThread, worker: MatlabSaveWorker) -> None:
        if self._owner.matlab_save_thread is thread:
            self._owner.matlab_save_thread = None
        if self._owner.matlab_save_worker is worker:
            self._owner.matlab_save_worker = None
        if self.fig_engine_lease is thread:
            self.fig_engine_lease = None
            self.engine_manager.release_engine()
        if self._owner.plot_state.cleaned_up:
            if self.pending_fig is not None:
                self.pending_fig = None
                self._owner.pending_saves = max(0, self._owner.pending_saves - 1)
            self._hooks.finish_cleanup_if_ready()
            return
        if self.pending_fig is not None and self.engine_manager.state is MatlabEngineState.READY:
            self._hooks.invoke_start_pending()

    @Slot(str)
    def handle_engine_unhealthy(self, error: str) -> None:
        if self.shutdown_requested:
            logger.error("MATLAB Engine health check failed during shutdown: %s", error)
            return
        self.engine_manager.engine_unresponsive(RuntimeError(error))
        if self.retry_count >= 1:
            self.finish_pending_failure(f"FIG: MATLAB Engine remained unresponsive: {error}")
            return
        self.retry_count += 1
        logger.warning("Retrying FIG save after MATLAB Engine health check failed: %s", error)
        self._hooks.set_status("Restarting MATLAB…", True)
        self.engine_manager.request_engine()

    def finish_pending_failure(self, error: str) -> None:
        if self.pending_fig is None:
            return
        self.pending_fig = None
        self._owner.error_list.append(error)
        self._owner.pending_saves = max(0, self._owner.pending_saves - 1)
        self._hooks.set_status("Error saving FIG", False)
        self._hooks.check_all_saves_done()

    def queue_fig(self, request: tuple[PreparedMatlabFigPayload | str, str, str, str, str]) -> None:
        if self.shutdown_requested:
            return
        if not self.engine_manager.available:
            self._owner.error_list.append("FIG: MATLAB Engine support is not available.")
            return
        if self.pending_fig is not None:
            self._owner.error_list.append("FIG: Another figure save is already pending.")
            return

        self.pending_fig = request
        self.retry_count = int(self.engine_manager.state is MatlabEngineState.FAILED)
        self._owner.pending_saves += 1
        state = self.engine_manager.request_engine()
        if state is MatlabEngineState.READY:
            self._hooks.invoke_start_pending()
        elif state is MatlabEngineState.STARTING and self.pending_fig is not None:
            self._hooks.set_status("Waiting for MATLAB…", True)
        elif state is MatlabEngineState.UNAVAILABLE:
            self.finish_pending_failure("FIG: MATLAB Engine support is not available.")

    @Slot(str, bool, str)
    def handle_save_finished(self, filetype: str, success: bool, message_or_filename: str) -> None:
        self.pending_fig = None
        self._owner.pending_saves -= 1
        if success:
            logger.info("Successfully saved %s: %s", filetype, message_or_filename)
            self._owner.saved_files_list.append(Path(message_or_filename))
            self._hooks.set_status(f"{Path(message_or_filename).name} saved.", False)
        else:
            logger.error("Failed to save %s: %s", filetype, message_or_filename)
            self._owner.error_list.append(f"{filetype.upper()}: {message_or_filename}")
            self._hooks.set_status(f"Error saving {filetype}.", False)
        self._hooks.check_all_saves_done()

    def prepare_shutdown(self) -> bool:
        if self.shutdown_requested:
            return False
        self.shutdown_requested = True
        self._hooks.stop_status_clear()
        self.engine_manager.shutdown()
        return True

    def cleanup_inactive_thread(self) -> None:
        thread = self._owner.matlab_save_thread
        if thread is None or not shiboken6.isValid(thread):
            if thread is not None:
                self.thread_contexts.pop(id(thread), None)
            self._owner.matlab_save_thread = None
            self._owner.matlab_save_worker = None
            if self.fig_engine_lease is not None:
                self.fig_engine_lease = None
                self.engine_manager.release_engine()
            if self.pending_fig is not None:
                self.pending_fig = None
                self._owner.pending_saves = max(0, self._owner.pending_saves - 1)
