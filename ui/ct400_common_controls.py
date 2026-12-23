"""Shared CT400 laser power/port composition widget and concrete panel base (Layer 3C)."""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Literal

import shiboken6
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from hardware.ct400_types import LaserInput
from hardware.interfaces import AbstractCT400, is_simulated_ct400
from logic.config_model import AppConfig
from logic.ct400_panel_presenter import (
    CT400ActionPolicyState,
    CT400ControlAvailability,
    compute_ct400_control_availability,
)
from logic.laser_power import format_power_for_unit, laser_power_to_mw, normalize_power_unit
from ui.primitives.lifecycle import is_widget_shutting_down
from ui.primitives.modals import ModalSeverity, show_modal_unless_shutting_down
from ui.primitives.numeric_inputs import LaserPowerInput
from ui.primitives.styling import ActionRole, configure_action_button
from ui.typography import style_group_box_title
from ui.unsaved_prompts import confirm_discard_unsaved_acquisition

logger = logging.getLogger("LabApp.control_panel")

MAIN_ACTION_BUTTON_MIN_HEIGHT = 35
MAIN_ACTION_BUTTON_MIN_WIDTH = 130


def is_panel_shutting_down(panel: QWidget, *local_flags: bool) -> bool:
    """Return True when local flags, widget validity, app teardown, or host window indicate shutdown.

    Avoids self-recursion when called from a panel's own ``is_shutting_down()`` predicate by
    delegating only the distinct top-level host window (if any) to ``is_widget_shutting_down``.
    """
    if any(local_flags) or not shiboken6.isValid(panel):
        return True
    top_window = panel.window()
    host = top_window if (top_window is not None and top_window is not panel) else None
    return is_widget_shutting_down(host)


def build_ct400_toggle_button(
    text: str,
    *,
    role: ActionRole,
    object_name: str,
    dynamic_prop: str,
    parent: QWidget,
) -> QPushButton:
    """Create a styled CT400 primary start/stop toggle button with standard dimensions."""
    button = QPushButton(text, parent)
    configure_action_button(
        button,
        role=role,
        object_name=object_name,
        dynamic_prop=dynamic_prop,
        icon="icons:play.svg",
        min_height=MAIN_ACTION_BUTTON_MIN_HEIGHT,
    )
    button.setMinimumWidth(MAIN_ACTION_BUTTON_MIN_WIDTH)
    return button


def build_labeled_line_edit_group(
    title: str,
    rows: tuple[tuple[str, QLineEdit], ...],
    parent: QWidget,
) -> QGroupBox:
    """Arrange labeled ``QLineEdit`` rows in a titled ``QGroupBox`` grid."""
    group = QGroupBox(title, parent)
    style_group_box_title(group)
    grid = QGridLayout(group)
    grid.setSpacing(8)
    for row_index, (label, edit) in enumerate(rows):
        edit.setParent(group)
        grid.addWidget(QLabel(label, group), row_index, 0)
        grid.addWidget(edit, row_index, 1)
    grid.setColumnStretch(1, 1)
    return group


def build_detector_checkbox_group(
    title: str,
    parent: QWidget,
    *,
    object_name: str = "",
    checkbox_prefix: str = "",
    default_checked: tuple[bool, bool, bool, bool] = (True, True, True, True),
    lock_first_tooltip: str = "",
) -> tuple[QGroupBox, list[QCheckBox]]:
    """Build a 4-detector horizontal ``QGroupBox`` returning ``(group_box, checkboxes)``."""
    group = QGroupBox(title, parent)
    if object_name:
        group.setObjectName(object_name)
    style_group_box_title(group)
    layout = QHBoxLayout(group)
    checkboxes: list[QCheckBox] = []
    for index in range(4):
        cb = QCheckBox(f"Det {index + 1}", group)
        if checkbox_prefix:
            cb.setObjectName(f"{checkbox_prefix}{index + 1}CheckBox")
        cb.setChecked(default_checked[index])
        if index == 0 and lock_first_tooltip:
            cb.setToolTip(lock_first_tooltip)
            cb.setEnabled(False)
        checkboxes.append(cb)
        layout.addWidget(cb)
    return group, checkboxes


def confirm_unsaved_overwrite_guarded(
    panel: QWidget,
    *,
    title: str,
    message: str,
    context: str,
    still_valid: Callable[[], bool],
    abort_log: str,
) -> bool:
    """Ask to discard an unsaved acquisition and enforce post-modal widget validity and TOCTOU re-checks."""
    if not confirm_discard_unsaved_acquisition(
        panel,
        title=title,
        message=message,
        context=context,
        message_box_cls=QMessageBox,
    ):
        return False
    if not shiboken6.isValid(panel):
        return False
    if not still_valid():
        logger.info(abort_log)
        return False
    return True


