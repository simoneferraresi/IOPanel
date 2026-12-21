"""Zero-hardware modal helpers with shutdown gating, un-suppressed safety alerts, and TOCTOU re-checks."""

from __future__ import annotations

import logging
from collections.abc import Callable, Collection, Sequence
from pathlib import Path
from typing import Any, Literal

import shiboken6
from PySide6.QtWidgets import QMessageBox, QWidget

from ui.primitives.lifecycle import is_widget_shutting_down

logger = logging.getLogger("LabApp.ui.modals")

ModalSeverity = Literal["information", "warning", "critical"]
_VALID_SEVERITIES = frozenset({"information", "warning", "critical"})


def _resolve_message_box_method(severity: ModalSeverity) -> Callable[..., Any]:
    """Resolve ``QMessageBox.<severity>`` dynamically at call time so monkeypatches always intercept."""
    if severity not in _VALID_SEVERITIES:
        raise ValueError(f"Unsupported modal severity: {severity!r}")
    return getattr(QMessageBox, severity)


def show_modal_unless_shutting_down(
    parent: QWidget | None,
    severity: ModalSeverity,
    title: str,
    message: str,
    *,
    shutting_down: bool = False,
    context: str = "",
) -> bool:
    """Show a ``QMessageBox`` unless ``parent`` is invalid or shutting down; return True if shown."""
    if is_widget_shutting_down(parent, shutting_down):
        logger.debug("Suppressing %s modal (%s) during shutdown.", severity, context or title)
        return False
    _resolve_message_box_method(severity)(parent, title, message)
    return True


def show_shutdown_safety_alert(
    parent: QWidget | None,
    severity: ModalSeverity,
    title: str,
    message: str,
    *,
    context: str = "",
) -> bool:
    """Always display a critical shutdown safety alert (never suppressed by shutdown latches)."""
    effective_parent = parent if (parent is not None and shiboken6.isValid(parent)) else None
    if context:
        logger.warning("Displaying shutdown safety alert (%s): %s", context, title)
    _resolve_message_box_method(severity)(effective_parent, title, message)
    return True


def confirm_guarded_action(
    parent: QWidget | None,
    title: str,
    message: str,
    *,
    still_valid: Callable[[], bool] | None = None,
    default_yes: bool = False,
    context: str = "",
) -> bool:
    """Ask a Yes/No confirmation and re-verify widget validity, shutdown state, and ``still_valid`` after return."""
    if is_widget_shutting_down(parent):
        logger.debug("Skipping confirmation (%s) because widget is shutting down.", context or title)
        return False
    buttons = QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
    default_button = QMessageBox.StandardButton.Yes if default_yes else QMessageBox.StandardButton.No
    answer = QMessageBox.question(parent, title, message, buttons, default_button)
    if answer != QMessageBox.StandardButton.Yes:
        return False
    if parent is not None and not shiboken6.isValid(parent):
        logger.info("Cancelling confirmed action (%s): parent widget was destroyed during modal.", context or title)
        return False
    if is_widget_shutting_down(parent):
        logger.info("Cancelling confirmed action (%s): shutdown started during modal.", context or title)
        return False
    if still_valid is not None and not still_valid():
        logger.info("Cancelling confirmed action (%s): precondition changed during modal.", context or title)
        return False
    return True


def confirm_overwrite_targets(
    parent: QWidget | None,
    targets: Collection[Path],
    *,
    still_valid: Callable[[], bool] | None = None,
    title: str = "Overwrite Existing Files?",
    context: str = "overwrite_targets",
) -> frozenset[Path] | None:
    """Return existing target conflicts after confirmation (empty frozenset if none), or None if cancelled."""
    if is_widget_shutting_down(parent):
        return None
    conflicts = frozenset(path for path in targets if path.exists())
    if not conflicts:
        return frozenset()
    listing = "\n".join(str(path) for path in sorted(conflicts))
    message = f"The following export targets already exist:\n{listing}\n\nOverwrite all listed files?"
    confirmed = confirm_guarded_action(
        parent,
        title,
        message,
        still_valid=still_valid,
        default_yes=False,
        context=context,
    )
    return conflicts if confirmed else None


def show_export_outcome(
    parent: QWidget | None,
    saved: Sequence[Path | str],
    errors: Sequence[str],
    *,
    titles: tuple[str, str] = ("Export Complete", "Export Issues"),
    context: str = "export_outcome",
) -> bool:
    """Present export results via ``QMessageBox`` unless shutting down; return True if a dialog was shown."""
    if is_widget_shutting_down(parent):
        return False
    success_title, error_title = titles
    saved_text = "\n".join(str(path) for path in saved)
    if errors:
        error_text = "\n".join(errors)
        body = f"Files saved:\n{saved_text}\n\nErrors:\n{error_text}" if saved else f"Errors:\n{error_text}"
        return show_modal_unless_shutting_down(parent, "warning", error_title, body, context=context)
    if saved:
        return show_modal_unless_shutting_down(
            parent, "information", success_title, f"Saved:\n{saved_text}", context=context
        )
    return False
