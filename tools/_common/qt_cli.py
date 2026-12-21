"""Shared Qt CLI bootstrap and event-pumping helpers for GUI diagnostic tools."""

from __future__ import annotations

import time
from collections.abc import Callable, Sequence

from PySide6.QtCore import QCoreApplication, QEvent
from PySide6.QtWidgets import QApplication


def ensure_qapplication(
    argv: Sequence[str] | None = None,
    *,
    quit_on_last_window_closed: bool | None = None,
) -> QApplication:
    """Return the active ``QApplication`` or construct one with exact narrowing."""
    existing = QApplication.instance()
    if isinstance(existing, QApplication):
        app = existing
    elif existing is not None:
        raise RuntimeError(f"Expected QApplication instance, got {type(existing).__name__}")
    else:
        app = QApplication(list(argv) if argv is not None else [])
    if quit_on_last_window_closed is not None:
        app.setQuitOnLastWindowClosed(quit_on_last_window_closed)
    return app


def process_events(app: QCoreApplication | None = None) -> None:
    """Pump pending Qt events on the provided or active application instance."""
    if app is not None:
        app.processEvents()
        return
    QCoreApplication.processEvents()


def drain_deferred_deletes(app: QCoreApplication | None = None) -> None:
    """Process pending events and flush queued ``DeferredDelete`` deliveries."""
    process_events(app)
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def pump_until(
    app: QCoreApplication,
    predicate: Callable[[], bool],
    *,
    timeout_seconds: float,
    poll_interval_seconds: float = 0.01,
) -> bool:
    """Pump Qt events until ``predicate()`` returns True or ``timeout_seconds`` elapses."""
    deadline = time.monotonic() + max(0.0, timeout_seconds)
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return True
        time.sleep(poll_interval_seconds)
    app.processEvents()
    return bool(predicate())
