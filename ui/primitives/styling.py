"""Zero-hardware local widget styling primitives and semantic palette tokens (never app-wide QSS)."""

from __future__ import annotations

from typing import Literal

from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QLabel, QPushButton, QWidget

from ui.assets import ui_icon

# Semantic palette constants shared across widget-scoped stylesheets.
COLOR_PRIMARY_BLUE = "#1976d2"
COLOR_START_GREEN = "#2e7d32"
COLOR_DANGER_RED = "#c62828"
COLOR_DISABLED_BG = "#e0e0e0"
COLOR_DISABLED_FG = "#888888"
COLOR_ERROR_TEXT = "#b71c1c"
COLOR_VALIDATION_ERROR = "#b00020"
COLOR_WARNING_TEXT = "#8a4b08"
COLOR_WARNING_BG = "#fff3e0"
COLOR_WARNING_BORDER = "#e65100"
COLOR_ERROR_BG = "#fdecea"
COLOR_ERROR_BORDER = "#f5c2c7"
COLOR_CAMERA_STATUS_BG = "#333"
COLOR_CAMERA_STATUS_WARNING_FG = "#ffc107"
COLOR_CAMERA_STATUS_NEUTRAL_FG = "grey"

ActionRole = Literal["primary_blue", "start_green", "danger_red", "toggle_green_red", "toggle_blue_red"]
BannerTone = Literal["error_inline", "error_box", "warning_box", "notice_inline"]
CameraVideoStatus = Literal["waiting", "warning", "active", "inactive"]

_SOLID_ACTION_COLORS: dict[str, str] = {
    "primary_blue": COLOR_PRIMARY_BLUE,
    "start_green": COLOR_START_GREEN,
    "danger_red": COLOR_DANGER_RED,
}

_TOGGLE_ACTION_COLORS: dict[str, tuple[str, str]] = {
    "toggle_green_red": (COLOR_START_GREEN, COLOR_DANGER_RED),
    "toggle_blue_red": (COLOR_PRIMARY_BLUE, COLOR_DANGER_RED),
}

_BANNER_QSS: dict[BannerTone, str] = {
    "error_inline": f"color: {COLOR_ERROR_TEXT};",
    "error_box": (
        f"background-color: {COLOR_ERROR_BG}; color: {COLOR_ERROR_TEXT}; "
        f"border: 1px solid {COLOR_ERROR_BORDER}; padding: 6px; border-radius: 3px;"
    ),
    "warning_box": (
        f"background-color: {COLOR_WARNING_BG}; color: {COLOR_ERROR_TEXT}; "
        f"border: 1px solid {COLOR_WARNING_BORDER}; padding: 6px; border-radius: 3px;"
    ),
    "notice_inline": f"color: {COLOR_WARNING_TEXT}; padding: 0 3px;",
}

_CAMERA_VIDEO_STATUS_QSS: dict[CameraVideoStatus, str] = {
    "waiting": f"background-color: transparent; color: {COLOR_CAMERA_STATUS_NEUTRAL_FG};",
    "warning": f"background-color: {COLOR_CAMERA_STATUS_BG}; color: {COLOR_CAMERA_STATUS_WARNING_FG};",
    "active": "background-color: transparent;",
    "inactive": f"background-color: black; color: {COLOR_CAMERA_STATUS_NEUTRAL_FG};",
}


def repolish_widget(widget: QWidget, *, prop_name: str | None = None, value: object = None) -> None:
    """Optionally update a dynamic Qt property and re-polish ``widget`` so local QSS updates immediately."""
    if prop_name is not None:
        widget.setProperty(prop_name, value)
    style = widget.style()
    if style is not None:
        style.unpolish(widget)
        style.polish(widget)
    widget.update()


def _action_button_qss(object_name: str, role: ActionRole, dynamic_prop: str | None) -> str:
    selector = f"QPushButton#{object_name}"
    if role in _SOLID_ACTION_COLORS:
        bg = _SOLID_ACTION_COLORS[role]
        return (
            f"{selector} {{ background-color: {bg}; color: white; }}\n"
            f"{selector}:disabled {{ background-color: {COLOR_DISABLED_BG}; color: {COLOR_DISABLED_FG}; }}"
        )
    if role in _TOGGLE_ACTION_COLORS:
        idle_bg, active_bg = _TOGGLE_ACTION_COLORS[role]
        prop = dynamic_prop or "running"
        return (
            f"{selector} {{ background-color: {idle_bg}; color: white; }}\n"
            f'{selector}[{prop}="true"] {{ background-color: {active_bg}; color: white; }}\n'
            f'{selector}:disabled,\n{selector}[{prop}="true"]:disabled '
            f"{{ background-color: {COLOR_DISABLED_BG}; color: {COLOR_DISABLED_FG}; }}"
        )
    raise ValueError(f"Unsupported action button role: {role!r}")


def configure_action_button(
    button: QPushButton,
    *,
    role: ActionRole,
    object_name: str,
    dynamic_prop: str | None = None,
    icon: QIcon | str | None = None,
    min_height: int = 35,
) -> QPushButton:
    """Apply semantic widget-scoped styling, object name, optional icon, and minimum height to ``button``."""
    if not object_name.strip():
        raise ValueError("object_name must not be empty")
    button.setObjectName(object_name)
    if min_height > 0:
        button.setMinimumHeight(min_height)
    if icon is not None:
        button.setIcon(icon if isinstance(icon, QIcon) else ui_icon(icon))
    button.setStyleSheet(_action_button_qss(object_name, role, dynamic_prop))
    return button


class StatusBannerLabel(QLabel):
    """Consistent word-wrapped, hidden-by-default inline error/warning banner label."""

    def __init__(
        self,
        tone: BannerTone = "error_inline",
        *,
        object_name: str = "",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__("", parent)
        if object_name:
            self.setObjectName(object_name)
        self.setWordWrap(True)
        self._tone: BannerTone = tone
        self.set_tone(tone)
        self.hide()

    @property
    def tone(self) -> BannerTone:
        return self._tone

    def set_tone(self, tone: BannerTone) -> None:
        if tone not in _BANNER_QSS:
            raise ValueError(f"Unsupported banner tone: {tone!r}")
        self._tone = tone
        self.setStyleSheet(_BANNER_QSS[tone])

    def show_message(self, message: str) -> None:
        """Display ``message`` and show the banner, or clear and hide when blank."""
        if not message or not message.strip():
            self.clear_message()
            return
        self.setText(message)
        self.show()

    def clear_message(self) -> None:
        """Clear banner text and hide the widget."""
        self.clear()
        self.hide()


def camera_video_status_qss(state: CameraVideoStatus = "waiting") -> str:
    """Return widget-scoped QSS for camera video status labels."""
    if state not in _CAMERA_VIDEO_STATUS_QSS:
        raise ValueError(f"Unsupported camera video status: {state!r}")
    return _CAMERA_VIDEO_STATUS_QSS[state]


def dark_overlay_toolbutton_qss() -> str:
    """Return widget-scoped QSS for dark translucent floating overlay ``QToolButton`` controls."""
    return (
        "QToolButton { background: rgba(25, 25, 25, 190); color: white; border: 0; border-radius: 4px; }"
        "QToolButton:hover { background: rgba(55, 55, 55, 230); }"
        "QToolButton:pressed, QToolButton:checked { background: rgba(75, 75, 75, 235); }"
    )
