"""Real-Qt lifecycle, TaskRunner, export worker, modal safety, validator, styling, and form tests."""

from __future__ import annotations

import functools
import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import cast, override

import numpy as np
import pytest
import shiboken6
from PySide6.QtCore import (
    QCoreApplication,
    QEvent,
    QMetaObject,
    QObject,
    QRunnable,
    Qt,
    QThread,
    QThreadPool,
    Signal,
    Slot,
)
from PySide6.QtGui import QCloseEvent, QDoubleValidator, QIcon, QValidator
from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox, QPushButton, QWidget

from logic.csv_mat_export_worker import (
    CsvMatExportJob,
    CsvMatExportOutcome,
    CsvMatExportPolicy,
    CsvMatExportWorker,
)
from logic.export_file_io import CsvMatPayload, write_staged_csv_mat
from logic.export_task_lifecycle import ExportTaskLifecycle, OneShotTaskLifecycle
from logic.power_monitor_export_worker import PowerMonitorExportOutcome, PowerMonitorExportWorker
from logic.qt_worker_lifecycle import retire_worker_on_thread_finish
from logic.scan_export_worker import ScanExportOutcome, ScanExportWorker
from logic.task_runner import BaseWorker, TaskRunner, TaskWiring
from ui.assets import ui_icon
from ui.primitives.forms import (
    DirectoryBrowseRow,
    make_group_box,
    make_icon_tool_button,
    make_readonly_table,
    populate_readonly_rows,
)
from ui.primitives.lifecycle import (
    AsyncExportRunner,
    DeferredCloseGuard,
    ServiceTaskController,
    is_widget_shutting_down,
)
from ui.primitives.modals import (
    confirm_guarded_action,
    confirm_overwrite_targets,
    show_export_outcome,
    show_modal_unless_shutting_down,
    show_shutdown_safety_alert,
)
from ui.primitives.numeric_inputs import (
    LaserPowerInput,
    c_locale_no_group_sep,
    create_double_validator,
    create_int_validator,
)
from ui.primitives.styling import (
    COLOR_DANGER_RED,
    COLOR_PRIMARY_BLUE,
    StatusBannerLabel,
    camera_video_status_qss,
    configure_action_button,
    dark_overlay_toolbutton_qss,
    repolish_widget,
)


class _ShutdownCapableWidget(QWidget):
    """Public-API shutdown predicate test double without private pokes."""

    shutdown_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.requested = False
        self.in_progress = False
        self.shutting_down = False

    def is_shutdown_requested(self) -> bool:
        return self.requested

    def is_shutdown_in_progress(self) -> bool:
        return self.in_progress

    def is_shutting_down(self) -> bool:
        return self.shutting_down


class _PoolEmittingExportWorker(BaseWorker):
    """Export worker that emits ``outcome`` from a background ``QThreadPool`` thread."""

    outcome = Signal(object)

    def __init__(self, payload: str, emit_threads: list[QThread]) -> None:
        super().__init__()
        self.payload = payload
        self.emit_threads = emit_threads

    @Slot()
    @override
    def run(self) -> None:
        done = threading.Event()
        worker = self

        class _EmitterRunnable(QRunnable):
            @override
            def run(self) -> None:
                try:
                    worker.emit_threads.append(QThread.currentThread())
                    worker.outcome.emit(worker.payload)
                finally:
                    done.set()

        QThreadPool.globalInstance().start(_EmitterRunnable())
        done.wait(timeout=5.0)
        self.finished.emit()


class _GatedServiceWorker(BaseWorker):
    """Service worker whose cooperative shutdown blocks on a threading gate."""

    def __init__(self, entered: threading.Event, release: threading.Event) -> None:
        super().__init__()
        self.entered = entered
        self.release = release

    @Slot()
    def shutdown(self) -> None:
        self.entered.set()
        self.release.wait(timeout=5.0)
        self.finished.emit()


def _flush_deferred_deletes() -> None:
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    QCoreApplication.processEvents()


def test_async_export_runner_delivers_queued_outcome_on_gui_thread_from_threadpool(qtbot) -> None:
    app = QCoreApplication.instance()
    assert app is not None
    gui_thread = app.thread()

    owner = QWidget()
    qtbot.addWidget(owner)
    runner = AsyncExportRunner[str](owner)

    emit_threads: list[QThread] = []
    completed_events: list[tuple[object, bool]] = []
    idle_threads: list[bool] = []

    runner.completed.connect(lambda value: completed_events.append((value, QThread.currentThread() is gui_thread)))
    runner.became_idle.connect(lambda: idle_threads.append(QThread.currentThread() is gui_thread))

    worker = _PoolEmittingExportWorker("exported-ok", emit_threads)
    runner.start(worker)
    assert runner.busy is True

    with pytest.raises(RuntimeError, match="Cannot start another export"):
        runner.start(_PoolEmittingExportWorker("duplicate", []))

    qtbot.waitUntil(lambda: len(idle_threads) == 1 and not runner.busy, timeout=5000)

    assert len(emit_threads) == 1 and emit_threads[0] is not gui_thread
    assert completed_events == [("exported-ok", True)]
    assert idle_threads == [True]
    assert runner.busy is False


