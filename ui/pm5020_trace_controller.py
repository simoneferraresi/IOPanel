"""Trace-sample buffering, redraw coalescing, compat descriptors, and export controller for PM5020Panel."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from PySide6.QtCore import QObject, QTimer
from PySide6.QtWidgets import QMessageBox, QWidget
from shiboken6 import isValid

from app_settings import AppSettings
from hardware.pm5020_types import ChannelConfig, PowerChannel, PowerReading
from logic.csv_mat_export_worker import (
    CsvMatExportJob,
    CsvMatExportOutcome,
    CsvMatExportPolicy,
    CsvMatExportWorker,
)
from logic.export_file_io import write_staged_csv_mat
from logic.export_task_lifecycle import ExportTaskLifecycle
from logic.pm5020_presenter import (
    PM5020TraceExportGateInput,
    PM5020TraceExportPlan,
    PM5020TraceMetadataInput,
    can_start_trace_export,
    format_save_traces_tooltip,
    format_trace_export_plan,
)
from logic.pm5020_trace_export import (
    PM5020TraceRecording,
    PM5020TraceSampleBuffer,
    build_pm5020_trace_export_v1,
    derive_pm5020_trace_export_targets,
)
from logic.power_monitor_export import PowerMonitorExportPayload
from ui.pm5020_channel_widget import PM5020ChannelControls
from ui.pm5020_controls_view import PM5020PanelWidgets
from ui.primitives.lifecycle import AsyncExportRunner
from ui.primitives.modals import confirm_overwrite_targets, show_export_outcome, show_modal_unless_shutting_down
from ui.unsaved_prompts import confirm_discard_unsaved_acquisition

logger = logging.getLogger("LabApp.pm5020_panel")
_REDRAW_COALESCE_INTERVAL_MS = 20


class DelegateAttr[T]:
    """Descriptor forwarding compatibility attributes to a composed public controller."""

    def __init__(self, target_attr: str, field_name: str, *, readonly: bool = False) -> None:
        self._target_attr = target_attr
        self._field_name = field_name
        self._readonly = readonly

    def __get__(self, obj: object, _owner: type | None = None) -> Any:
        return getattr(getattr(obj, self._target_attr), self._field_name)

    def __set__(self, obj: object, value: Any) -> None:
        if self._readonly:
            raise AttributeError(f"Attribute '{self._field_name}' is read-only")
        setattr(getattr(obj, self._target_attr), self._field_name, value)


class PM5020CompatAttributesMixin:
    """Backward-compatibility descriptor aliases forwarding legacy test-inspected attributes."""

    _thread_started = DelegateAttr("service_controller", "started", readonly=True)
    _shutdown_timer = DelegateAttr("service_controller", "shutdown_timer", readonly=True)
    _trace_export_lifecycle = DelegateAttr("traces", "lifecycle", readonly=True)
    _redraw_timer = DelegateAttr("traces", "redraw_timer")
    _redraw_pending = DelegateAttr("traces", "redraw_pending")
    _connection_request_pending = DelegateAttr("session", "connection_request_pending")
    _connection_operation_started = DelegateAttr("session", "connection_operation_started")
    _sync_active = DelegateAttr("session", "sync_active")
    _backend_state = DelegateAttr("session", "backend_state")
    _activity = DelegateAttr("session", "activity")
    _configuration_applied = DelegateAttr("session", "configuration_applied")
    _configuration_dirty = DelegateAttr("session", "configuration_dirty")
    _settings_revision = DelegateAttr("session", "settings_revision")
    _connection_generation = DelegateAttr("session", "connection_generation")
    _next_connection_generation = DelegateAttr("session", "next_connection_generation")
    _configuration_request_id = DelegateAttr("session", "configuration_request_id")
    _pending_configuration = DelegateAttr("session", "pending_configuration")
    _monitor_session_id = DelegateAttr("session", "monitor_session_id")
    _interval_request_id = DelegateAttr("session", "interval_request_id")
    _pending_interval_request = DelegateAttr("session", "pending_interval_request")
    _in_flight_interval_requests = DelegateAttr("session", "in_flight_interval_requests")
    _resuming_interval_ms = DelegateAttr("session", "resuming_interval_ms")
    _requested_interval_ms = DelegateAttr("session", "requested_interval_ms")
    _acknowledged_interval_ms = DelegateAttr("session", "acknowledged_interval_ms")
    _starting_interval_ms = DelegateAttr("session", "starting_interval_ms")
    _monitor_session = DelegateAttr("session", "monitor_session")
    _paused = DelegateAttr("session", "paused")
    _last_elapsed = DelegateAttr("session", "last_elapsed")
    _pending_start_configs = DelegateAttr("session", "pending_start_configs")
    _trace_samples = DelegateAttr("traces", "samples")
    _trace_configs = DelegateAttr("traces", "configs")
    _trace_started_at_utc = DelegateAttr("traces", "started_at_utc")
    _trace_completed_at_utc = DelegateAttr("traces", "completed_at_utc")
    _trace_recording_active = DelegateAttr("traces", "recording_active")
    _trace_initial_poll_ms = DelegateAttr("traces", "initial_poll_ms")
    _trace_final_poll_ms = DelegateAttr("traces", "final_poll_ms")
    _trace_session_generation = DelegateAttr("traces", "session_generation")
    _saved_trace_generation = DelegateAttr("traces", "saved_generation")
    _export_trace_generation = DelegateAttr("traces", "export_generation")
    _trace_overflow_warned = DelegateAttr("traces", "overflow_warned")
    _last_save_tooltip_dropped = DelegateAttr("traces", "last_save_tooltip_dropped")


def _write_pm5020_trace_format(
    name: str, destination: Path, payload: PowerMonitorExportPayload, *, overwrite_confirmed: bool
) -> None:
    write_staged_csv_mat(
        name,
        destination,
        payload,
        overwrite_confirmed=overwrite_confirmed,
        temp_prefix=".iopanel-monitor-",
        error_context="PM5020",
    )


_PM5020_TRACE_EXPORT_POLICY = CsvMatExportPolicy[PowerMonitorExportPayload, CsvMatExportOutcome](
    write_format=_write_pm5020_trace_format,
    outcome_factory=CsvMatExportOutcome,
    logger=logger,
    error_log_template="PM5020 %s export failed: %s",
    build_error_label="PM5020 trace export",
)


@dataclass(frozen=True, slots=True)
class TraceExportContext:
    parent: QWidget
    backend_mode: str
    settings: AppSettings | None
    dialog_cls: Any
    columns_builder: Callable[..., PowerMonitorExportPayload]
    can_export: Callable[[], bool]
    show_error: Callable[[str], None]


class PM5020TraceController(QObject):
    """Manage PM5020 bounded trace samples, coalesced redraws, unsaved guards, and background export."""

    def __init__(self, owner: QWidget, *, max_trace_samples: int, on_flush_redraw: Callable[[], None]) -> None:
        super().__init__(owner)
        self._max_trace_samples = max_trace_samples
        self.samples: PM5020TraceSampleBuffer | list[tuple[PowerReading, float]] = PM5020TraceSampleBuffer(
            maxlen=max_trace_samples
        )
        self.overflow_warned = self.recording_active = False
        self.redraw_pending = True
        self.last_save_tooltip_dropped: int | None = None
        self.configs: tuple[tuple[PowerChannel, ChannelConfig], ...] = ()
        self.started_at_utc: datetime | None = None
        self.completed_at_utc: datetime | None = None
        self.initial_poll_ms = self.final_poll_ms = 1000
        self.session_generation = 0
        self.saved_generation: int | None = None
        self.export_generation: int | None = None
        self.export_runner = AsyncExportRunner[CsvMatExportOutcome](owner)
        self.redraw_timer = QTimer(owner)
        self.redraw_timer.setSingleShot(True)
        self.redraw_timer.setInterval(_REDRAW_COALESCE_INTERVAL_MS)
        self.redraw_timer.timeout.connect(on_flush_redraw)

    @property
    def busy(self) -> bool:
        return self.export_runner.busy

    @property
    def lifecycle(self) -> ExportTaskLifecycle[CsvMatExportOutcome]:
        return self.export_runner.lifecycle

    def dropped_count(self) -> int:
        return self.samples.dropped_count if isinstance(self.samples, PM5020TraceSampleBuffer) else 0

    def has_channel(self, channel: PowerChannel) -> bool:
        if isinstance(self.samples, PM5020TraceSampleBuffer):
            return self.samples.has_channel(channel)
        return any(reading.channel is channel for reading, _elapsed in self.samples)

    def remove_channel(self, channel: PowerChannel) -> int:
        if isinstance(self.samples, PM5020TraceSampleBuffer):
            return self.samples.remove_channel(channel)
        before = len(self.samples)
        self.samples = [item for item in self.samples if item[0].channel is not channel]
        return before - len(self.samples)

    def clear_samples(self) -> None:
        if isinstance(self.samples, PM5020TraceSampleBuffer):
            self.samples.clear()
        else:
            self.samples = PM5020TraceSampleBuffer(maxlen=self._max_trace_samples)
        self.overflow_warned = False

    def reset_metadata(self) -> None:
        self.configs = ()
        self.started_at_utc = self.completed_at_utc = self.saved_generation = None

    def has_unsaved(self) -> bool:
        return bool(self.samples) and self.saved_generation != self.session_generation

    def next_tooltip_if_changed(self) -> str | None:
        dropped = self.dropped_count()
        if dropped == self.last_save_tooltip_dropped:
            return None
        self.last_save_tooltip_dropped = dropped
        return format_save_traces_tooltip(self._max_trace_samples, dropped)

    def redraw_now(self, widgets: PM5020PanelWidgets, last_elapsed: float) -> None:
        window_s = int(widgets.history.currentData())
        widgets.ch1.redraw(last_elapsed, window_s)
        widgets.ch2.redraw(last_elapsed, window_s)

    def request_redraw(self, parent: QWidget, widgets: PM5020PanelWidgets, last_elapsed: float) -> None:
        self.redraw_timer.stop()
        if not parent.isVisible():
            self.redraw_pending = True
            return
        self.redraw_pending = False
        self.redraw_now(widgets, last_elapsed)

    def flush_redraw(
        self, parent: QWidget, widgets: PM5020PanelWidgets, last_elapsed: float, *, shutting_down: bool
    ) -> None:
        self.redraw_timer.stop()
        if not self.redraw_pending or not parent.isVisible() or shutting_down:
            return
        self.redraw_pending = False
        self.redraw_now(widgets, last_elapsed)

    def record_sample(self, reading: PowerReading, elapsed_s: float) -> bool:
        if not self.recording_active:
            return False
        if isinstance(self.samples, PM5020TraceSampleBuffer):
            if self.samples.append((reading, elapsed_s)) and not self.overflow_warned:
                self.overflow_warned = True
                logger.warning(
                    "PM5020 trace buffer reached its %d-sample limit; oldest samples will be dropped.",
                    self._max_trace_samples,
                )
                return True
            return False
        if len(self.samples) >= self._max_trace_samples:
            del self.samples[: len(self.samples) - self._max_trace_samples + 1]
        self.samples.append((reading, elapsed_s))
        return False

    def handle_reading(
        self,
        parent: QWidget,
        widgets: PM5020PanelWidgets,
        reading: PowerReading,
        elapsed_s: float,
        *,
        shutting_down: bool,
    ) -> bool:
        overflowed = self.record_sample(reading, elapsed_s)
        (widgets.ch1 if reading.channel is PowerChannel.CH1 else widgets.ch2).set_reading(reading, elapsed_s)
        self.redraw_pending = True
        if parent.isVisible() and not shutting_down and not self.redraw_timer.isActive():
            self.redraw_timer.start()
        return overflowed

    def begin_session(self, configs: tuple[tuple[PowerChannel, ChannelConfig], ...], starting_interval_ms: int) -> None:
        self.session_generation += 1
        self.saved_generation = None
        self.clear_samples()
        self.configs = configs
        self.started_at_utc, self.completed_at_utc = datetime.now(UTC), None
        self.initial_poll_ms = self.final_poll_ms = starting_interval_ms
        self.recording_active = True

    def finish_recording(self) -> None:
        if not self.recording_active:
            return
        self.recording_active, self.completed_at_utc = False, datetime.now(UTC)
        if self.started_at_utc is not None and self.completed_at_utc < self.started_at_utc:
            logger.warning(
                "PM5020: System wall clock stepped backward during trace recording (%s -> %s); "
                "retaining trace with monotonic elapsed_s.",
                self.started_at_utc.isoformat(),
                self.completed_at_utc.isoformat(),
            )

    def confirm_replace_before_start(self, parent: QWidget, *, still_valid: Callable[[], bool]) -> bool:
        if not self.has_unsaved():
            return True
        accepted = confirm_discard_unsaved_acquisition(
            parent,
            title="Replace Unsaved PM5020 Traces?",
            message="The previous PM5020 monitoring traces have not been saved.\n\n"
            "Start a new monitoring session and discard the previous traces?",
            context="PM5020Panel._start",
            message_box_cls=QMessageBox,
        )
        if not accepted or not isValid(parent):
            return False
        if not still_valid():
            logger.info("Aborting PM5020 monitoring start after confirmation because state changed.")
            return False
        return True

    def clear_channel(
        self, parent: QWidget, channel: PM5020ChannelControls, *, confirm: bool, is_shutting_down: Callable[[], bool]
    ) -> tuple[bool, bool]:
        has_samples = self.has_channel(channel.channel)
        if confirm and has_samples and not self.busy and self.has_unsaved():
            accepted = confirm_discard_unsaved_acquisition(
                parent,
                title=f"Clear Unsaved PM5020 CH{channel.channel.value} Trace?",
                message=f"The captured PM5020 CH{channel.channel.value} trace samples have not been saved.\n\n"
                f"Clear the CH{channel.channel.value} plot and discard its unsaved trace samples?",
                context="PM5020Panel._clear_channel",
                message_box_cls=QMessageBox,
            )
            if not accepted or not isValid(parent) or is_shutting_down():
                return False, False
        channel.clear_history()
        if not (has_samples and not self.busy):
            return True, False
        self.remove_channel(channel.channel)
        if not self.samples:
            self.overflow_warned = False
            if not self.recording_active:
                self.reset_metadata()
        return True, True

    def clear_all(
        self,
        parent: QWidget,
        channels: tuple[PM5020ChannelControls, PM5020ChannelControls],
        *,
        confirm: bool,
        is_shutting_down: Callable[[], bool],
    ) -> tuple[bool, bool]:
        if confirm and not self.busy and self.has_unsaved():
            accepted = confirm_discard_unsaved_acquisition(
                parent,
                title="Clear Unsaved PM5020 Traces?",
                message="The captured PM5020 monitoring traces have not been saved.\n\n"
                "Clear both plots and discard the unsaved traces?",
                context="PM5020Panel._clear_history",
                message_box_cls=QMessageBox,
            )
            if not accepted or not isValid(parent) or is_shutting_down():
                return False, False
        for channel in channels:
            channel.clear_history()
        if self.busy:
            return True, False
        self.clear_samples()
        if not self.recording_active:
            self.reset_metadata()
        return True, True

    def clear_recording(
        self,
        parent: QWidget,
        *,
        confirm: bool,
        is_monitor_session_active: Callable[[], bool],
        is_shutting_down: Callable[[], bool],
    ) -> bool:
        if self.recording_active or is_monitor_session_active() or self.busy:
            return False
        if confirm and self.has_unsaved():
            accepted = confirm_discard_unsaved_acquisition(
                parent,
                title="Clear Unsaved PM5020 Traces?",
                message="The captured PM5020 monitoring traces have not been saved.\n\n"
                "Clear and discard the unsaved traces?",
                context="PM5020Panel.clear_trace_recording",
                message_box_cls=QMessageBox,
            )
            if (
                not accepted
                or not isValid(parent)
                or is_shutting_down()
                or self.recording_active
                or is_monitor_session_active()
                or self.busy
            ):
                return False
        self.clear_samples()
        self.reset_metadata()
        return True

    def can_start_export(self, *, shutting_down: bool, monitor_session: bool, sync_active: bool) -> bool:
        return can_start_trace_export(
            PM5020TraceExportGateInput(
                shutting_down, self.recording_active, monitor_session, sync_active, self.busy, bool(self.samples)
            )
        )

    def _prepare_plan(self, ctx: TraceExportContext) -> tuple[PM5020TraceExportPlan, datetime, datetime] | None:
        started_at, completed_at = self.started_at_utc, self.completed_at_utc
        if not ctx.can_export() or started_at is None or completed_at is None:
            return None
        try:
            plan = format_trace_export_plan(
                PM5020TraceMetadataInput(
                    self.configs,
                    started_at,
                    completed_at,
                    ctx.backend_mode,
                    self.initial_poll_ms,
                    self.final_poll_ms,
                    self.dropped_count(),
                )
            )
        except ValueError as exc:
            ctx.show_error(f"Could not prepare PM5020 trace export: {exc}")
            show_modal_unless_shutting_down(
                ctx.parent, "warning", "Save PM5020 Traces", str(exc), context="PM5020Panel._save_traces"
            )
            return None
        if plan.wall_clock_step_detected and plan.wall_clock_step_warning:
            logger.warning("PM5020: %s", plan.wall_clock_step_warning)
        return plan, started_at, completed_at

    def _build_payload_builder(
        self, ctx: TraceExportContext, plan: PM5020TraceExportPlan, timestamps: tuple[datetime, datetime], comment: str
    ) -> Callable[[], PowerMonitorExportPayload]:
        started_at, completed_at = timestamps
        backend, init_ms, final_ms = ctx.backend_mode, self.initial_poll_ms, self.final_poll_ms
        if isinstance(self.samples, PM5020TraceSampleBuffer):
            columns = self.samples.snapshot_columns()
            return lambda: ctx.columns_builder(
                columns,
                channel_configs=plan.channel_configs,
                started_at_utc=started_at,
                completed_at_utc=completed_at,
                backend=backend,
                initial_poll_interval_ms=init_ms,
                final_poll_interval_ms=final_ms,
                comment=comment,
            )
        raw_samples = tuple(self.samples)
        return lambda: build_pm5020_trace_export_v1(
            PM5020TraceRecording(
                raw_samples, plan.channel_configs, started_at, completed_at, backend, init_ms, final_ms
            ),
            comment=comment,
        )

    def save_traces(self, ctx: TraceExportContext) -> bool:
        prepared = self._prepare_plan(ctx)
        if prepared is None:
            return False
        plan, started_at, completed_at = prepared
        directory = ctx.settings.pm5020_trace_export_directory() if ctx.settings else Path.cwd()
        formats = ctx.settings.pm5020_trace_export_formats() if ctx.settings else (True, True)
        dialog = ctx.dialog_cls(
            directory, plan.default_base_name, formats, ctx.parent, title="Save PM5020 Channel Traces"
        )
        if dialog.exec() != dialog.DialogCode.Accepted or not isValid(ctx.parent):
            return False
        if not ctx.can_export():
            logger.info("Aborting PM5020 trace export after dialog because shutdown or state change occurred.")
            return False
        request = dialog.export_request
        if request is None or not (request.csv or request.mat):
            return False
        targets = derive_pm5020_trace_export_targets(
            request.directory / request.base_name, include_csv=request.csv, include_mat=request.mat
        )
        conflicts = confirm_overwrite_targets(
            ctx.parent, targets.values(), still_valid=ctx.can_export, context="PM5020Panel._save_traces"
        )
        if conflicts is None or not isValid(ctx.parent):
            return False
        if ctx.settings:
            ctx.settings.set_pm5020_trace_export_directory(request.directory)
            ctx.settings.set_pm5020_trace_export_formats(csv=request.csv, mat=request.mat)
            ctx.settings.sync()
        builder = self._build_payload_builder(ctx, plan, (started_at, completed_at), request.comment)
        self.export_generation = self.session_generation
        self.export_runner.start(
            CsvMatExportWorker(
                CsvMatExportJob(targets=targets, confirmed_overwrites=conflicts, payload_builder=builder),
                _PM5020_TRACE_EXPORT_POLICY,
            )
        )
        return True

    def handle_export_completed(self, parent: QWidget, outcome: object) -> None:
        if not isinstance(outcome, CsvMatExportOutcome):
            return
        exported_generation, self.export_generation = self.export_generation, None
        if outcome.saved and exported_generation is not None:
            self.saved_generation = exported_generation
        show_export_outcome(
            parent,
            outcome.saved,
            outcome.errors,
            titles=("PM5020 Export Complete", "PM5020 Export Issues"),
            context="PM5020Panel._on_trace_export_completed",
        )