class CT400CommonLaserGroup(QWidget):
    """Composable widget encapsulating CT400 laser power (mW/dBm) and laser input port controls."""

    def __init__(self, initial_unit: str = "mW", *, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        normalized_unit = normalize_power_unit(initial_unit)

        outer_layout = QVBoxLayout(self)
        outer_layout.setContentsMargins(0, 0, 0, 0)

        self.group_box = QGroupBox("Common Laser Settings", self)
        style_group_box_title(self.group_box)
        grid = QGridLayout(self.group_box)
        grid.setSpacing(8)

        grid.addWidget(QLabel("Laser Power:", self.group_box), 0, 0)
        self.power_input = LaserPowerInput(normalized_unit, parent=self.group_box)
        grid.addWidget(self.power_input, 0, 1)

        grid.addWidget(QLabel("Laser Input Port:", self.group_box), 1, 0)
        self.input_port = QComboBox(self.group_box)
        for member in LaserInput:
            self.input_port.addItem(member.name.split("_")[-1], userData=member)
        grid.addWidget(self.input_port, 1, 1)

        grid.setColumnStretch(1, 1)
        outer_layout.addWidget(self.group_box)

    @property
    def laser_power(self) -> QLineEdit:
        return self.power_input.line_edit

    @property
    def power_unit(self) -> QComboBox:
        return self.power_input.unit_combo

    def set_unit_without_conversion(self, unit: str) -> None:
        self.power_input.set_unit_without_conversion(unit)

    def set_laser_power_input(self, value_text: str, unit: str) -> None:
        self.power_input.set_value_without_conversion(value_text, unit)

    def laser_power_mw(self) -> float:
        return self.power_input.power_mw()

    def set_power_from_defaults(self, power_value: float, power_unit: str) -> None:
        power_mw = laser_power_to_mw(power_value, power_unit)
        self.set_laser_power_input(format_power_for_unit(power_mw, power_unit), power_unit)

    def select_input_port_value(self, port_value: int) -> bool:
        for index in range(self.input_port.count()):
            port_data = self.input_port.itemData(index)
            if isinstance(port_data, LaserInput) and port_data.value == port_value:
                self.input_port.setCurrentIndex(index)
                return True
        return False

    def configurable_widgets(self) -> list[QWidget]:
        return [self.laser_power, self.power_unit, self.input_port]


class CT400InstrumentPanelBase(QWidget):
    """Concrete base widget sharing CT400 connection, lease, laser controls, and shutdown gating."""

    def __init__(
        self,
        ct400_device: AbstractCT400 | None,
        config: AppConfig,
        *,
        initial_power_unit: str = "mW",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.ct400: AbstractCT400 | None = ct400_device
        self.config = config
        self.is_simulated = is_simulated_ct400(ct400_device)
        self.is_instrument_connected = self.is_simulated
        self.connected_laser_input: LaserInput | None = None
        self.connected_speed_nm_s: int | None = None
        self.ct400_operation_state = "IDLE"
        self._calibration_blocked = False
        self._shutdown_requested = False
        self._lease_start_authorizer: Callable[[], bool] | None = None

        self.main_layout = QVBoxLayout(self)
        self.main_layout.setContentsMargins(10, 10, 10, 10)
        self.main_layout.setSpacing(10)

        self.common_laser_group = CT400CommonLaserGroup(initial_power_unit, parent=self)
        self.laser_power = self.common_laser_group.laser_power
        self.power_unit = self.common_laser_group.power_unit
        self.input_port = self.common_laser_group.input_port
        self.main_layout.addWidget(self.common_laser_group)

    def is_busy(self) -> bool:
        return False

    def _force_stop(self) -> None:
        return None

    def _owns_operation_state(self, state: str) -> bool:
        return False

    def _get_configurable_widgets(self) -> list[QWidget]:
        return self.common_laser_group.configurable_widgets()

    def is_shutting_down(self) -> bool:
        """Return True when this panel or its host window is shutting down."""
        return is_panel_shutting_down(self, self._shutdown_requested)

    _is_shutting_down = is_shutting_down

    def _show_modal(self, severity: ModalSeverity, title: str, message: str, *, context: str = "") -> bool:
        return show_modal_unless_shutting_down(self, severity, title, message, context=context)

    def _selected_input_is_authorized(self) -> bool:
        if self.is_simulated:
            return True
        selected = self.input_port.currentData()
        return isinstance(selected, LaserInput) and selected is self.connected_laser_input

    def _refresh_action_state(self, *_args: object) -> None:
        self.on_instrument_connected(self.is_simulated or self.connected_laser_input is not None)

    def _require_connected_ct400(
        self,
        *,
        inconsistent_log: str,
        show_warning: bool = True,
        context: str = "",
    ) -> AbstractCT400 | None:
        ct400 = self.ct400
        if self.is_instrument_connected and ct400 is None:
            logger.error(inconsistent_log)
        if not self.is_instrument_connected or ct400 is None or not self._selected_input_is_authorized():
            if show_warning:
                self._show_modal("warning", "Not Connected", "CT400 device is not connected.", context=context)
            return None
        return ct400

    def set_instrument(self, ct400_device: AbstractCT400 | None, *, simulated: bool | None = None) -> None:
        """Assign the live CT400 device and update UI state."""
        logger.info("'%s' received instrument object: %s", self.objectName(), ct400_device is not None)
        will_be_simulated = is_simulated_ct400(ct400_device) if simulated is None else simulated
        if self.is_busy() and (ct400_device is not self.ct400 or not will_be_simulated):
            logger.warning("Instrument changed during operation on '%s'. Forcing stop.", self.objectName())
            self._force_stop()
        self.ct400 = ct400_device
        self.is_simulated = will_be_simulated
        self.connected_laser_input = None
        self.connected_speed_nm_s = None
        self.on_instrument_connected(self.is_simulated)

    def set_connected_laser_input(
        self, laser_input: LaserInput | None, *, configured_speed_nm_s: int | None = None
    ) -> None:
        """Project confirmed Connect-time input and speed into this panel."""
        will_be_connected = self.is_simulated or laser_input is not None
        if self.is_busy() and (
            not will_be_connected
            or (self.connected_laser_input is not None and laser_input is not self.connected_laser_input)
        ):
            logger.warning(
                "Laser input authorization changed or revoked during operation on '%s'. "
                "Forcing stop before updating input.",
                self.objectName(),
            )
            self._force_stop()
        self.connected_laser_input = laser_input
        self.connected_speed_nm_s = configured_speed_nm_s if laser_input is not None else None
        self.on_instrument_connected(will_be_connected)

    def prepare_shutdown(self) -> None:
        """Latch shutdown state to suppress modals and prevent new operations."""
        if self._shutdown_requested:
            return
        self._shutdown_requested = True
        self.on_instrument_connected(self.is_instrument_connected)

    def set_lease_start_authorizer(self, authorizer: Callable[[], bool] | None) -> None:
        self._lease_start_authorizer = authorizer

    def _lease_start_allowed(self) -> bool:
        callback = self._lease_start_authorizer
        return callback is None or callback()

    @property
    def calibration_blocked(self) -> bool:
        return self._calibration_blocked

    def set_calibration_blocked(self, blocked: bool) -> None:
        self._calibration_blocked = blocked
        self.on_instrument_connected(self.is_instrument_connected)

    def reset_common_state_for_reuse(self, config: AppConfig) -> None:
        """Reset shared CT400 connection, shutdown, and calibration latches for test reuse."""
        self.config = config
        self._shutdown_requested = False
        self._calibration_blocked = False
        self.connected_laser_input = None
        self.connected_speed_nm_s = None
        self.set_instrument(None)
        self.set_ct400_operation_state("IDLE")

    def set_ct400_operation_state(self, state: str) -> None:
        self.ct400_operation_state = state
        self.on_instrument_connected(self.is_instrument_connected)

    def set_laser_power_input(self, value_text: str, unit: str) -> None:
        self.common_laser_group.set_laser_power_input(value_text, unit)

    def get_laser_power_mw(self) -> float:
        return self.common_laser_group.laser_power_mw()

    def on_instrument_connected(self, is_connected: bool) -> None:
        logger.info("'%s' notified: Instrument connected = %s", self.objectName(), is_connected)
        if not is_connected and self.is_busy():
            logger.warning("Instrument disconnected during operation on '%s'. Forcing stop.", self.objectName())
            self._force_stop()
        self.is_instrument_connected = is_connected

    def _apply_control_availability(
        self,
        *,
        is_connected: bool,
        action_kind: Literal["scan", "monitor"],
        action_button: QPushButton,
        stop_pending: bool = False,
        safety_quarantined: bool = False,
    ) -> CT400ControlAvailability:
        availability = compute_ct400_control_availability(
            CT400ActionPolicyState(
                action_kind=action_kind,
                is_connected=is_connected,
                shutting_down=self.is_shutting_down(),
                operation_state=self.ct400_operation_state,
                owns_operation=self._owns_operation_state(self.ct400_operation_state),
                selected_input_authorized=self._selected_input_is_authorized(),
                connected_laser_input=self.connected_laser_input,
                calibration_blocked=self._calibration_blocked,
                stop_pending=stop_pending,
                safety_quarantined=safety_quarantined,
            ),
            is_busy=self.is_busy(),
        )
        for widget in self._get_configurable_widgets():
            widget.setEnabled(availability.config_inputs_enabled)
        action_button.setEnabled(availability.action_button_enabled)
        if not availability.action_button_enabled:
            if availability.disabled_reason:
                action_button.setToolTip(availability.disabled_reason)
        elif not stop_pending:
            action_button.setToolTip("")
        return availability