def test_service_task_controller_reparents_before_start_and_retires_without_terminate(qtbot, monkeypatch) -> None:
    app = QCoreApplication.instance()
    assert app is not None

    owner = QWidget()
    qtbot.addWidget(owner)
    entered, release = threading.Event(), threading.Event()
    worker = _GatedServiceWorker(entered, release)
    controller = ServiceTaskController(owner, worker, thread_name="TestServiceWorker", shutdown_timeout_ms=25)

    assert not hasattr(controller, "shutdown_complete")
    assert controller.started is False and controller.retired is False
    assert controller.task.parent() is controller
    assert controller.worker_thread.objectName() == "TestServiceWorker"

    call_order: list[str] = []
    terminate_calls: list[str] = []
    orig_set_parent = controller.task.setParent
    orig_start = controller.task.start

    def _recording_set_parent(parent) -> None:
        call_order.append("setParent_app" if parent is app else "setParent_other")
        orig_set_parent(parent)

    def _recording_start() -> None:
        call_order.append("start")
        orig_start()

    monkeypatch.setattr(controller.task, "setParent", _recording_set_parent)
    monkeypatch.setattr(controller.task, "start", _recording_start)
    monkeypatch.setattr(controller.worker_thread, "terminate", lambda: terminate_calls.append("terminate"))

    retired_events: list[bool] = []
    timeout_events: list[bool] = []
    controller.service_retired.connect(lambda: retired_events.append(True))
    controller.shutdown_timed_out.connect(lambda: timeout_events.append(True))

    class _ShutdownBridge(QWidget):
        request_stop = Signal()

    bridge = _ShutdownBridge(owner)
    bridge.request_stop.connect(worker.shutdown, Qt.ConnectionType.QueuedConnection)

    try:
        assert controller.ensure_started() is True
        assert controller.ensure_started() is False
        assert call_order == ["setParent_app", "start"]
        assert controller.task.parent() is app
        assert controller.is_running is True

        assert controller.begin_shutdown(bridge.request_stop.emit) is False
        assert entered.wait(timeout=3.0)
        qtbot.waitUntil(lambda: len(timeout_events) == 1, timeout=3000)
        assert terminate_calls == []
        assert controller.retired is False and controller.is_running is True
    finally:
        release.set()

    qtbot.waitUntil(lambda: controller.retired and len(retired_events) == 1, timeout=5000)
    assert controller.begin_shutdown() is True
    assert retired_events == [True]
    assert terminate_calls == []


def test_service_task_controller_never_started_retires_synchronously_without_reparenting(qtbot) -> None:
    owner = QWidget()
    qtbot.addWidget(owner)
    controller = ServiceTaskController(owner, BaseWorker())

    retired: list[bool] = []
    controller.service_retired.connect(lambda: retired.append(True))

    assert controller.begin_shutdown() is True
    assert controller.retired is True
    assert retired == [True]
    assert controller.task.parent() is controller
    assert controller.ensure_started() is False


def test_deferred_close_guard_defers_and_resumes_close(qtbot) -> None:
    class _GuardedWidget(QWidget):
        def __init__(self) -> None:
            super().__init__()
            self.guard = DeferredCloseGuard(self)
            self.ready = False
            self.begin_calls = 0
            self.closed_accepted = False

        def begin_work_shutdown(self) -> None:
            self.begin_calls += 1

        @override
        def closeEvent(self, event: QCloseEvent) -> None:
            if not self.guard.handle_close_event(
                event,
                is_ready_to_close=lambda: self.ready,
                begin_shutdown=self.begin_work_shutdown,
            ):
                return
            self.closed_accepted = True
            super().closeEvent(event)

    widget = _GuardedWidget()
    qtbot.addWidget(widget)
    widget.show()

    assert widget.close() is False
    assert widget.begin_calls == 1
    assert widget.guard.close_pending is True
    assert widget.closed_accepted is False

    widget.ready = True
    assert widget.guard.resume_close_if_pending() is True
    qtbot.waitUntil(lambda: widget.closed_accepted, timeout=3000)
    assert widget.guard.close_pending is False


def test_is_widget_shutting_down_ignores_signal_instance_truthiness_and_fails_closed(qtbot, monkeypatch) -> None:
    class _AdversarialSignalWidget(QWidget):
        shutdown_requested = Signal()
        is_shutting_down = Signal()

    host = _ShutdownCapableWidget()
    qtbot.addWidget(host)
    child = _AdversarialSignalWidget(host)

    # Confirm PySide6 SignalInstance objects are truthy yet never trigger shutdown detection.
    assert bool(host.shutdown_requested) is True
    assert bool(child.shutdown_requested) is True
    assert bool(child.is_shutting_down) is True
    assert is_widget_shutting_down(None) is False
    assert is_widget_shutting_down(None, True) is True
    with monkeypatch.context() as mp:
        mp.setattr(QCoreApplication, "closingDown", staticmethod(lambda: True))
        assert is_widget_shutting_down(None) is True
    assert is_widget_shutting_down(host) is False
    assert is_widget_shutting_down(child) is False
    assert is_widget_shutting_down(child, True) is True

    host.requested = True
    assert is_widget_shutting_down(host) is True
    assert is_widget_shutting_down(child) is True

    host.requested = False
    host.in_progress = True
    assert is_widget_shutting_down(child) is True

    host.in_progress = False
    host.shutting_down = True
    assert is_widget_shutting_down(child) is True

    ephemeral = QWidget()
    ephemeral.deleteLater()
    _flush_deferred_deletes()
    assert not shiboken6.isValid(ephemeral)
    assert is_widget_shutting_down(ephemeral) is True


def test_shutdown_safety_alert_fires_unsuppressed_and_resolves_qmessagebox_dynamically(qtbot, monkeypatch) -> None:
    parent = _ShutdownCapableWidget()
    qtbot.addWidget(parent)
    parent.requested = True

    warnings: list[tuple[object, str, str]] = []
    criticals: list[tuple[object, str, str]] = []
    monkeypatch.setattr(QMessageBox, "warning", staticmethod(lambda p, t, m: warnings.append((p, t, m))))
    monkeypatch.setattr(QMessageBox, "critical", staticmethod(lambda p, t, m: criticals.append((p, t, m))))

    assert show_modal_unless_shutting_down(parent, "warning", "Routine", "Suppressed") is False
    assert warnings == []

    assert (
        show_shutdown_safety_alert(
            parent,
            "critical",
            "Laser Shutdown Warning",
            "Confirm CT400 laser output is OFF.",
            context="ct400_exit",
        )
        is True
    )
    assert criticals == [(parent, "Laser Shutdown Warning", "Confirm CT400 laser output is OFF.")]

    deleted_parent = QWidget()
    deleted_parent.deleteLater()
    _flush_deferred_deletes()
    assert not shiboken6.isValid(deleted_parent)

    assert show_shutdown_safety_alert(deleted_parent, "warning", "Deleted Parent", "Still fires") is True
    assert warnings == [(None, "Deleted Parent", "Still fires")]


