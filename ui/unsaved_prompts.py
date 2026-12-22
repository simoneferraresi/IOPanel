"""Non-interactive/test modal suppression policy for unsaved-acquisition confirmations."""

from __future__ import annotations

import contextlib
import logging
import os
from collections.abc import Generator
from typing import Any

from PySide6.QtWidgets import QMessageBox, QWidget

from ui.primitives.lifecycle import is_widget_shutting_down

logger = logging.getLogger("LabApp.unsaved_prompts")

ENV_SUPPRESS_UNSAVED_PROMPTS = "IOPANEL_SUPPRESS_UNSAVED_PROMPTS"
_unsaved_prompts_suppressed = False


def set_unsaved_prompts_suppressed(suppressed: bool) -> bool:
    """Set process-wide unsaved-acquisition modal suppression and return the previous value."""
    global _unsaved_prompts_suppressed
    previous = _unsaved_prompts_suppressed
    _unsaved_prompts_suppressed = bool(suppressed)
    return previous


def _widget_or_window_suppresses_unsaved_prompts(widget: QWidget) -> bool:
    if getattr(widget, "unsaved_prompts_suppressed", False) is True:
        return True
    top_window = widget.window()
    return (
        top_window is not None
        and top_window is not widget
        and getattr(top_window, "unsaved_prompts_suppressed", False) is True
    )


def unsaved_prompts_suppressed(widget: QWidget | None = None) -> bool:
    """Return True when unsaved-acquisition confirmation dialogs must be suppressed.

    Aligned with Wave 1 PR-05 modal suppression policy:
    - Never open blocking confirmation dialogs once shutdown is latched on the
      widget or its top-level window.
    - Suppress in non-interactive/test execution (``tests/conftest.py``,
      ``--smoke-test``, or ``IOPANEL_SUPPRESS_UNSAVED_PROMPTS=1``).
    """
    if _unsaved_prompts_suppressed:
        return True
    env_flag = os.environ.get(ENV_SUPPRESS_UNSAVED_PROMPTS, "").strip().casefold()
    if env_flag in {"1", "true", "yes"}:
        return True
    if widget is not None:
        if is_widget_shutting_down(widget):
            return True
        if _widget_or_window_suppresses_unsaved_prompts(widget):
            return True
    return False


@contextlib.contextmanager
def suppress_unsaved_prompts(suppressed: bool = True) -> Generator[None, None, None]:
    """Temporarily override process-wide unsaved-acquisition modal suppression."""
    previous = set_unsaved_prompts_suppressed(suppressed)
    try:
        yield
    finally:
        set_unsaved_prompts_suppressed(previous)


def confirm_discard_unsaved_acquisition(
    parent: QWidget,
    *,
    title: str,
    message: str,
    context: str,
    message_box_cls: Any = None,
) -> bool:
    """Ask the operator before discarding unsaved data, unless non-interactive suppression applies."""
    if unsaved_prompts_suppressed(parent):
        logger.debug("Suppressing unsaved-acquisition prompt (%s) in non-interactive or shutdown mode.", context)
        return True
    box_cls = QMessageBox if message_box_cls is None else message_box_cls
    answer = box_cls.question(
        parent,
        title,
        message,
        box_cls.StandardButton.Yes | box_cls.StandardButton.No,
        box_cls.StandardButton.No,
    )
    return answer == box_cls.StandardButton.Yes
