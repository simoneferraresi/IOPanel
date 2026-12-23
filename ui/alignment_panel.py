"""Auto-alignment and 3D power-mapping panel with lazy OpenGL host and safe worker retirement."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, override
from weakref import WeakMethod, ref

import shiboken6
from PySide6.QtCore import QCoreApplication, QObject, Qt, QThread, Signal, Slot
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import QHBoxLayout, QLabel, QMessageBox, QPushButton, QWidget

from hardware import alignment_worker as aw
from hardware.interfaces import AbstractCT400, AbstractPiezo, CT400SafetyIssue
from logic import alignment_models as am
from logic.qt_worker_lifecycle import retire_worker_on_thread_finish
from ui.alignment_3d_host import LazyPlot3DHost
from ui.alignment_colorbar import ColorBarWidget
from ui.alignment_controls_widget import ALIGNMENT_ACTION_BUTTON_STYLE, AlignmentControlsWidget
from ui.primitives.lifecycle import DeferredCloseGuard, is_widget_shutting_down
from ui.primitives.modals import ModalSeverity, show_modal_unless_shutting_down
from ui.primitives.styling import repolish_widget

if TYPE_CHECKING:
    from logic.config_model import AppConfig

__all__ = ["ALIGNMENT_ACTION_BUTTON_STYLE", "AlignmentPanel", "QMessageBox"]

logger = logging.getLogger("LabApp.AlignmentPanel")
_PROGRESS_LOG_INTERVAL_S = 0.5
_LIVE_ALIGNMENT_THREADS: set[QThread] = set()


class _AlignmentThreadTracker(QObject):
    """Track an app-owned AlignmentWorker QThread through native retirement (after retire_worker_on_thread_finish)."""

    def __init__(self, thread: QThread, panel: AlignmentPanel) -> None:
        super().__init__(thread)
        self._thread, self._panel_ref = thread, ref(panel)
        thread.finished.connect(self._on_thread_finished, Qt.ConnectionType.QueuedConnection)

    @Slot()
    def _on_thread_finished(self) -> None:
        _LIVE_ALIGNMENT_THREADS.discard(self._thread)
        if shiboken6.isValid(self._thread):
            self._thread.deleteLater()
        panel = self._panel_ref()
        if panel is not None and shiboken6.isValid(panel):
            panel.on_worker_thread_retired(self._thread)


class AlignmentPanel(QWidget):
    """Control panel orchestrating persistent alignment workers and lazy 3D power map display."""

    start_alignment_requested = Signal(object)
    start_mapping_requested = Signal(object)
    start_spiral_alignment_requested = Signal(object, object)
    alignment_safety_uncertain = Signal(object)
    operation_started = Signal()
    operation_finished = Signal()
    shutdown_complete = Signal()

    def __init__(
        self,
        ct400: AbstractCT400 | None,
        piezo_left: AbstractPiezo | None,
        piezo_right: AbstractPiezo | None,
        parent: QWidget | None = None,
        config: AppConfig | None = None,
        *,
        suppress_modals: bool = False,
    ) -> None:
        super().__init__(parent)
        self.ct400, self.piezo_left, self.piezo_right, self.config = ct400, piezo_left, piezo_right, config
        self._suppress_modals = bool(suppress_modals)
        self.worker_thread: QThread | None = None
        self.alignment_worker: aw.AlignmentWorker | None = None
        self._retiring_threads: set[QThread] = set()
        self._close_guard = DeferredCloseGuard(self)
        self._worker_quit_on_finish_connected = self._shutdown_complete_emitted = False
        self._hardware_ready = self._stop_requested = self._shutdown_requested = self._safety_quarantined = False
        self._ct400_operation_state, self._active_mode = "IDLE", None
        self._last_safety_issue: CT400SafetyIssue | None = None
        self._start_authorizer: WeakMethod | None = None
        self._last_mapping_progress_percent, self._last_progress_log_time, self._last_progress_log_message = -1, 0.0, ""
        self._last_mapping_result: aw.MappingResult | None = None
        self._init_ui()
        self.set_hardware_ready(bool(ct400 and piezo_left and piezo_right))

    def _init_ui(self) -> None:
        main_layout = QHBoxLayout(self)
        main_layout.setContentsMargins(5, 5, 5, 5)
        main_layout.setSpacing(10)
        c = self._controls = AlignmentControlsWidget(config=self.config, parent=self)
        c.bind_to_panel(self)
        self.input_port_combo = c.input_port_combo
        self.colorbar_widget = ColorBarWidget()
        vf = lambda _h: self.create_plot3d_widget()
        self.plot_host = LazyPlot3DHost(colorbar_widget=self.colorbar_widget, viewer_factory=vf, parent=self)
        main_layout.addWidget(c)
        main_layout.addWidget(self.plot_host, stretch=1)
        main_layout.addWidget(self.colorbar_widget)
        c.map_bounds_changed.connect(self._update_map_points_summary)
        self.input_port_combo.currentIndexChanged.connect(self.refresh_control_availability)
        c.align_button.clicked.connect(self.toggle_alignment)
        c.map_button.clicked.connect(self.toggle_mapping)
        c.spiral_align_button.clicked.connect(self.toggle_spiral_alignment)
        c.stop_operation_button.clicked.connect(self.request_stop)
        self._update_map_points_summary()

    @property
    def plot_3d_widget(self) -> Any | None:
        return self.plot_host.viewer

    @property
    def plot_placeholder(self) -> QLabel:
        return self.plot_host.placeholder

    @property
    def hardware_ready(self) -> bool:
        return self._hardware_ready

    suppress_modals = property(lambda self: self._suppress_modals)
    is_operation_active = property(lambda self: self._is_operation_active())
    active_mode = property(lambda self: self._active_mode)
    ct400_operation_state = property(lambda self: self._ct400_operation_state)
    plot3d_widget = property(lambda self: self.plot_host.ensure_viewer())
    shutdown_finished = property(lambda self: not self._is_operation_active() and not self.has_live_worker_threads())
    _close_pending = property(
        lambda self: self._close_guard.close_pending,
        lambda self, v: self._close_guard.mark_close_pending() if v else self._close_guard.clear_close_pending(),
    )

    def create_plot3d_widget(self) -> Any:
        from ui.plot_3d_widget import Plot3DWidget

        return Plot3DWidget(self.plot_host)

    @override
    def showEvent(self, event) -> None:
        super().showEvent(event)
        self.plot_host.handle_show_event()

    def _show_panel_modal(self, severity: ModalSeverity, title: str, message: str, *, context: str) -> None:
        suppressed = self._suppress_modals or is_widget_shutting_down(self, self._shutdown_requested)
        if not show_modal_unless_shutting_down(
            self, severity, title, message, shutting_down=suppressed, context=context
        ):
            logger.info("Suppressing %s modal during shutdown (%s).", title, context)

    def set_hardware(self, ct400: AbstractCT400, piezo_left: AbstractPiezo, piezo_right: AbstractPiezo) -> None:
        if is_widget_shutting_down(self, self._shutdown_requested):
            logger.warning("Ignoring alignment hardware update while panel is shutting down.")
            return
        if self._active_mode is not None or self._ct400_operation_state == "ALIGNMENT":
            logger.warning("Ignoring alignment hardware replacement while an operation is active.")
            return
        same_hw = (self.ct400, self.piezo_left, self.piezo_right) == (ct400, piezo_left, piezo_right)
        if same_hw and self.worker_thread is not None and self.worker_thread.isRunning():
            self.set_hardware_ready(True)
            return
        self.set_hardware_ready(False)
        self._teardown_worker()
        if ct400 is not self.ct400:
            self._safety_quarantined, self._last_safety_issue = False, None
        self.ct400, self.piezo_left, self.piezo_right = ct400, piezo_left, piezo_right
        self._setup_worker_and_connections()
        self.set_hardware_ready(self.alignment_worker is not None and self.worker_thread is not None)

    def safety_issue(self) -> CT400SafetyIssue | None:
        return self._last_safety_issue or (self.alignment_worker.safety_issue() if self.alignment_worker else None)

    def clear_safety_quarantine(self) -> None:
        self._safety_quarantined, self._last_safety_issue = False, None
        if self.alignment_worker is not None:
            self.alignment_worker.clear_safety_issue()
        self.refresh_control_availability()

    def clear_hardware(self) -> None:
        if self._active_mode is not None or self._ct400_operation_state == "ALIGNMENT":
            logger.warning("Ignoring hardware clear while an alignment operation is active.")
            return
        self.set_hardware_ready(False)
        self._teardown_worker()
        self.ct400 = self.piezo_left = self.piezo_right = self._active_mode = None

    def _worker_signal_pairs(self, w: aw.AlignmentWorker) -> tuple[tuple[Any, Any], ...]:
        return (
            (self.start_alignment_requested, w.run_alignment),
            (self.start_mapping_requested, w.run_mapping),
            (self.start_spiral_alignment_requested, w.run_spiral_alignment),
            (w.progress_updated, self.on_progress_update),
            (w.alignment_finished, self.on_alignment_finished),
            (w.error_occurred, self.on_worker_error),
            (w.mapping_progress, self.on_mapping_progress),
            (w.mapping_finished, self.on_mapping_finished),
            (w.mapping_result_ready, self._on_mapping_result_ready),
            (w.safety_uncertain, self._on_worker_safety_uncertain),
            (w.operation_finished, self._on_worker_operation_finished),
        )

    def _setup_worker_and_connections(self) -> None:
        if self.worker_thread is not None:
            return
        if self.ct400 is None or self.piezo_left is None or self.piezo_right is None:
            logger.error("Cannot setup worker, hardware dependencies are missing.")
            return
        thread = QThread(QCoreApplication.instance())
        thread.setObjectName("alignment-worker-thread")
        self.worker_thread = thread
        self.alignment_worker = aw.AlignmentWorker(self.ct400, self.piezo_left, self.piezo_right, config=self.config)
        self.alignment_worker.moveToThread(thread)
        retire_worker_on_thread_finish(thread, self.alignment_worker)
        _LIVE_ALIGNMENT_THREADS.add(thread)
        self._retiring_threads.add(thread)
        _AlignmentThreadTracker(thread, self)
        self._worker_quit_on_finish_connected = False
        for signal, slot in self._worker_signal_pairs(self.alignment_worker):
            signal.connect(slot)
        thread.start()
        logger.info("Alignment worker and thread started successfully.")

    def _teardown_worker(self) -> None:
        worker, thread = self.alignment_worker, self.worker_thread
        if worker is not None:
            for signal, slot in self._worker_signal_pairs(worker):
                try:
                    signal.disconnect(slot)
                except (RuntimeError, TypeError):
                    pass
            worker.stop()
        self.alignment_worker = self.worker_thread = None
        self._worker_quit_on_finish_connected = False
        if thread is not None and shiboken6.isValid(thread):
            if thread in _LIVE_ALIGNMENT_THREADS or thread.isRunning():
                self._retiring_threads.add(thread)
            if thread.isRunning():
                thread.requestInterruption()
                thread.quit()

    def _is_operation_active(self) -> bool:
        worker = self.alignment_worker
        owned = self._active_mode is not None or self._ct400_operation_state == "ALIGNMENT"
        return bool(owned or (worker is not None and worker.is_running))

    def has_live_worker_threads(self) -> bool:
        self._retiring_threads = {t for t in self._retiring_threads if shiboken6.isValid(t)}
        live_cur = self.worker_thread is not None and shiboken6.isValid(self.worker_thread)
        return bool(self._retiring_threads or live_cur)

    def _emit_shutdown_complete_if_ready(self) -> None:
        if not self._shutdown_requested or not self.shutdown_finished:
            return
        if not self._shutdown_complete_emitted:
            self._shutdown_complete_emitted = True
            self.shutdown_complete.emit()
        self._close_guard.resume_close_if_pending()

    def _request_worker_stop_for_shutdown(self) -> None:
        self._stop_requested = True
        worker, thread = self.alignment_worker, self.worker_thread
        if worker is not None:
            if thread is not None and shiboken6.isValid(thread) and not self._worker_quit_on_finish_connected:
                worker.operation_finished.connect(thread.quit, Qt.ConnectionType.DirectConnection)
                self._worker_quit_on_finish_connected = True
            worker.stop()
        if self._active_mode is not None:
            self._controls.status_label.setText(f"Status: Stopping {self._active_mode}…")
        self.refresh_control_availability()

    def on_worker_thread_retired(self, thread: QThread) -> None:
        self._retiring_threads.discard(thread)
        if self.worker_thread is thread:
            self.worker_thread = self.alignment_worker = None
            self._worker_quit_on_finish_connected = False
        self._emit_shutdown_complete_if_ready()

    _on_worker_thread_retired = on_worker_thread_retired

    def set_hardware_ready(self, is_ready: bool) -> None:
        self._hardware_ready = bool(is_ready)
        self.refresh_control_availability()
        self.setToolTip("" if is_ready else "Hardware for alignment is not yet available or failed to initialize.")

    def set_ct400_operation_state(self, state: str) -> None:
        self._ct400_operation_state = state
        self.refresh_control_availability()
        if self._shutdown_requested:
            self._emit_shutdown_complete_if_ready()

    def set_start_authorizer(self, authorizer: Callable[[], bool]) -> None:
        self._start_authorizer = WeakMethod(authorizer)
        self.refresh_control_availability()

    def _is_start_authorized(self) -> bool:
        auth = self._start_authorizer() if self._start_authorizer is not None else None
        if self._start_authorizer is not None and auth is None:
            return False
        try:
            return True if auth is None else bool(auth())
        except Exception:
            logger.exception("Alignment start authorization check failed; blocking operation.")
            return False

    def prepare_shutdown(self) -> None:
        if not self._shutdown_requested:
            self._shutdown_requested = True
            self.refresh_control_availability()

    def reset_shutdown_state(self) -> None:
        """Reset transient shutdown and active-mode latches for reused test panels."""
        self._active_mode, self._ct400_operation_state = None, "IDLE"
        self._shutdown_requested = self._shutdown_complete_emitted = False
        self._close_guard.clear_close_pending()

    def reset_for_test_reuse(self) -> None:
        """Reset transient shutdown, worker-mode, progress, hardware, and 3D host state for test reuse."""
        self.clear_safety_quarantine()
        self.reset_shutdown_state()
        self._stop_requested = False
        self._last_mapping_progress_percent, self._last_progress_log_time, self._last_progress_log_message = -1, 0.0, ""
        self._last_mapping_result = None
        self.clear_hardware()
        self.plot_host.reset_for_reuse()
        self.input_port_combo.setCurrentIndex(0)
        self.reset_buttons()

    def _current_availability(self) -> am.AlignmentAvailabilityState:
        shut = is_widget_shutting_down(self, self._shutdown_requested)
        q, auth, stop = self._safety_quarantined, self._is_start_authorized(), self._stop_requested
        st = am.AlignmentPanelState(
            self._hardware_ready, shut, self._ct400_operation_state, self._active_mode, q, auth, stop
        )
        return am.compute_alignment_availability(st)

    def refresh_control_availability(self, *_args: object) -> None:
        self._controls.apply_availability(self._current_availability())

    _update_control_availability = refresh_control_availability

    def _can_start_operation(self) -> bool:
        if not self._current_availability().idle_ready:
            return False
        try:
            return bool(self.alignment_worker and self.worker_thread and self.worker_thread.isRunning())
        except RuntimeError:
            return False

    def _claim_operation(self, mode: str) -> bool:
        if not self._can_start_operation():
            return False
        self._active_mode, self._stop_requested, self._last_safety_issue = mode, False, None
        self.operation_started.emit()
        if self._ct400_operation_state != "ALIGNMENT" or self.alignment_worker is None:
            self._active_mode = None
            self.refresh_control_availability()
            return False
        self.alignment_worker.begin_operation()
        self.refresh_control_availability()
        return True

    def _start_worker_operation(self, emit_operation: Callable[..., Any], *args: object) -> None:
        try:
            emit_operation(*args)
        except Exception as exc:
            logger.exception("Could not start alignment worker operation.")
            self._show_panel_modal("critical", "Alignment Start Error", str(exc), context="start_error")
            if self.alignment_worker is not None:
                self.alignment_worker.stop()
            self._active_mode, self._stop_requested = None, False
            self.operation_finished.emit()

    def request_stop(self) -> None:
        if self._ct400_operation_state != "ALIGNMENT" or self._active_mode is None or self._stop_requested:
            return
        self._stop_requested = True
        self._controls.status_label.setText(f"Status: Stopping {self._active_mode}…")
        if self.alignment_worker is not None:
            self.alignment_worker.stop()
        self.refresh_control_availability()

    def _prepare_start(
        self, mode: str, build_fn: Callable[[], Any], err_prefix: str, *, button: QPushButton | None = None
    ) -> Any | None:
        settings: Any | None = None
        if self._can_start_operation():
            try:
                settings = build_fn()
            except (ValueError, TypeError) as exc:
                self._show_panel_modal("critical", "Invalid Input", f"{err_prefix} Error: {exc}", context=mode)
        if settings is not None and self._claim_operation(mode):
            return settings
        if button is not None:
            button.setChecked(False)
        return None

    def toggle_spiral_alignment(self) -> None:
        build = lambda: (self.alignment_settings(), aw.SpiralSearchSettings(*self._controls.spiral_bounds()))
        if (pair := self._prepare_start("spiral", build, "Please check spiral or laser settings.")) is not None:
            self._start_worker_operation(self.start_spiral_alignment_requested.emit, pair[0], pair[1])

    def toggle_alignment(self, checked: bool) -> None:
        btn = self._controls.align_button
        if not checked:
            self.request_stop() if self._active_mode == "fine alignment" else btn.setChecked(False)
            repolish_widget(btn)
            return
        err = "Please check laser settings."
        if (s := self._prepare_start("fine alignment", self.alignment_settings, err, button=btn)) is not None:
            self._controls.set_button_running(btn, True, "Stop Alignment")
            self._start_worker_operation(self.start_alignment_requested.emit, s)

    def toggle_mapping(self, checked: bool) -> None:
        btn = self._controls.map_button
        if not checked:
            self.request_stop() if self._active_mode == "mapping" else btn.setChecked(False)
            repolish_widget(btn)
            return
        build = lambda: aw.MappingSettings(**self._controls.mapping_kwargs())
        if (s := self._prepare_start("mapping", build, "Please check mapping or laser settings.", button=btn)) is None:
            self._controls.map_progress.setVisible(False)
            return
        self._last_mapping_progress_percent, self._last_mapping_result = -1, None
        self._controls.begin_mapping_ui()
        self._start_worker_operation(self.start_mapping_requested.emit, s)

    def reset_buttons(self) -> None:
        self._controls.reset_action_buttons()
        self.refresh_control_availability()

    def set_laser_power_input(self, value_text: str, unit: str) -> None:
        self._controls.set_laser_power_input(value_text, unit)

    def get_laser_power_mw(self) -> float:
        return self._controls.get_laser_power_mw()

    def alignment_settings(self) -> aw.AlignmentSettings:
        return aw.AlignmentSettings(**self._controls.alignment_kwargs())

    def _on_worker_safety_uncertain(self, issue: CT400SafetyIssue) -> None:
        self._safety_quarantined, self._last_safety_issue = True, issue
        self.refresh_control_availability()
        self.alignment_safety_uncertain.emit(issue)

    def _update_map_points_summary(self, *_args: object) -> None:
        try:
            total: int | None = aw.estimate_mapping_point_count(*self._controls.map_bounds_tuple())
        except ValueError:
            total = None
        self._controls.update_map_points_summary(total, max_points=aw.MAX_MAPPING_POINTS)

    def _on_mapping_result_ready(self, result: aw.MappingResult) -> None:
        self._last_mapping_result = result

    def _on_worker_operation_finished(self) -> None:
        self._active_mode, self._stop_requested, self._last_mapping_progress_percent = None, False, -1
        self._controls.status_label.setText("Status: Idle")
        self.reset_buttons()
        self.operation_finished.emit()
        if self._close_pending or self._shutdown_requested:
            self._teardown_worker()
            self._emit_shutdown_complete_if_ready()

    def on_progress_update(self, message: str, power: float, is_final_for_axis: bool) -> None:
        self._controls.status_label.setText(f"Status: {message}")
        self._controls.update_power_display(power)
        now = time.monotonic()
        dt, prev = now - self._last_progress_log_time, self._last_progress_log_message
        if am.should_log_progress_info(
            message,
            is_final_for_axis=is_final_for_axis,
            last_message=prev,
            elapsed_since_last_s=dt,
            min_interval_s=_PROGRESS_LOG_INTERVAL_S,
        ):
            logger.info("%s", message)
            self._last_progress_log_time, self._last_progress_log_message = now, message
        else:
            logger.debug("%s", message)

    def on_alignment_finished(
        self, status: str, initial_power: float, final_power: float, initial_positions: dict, final_positions: dict
    ) -> None:
        self.reset_buttons()
        self._controls.status_label.setText("Status: Finishing laser cleanup…")
        p0, p1, z = initial_positions, final_positions, self._controls.butt_coupling_cb.isChecked()
        s = am.summarize_alignment_result(status, initial_power, final_power, p0, p1, include_left_z=z)
        if s.update_power_value is not None:
            self._controls.update_power_display(s.update_power_value)
        self._show_panel_modal(s.modal_severity, s.modal_title, s.modal_body, context="align_done")

    def on_mapping_progress(self, percent: int, total_points: int) -> None:
        if percent == self._last_mapping_progress_percent and percent < 100:
            return
        self._last_mapping_progress_percent = percent
        self._controls.show_mapping_progress(percent, total_points)

    def on_mapping_finished(self, x_coords: Any, y_coords: Any, z_power_grid: Any) -> None:
        logger.info("Mapping finished. Updating 3D plot.")
        last = self._last_mapping_result
        axes, mask = (last.axes, last.clamped_mask) if last else (("x", "y"), None)
        summary = am.summarize_mapping_result(x_coords, y_coords, z_power_grid, axes=axes, clamped_mask=mask)
        self.reset_buttons()
        self._controls.map_progress.setVisible(False)
        if not summary.has_data:
            logger.warning("Ignoring empty mapping result.")
            self._controls.status_label.setText("Status: Mapping returned no data.")
            return
        render_failed = not self.plot_host.set_mapping_result(x_coords, y_coords, z_power_grid, summary.title)
        self._controls.status_label.setText("Status: Finishing laser cleanup…")
        msg = am.format_mapping_completion_message(render_failed=render_failed, clamped_points=summary.clamped_points)
        self._show_panel_modal("information", "Map Complete", msg, context="map_complete")

    def on_worker_error(self, message: str) -> None:
        self._show_panel_modal("critical", "Worker Error", message, context="worker_error")
        self._controls.status_label.setText("Status: Error!")
        self._controls.map_progress.setVisible(False)
        self.refresh_control_availability()

    def _request_shutdown_stop(self) -> bool:
        self._shutdown_requested = True
        self.refresh_control_availability()
        if self._is_operation_active():
            self._request_worker_stop_for_shutdown()
            return False
        return True

    def _begin_close_shutdown(self) -> None:
        if self._request_shutdown_stop() and self.has_live_worker_threads():
            self._teardown_worker()

    def cleanup(self) -> bool:
        if not self._request_shutdown_stop():
            logger.warning("Alignment cleanup deferred until its CT400 operation has completed.")
            return False
        self.plot_host.cleanup()
        self._teardown_worker()
        self._emit_shutdown_complete_if_ready()
        return True

    @override
    def closeEvent(self, event: QCloseEvent) -> None:
        g, ready, begin = self._close_guard, lambda: self.shutdown_finished, self._begin_close_shutdown
        if g.handle_close_event(event, is_ready_to_close=ready, begin_shutdown=begin):
            self.plot_host.cleanup()
            super().closeEvent(event)