def test_confirm_guarded_action_enforces_post_exec_validity_and_shutdown_guards(qtbot, monkeypatch, tmp_path) -> None:
    parent = _ShutdownCapableWidget()
    qtbot.addWidget(parent)

    # 1. Valid confirmation invokes still_valid() after Yes.
    checks = 0

    def _valid() -> bool:
        nonlocal checks
        checks += 1
        return True

    monkeypatch.setattr(QMessageBox, "question", staticmethod(lambda *_a: QMessageBox.StandardButton.Yes))
    assert confirm_guarded_action(parent, "Confirm", "Proceed?", still_valid=_valid, context="ok") is True
    assert checks == 1

    # 2. Shutdown starting during modal suppresses confirmation without calling still_valid().
    checks = 0

    def _shutdown_during_modal(*_args):
        parent.requested = True
        return QMessageBox.StandardButton.Yes

    monkeypatch.setattr(QMessageBox, "question", staticmethod(_shutdown_during_modal))
    assert confirm_guarded_action(parent, "Confirm", "Proceed?", still_valid=_valid, context="shutdown_race") is False
    assert checks == 0

    # 3. Parent deletion during modal suppresses confirmation without calling still_valid().
    doomed_parent = _ShutdownCapableWidget()
    checks = 0

    def _delete_during_modal(*_args):
        doomed_parent.deleteLater()
        _flush_deferred_deletes()
        return QMessageBox.StandardButton.Yes

    monkeypatch.setattr(QMessageBox, "question", staticmethod(_delete_during_modal))
    assert (
        confirm_guarded_action(doomed_parent, "Confirm", "Proceed?", still_valid=_valid, context="delete_race") is False
    )
    assert not shiboken6.isValid(doomed_parent)
    assert checks == 0

    # 4. confirm_overwrite_targets and show_export_outcome cover normal and shutdown paths.
    parent.requested = False
    fresh_path = tmp_path / "fresh.csv"
    assert confirm_overwrite_targets(parent, [fresh_path]) == frozenset()

    existing_path = tmp_path / "existing.csv"
    existing_path.write_text("data\n", encoding="utf-8")
    monkeypatch.setattr(QMessageBox, "question", staticmethod(lambda *_a: QMessageBox.StandardButton.Yes))
    assert confirm_overwrite_targets(parent, [existing_path]) == frozenset({existing_path})

    monkeypatch.setattr(QMessageBox, "question", staticmethod(lambda *_a: QMessageBox.StandardButton.No))
    assert confirm_overwrite_targets(parent, [existing_path]) is None

    infos: list[tuple[str, str]] = []
    warns: list[tuple[str, str]] = []
    monkeypatch.setattr(QMessageBox, "information", staticmethod(lambda _p, t, m: infos.append((t, m))))
    monkeypatch.setattr(QMessageBox, "warning", staticmethod(lambda _p, t, m: warns.append((t, m))))

    assert show_export_outcome(parent, [existing_path], []) is True
    assert len(infos) == 1 and infos[0][0] == "Export Complete"
    assert show_export_outcome(parent, [existing_path], ["disk full"]) is True
    assert len(warns) == 1 and warns[0][0] == "Export Issues" and "disk full" in warns[0][1]
    assert show_export_outcome(parent, [], []) is False

    parent.requested = True
    assert show_export_outcome(parent, [existing_path], ["ignored"]) is False
    assert len(warns) == 1


def _validate_state(validator: QValidator, text: str) -> QValidator.State:
    result = cast(tuple[QValidator.State, str, int], validator.validate(text, 0))
    return result[0]


def test_numeric_input_validators_and_laser_power_widget(qtbot) -> None:
    assert c_locale_no_group_sep().numberOptions() & c_locale_no_group_sep().NumberOption.RejectGroupSeparator

    sci_validator = create_double_validator(-1.0, 1.0, 6)
    assert _validate_state(sci_validator, "1e-3") == QValidator.State.Acceptable
    assert _validate_state(sci_validator, "-1e-4") == QValidator.State.Acceptable
    assert _validate_state(sci_validator, "1,000") == QValidator.State.Invalid

    std_validator = create_double_validator(0.0, 100.0, 3, notation=QDoubleValidator.Notation.StandardNotation)
    assert _validate_state(std_validator, "12.345") == QValidator.State.Acceptable
    assert _validate_state(std_validator, "1,000") == QValidator.State.Invalid

    int_validator = create_int_validator(1, 1000)
    assert _validate_state(int_validator, "500") == QValidator.State.Acceptable
    assert _validate_state(int_validator, "1,000") == QValidator.State.Invalid

    power_input = LaserPowerInput()
    qtbot.addWidget(power_input)
    power_input.set_value_without_conversion("1", "mW")
    assert power_input.unit == "mW" and power_input.power_mw() == pytest.approx(1.0)

    power_input.unit_combo.setCurrentText("dBm")
    assert power_input.unit == "dBm" and power_input.value_text() == "0"
    assert power_input.power_mw() == pytest.approx(1.0)

    power_input.unit_combo.setCurrentText("mW")
    assert power_input.unit == "mW" and power_input.value_text() == "1"

    power_input.line_edit.setText("-5")
    with pytest.raises(ValueError, match="outside the allowed range"):
        power_input.power_mw()

    # Unit toggles must reuse the single owned QDoubleValidator instead of leaking child instances.
    initial_validator = power_input.line_edit.validator()
    assert isinstance(initial_validator, QDoubleValidator)
    mw_bounds = (initial_validator.bottom(), initial_validator.top())
    power_input.set_value_without_conversion("1", "mW")
    for target_unit in ("dBm", "mW") * 5:
        power_input.unit_combo.setCurrentText(target_unit)
    assert power_input.line_edit.validator() is initial_validator
    assert len(power_input.line_edit.findChildren(QDoubleValidator)) == 1
    power_input.unit_combo.setCurrentText("dBm")
    dbm_bounds = (initial_validator.bottom(), initial_validator.top())
    assert dbm_bounds != mw_bounds

    # set_unit_without_conversion routes through normalize_power_unit (canonical error + no text conversion).
    power_input.line_edit.setText("2.5")
    power_input.set_unit_without_conversion("mW")
    assert power_input.unit == "mW" and power_input.unit_combo.currentText() == "mW"
    assert power_input.value_text() == "2.5"
    power_input.set_unit_without_conversion("dBm")
    assert power_input.unit == "dBm" and power_input.unit_combo.currentText() == "dBm"
    assert power_input.value_text() == "2.5"
    with pytest.raises(ValueError, match="Unsupported laser power unit"):
        power_input.set_unit_without_conversion("dbm")
    assert len(power_input.line_edit.findChildren(QDoubleValidator)) == 1


