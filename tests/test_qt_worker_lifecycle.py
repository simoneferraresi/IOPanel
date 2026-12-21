"""Real-Qt lifecycle, modal safety, validator, styling, and form tests for ``ui/primitives/*``."""

from __future__ import annotations

import threading
from typing import cast, override

import pytest
import shiboken6
from PySide6.QtCore import QCoreApplication, QEvent, QRunnable, Qt, QThread, QThreadPool, Signal, Slot
from PySide6.QtGui import QCloseEvent, QDoubleValidator, QIcon, QValidator
from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox, QPushButton, QWidget

from logic.task_runner import BaseWorker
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
