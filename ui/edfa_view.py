"""Widget layout builder and panel option models for ``EDFAReadOnlyPanel``."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TypedDict

from PySide6.QtCore import Qt
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QComboBox,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from logic.edfa_monitor import EDFAMonitorWorker
from ui.primitives.forms import make_group_box
from ui.primitives.styling import StatusBannerLabel, configure_action_button
from ui.typography import make_font

_MetricSpec = tuple[str, str, int, int, int]
OPTICAL_METRICS: tuple[_MetricSpec, ...] = (
    ("edfaOutputLabel", "Output optical power", 0, 0, 18),
    ("edfaInputLabel", "Input optical power (indicative)", 0, 1, 18),
    ("edfaInputThresholdLabel", "Reported minimum input", 1, 0, 15),
    ("edfaSetpointLabel", "Output setpoint (not measured)", 1, 1, 15),
)
CONFIG_METRICS: tuple[_MetricSpec, ...] = (
    ("edfaPowerLimitLabel", "Output power limit", 0, 0, 12),
    ("edfaCurrentSetpointLabel", "Diode current setpoint", 0, 1, 12),
    ("edfaCurrentLimitLabel", "Diode current limit", 1, 0, 12),
    ("edfaGainSetpointLabel", "Gain setpoint", 1, 1, 12),
    ("edfaGainLimitLabel", "Gain limit", 2, 0, 12),
    ("edfaConfigUpdatedLabel", "Settings read at (UTC)", 2, 1, 11),
)
HEALTH_METRICS: tuple[_MetricSpec, ...] = (
    ("edfaCurrentLabel", "Pump diode current", 0, 0, 13),
    ("edfaTemperatureLabel", "Case temperature", 0, 1, 13),
    ("edfaControlModeLabel", "Control mode", 1, 0, 13),
    ("edfaReflectionLabel", "Back-reflection (% of max.)", 1, 1, 12),
    ("edfaRawStatusLabel", "Raw status word", 2, 0, 12),
    ("edfaUpdatedLabel", "Sampled at (UTC)", 2, 1, 12),
    ("edfaEmissionStartingLabel", "Emission starting (bit 5)", 3, 0, 12),
    ("edfaThreeSecondStartupLabel", "3-second startup (bit 14)", 3, 1, 12),
)
CONFIG_LABEL_KEYS: tuple[str, ...] = tuple(spec[0] for spec in CONFIG_METRICS)
ALERT_LABEL_KEYS: tuple[str, str] = ("edfaEmissionStartingLabel", "edfaThreeSecondStartupLabel")


@dataclass(frozen=True, slots=True)
class EDFAPanelOptions:
    """Configuration options for constructing ``EDFAReadOnlyPanel``."""

    backend_mode: str = "simulation"
    resource_name: str = ""
    timeout_ms: int = 3000
    write_termination: str = "none"
    read_termination: str = "none"
    worker: EDFAMonitorWorker | None = None


class EDFAPanelKwargs(TypedDict, total=False):
    """Legacy keyword arguments accepted by ``EDFAReadOnlyPanel.__init__``."""

    backend_mode: str
    resource_name: str
    timeout_ms: int
    write_termination: str
    read_termination: str
    worker: EDFAMonitorWorker | None


def resolve_edfa_options(options: EDFAPanelOptions | None, legacy_kwargs: EDFAPanelKwargs) -> EDFAPanelOptions:
    if options is not None and legacy_kwargs:
        raise TypeError("Pass either options or legacy keyword arguments, not both")
    resolved = options if options is not None else EDFAPanelOptions(**legacy_kwargs)
    if resolved.backend_mode not in {"simulation", "physical"}:
        raise ValueError(f"Unsupported EDFA backend: {resolved.backend_mode!r}")
    return resolved


@dataclass(slots=True)
class EDFAPanelWidgets:
    """Widget references assembled for ``EDFAReadOnlyPanel``."""

    controls_panel: QWidget
    dashboard_panel: QWidget
    read_button: QPushButton
    configuration_button: QPushButton
    interval_combo: QComboBox
    start_button: QPushButton
    stop_button: QPushButton
    error_label: StatusBannerLabel
    safety_label: QLabel
    reading_labels: dict[str, QLabel]
    startup_banner_label: StatusBannerLabel


def _build_metric_group(
    parent: QWidget, labels: dict[str, QLabel], title: str, obj: str, metrics: tuple[_MetricSpec, ...], spacing: int
) -> tuple[QGroupBox, QGridLayout]:
    group = make_group_box(title, object_name=obj, parent=parent)
    grid = QGridLayout(group)
    grid.setContentsMargins(10, 14, 10, 8)
    grid.setSpacing(spacing)
    grid.setColumnStretch(0, 1)
    grid.setColumnStretch(1, 1)
    heading_font = make_font("sans", 10)
    for key, caption, row, col, size in metrics:
        cell = QWidget()
        stack = QVBoxLayout(cell)
        stack.setContentsMargins(6, 5, 6, 5)
        stack.setSpacing(3)
        heading, value = QLabel(caption), QLabel("—")
        heading.setFont(heading_font)
        value.setObjectName(key)
        value.setFont(make_font("mono", size, QFont.Weight.DemiBold))
        value.setWordWrap(True)
        value.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        labels[key] = value
        stack.addWidget(heading)
        stack.addWidget(value)
        grid.addWidget(cell, row, col)
    return group, grid


def _build_controls_panel(
    parent: QWidget,
) -> tuple[QWidget, QPushButton, QPushButton, QComboBox, QPushButton, QPushButton, StatusBannerLabel, QLabel]:
    panel = QWidget(parent)
    panel.setObjectName("edfaControlsContent")
    panel.setMinimumWidth(320)
    panel.setMaximumWidth(400)
    layout = QVBoxLayout(panel)
    layout.setContentsMargins(10, 10, 10, 10)
    layout.setSpacing(10)

    operation = make_group_box("Read-only acquisition", object_name="edfaOperationGroup", parent=parent)
    op_layout = QVBoxLayout(operation)
    op_layout.setSpacing(7)
    read_button, configuration_button = QPushButton("Read once"), QPushButton("Read configuration")
    for btn, name in ((read_button, "edfaReadButton"), (configuration_button, "edfaConfigurationButton")):
        btn.setObjectName(name)
        btn.setMinimumHeight(35)
        op_layout.addWidget(btn)
    configuration_button.setToolTip(
        "On-demand configuration and limits: never part of periodic monitoring; "
        "new physical GPIB queries require supervised qualification."
    )
    interval_row = QHBoxLayout()
    interval_row.addWidget(QLabel("Update every:"))
    interval_combo = QComboBox()
    interval_combo.setObjectName("edfaIntervalCombo")
    for seconds in (2, 5, 10):
        interval_combo.addItem(f"{seconds} s", seconds * 1000)
    interval_row.addWidget(interval_combo, stretch=1)
    op_layout.addLayout(interval_row)

    actions = QHBoxLayout()
    actions.setSpacing(6)
    start_button = configure_action_button(
        QPushButton("Start"), role="primary_blue", object_name="edfaStartButton", icon="play.svg"
    )
    stop_button = configure_action_button(
        QPushButton("Stop"), role="danger_red", object_name="edfaStopButton", icon="stop.svg"
    )
    actions.addWidget(start_button, stretch=1)
    actions.addWidget(stop_button, stretch=1)
    op_layout.addLayout(actions)

    error_label = StatusBannerLabel("error_inline", object_name="edfaErrorLabel", parent=parent)
    safety_label = QLabel(
        "Read-only observations cannot certify safe optical conditions. "
        "This tab provides no emission, gain, diode-current, or optical-power controls."
    )
    safety_label.setObjectName("edfaSafetyLabel")
    safety_label.setWordWrap(True)
    for widget in (operation, error_label, safety_label):
        layout.addWidget(widget)
    layout.addStretch(1)
    return (
        panel,
        read_button,
        configuration_button,
        interval_combo,
        start_button,
        stop_button,
        error_label,
        safety_label,
    )


def build_edfa_panel_widgets(parent: QWidget) -> EDFAPanelWidgets:
    """Build the EDFA controls column and read-only telemetry dashboard inside *parent*."""
    root = QHBoxLayout(parent)
    root.setContentsMargins(5, 5, 5, 5)
    root.setSpacing(10)
    controls_panel, read_btn, cfg_btn, interval_combo, start_btn, stop_btn, error_label, safety_label = (
        _build_controls_panel(parent)
    )
    root.addWidget(controls_panel, stretch=0)

    dashboard = QWidget(parent)
    dashboard.setObjectName("edfaTelemetryContent")
    dashboard.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
    dash_layout = QHBoxLayout(dashboard)
    dash_layout.setContentsMargins(0, 0, 0, 0)
    dash_layout.setSpacing(10)
    reading_labels: dict[str, QLabel] = {}

    col = QWidget()
    stack = QVBoxLayout(col)
    stack.setContentsMargins(0, 0, 0, 0)
    stack.setSpacing(10)
    stack.addWidget(
        _build_metric_group(parent, reading_labels, "Optical monitoring", "edfaOpticalGroup", OPTICAL_METRICS, 8)[0]
    )
    stack.addWidget(
        _build_metric_group(
            parent,
            reading_labels,
            "Configuration and limits (manual refresh)",
            "edfaConfigurationGroup",
            CONFIG_METRICS,
            5,
        )[0]
    )
    stack.addStretch(1)
    dash_layout.addWidget(col, stretch=1)

    health, grid = _build_metric_group(parent, reading_labels, "Amplifier status", "edfaHealthGroup", HEALTH_METRICS, 6)
    startup_banner = StatusBannerLabel("warning_box", object_name="edfaStartupBannerLabel", parent=parent)
    startup_banner.setFont(make_font("sans", 10, QFont.Weight.DemiBold))
    grid.addWidget(startup_banner, 4, 0, 1, 2)
    dash_layout.addWidget(health, stretch=1)
    root.addWidget(dashboard, stretch=1)

    return EDFAPanelWidgets(
        controls_panel,
        dashboard,
        read_btn,
        cfg_btn,
        interval_combo,
        start_btn,
        stop_btn,
        error_label,
        safety_label,
        reading_labels,
        startup_banner,
    )