def test_styling_and_forms_primitives_smoke_with_zero_app_stylesheet(qtbot, monkeypatch, tmp_path) -> None:
    app = QApplication.instance()
    assert isinstance(app, QApplication)
    assert app.styleSheet() == ""

    button = QPushButton("Start")
    qtbot.addWidget(button)
    configure_action_button(
        button,
        role="toggle_blue_red",
        object_name="smokeToggleButton",
        dynamic_prop="running",
        icon="play.svg",
    )
    assert COLOR_PRIMARY_BLUE in button.styleSheet() and COLOR_DANGER_RED in button.styleSheet()
    repolish_widget(button, prop_name="running", value=True)
    assert button.property("running") is True

    banner = StatusBannerLabel("warning_box", object_name="smokeBanner")
    qtbot.addWidget(banner)
    assert banner.isHidden()
    banner.show_message("Transient warning")
    assert not banner.isHidden() and banner.text() == "Transient warning"
    banner.show_message("   ")
    assert banner.isHidden() and banner.text() == ""

    for state in ("waiting", "warning", "active", "inactive"):
        assert camera_video_status_qss(state)
    assert "QToolButton" in dark_overlay_toolbutton_qss()

    group = make_group_box("Parameters", object_name="smokeGroup")
    qtbot.addWidget(group)
    assert group.title() == "Parameters" and "font-weight: bold" in group.styleSheet()

    browse_row = DirectoryBrowseRow(initial_path=tmp_path, placeholder="Choose folder")
    qtbot.addWidget(browse_row)
    chosen = tmp_path / "selected"
    chosen.mkdir()
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", staticmethod(lambda *_a: str(chosen)))
    assert browse_row.browse() == str(chosen)
    assert browse_row.path() == chosen

    table = make_readonly_table(["Name", "Value"], single_selection=True, hide_vertical_header=True)
    qtbot.addWidget(table)
    populate_readonly_rows(table, [("CH1", "1.0 mW"), ("CH2", "2.0 mW")], bold_columns=(0,))
    assert table.rowCount() == 2 and table.columnCount() == 2
    first_item = table.item(0, 0)
    assert first_item is not None
    assert not (first_item.flags() & Qt.ItemFlag.ItemIsEditable)
    assert first_item.font().bold() is True

    icon_btn = make_icon_tool_button("refresh.svg", "Refresh", size=28)
    qtbot.addWidget(icon_btn)
    assert not icon_btn.icon().isNull() and icon_btn.accessibleName() == "Refresh"
    icon_btn_qicon = make_icon_tool_button(QIcon(ui_icon("refresh.svg")), "Refresh 2", accessible_name="Custom")
    qtbot.addWidget(icon_btn_qicon)
    assert icon_btn_qicon.accessibleName() == "Custom"
    legacy_uri = ":" + "/icons/refresh.svg"
    with pytest.raises(ValueError, match="Legacy Qt resource URI"):
        make_icon_tool_button(legacy_uri, "Legacy")

    assert app.styleSheet() == ""


# --- Hardened TaskRunner, OneShotTaskLifecycle, and CsvMatExportWorker regressions ---


class _GatedOneShotWorker(BaseWorker):
    """One-shot worker that pauses inside run() until released."""

    def __init__(self, entered: threading.Event, release: threading.Event) -> None:
        super().__init__()
        self.entered = entered
        self.release = release

    @override
    @Slot()
    def run(self) -> None:
        self.entered.set()
        self.release.wait(timeout=5.0)
        self.finished.emit()


class _CustomWiredWorker(QObject):
    """Non-BaseWorker QObject using custom entry slot and signal names."""

    done = Signal()
    fault = Signal(str)
    executed = Signal(object, str)

    @Slot()
    def execute(self) -> None:
        current = QThread.currentThread()
        self.executed.emit(current, current.objectName())
        self.fault.emit("custom-err")
        self.done.emit()


class _NoAutoQuitWorker(QObject):
    """Custom worker with signals disabled in TaskWiring."""

    done = Signal()
    fault = Signal(str)
    pinged = Signal()

    @Slot()
    def ping(self) -> None:
        self.done.emit()
        self.fault.emit("ignored-err")
        self.pinged.emit()


class _PlainMethodWorker(QObject):
    """Worker whose entry method is missing @Slot() registration."""

    finished = Signal()
    error = Signal(str)
    not_a_signal = 42

    def plain_entry(self) -> None:
        self.finished.emit()


class _NamedThreadOutcomeWorker(BaseWorker):
    """One-shot worker reporting its execution thread and objectName."""

    outcome = Signal(object)

    def __init__(self, value: str, observed_threads: list[tuple[QThread, str]]) -> None:
        super().__init__()
        self.value = value
        self.observed_threads = observed_threads

    @override
    @Slot()
    def run(self) -> None:
        current = QThread.currentThread()
        self.observed_threads.append((current, current.objectName()))
        self.outcome.emit(self.value)
        self.finished.emit()


