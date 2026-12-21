"""Reusable camera parameter slider control, controls drawer, debouncer, and view-mode state (Layer 3C)."""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any, Literal

from PySide6.QtCore import QObject, QPoint, QSignalBlocker, Qt, QTimer, Signal, Slot
from PySide6.QtGui import QDoubleValidator
from PySide6.QtWidgets import (
    QButtonGroup,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QSizePolicy,
    QSlider,
    QToolButton,
    QToolTip,
    QVBoxLayout,
    QWidget,
)

from hardware.camera_capabilities import ROI
from logic.camera_presenter import (
    VIEW_MODES,
    CameraControlSnapshot,
    ParameterControlSpec,
    SliderScaleModel,
    apply_camera_parameter,
    capture_view_mode_baseline,
    is_finite_number,
    match_view_mode_height,
    resolve_camera_roi_and_features,
)
from ui.camera_workers import ViewModeWorker
from ui.constants import OP_AUTO_EXPOSURE, OP_AUTO_GAIN
from ui.primitives.numeric_inputs import create_double_validator

logger = logging.getLogger("LabApp.camera_widgets")

_VIEW_MODE_BASE_QSS = (
    "QToolButton { border: 1px solid palette(mid); border-right: 0; padding: 2px; }"
    "QToolButton:hover { background: palette(midlight); }"
    "QToolButton:checked { background: palette(highlight); color: palette(highlighted-text); "
    "border-color: palette(highlight); }"
    "QToolButton:disabled { color: palette(mid); }"
)


