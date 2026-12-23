"""Widget builder, options, interval D9 validator, and preference helpers for ``PM5020Panel``."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, TypedDict

from PySide6.QtCore import QSignalBlocker, Qt
from PySide6.QtGui import QDoubleValidator, QIcon
from PySide6.QtWidgets import (
    QComboBox,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from hardware.pm5020_types import ChannelConfig, PowerChannel
from logic.device_lease_registry import DeviceLeaseRegistry
from logic.pm5020_monitor import PM5020MonitorWorker
from logic.pm5020_presenter import (
    HISTORY_SECONDS,
    PM5020ControlAvailability,
    format_interval_for_unit,
    parse_interval_ms,
)
from logic.pm5020_trace_export import MAX_PM5020_TRACE_SAMPLES
from ui.app_settings import AppSettings
from ui.assets import ui_icon
from ui.pm5020_channel_widget import PM5020ChannelControls
from ui.primitives.forms import make_group_box
from ui.primitives.modals import confirm_guarded_action
from ui.primitives.numeric_inputs import create_double_validator
from ui.primitives.styling import StatusBannerLabel, configure_action_button


@dataclass(frozen=True, slots=True)
class PM5020PanelOptions:
    worker: PM5020MonitorWorker | None = None
    backend_mode: str = "simulation"
    resource_name: str = ""
    wrapper_path: str = ""
    dll_path: str = ""
    wrapper_sha256: str = ""
    settings: AppSettings | None = None
    lease_registry: DeviceLeaseRegistry | None = None
    max_trace_samples: int = MAX_PM5020_TRACE_SAMPLES


class PM5020PanelKwargs(TypedDict, total=False):
    worker: PM5020MonitorWorker | None
    backend_mode: str
    resource_name: str
    wrapper_path: str
    dll_path: str
    wrapper_sha256: str
    settings: AppSettings | None
    lease_registry: DeviceLeaseRegistry | None
    max_trace_samples: int


def resolve_panel_options(options: PM5020PanelOptions | None, legacy_kwargs: PM5020PanelKwargs) -> PM5020PanelOptions:
    if options is not None and legacy_kwargs:
        raise TypeError("Pass either options or legacy keyword arguments, not both")
    resolved = options if options is not None else PM5020PanelOptions(**legacy_kwargs)
    if resolved.backend_mode not in {"physical", "simulation"}:
        raise ValueError(f"Unsupported PM5020 backend mode: {resolved.backend_mode!r}")
    return resolved


def create_pm5020_worker(opts: PM5020PanelOptions) -> PM5020MonitorWorker:
    worker = (
        opts.worker
        if opts.worker is not None
        else PM5020MonitorWorker(
            wrapper_path=opts.wrapper_path or None,
            dll_path=opts.dll_path or None,
            wrapper_sha256=opts.wrapper_sha256 or None,
        )
    )
    if opts.lease_registry is not None:
        worker.bind_lease_registry(opts.lease_registry)
    if opts.backend_mode == "simulation":
        worker.allow_simulated_sync()
    return worker


@dataclass(slots=True)
class PM5020PanelWidgets:
    controls_panel: QWidget
    mode_label: QLabel
    error_label: StatusBannerLabel
    confirm_recovery_button: QPushButton
    ch1: PM5020ChannelControls
    ch2: PM5020ChannelControls
    interval: QLineEdit
    interval_unit: QComboBox
    history: QComboBox
    start_button: QPushButton
    pause_resume_button: QPushButton
    stop_button: QPushButton
    plot_container: QWidget
    icon_play: QIcon
    icon_pause: QIcon
    icon_stop: QIcon


def bind_interval_validator(interval: QLineEdit, unit: str) -> None:
    """Bind a C-locale scientific-notation validator rejecting group separators for ``unit``."""
    bottom, top, decimals = (0.25, 5.0, 3) if unit == "s" else (250.0, 5000.0, 0)
    interval.setValidator(
        create_double_validator(bottom, top, decimals, interval, notation=QDoubleValidator.Notation.ScientificNotation)
    )


def _build_operation_group(
    parent: QWidget, *, icon_play: QIcon, icon_pause: QIcon, icon_stop: QIcon
) -> tuple[QWidget, QLineEdit, QComboBox, QComboBox, QPushButton, QPushButton, QPushButton]:
    controls = make_group_box("Operation", object_name="pm5020OperationGroup", parent=parent)
    controls_layout = QGridLayout(controls)
    interval = QLineEdit("1")
    interval.setObjectName("pm5020UpdateInterval")
    interval.setMinimumWidth(56)
    bind_interval_validator(interval, "s")
    interval.setToolTip("Requested polling interval; actual acquisition rate depends on USB/instrument latency")

    interval_unit = QComboBox()
    interval_unit.addItems(("ms", "s"))
    interval_unit.setCurrentText("s")
    interval_unit.setFixedWidth(58)

    history = QComboBox()
    for seconds in HISTORY_SECONDS:
        history.addItem(f"{seconds} s" if seconds < 60 else f"{seconds // 60} min", seconds)

    start_button = configure_action_button(
        QPushButton("Start"), role="primary_blue", object_name="pm5020StartButton", icon=icon_play
    )
    pause_resume_button = QPushButton("Pause")
    pause_resume_button.setObjectName("pm5020PauseResumeButton")
    pause_resume_button.setIcon(icon_pause)
    pause_resume_button.setMinimumHeight(35)
    stop_button = configure_action_button(
        QPushButton("Stop"), role="danger_red", object_name="pm5020StopButton", icon=icon_stop
    )
    for button in (start_button, pause_resume_button, stop_button):
        button.setEnabled(False)

    controls_layout.addWidget(QLabel("Update every:"), 0, 0)
    update_row = QHBoxLayout()
    update_row.addWidget(interval, stretch=1)
    update_row.addWidget(interval_unit)
    controls_layout.addLayout(update_row, 0, 1)
    controls_layout.addWidget(QLabel("Plot history:"), 1, 0)
    controls_layout.addWidget(history, 1, 1)
    actions_layout = QHBoxLayout()
    for button in (start_button, pause_resume_button, stop_button):
        actions_layout.addWidget(button, stretch=1)
    controls_layout.addLayout(actions_layout, 2, 0, 1, 2)
    return controls, interval, interval_unit, history, start_button, pause_resume_button, stop_button


def build_pm5020_panel_widgets(parent: QWidget, *, backend_mode: str) -> PM5020PanelWidgets:
    icon_play, icon_pause, icon_stop = ui_icon("play.svg"), ui_icon("pause.svg"), ui_icon("stop.svg")
    root = QHBoxLayout(parent)
    root.setContentsMargins(5, 5, 5, 5)
    root.setSpacing(10)

    controls_panel = QWidget(parent)
    controls_panel.setObjectName("pm5020ControlsContent")
    controls_panel.setMinimumWidth(320)
    controls_panel.setMaximumWidth(400)
    layout = QVBoxLayout(controls_panel)
    layout.setContentsMargins(10, 10, 10, 10)
    layout.setSpacing(10)

    mode_label = QLabel("Simulation — readings are simulated" if backend_mode == "simulation" else "Physical PM5020")
    mode_label.setObjectName("pm5020BackendModeLabel")
    mode_label.hide()
    error_label = StatusBannerLabel("error_inline", object_name="pm5020ErrorLabel", parent=parent)
    confirm_recovery_button = QPushButton("Confirm PM5020 Recovery")
    confirm_recovery_button.setObjectName("pm5020ConfirmRecoveryButton")
    confirm_recovery_button.setToolTip(
        "Confirm that the PM5020 has been verified or reset externally and release quarantine"
    )
    confirm_recovery_button.setEnabled(False)
    confirm_recovery_button.hide()

    ch1 = PM5020ChannelControls(PowerChannel.CH1, default_wavelength_nm=1550.0, default_unit="mW")
    ch2 = PM5020ChannelControls(PowerChannel.CH2, default_wavelength_nm=775.0, default_unit="nW")
    op_group, interval, interval_unit, history, start_btn, pause_btn, stop_btn = _build_operation_group(
        parent, icon_play=icon_play, icon_pause=icon_pause, icon_stop=icon_stop
    )
    for w in (error_label, confirm_recovery_button, ch1, ch2, op_group):
        layout.addWidget(w)
    layout.addStretch(1)
    root.addWidget(controls_panel, stretch=0)

    plot_container = QWidget()
    plot_container.setObjectName("pm5020PlotsContainer")
    plots = QVBoxLayout(plot_container)
    plots.setContentsMargins(0, 0, 0, 0)
    plots.setSpacing(6)
    plots.addWidget(ch1.trace_view, stretch=1)
    plots.addWidget(ch2.trace_view, stretch=1)
    root.addWidget(plot_container, stretch=1)
    return PM5020PanelWidgets(
        controls_panel,
        mode_label,
        error_label,
        confirm_recovery_button,
        ch1,
        ch2,
        interval,
        interval_unit,
        history,
        start_btn,
        pause_btn,
        stop_btn,
        plot_container,
        icon_play,
        icon_pause,
        icon_stop,
    )


def connect_pm5020_command_signals(panel: Any, worker: PM5020MonitorWorker) -> None:
    """Wire all public command signals on ``panel`` to public slots on ``worker``."""
    for sig, slot in (
        (panel.connect_requested, worker.connect_instrument),
        (panel.configure_requested, worker.configure_channels),
        (panel.channels_requested, worker.set_channels),
        (panel.start_requested, worker.start_monitoring),
        (panel.pause_requested, worker.pause_monitoring),
        (panel.resume_requested, worker.resume_monitoring),
        (panel.interval_update_requested, worker.update_monitor_interval),
        (panel.stop_requested, worker.stop_monitoring),
        (panel.disconnect_requested, worker.disconnect_instrument),
        (panel.recovery_confirm_requested, worker.confirm_operator_recovery),
        (panel.shutdown_requested, worker.shutdown),
    ):
        sig.connect(slot)
    queued = Qt.ConnectionType.QueuedConnection
    for sig, slot in (
        (panel.sync_quiesce_requested, worker.quiesce_for_synchronized),
        (panel.sync_arm_requested, worker.arm_synchronized),
        (panel.sync_triggers_delivered, worker.deliver_synchronized_triggers),
        (panel.sync_retrieve_requested, worker.retrieve_synchronized),
        (panel.sync_cleanup_requested, worker.cleanup_synchronized),
        (panel.sync_recovery_requested, worker.recover_synchronized),
    ):
        sig.connect(slot, queued)


def connect_pm5020_channel_signals(
    channels: tuple[PM5020ChannelControls, PM5020ChannelControls],
    *,
    on_input_changed: Callable[..., Any],
    on_edited: Callable[..., Any],
    on_redraw: Callable[..., Any],
) -> None:
    for ch in channels:
        ch.wavelength.textChanged.connect(on_input_changed)
        ch.wavelength.editingFinished.connect(on_edited)
        ch.auto_range.toggled.connect(on_edited)
        ch.manual_range.textChanged.connect(on_input_changed)
        ch.manual_range.editingFinished.connect(on_edited)
        ch.input_filter.toggled.connect(on_edited)
        ch.enabled.toggled.connect(on_edited)
        ch.range_unit.currentTextChanged.connect(on_edited)
        ch.unit.currentTextChanged.connect(lambda _text: on_redraw())


def synchronized_channel_configs(
    ch1: PM5020ChannelControls, ch2: PM5020ChannelControls
) -> tuple[tuple[PowerChannel, ChannelConfig], ...]:
    configs: list[tuple[PowerChannel, ChannelConfig]] = []
    for ch in (ch1, ch2):
        try:
            configs.append((ch.channel, ch.channel_config()))
        except ValueError:
            continue
    return tuple(configs)


def convert_interval_widget_unit(interval: QLineEdit, previous_unit: str, new_unit: str) -> float | None:
    try:
        milliseconds: float | None = float(
            parse_interval_ms(interval.text(), previous_unit, acceptable_input=interval.hasAcceptableInput())
        )
    except ValueError:
        milliseconds = None
    with QSignalBlocker(interval):
        bind_interval_validator(interval, new_unit)
        if milliseconds is not None:
            interval.setText(format_interval_for_unit(milliseconds, new_unit))
    return milliseconds


def restore_pm5020_preferences(settings: AppSettings, widgets: PM5020PanelWidgets) -> tuple[str, int]:
    values = [settings.pm5020_channel_preferences(1), settings.pm5020_channel_preferences(2)]
    if not any(item["enabled"] for item in values):
        values[0]["enabled"] = True
    for controls, prefs in zip((widgets.ch1, widgets.ch2), values, strict=True):
        controls.apply_preferences(prefs)
    shared = settings.pm5020_preferences()
    interval_unit, monitor_interval_ms = str(shared["interval_unit"]), int(shared["monitor_interval_ms"])
    with QSignalBlocker(widgets.interval_unit):
        widgets.interval_unit.setCurrentText(interval_unit)
    bind_interval_validator(widgets.interval, interval_unit)
    widgets.interval.setText(format_interval_for_unit(monitor_interval_ms, interval_unit))
    widgets.history.setCurrentIndex(widgets.history.findData(shared["history_seconds"]))
    return interval_unit, monitor_interval_ms


def save_pm5020_preferences(settings: AppSettings, widgets: PM5020PanelWidgets) -> None:
    for controls in (widgets.ch1, widgets.ch2):
        settings.set_pm5020_channel_preferences(controls.channel.value, controls.preferences_snapshot())
    try:
        interval_ms: int | None = parse_interval_ms(
            widgets.interval.text(),
            widgets.interval_unit.currentText(),
            acceptable_input=widgets.interval.hasAcceptableInput(),
        )
    except ValueError:
        interval_ms = None
    settings.set_pm5020_preferences(
        monitor_interval_ms=interval_ms,
        interval_unit=widgets.interval_unit.currentText(),
        history_seconds=int(widgets.history.currentData()),
    )


def apply_control_availability(
    widgets: PM5020PanelWidgets,
    avail: PM5020ControlAvailability,
    *,
    pause_shows_resume: bool | None,
    tooltip_update: str | None,
) -> bool:
    widgets.confirm_recovery_button.setVisible(avail.confirm_recovery_visible)
    widgets.confirm_recovery_button.setEnabled(avail.confirm_recovery_enabled)
    if avail.quarantine_error_message is not None:
        widgets.error_label.show_message(avail.quarantine_error_message)
    elif avail.show_existing_error:
        widgets.error_label.show()
    widgets.start_button.setEnabled(avail.can_start)
    if pause_shows_resume != avail.pause_button_shows_resume:
        widgets.pause_resume_button.setText("Resume" if avail.pause_button_shows_resume else "Pause")
        widgets.pause_resume_button.setIcon(
            widgets.icon_play if avail.pause_button_shows_resume else widgets.icon_pause
        )
    widgets.pause_resume_button.setEnabled(avail.pause_resume_enabled)
    widgets.stop_button.setEnabled(avail.stop_enabled)
    if tooltip_update is not None:
        widgets.ch1.save_traces_button.setToolTip(tooltip_update)
        widgets.ch2.save_traces_button.setToolTip(tooltip_update)
    widgets.ch1.set_controls_enabled(
        editable=avail.channel_controls_enabled,
        manual_enabled=avail.ch1_manual_range_enabled,
        can_save_traces=avail.can_save_traces,
    )
    widgets.ch2.set_controls_enabled(
        editable=avail.channel_controls_enabled,
        manual_enabled=avail.ch2_manual_range_enabled,
        can_save_traces=avail.can_save_traces,
    )
    return avail.pause_button_shows_resume


def prompt_pm5020_recovery(parent: QWidget, reason: str, *, still_valid: Callable[[], bool]) -> bool:
    return confirm_guarded_action(
        parent,
        "Confirm PM5020 Recovery",
        f"PM5020 is quarantined because its hardware state is uncertain:\n\n{reason}\n\n"
        "Have you physically checked, reconnected, or reset the PM5020 and verified it is ready "
        "to release quarantine? Reconnecting remains a separate explicit action.",
        still_valid=still_valid,
        context="PM5020Panel.prompt_operator_recovery",
    )