class _GuiLifecycleReceiver(QObject):
    """GUI-thread QObject receiver exercising OneShotTaskLifecycle 3-gate semantics."""

    def __init__(self, lifecycle: OneShotTaskLifecycle[str], gui_thread: QThread, parent: QObject) -> None:
        super().__init__(parent)
        self.lifecycle = lifecycle
        self.gui_thread = gui_thread
        self.outcome_events: list[tuple[object, bool]] = []
        self.finished_on_gui: list[bool] = []
        self.ready_results: list[str] = []
        self.idle_count = 0

    @Slot(object)
    def on_outcome(self, value: object) -> None:
        self.outcome_events.append((value, QThread.currentThread() is self.gui_thread))
        self.lifecycle.set_outcome(cast(str, value))
        self.collect_ready()

    @Slot()
    def on_thread_finished(self) -> None:
        self.finished_on_gui.append(QThread.currentThread() is self.gui_thread)
        self.lifecycle.set_thread_finished()
        self.collect_ready()

    def on_destroyed(self, task_id: int) -> None:
        self.lifecycle.release_destroyed(task_id)
        if self.lifecycle.take_idle_notification():
            self.idle_count += 1

    def collect_ready(self) -> None:
        result = self.lifecycle.take_ready_result()
        if result is not None:
            self.ready_results.append(result)
        if self.lifecycle.take_idle_notification():
            self.idle_count += 1


class _ForeignThreadReceiver(QObject):
    """QObject moved onto a non-GUI thread to verify affinity rejection."""

    @Slot(object)
    def on_outcome(self, _value: object) -> None:
        pass

    @Slot()
    def on_thread_finished(self) -> None:
        pass


class _NonQObjectHandler:
    """Plain Python receiver whose bound methods do not carry QObject thread affinity."""

    def on_outcome(self, _value: object) -> None:
        pass

    def on_thread_finished(self) -> None:
        pass


@dataclass(frozen=True, slots=True)
class _SampleCsvMatPayload:
    csv_data: np.ndarray | None
    csv_header: str
    mat_data: dict[str, object]


def test_task_runner_unstarted_parent_reparents_before_start_and_survives_early_owner_destroy(qapp, qtbot) -> None:
    _flush_deferred_deletes()
    before = set(qapp.findChildren(TaskRunner))

    # 1. Unstarted runner owned by unstarted_parent dies cleanly with owner without leaking onto qapp.
    owner = QObject()
    worker = BaseWorker()
    runner = TaskRunner(worker, auto_start_run=False, unstarted_parent=owner, thread_name="UnstartedOwned")
    assert runner.parent() is owner
    assert runner not in qapp.findChildren(TaskRunner)
    assert runner.worker_thread.objectName() == "UnstartedOwned"

    owner.deleteLater()
    _flush_deferred_deletes()
    qtbot.waitUntil(
        lambda: not shiboken6.isValid(owner) and not shiboken6.isValid(runner) and not shiboken6.isValid(worker),
        timeout=3000,
    )
    assert set(qapp.findChildren(TaskRunner)) == before

    # 2. Started runner automatically reparents to qapp before start and survives early owner destruction.
    owner2 = QObject()
    entered, release = threading.Event(), threading.Event()
    gated_worker = _GatedOneShotWorker(entered, release)
    started_runner = TaskRunner(gated_worker, unstarted_parent=owner2, thread_name="ReparentedStarted")
    assert started_runner.parent() is owner2
    assert started_runner not in qapp.findChildren(TaskRunner)
    stopped: list[bool] = []
    started_runner.stopped.connect(lambda: stopped.append(True))

    try:
        started_runner.start()
        assert started_runner.parent() is qapp
        assert entered.wait(timeout=3.0)
        owner2.deleteLater()
        _flush_deferred_deletes()
        qtbot.waitUntil(lambda: not shiboken6.isValid(owner2), timeout=3000)
        assert shiboken6.isValid(started_runner)
        assert started_runner.worker_thread.isRunning()
    finally:
        release.set()

    qtbot.waitUntil(lambda: stopped == [True] and not shiboken6.isValid(started_runner), timeout=5000)
    _flush_deferred_deletes()
    assert not shiboken6.isValid(gated_worker)
    assert set(qapp.findChildren(TaskRunner)) == before

    # 3. Invalid worker or unstarted_parent fails before super().__init__ with zero qapp leak.
    with pytest.raises(TypeError, match="QObject"):
        TaskRunner(cast(BaseWorker, object()))

    dead_owner = QObject()
    dead_owner.deleteLater()
    _flush_deferred_deletes()
    assert not shiboken6.isValid(dead_owner)
    dead_parent_worker = BaseWorker()
    with pytest.raises(RuntimeError, match="destroyed"):
        TaskRunner(dead_parent_worker, unstarted_parent=dead_owner)
    dead_parent_worker.deleteLater()

    bg_thread = QThread()
    foreign_owner = QObject()
    foreign_owner.moveToThread(bg_thread)
    foreign_worker = BaseWorker()
    foreign_worker.moveToThread(bg_thread)
    retire_worker_on_thread_finish(bg_thread, foreign_owner)
    retire_worker_on_thread_finish(bg_thread, foreign_worker)
    bg_thread.finished.connect(bg_thread.deleteLater)
    bg_thread.start()
    try:
        assert foreign_owner.thread() is bg_thread
        assert foreign_worker.thread() is bg_thread
        wrong_thread_worker = BaseWorker()
        with pytest.raises(RuntimeError, match="GUI thread"):
            TaskRunner(wrong_thread_worker, unstarted_parent=foreign_owner)
        wrong_thread_worker.deleteLater()
        with pytest.raises(RuntimeError, match="application thread"):
            TaskRunner(foreign_worker)
        assert set(qapp.findChildren(TaskRunner)) == before
    finally:
        bg_thread.quit()
        assert bg_thread.wait(3000)

    qtbot.waitUntil(
        lambda: (
            not shiboken6.isValid(foreign_owner)
            and not shiboken6.isValid(foreign_worker)
            and not shiboken6.isValid(bg_thread)
        ),
        timeout=3000,
    )
    _flush_deferred_deletes()
    assert set(qapp.findChildren(TaskRunner)) == before