class ParameterControl(QWidget):
    """Compound widget synchronizing a label, high-resolution slider, and C-locale line edit."""

    valueChanged = Signal(float)

    def __init__(self, spec: ParameterControlSpec, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.param_name = spec.name
        self._scale_model = SliderScaleModel(spec.min_val, spec.max_val, scale=spec.scale, decimals=spec.decimals)
        self._init_ui()
        self.slider.valueChanged.connect(self._handle_slider_change)
        self.edit.editingFinished.connect(self._handle_edit_change)
        self._feedback_timer = QTimer(self)
        self._feedback_timer.setSingleShot(True)
        self._feedback_timer.timeout.connect(self._restore_feedback_style)
        self._feedback_original_style = ""
        safe_initial = float(spec.initial_val) if is_finite_number(spec.initial_val) else self.min_val
        self.setValue(safe_initial, emit_signal=False)

    @property
    def min_val(self) -> float:
        return self._scale_model.min_val

    @property
    def max_val(self) -> float:
        return self._scale_model.max_val

    @property
    def scale(self) -> Literal["linear", "log"]:
        return self._scale_model.scale

    @property
    def decimals(self) -> int:
        return self._scale_model.decimals

    def _init_ui(self) -> None:
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        self.label = QLabel(f"{self.param_name}:")
        self.label.setFixedWidth(130)
        self.label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.slider = QSlider(Qt.Orientation.Horizontal)
        self.slider.setRange(0, self._scale_model.slider_steps)
        self.edit = QLineEdit()
        self.edit.setValidator(create_double_validator(self.min_val, self.max_val, self.decimals, self.edit))
        self.edit.setFixedWidth(70)
        layout.addWidget(self.label)
        layout.addWidget(self.slider)
        layout.addWidget(self.edit)
        layout.setStretch(1, 1)

    def _value_to_slider(self, value: float) -> int:
        return self._scale_model.value_to_slider(value)

    def _slider_to_value(self, slider_pos: int) -> float:
        return self._scale_model.slider_to_value(slider_pos)

    def _handle_slider_change(self, slider_pos: int) -> None:
        value = self._scale_model.slider_to_value(slider_pos)
        with QSignalBlocker(self.edit):
            self.edit.setText(self._scale_model.format_value(value))
        self.valueChanged.emit(value)

    def _handle_edit_change(self) -> None:
        try:
            value = self._scale_model.parse_edit_text(self.edit.text())
        except ValueError:
            self.edit.setText(self._scale_model.format_value(self._scale_model.slider_to_value(self.slider.value())))
            return
        self.edit.setText(self._scale_model.format_value(value))
        with QSignalBlocker(self.slider):
            self.slider.setValue(self._scale_model.value_to_slider(value))
        self.valueChanged.emit(value)

    def set_param_name(self, name: str) -> None:
        self.param_name = name
        self.label.setText(f"{name}:")

    def setRange(self, min_val: float, max_val: float) -> None:
        if not self._scale_model.set_range(min_val, max_val):
            logger.warning("Ignoring invalid range [%r, %r] for %s", min_val, max_val, self.param_name)
            return
        validator = self.edit.validator()
        if isinstance(validator, QDoubleValidator):
            validator.setRange(self.min_val, self.max_val, self.decimals)

    def setValue(self, value: float, emit_signal: bool = False) -> None:
        if not is_finite_number(value):
            logger.warning("Ignoring non-finite value %r for %s", value, self.param_name)
            return
        numeric = self._scale_model.clamp(float(value))
        with QSignalBlocker(self.slider), QSignalBlocker(self.edit):
            self.slider.setValue(self._scale_model.value_to_slider(numeric))
            self.edit.setText(self._scale_model.format_value(numeric))
        if emit_signal:
            self.valueChanged.emit(numeric)

    def value(self) -> float:
        return self._scale_model.slider_to_value(self.slider.value())

    def visual_feedback(self, success: bool = True, duration_ms: int = 400) -> None:
        if not self._feedback_timer.isActive():
            self._feedback_original_style = self.edit.styleSheet()
        self.edit.setStyleSheet(f"background-color: {'#e0ffe0' if success else '#ffe0e0'};")
        self._feedback_timer.start(duration_ms)

    def _restore_feedback_style(self) -> None:
        self.edit.setStyleSheet(self._feedback_original_style)


def _view_mode_button_style(index: int, total: int) -> str:
    if index == 0:
        return _VIEW_MODE_BASE_QSS + "QToolButton { border-top-left-radius: 4px; border-bottom-left-radius: 4px; }"
    if index == total - 1:
        return (
            _VIEW_MODE_BASE_QSS.replace("border-right: 0;", "border-right: 1px solid palette(mid);")
            + "QToolButton { border-top-right-radius: 4px; border-bottom-right-radius: 4px; }"
        )
    return _VIEW_MODE_BASE_QSS


class CameraControlsDrawer(QWidget):
    """Compact camera view-mode toolbar and collapsible exposure/gain/gamma settings drawer."""

    WIDGET_ATTRS: tuple[str, ...] = (
        "settings_drawer",
        "view_mode_label",
        "view_mode_selector",
        "view_mode_button_group",
        "view_mode_buttons",
        "view_mode_custom_label",
        "view_mode_apply",
        "exposure_control",
        "gain_control",
        "gamma_control",
        "exposure_btn",
        "gain_btn",
        "exposure_status",
        "gain_status",
    )

    view_mode_apply_requested = Signal()
    view_mode_selection_changed = Signal()
    parameter_changed = Signal(str, float)
    parameter_drag_released = Signal()
    auto_op_requested = Signal(str)

    def __init__(self, initial_snapshot: CameraControlSnapshot, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        controls_layout = QVBoxLayout(self)
        controls_layout.setContentsMargins(0, 0, 0, 0)
        controls_layout.setSpacing(4)
        controls_layout.addLayout(self._build_view_mode_toolbar())
        self.settings_drawer = self._build_settings_drawer(initial_snapshot)
        controls_layout.addWidget(self.settings_drawer)
        self.settings_drawer.setVisible(False)
        self.view_mode_state = CameraViewModeState(self)
        self.param_debouncer = CameraParameterDebouncer(self, self)

    def connect_handlers(
        self,
        *,
        on_selection: Callable[[], object],
        on_apply: Callable[[], object],
        on_param: Callable[[str, float], object],
        on_flush: Callable[[], object],
        on_auto: Callable[[str], object],
    ) -> None:
        """Wire all drawer & parameter-debouncer signals onto the owning panel."""
        self.view_mode_selection_changed.connect(on_selection)
        self.view_mode_apply_requested.connect(on_apply)
        self.parameter_changed.connect(on_param)
        self.parameter_drag_released.connect(on_flush)
        self.param_debouncer.timer.timeout.connect(on_flush)
        self.auto_op_requested.connect(on_auto)

    def _build_view_mode_toolbar(self) -> QHBoxLayout:
        toolbar = QHBoxLayout()
        toolbar.setContentsMargins(0, 0, 0, 0)
        toolbar.setSpacing(6)
        toolbar.addStretch(1)

        self.view_mode_label = QLabel("Camera mode:")
        self.view_mode_label.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        toolbar.addWidget(self.view_mode_label)
        toolbar.addSpacing(8)

        self.view_mode_selector = QWidget(self)
        self.view_mode_selector.setObjectName("cameraViewModeSelector")
        selector_layout = QHBoxLayout(self.view_mode_selector)
        selector_layout.setContentsMargins(0, 0, 0, 0)
        selector_layout.setSpacing(0)
        self.view_mode_button_group = QButtonGroup(self.view_mode_selector)
        self.view_mode_button_group.setExclusive(True)
        self.view_mode_button_group.idToggled.connect(lambda _id, _checked: self.view_mode_selection_changed.emit())

        self.view_mode_buttons: dict[int, QToolButton] = {}
        total_modes = len(VIEW_MODES)
        for index, (height, label, _aspect) in enumerate(VIEW_MODES):
            button = QToolButton(self.view_mode_selector)
            button.setObjectName(f"cameraViewMode{height}")
            button.setText("Full" if index == 0 else str(height))
            button.setCheckable(True)
            button.setFixedSize(43, 28)
            button.setAccessibleName(
                f"Full camera mode — 1292 by {height}" if index == 0 else f"{height} crop — 1292 by {height}"
            )
            button.setToolTip(f"{label}: 1292 by {height}")
            button.setStyleSheet(_view_mode_button_style(index, total_modes))
            self.view_mode_button_group.addButton(button, height)
            self.view_mode_buttons[height] = button
            selector_layout.addWidget(button)
        toolbar.addWidget(self.view_mode_selector)

        self.view_mode_custom_label = QLabel("Custom", self)
        self.view_mode_custom_label.setObjectName("cameraViewModeCustom")
        self.view_mode_custom_label.setToolTip("Current camera ROI does not match a preset")
        self.view_mode_custom_label.setVisible(False)
        toolbar.addWidget(self.view_mode_custom_label)
        toolbar.addSpacing(6)

        self.view_mode_apply = QPushButton("Apply")
        self.view_mode_apply.setObjectName("cameraViewModeApply")
        self.view_mode_apply.setFixedWidth(68)
        self.view_mode_apply.clicked.connect(self.view_mode_apply_requested.emit)
        toolbar.addWidget(self.view_mode_apply)
        toolbar.addStretch(1)
        return toolbar

    def _make_auto_row(
        self,
        control: ParameterControl,
        tooltip: str,
        op_type: str,
    ) -> tuple[QHBoxLayout, QPushButton, QLabel]:
        btn = QPushButton("Auto")
        btn.setToolTip(tooltip)
        btn.setMinimumWidth(56)
        btn.clicked.connect(lambda: self.auto_op_requested.emit(op_type))
        status = QLabel("")
        status.setFixedWidth(20)
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(6)
        row.addWidget(control, stretch=1)
        row.addWidget(btn)
        row.addWidget(status)
        return row, btn, status

    def _make_parameter_control(self, param_key: str, spec: ParameterControlSpec) -> ParameterControl:
        control = ParameterControl(spec)
        control.valueChanged.connect(lambda val: self.parameter_changed.emit(param_key, val))
        control.slider.sliderReleased.connect(self.parameter_drag_released.emit)
        return control

    def _build_settings_drawer(self, snapshot: CameraControlSnapshot) -> QWidget:
        drawer = QWidget(self)
        drawer.setObjectName("cameraSettingsDrawer")
        grid = QGridLayout(drawer)
        grid.setContentsMargins(0, 2, 0, 0)
        grid.setVerticalSpacing(5)
        grid.setHorizontalSpacing(8)

        exp_spec = ParameterControlSpec(
            "Exposure (µs)", snapshot.exposure_range[0], snapshot.exposure_range[1], snapshot.exposure_us, "log", 0
        )
        self.exposure_control = self._make_parameter_control("exposure", exp_spec)
        exposure_row, self.exposure_btn, self.exposure_status = self._make_auto_row(
            self.exposure_control, "Run single-shot auto exposure", OP_AUTO_EXPOSURE
        )
        grid.addLayout(exposure_row, 0, 0, 1, 3)

        gain_spec = ParameterControlSpec(
            snapshot.gain_label,
            snapshot.gain_display_range[0],
            snapshot.gain_display_range[1],
            snapshot.gain_value,
            "linear",
            2,
        )
        self.gain_control = self._make_parameter_control("gain", gain_spec)
        self.gain_control.setEnabled(snapshot.gain_enabled)
        gain_row, self.gain_btn, self.gain_status = self._make_auto_row(
            self.gain_control, "Run single-shot auto gain (if supported)", OP_AUTO_GAIN
        )
        grid.addLayout(gain_row, 1, 0, 1, 3)

        gamma_spec = ParameterControlSpec(
            "Gamma", snapshot.gamma_display_range[0], snapshot.gamma_display_range[1], snapshot.gamma_value, "linear", 2
        )
        self.gamma_control = self._make_parameter_control("gamma", gamma_spec)
        gamma_spacer = QWidget()
        gamma_spacer.setFixedWidth(self.exposure_btn.sizeHint().width() + self.exposure_status.width() + 6)
        gamma_row = QHBoxLayout()
        gamma_row.setContentsMargins(0, 0, 0, 0)
        gamma_row.setSpacing(6)
        gamma_row.addWidget(self.gamma_control, stretch=1)
        gamma_row.addWidget(gamma_spacer)
        grid.addLayout(gamma_row, 2, 0, 1, 3)
        grid.setColumnStretch(0, 1)
        return drawer

    def apply_snapshot(self, snapshot: CameraControlSnapshot) -> None:
        self.exposure_control.setRange(snapshot.exposure_range[0], snapshot.exposure_range[1])
        self.exposure_control.setValue(snapshot.exposure_us)
        if snapshot.gamma_range is not None:
            self.gamma_control.setRange(snapshot.gamma_range[0], snapshot.gamma_range[1])
        self.gamma_control.setValue(snapshot.gamma_value)
        if snapshot.gain_unit:
            self.gain_control.set_param_name(snapshot.gain_label)
        self.gain_control.setEnabled(snapshot.gain_enabled)
        if snapshot.gain_range is not None:
            self.gain_control.setRange(snapshot.gain_range[0], snapshot.gain_range[1])
            self.gain_control.setValue(snapshot.gain_value)

    def control_for_name(self, name: str) -> ParameterControl | None:
        return {"exposure": self.exposure_control, "gain": self.gain_control, "gamma": self.gamma_control}.get(name)

    def set_view_mode_selection(self, height: int | None, *, has_roi: bool) -> None:
        with QSignalBlocker(self.view_mode_button_group):
            if height is None:
                self.view_mode_button_group.setExclusive(False)
                for button in self.view_mode_buttons.values():
                    button.setChecked(False)
                self.view_mode_button_group.setExclusive(True)
            else:
                button = self.view_mode_buttons.get(height)
                if button is not None:
                    button.setChecked(True)
        self.view_mode_custom_label.setVisible(height is None and has_roi)

    def selected_view_mode_height(self) -> int | None:
        selected = self.view_mode_button_group.checkedId()
        return selected if selected in self.view_mode_buttons else None

    def update_view_mode_availability(self, *, physical: bool, busy: bool, current_height: int | None) -> None:
        if not physical:
            self.view_mode_apply.setToolTip("View mode ROI controls are available for physical cameras only.")
        selected = self.selected_view_mode_height()
        same = selected is not None and selected == current_height
        selector_enabled = physical and not busy
        apply_enabled = physical and not busy and selected is not None and not same
        if self.view_mode_selector.isEnabled() != selector_enabled:
            self.view_mode_selector.setEnabled(selector_enabled)
        if self.view_mode_apply.isEnabled() != apply_enabled:
            self.view_mode_apply.setEnabled(apply_enabled)

    def show_view_mode_feedback(self, message: str) -> None:
        anchor = self.view_mode_apply
        QToolTip.showText(anchor.mapToGlobal(QPoint(0, anchor.height())), message, anchor, anchor.rect(), 3500)

    def set_drawer_visible(self, visible: bool) -> None:
        self.setVisible(visible)
        self.settings_drawer.setVisible(visible)

    def clear_status_indicators(self, control: str | None = None) -> None:
        if control is None or control == "exposure":
            self.exposure_status.setText("")
        if control is None or control == "gain":
            self.gain_status.setText("")

    def _auto_widgets(self, op_type: str) -> tuple[str, ParameterControl, QPushButton, QLabel] | None:
        if op_type == OP_AUTO_EXPOSURE:
            return ("exposure", self.exposure_control, self.exposure_btn, self.exposure_status)
        if op_type == OP_AUTO_GAIN:
            return ("gain", self.gain_control, self.gain_btn, self.gain_status)
        return None

    def begin_auto_op(self, op_type: str) -> bool:
        entry = self._auto_widgets(op_type)
        if entry is None or not entry[2].isEnabled():
            return False
        entry[3].setText("⟳")
        entry[3].setStyleSheet("color: orange; font-weight: bold;")
        self.set_auto_buttons_enabled(False)
        return True

    def set_auto_buttons_enabled(self, enabled: bool) -> None:
        self.exposure_btn.setEnabled(enabled)
        self.gain_btn.setEnabled(enabled)

    def show_auto_outcome(self, op_type: str, *, success: bool, value: float | None) -> str | None:
        entry = self._auto_widgets(op_type)
        if entry is None:
            return None
        key, control, _btn, status = entry
        if value is not None:
            control.setValue(value)
        status.setText("✓" if success else "✗")
        status.setStyleSheet(f"color: {'green' if success else 'red'}; font-weight: bold;")
        return key

    def schedule_auto_outcome(
        self,
        owner: QObject,
        op_type: str,
        *,
        success: bool,
        value: float | None,
        clear_cb: Callable[[str], object],
        timer_cls: Any = QTimer,
    ) -> None:
        key = self.show_auto_outcome(op_type, success=success, value=value)
        if key is not None:
            timer_cls.singleShot(2500 if success else 3500, owner, lambda: clear_cb(key))


class CameraParameterDebouncer(QObject):
    """Coalesce dragged slider parameter updates and apply them with visual feedback & revert."""

    def __init__(self, drawer: CameraControlsDrawer, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._drawer = drawer
        self.pending_updates: dict[str, tuple[Any, float]] = {}
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.setInterval(35)

    def handle_change(self, name: str, value: float, camera: Any, *, can_apply: bool) -> None:
        if not can_apply:
            logger.warning("Parameter '%s' changed, but camera is not yet available.", name)
            return
        if not is_finite_number(value):
            logger.warning("Ignoring non-finite value %r for camera parameter '%s'.", value, name)
            return
        control = self._drawer.control_for_name(name)
        if control is None:
            logger.warning("Unhandled parameter change: %s", name)
            return
        if control.slider.isSliderDown():
            self.pending_updates[name] = (camera, value)
            self.timer.start()
            return
        self.apply_change(name, value, camera, current_camera=camera, can_apply=can_apply)

    def flush(self, current_camera: Any, *, can_apply_fn: Callable[[Any], bool]) -> None:
        updates = dict(self.pending_updates)
        self.pending_updates.clear()
        self.timer.stop()
        for name, (camera, value) in updates.items():
            self.apply_change(name, value, camera, current_camera=current_camera, can_apply=can_apply_fn(camera))

    @Slot()
    def cancel(self) -> None:
        self.timer.stop()
        self.pending_updates.clear()

    def apply_change(self, name: str, value: float, camera: Any, *, current_camera: Any, can_apply: bool) -> None:
        if camera is not current_camera or not can_apply or not is_finite_number(value):
            return
        control = self._drawer.control_for_name(name)
        if control is None:
            logger.warning("Unhandled parameter change: %s", name)
            return
        try:
            success, reverted = apply_camera_parameter(camera, name, value)
        except KeyError:
            logger.warning("Unhandled parameter change: %s", name)
            return
        control.visual_feedback(success)
        if not success and reverted is not None:
            QTimer.singleShot(100, control, lambda: control.setValue(reverted))


class CameraViewModeState:
    """Own physical-camera ROI preset tracking, baseline capture, and shutdown restoration."""

    def __init__(self, drawer: CameraControlsDrawer) -> None:
        self._drawer = drawer
        self.current_roi: ROI | None = None
        self.current_height: int | None = None
        self.baseline: dict[str, Any] | None = None
        self.changed = False

    def refresh(self, camera: Any, *, backend: str, busy: bool, roi: ROI | None = None) -> None:
        resolved_roi, features = resolve_camera_roi_and_features(camera, roi)
        self.current_roi = resolved_roi
        self.current_height = match_view_mode_height(resolved_roi, features)
        self._drawer.set_view_mode_selection(self.current_height, has_roi=resolved_roi is not None)
        self.update_availability(camera, backend=backend, busy=busy)

    def update_availability(self, camera: Any, *, backend: str, busy: bool) -> None:
        physical = bool(
            camera is not None and backend != "simulation" and callable(getattr(camera, "apply_view_mode", None))
        )
        self._drawer.update_view_mode_availability(physical=physical, busy=busy, current_height=self.current_height)

    def create_worker(
        self,
        camera: Any,
        *,
        on_missing_baseline: Callable[[str], object],
        signal_parent: QObject,
        on_finished: Callable[[Any, str], object],
    ) -> ViewModeWorker | None:
        height = self._drawer.selected_view_mode_height()
        if height is None or not self._drawer.view_mode_apply.isEnabled():
            return None
        if self.baseline is None:
            captured = capture_view_mode_baseline(camera)
            if captured is None:
                on_missing_baseline("Cannot read frame-rate baseline")
                return None
            self.baseline = captured
        self.changed = True
        worker = ViewModeWorker(camera, int(height))
        worker.signals.setParent(signal_parent)
        worker.signals.finished.connect(on_finished)
        worker.signals.finished.connect(worker.signals.deleteLater)
        return worker

    def restore_baseline_if_needed(self, camera: Any) -> None:
        if camera is not None and self.changed and self.baseline is not None:
            try:
                camera.restore_view_mode_baseline(self.baseline)
            except Exception as exc:  # noqa: BLE001 - shutdown restoration is best effort.
                logger.warning("Could not restore camera view-mode baseline: %s", exc)

    def apply_success_result(
        self,
        result: Any,
        *,
        camera: Any,
        viewport: Any,
        backend: str,
        busy: bool,
    ) -> None:
        self.changed = True
        viewport.setText("Waiting for fresh frames…")
        new_roi = result.get("roi") if isinstance(result, dict) else None
        if isinstance(new_roi, ROI) and new_roi.width > 0 and new_roi.height > 0:
            viewport.set_aspect_ratio(new_roi.width, new_roi.height)
        self.refresh(camera, backend=backend, busy=busy, roi=new_roi if isinstance(new_roi, ROI) else None)