def test_task_runner_custom_wiring_entry_slot_signals_and_validation(qapp, qtbot) -> None:
    _flush_deferred_deletes()
    before = set(qapp.findChildren(TaskRunner))
    gui_thread = qapp.thread()

    # 1. Non-BaseWorker QObject with custom entry slot, auto_quit_signal, error_signal, and thread_name.
    custom_worker = _CustomWiredWorker()
    executed_info: list[tuple[QThread, str]] = []
    errors: list[str] = []
    stopped: list[bool] = []
    custom_worker.executed.connect(lambda thread_obj, name: executed_info.append((thread_obj, name)))

    runner = TaskRunner(
        custom_worker,
        thread_name="CustomWired",
        wiring=TaskWiring(entry_slot="execute", auto_quit_signal="done", error_signal="fault"),
    )
    runner.error_occurred.connect(errors.append)
    runner.stopped.connect(lambda: stopped.append(True))
    runner.start()

    qtbot.waitUntil(lambda: stopped == [True] and not shiboken6.isValid(runner), timeout=5000)
    _flush_deferred_deletes()
    assert len(executed_info) == 1
    assert executed_info[0][0] is not gui_thread and executed_info[0][1] == "CustomWired"
    assert errors == ["custom-err"]
    assert set(qapp.findChildren(TaskRunner)) == before

    # 2. TaskWiring(auto_quit_signal=None, error_signal=None) ignores worker signals until explicit stop().
    no_quit_worker = _NoAutoQuitWorker()
    pinged: list[bool] = []
    no_quit_errors: list[str] = []
    no_quit_stopped: list[bool] = []
    no_quit_worker.pinged.connect(lambda: pinged.append(True))

    no_quit_runner = TaskRunner(
        no_quit_worker,
        auto_start_run=False,
        wiring=TaskWiring(auto_quit_signal=None, error_signal=None),
    )
    no_quit_runner.error_occurred.connect(no_quit_errors.append)
    no_quit_runner.stopped.connect(lambda: no_quit_stopped.append(True))
    no_quit_runner.start()
    try:
        assert QMetaObject.invokeMethod(no_quit_worker, "ping", Qt.ConnectionType.QueuedConnection)
        qtbot.waitUntil(lambda: pinged == [True], timeout=3000)
        QCoreApplication.processEvents()
        assert no_quit_runner.worker_thread.isRunning()
        assert no_quit_stopped == []
        assert no_quit_errors == []
    finally:
        no_quit_runner.stop()

    qtbot.waitUntil(lambda: no_quit_stopped == [True] and not shiboken6.isValid(no_quit_runner), timeout=5000)
    _flush_deferred_deletes()
    assert set(qapp.findChildren(TaskRunner)) == before

    # 3. Invalid signal names, missing/non-@Slot entry_slot, and retire_delete=False fail fast with zero leak.
    plain_worker = _PlainMethodWorker()
    for bad_wiring in (
        TaskWiring(auto_quit_signal="missing_done"),
        TaskWiring(error_signal="missing_fault"),
        TaskWiring(auto_quit_signal=""),
        TaskWiring(auto_quit_signal="not_a_signal"),
    ):
        with pytest.raises(TypeError):
            TaskRunner(plain_worker, auto_start_run=False, wiring=bad_wiring)

    for bad_slot_wiring in (
        TaskWiring(entry_slot="missing_slot"),
        TaskWiring(entry_slot="plain_entry"),
        TaskWiring(entry_slot=""),
    ):
        with pytest.raises(ValueError):
            TaskRunner(plain_worker, auto_start_run=True, wiring=bad_slot_wiring)

    retire_delete_worker = BaseWorker()
    with pytest.raises(TypeError, match="retire_delete"):
        cast(Callable[..., TaskRunner], TaskRunner)(retire_delete_worker, retire_delete=False)
    retire_delete_worker.deleteLater()

    plain_worker.deleteLater()
    _flush_deferred_deletes()
    assert set(qapp.findChildren(TaskRunner)) == before


def test_one_shot_task_lifecycle_enforces_gui_qobject_receivers_and_marshals_to_gui(qapp, qtbot) -> None:
    _flush_deferred_deletes()
    before = set(qapp.findChildren(TaskRunner))
    gui_thread = qapp.thread()
    assert ExportTaskLifecycle is OneShotTaskLifecycle

    owner = QWidget()
    qtbot.addWidget(owner)
    lifecycle = OneShotTaskLifecycle[str](owner, task_label="import")
    receiver = _GuiLifecycleReceiver(lifecycle, gui_thread, owner)
    plain_handler = _NonQObjectHandler()

    def _plain_outcome(_value: str) -> None:
        pass

    def _plain_finished() -> None:
        pass

    def _noop_destroyed(_task_id: int) -> None:
        pass

    invalid_type_pairs: list[tuple[Callable[[str], None], Callable[[], None]]] = [
        (_plain_outcome, receiver.on_thread_finished),
        (receiver.on_outcome, _plain_finished),
        (lambda _v: None, receiver.on_thread_finished),
        (receiver.on_outcome, lambda: None),
        (functools.partial(receiver.on_outcome), receiver.on_thread_finished),
        (receiver.on_outcome, functools.partial(receiver.on_thread_finished)),
        (plain_handler.on_outcome, receiver.on_thread_finished),
        (receiver.on_outcome, plain_handler.on_thread_finished),
    ]
    for bad_outcome, bad_finished in invalid_type_pairs:
        candidate = _NamedThreadOutcomeWorker("rejected", [])
        with pytest.raises(TypeError):
            lifecycle.start(
                candidate,
                on_outcome=bad_outcome,
                on_thread_finished=bad_finished,
                on_destroyed=_noop_destroyed,
            )
        candidate.deleteLater()
        assert not lifecycle.busy

    dead_receiver = _ForeignThreadReceiver()
    dead_receiver.deleteLater()
    _flush_deferred_deletes()
    assert not shiboken6.isValid(dead_receiver)
    for bad_outcome, bad_finished in (
        (dead_receiver.on_outcome, receiver.on_thread_finished),
        (receiver.on_outcome, dead_receiver.on_thread_finished),
    ):
        candidate = _NamedThreadOutcomeWorker("dead-recv", [])
        with pytest.raises(RuntimeError, match="destroyed"):
            lifecycle.start(
                candidate,
                on_outcome=bad_outcome,
                on_thread_finished=bad_finished,
                on_destroyed=_noop_destroyed,
            )
        candidate.deleteLater()
        assert not lifecycle.busy

    bg_thread = QThread()
    foreign_receiver = _ForeignThreadReceiver()
    foreign_receiver.moveToThread(bg_thread)
    retire_worker_on_thread_finish(bg_thread, foreign_receiver)
    bg_thread.finished.connect(bg_thread.deleteLater)
    bg_thread.start()
    try:
        for bad_outcome, bad_finished in (
            (foreign_receiver.on_outcome, receiver.on_thread_finished),
            (receiver.on_outcome, foreign_receiver.on_thread_finished),
        ):
            candidate = _NamedThreadOutcomeWorker("foreign-recv", [])
            with pytest.raises(RuntimeError, match="owner's Qt thread"):
                lifecycle.start(
                    candidate,
                    on_outcome=bad_outcome,
                    on_thread_finished=bad_finished,
                    on_destroyed=_noop_destroyed,
                )
            candidate.deleteLater()
            assert not lifecycle.busy
    finally:
        bg_thread.quit()
        assert bg_thread.wait(3000)

    missing_signal_worker = BaseWorker()
    with pytest.raises(TypeError, match="outcome"):
        lifecycle.start(
            missing_signal_worker,
            on_outcome=receiver.on_outcome,
            on_thread_finished=receiver.on_thread_finished,
            on_destroyed=_noop_destroyed,
        )
    missing_signal_worker.deleteLater()
    assert not lifecycle.busy

    qtbot.waitUntil(
        lambda: not shiboken6.isValid(foreign_receiver) and not shiboken6.isValid(bg_thread),
        timeout=3000,
    )
    _flush_deferred_deletes()
    assert set(qapp.findChildren(TaskRunner)) == before

    # Valid GUI-thread QObject @Slot receivers run on GUI thread with custom thread_name and 3-gate semantics.
    observed_threads: list[tuple[QThread, str]] = []
    worker = _NamedThreadOutcomeWorker("loaded-ok", observed_threads)
    lifecycle.start(
        worker,
        on_outcome=receiver.on_outcome,
        on_thread_finished=receiver.on_thread_finished,
        on_destroyed=receiver.on_destroyed,
        thread_name="OneShotImportThread",
    )
    assert lifecycle.busy is True

    duplicate_worker = _NamedThreadOutcomeWorker("dup", [])
    with pytest.raises(RuntimeError, match="Cannot start another import while a native import thread is owned."):
        lifecycle.start(
            duplicate_worker,
            on_outcome=receiver.on_outcome,
            on_thread_finished=receiver.on_thread_finished,
            on_destroyed=receiver.on_destroyed,
        )
    duplicate_worker.deleteLater()

    qtbot.waitUntil(lambda: receiver.idle_count == 1 and not lifecycle.busy, timeout=5000)
    _flush_deferred_deletes()

    assert len(observed_threads) == 1
    assert observed_threads[0][0] is not gui_thread and observed_threads[0][1] == "OneShotImportThread"
    assert receiver.outcome_events == [("loaded-ok", True)]
    assert receiver.finished_on_gui == [True]
    assert receiver.ready_results == ["loaded-ok"]
    assert receiver.idle_count == 1
    assert set(qapp.findChildren(TaskRunner)) == before


def test_one_shot_task_lifecycle_recovers_when_task_start_raises(qapp, qtbot, monkeypatch) -> None:
    _flush_deferred_deletes()
    before = set(qapp.findChildren(TaskRunner))
    gui_thread = qapp.thread()

    owner = QWidget()
    qtbot.addWidget(owner)
    lifecycle = OneShotTaskLifecycle[str](owner, task_label="export")
    receiver = _GuiLifecycleReceiver(lifecycle, gui_thread, owner)

    # 1. Failure after thread launch (QMetaObject.invokeMethod returns False) clears active_task and unblocks busy.
    with monkeypatch.context() as mp:
        mp.setattr(QMetaObject, "invokeMethod", staticmethod(lambda *_a, **_kw: False))
        invoke_fail_worker = _NamedThreadOutcomeWorker("never-invoked", [])
        with pytest.raises(RuntimeError, match="Failed to invoke worker entry slot"):
            lifecycle.start(
                invoke_fail_worker,
                on_outcome=receiver.on_outcome,
                on_thread_finished=receiver.on_thread_finished,
                on_destroyed=receiver.on_destroyed,
            )
    assert lifecycle.active_task is None
    qtbot.waitUntil(lambda: not lifecycle.busy and receiver.idle_count == 1, timeout=5000)
    _flush_deferred_deletes()
    assert receiver.outcome_events == []
    assert set(qapp.findChildren(TaskRunner)) == before

    # 2. Failure before thread launch clears active_task and disposes unstarted TaskRunner + QThread.
    with monkeypatch.context() as mp:

        def _fail_before_launch(_self: TaskRunner) -> None:
            raise RuntimeError("pre-start launch failure")

        mp.setattr(TaskRunner, "start", _fail_before_launch)
        pre_fail_worker = _NamedThreadOutcomeWorker("never-launched", [])
        with pytest.raises(RuntimeError, match="pre-start launch failure"):
            lifecycle.start(
                pre_fail_worker,
                on_outcome=receiver.on_outcome,
                on_thread_finished=receiver.on_thread_finished,
                on_destroyed=receiver.on_destroyed,
            )
    assert lifecycle.active_task is None
    qtbot.waitUntil(lambda: not lifecycle.busy and receiver.idle_count == 2, timeout=5000)
    _flush_deferred_deletes()
    assert receiver.outcome_events == []
    assert set(qapp.findChildren(TaskRunner)) == before

    # 3. Lifecycle is completely healthy for a subsequent real run after both start failures.
    observed: list[tuple[QThread, str]] = []
    lifecycle.start(
        _NamedThreadOutcomeWorker("recovered-ok", observed),
        on_outcome=receiver.on_outcome,
        on_thread_finished=receiver.on_thread_finished,
        on_destroyed=receiver.on_destroyed,
        thread_name="RecoveredExportThread",
    )
    qtbot.waitUntil(lambda: not lifecycle.busy and receiver.idle_count == 3, timeout=5000)
    _flush_deferred_deletes()
    assert receiver.ready_results == ["recovered-ok"]
    assert len(observed) == 1 and observed[0][0] is not gui_thread and observed[0][1] == "RecoveredExportThread"
    assert set(qapp.findChildren(TaskRunner)) == before


def test_csv_mat_export_worker_direct_builder_error_and_async_export_runner_affinity(qapp, qtbot, tmp_path) -> None:
    _flush_deferred_deletes()
    before = set(qapp.findChildren(TaskRunner))
    gui_thread = qapp.thread()

    assert issubclass(ScanExportWorker, CsvMatExportWorker)
    assert issubclass(PowerMonitorExportWorker, CsvMatExportWorker)
    assert issubclass(ScanExportOutcome, CsvMatExportOutcome)
    assert issubclass(PowerMonitorExportOutcome, CsvMatExportOutcome)

    with pytest.raises(ValueError, match="requires either payload or payload_builder"):
        CsvMatExportJob[CsvMatPayload](targets={"CSV": tmp_path / "none.csv"}, confirmed_overwrites=frozenset())

    sample_payload = _SampleCsvMatPayload(
        csv_data=np.array([[1.0, 2.0], [3.0, 4.0]], dtype=np.float64),
        csv_header="x,y",
        mat_data={"x": np.array([1.0, 3.0], dtype=np.float64)},
    )

    def _write_test_format(
        name: str, destination: Path, payload: CsvMatPayload, *, overwrite_confirmed: bool
    ) -> str | None:
        return write_staged_csv_mat(
            name,
            destination,
            payload,
            overwrite_confirmed=overwrite_confirmed,
            temp_prefix=".iopanel-test-",
            error_context="test",
        )

    policy = CsvMatExportPolicy[CsvMatPayload, CsvMatExportOutcome](
        write_format=_write_test_format,
        outcome_factory=CsvMatExportOutcome,
        logger=logging.getLogger("LabApp.test_csv_mat_export_worker"),
        error_log_template="Test %s export failed: %s",
        build_error_label="Test export",
    )

    owner = QWidget()
    qtbot.addWidget(owner)
    runner = AsyncExportRunner[CsvMatExportOutcome](owner)
    completed: list[tuple[CsvMatExportOutcome, bool]] = []
    idle_on_gui: list[bool] = []
    runner.completed.connect(
        lambda result: completed.append((cast(CsvMatExportOutcome, result), QThread.currentThread() is gui_thread))
    )
    runner.became_idle.connect(lambda: idle_on_gui.append(QThread.currentThread() is gui_thread))

    def _run_export(job: CsvMatExportJob[CsvMatPayload]) -> CsvMatExportOutcome:
        expected_count = len(idle_on_gui) + 1
        runner.start(CsvMatExportWorker(job, policy))
        qtbot.waitUntil(lambda: len(idle_on_gui) == expected_count and not runner.busy, timeout=5000)
        outcome, on_gui = completed[-1]
        assert on_gui is True and idle_on_gui[-1] is True
        return outcome

    # 1. Direct payload export via AsyncExportRunner delivers on GUI thread and leaves no staged .tmp files.
    direct_csv = tmp_path / "direct.csv"
    direct_outcome = _run_export(
        CsvMatExportJob(targets={"CSV": direct_csv}, confirmed_overwrites=frozenset(), payload=sample_payload)
    )
    assert direct_outcome == CsvMatExportOutcome((direct_csv,), ())
    assert direct_csv.is_file() and "x,y" in direct_csv.read_text(encoding="utf-8")
    assert not list(tmp_path.glob("*.tmp")) and not list(tmp_path.glob(".iopanel-test-*"))

    # 2. Deferred payload_builder succeeds off the GUI thread.
    builder_calls: list[bool] = []
    built_csv = tmp_path / "built.csv"
    built_outcome = _run_export(
        CsvMatExportJob(
            targets={"CSV": built_csv},
            confirmed_overwrites=frozenset(),
            payload_builder=lambda: (builder_calls.append(True), sample_payload)[1],
        )
    )
    assert builder_calls == [True]
    assert built_outcome == CsvMatExportOutcome((built_csv,), ())
    assert built_csv.is_file()

    # 3. Deferred payload_builder exception produces clean outcome without writing files.
    boom_csv = tmp_path / "boom.csv"
    boom_outcome = _run_export(
        CsvMatExportJob(
            targets={"CSV": boom_csv},
            confirmed_overwrites=frozenset(),
            payload_builder=lambda: (_ for _ in ()).throw(ValueError("boom")),
        )
    )
    assert boom_outcome == CsvMatExportOutcome((), ("boom",))
    assert not boom_csv.exists()

    # 4. Partial-format error isolation saves healthy formats while reporting failing ones.
    partial_csv = tmp_path / "partial.csv"
    bad_target = tmp_path / "partial.bad"
    partial_outcome = _run_export(
        CsvMatExportJob(
            targets={"CSV": partial_csv, "BAD": bad_target},
            confirmed_overwrites=frozenset(),
            payload=sample_payload,
        )
    )
    assert partial_outcome.saved == (partial_csv,)
    assert len(partial_outcome.errors) == 1 and "Unsupported test export format: BAD" in partial_outcome.errors[0]
    assert partial_csv.is_file() and not bad_target.exists()
    assert not list(tmp_path.glob("*.tmp")) and not list(tmp_path.glob(".iopanel-test-*"))

    _flush_deferred_deletes()
    assert set(qapp.findChildren(TaskRunner)) == before
