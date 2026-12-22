"""CameraDiscoveryDialog cancellation, GUI-thread worker destruction, and MainWindow teardown coupling tests."""

from __future__ import annotations

import gc
import threading
from types import SimpleNamespace

from PySide6.QtCore import QCoreApplication, QEvent, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QDialogButtonBox

from tests.pure_helpers import make_gate
from tests.qt_helpers import build_test_mainwindow
from ui import discovery_dialog as discovery_mod


def test_camera_discovery_unavailable_copy_close_escape_and_gui_thread_destruction(qtbot, qapp, monkeypatch):
    """IOP-055 / IOP-006 / QT-001 / BLIND-015: Unavailable copy, close/Escape cancel, and GUI-thread worker teardown."""
    monkeypatch.setattr(discovery_mod, "VIMBA_AVAILABLE", False)
    unavail = discovery_mod.CameraDiscoveryDialog()
    qtbot.addWidget(unavail)
    item = unavail.table.item(0, 0)
    assert item is not None and "camera extra" not in item.text().lower() and "vimba x sdk" in item.text().lower()

    # Close button and Escape both cancel discovery and defer destruction cleanly.
    entered, release = make_gate()
    cancel_events: list[threading.Event | None] = []
    monkeypatch.setattr(discovery_mod, "VIMBA_AVAILABLE", True)
    monkeypatch.setattr(
        discovery_mod.VimbaCam,
        "list_cameras",
        staticmethod(
            lambda *, on_update=None, cancel_event=None: (
                cancel_events.append(cancel_event),
                entered.set(),
                release.wait(3.0),
                [],
            )[3]
        ),
    )
    dlg1 = discovery_mod.CameraDiscoveryDialog()
    qtbot.addWidget(dlg1)
    assert entered.wait(timeout=2.0)
    box = dlg1.findChild(QDialogButtonBox)
    assert box is not None
    close_btn = box.button(QDialogButtonBox.StandardButton.Close)
    assert close_btn is not None
    close_btn.click()
    assert cancel_events[-1] is not None and cancel_events[-1].is_set() and dlg1.discovery_active
    release.set()
    qtbot.waitUntil(lambda: not dlg1.discovery_active, timeout=3000)

    entered.clear()
    release.clear()
    dlg2 = discovery_mod.CameraDiscoveryDialog()
    qtbot.addWidget(dlg2)
    dlg2.show()
    assert entered.wait(timeout=2.0)
    QTest.keyClick(dlg2, Qt.Key.Key_Escape)
    assert cancel_events[-1] is not None and cancel_events[-1].is_set() and dlg2.discovery_active
    release.set()
    qtbot.waitUntil(lambda: not dlg2.discovery_active and not dlg2.isVisible(), timeout=3000)

    # Worker instances are destroyed strictly on GUI thread (2 iterations).
    gui_tid, counts = threading.get_ident(), {"gui": 0, "bg": 0}
    orig_cls = discovery_mod._CameraDiscoveryWorker

    class TrackedWorker(orig_cls):
        def __del__(self):
            counts["gui" if threading.get_ident() == gui_tid else "bg"] += 1

    monkeypatch.setattr(discovery_mod, "_CameraDiscoveryWorker", TrackedWorker)
    for _ in range(2):
        e, r = make_gate()
        monkeypatch.setattr(
            discovery_mod.VimbaCam,
            "list_cameras",
            staticmethod(lambda *, on_update=None, cancel_event=None, _e=e, _r=r: (_e.set(), _r.wait(1.0), [])[2]),
        )
        dlg = discovery_mod.CameraDiscoveryDialog()
        qtbot.addWidget(dlg)
        assert e.wait(timeout=2.0)
        dlg.reject()
        r.set()
        qtbot.waitUntil(lambda d=dlg: not d.discovery_active, timeout=3000)
        dlg.close()
        dlg.deleteLater()

    def _destroyed():
        qapp.processEvents()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        gc.collect()
        return counts["gui"] + counts["bg"] >= 2

    qtbot.waitUntil(_destroyed, timeout=3000)
    assert counts["bg"] == 0 and counts["gui"] >= 2


def test_mainwindow_close_defers_vimba_exit_until_camera_discovery_finishes(qtbot, monkeypatch, tmp_path):
    """IOP-006 / QT-001: MainWindow waits for active discovery retirement before VmbSystem.__exit__."""
    window = build_test_mainwindow(qtbot, monkeypatch, settings_path=tmp_path / "prefs.ini")
    vmb_exited, observed, (entered, release) = threading.Event(), [], make_gate()
    cancel_events: list[threading.Event | None] = []
    window.vmb_instance = SimpleNamespace(__exit__=lambda *_a: vmb_exited.set())
    monkeypatch.setattr(discovery_mod, "VIMBA_AVAILABLE", True)
    monkeypatch.setattr(
        discovery_mod.VimbaCam,
        "list_cameras",
        staticmethod(
            lambda *, on_update=None, cancel_event=None: (
                cancel_events.append(cancel_event),
                entered.set(),
                release.wait(3.0),
                observed.append(vmb_exited.is_set()),
                [],
            )[4]
        ),
    )
    dialog = discovery_mod.CameraDiscoveryDialog(window)
    assert entered.wait(timeout=2.0)
    try:
        assert window.close() is False and not window.is_shutdown_complete() and not vmb_exited.is_set()
        assert dialog.discovery_active and cancel_events[-1] is not None and cancel_events[-1].is_set()
    finally:
        release.set()
    qtbot.waitUntil(lambda: window.is_shutdown_complete(), timeout=3000)
    assert observed == [False] and vmb_exited.is_set()


def test_mainwindow_discovery_dialog_delete_later_idle_close_and_post_close_refresh_guard(
    qtbot, qapp, monkeypatch, tmp_path
):
    """IOP-006 / ARCH-007 / F-03: Repeated dialog opens deleteLater; idle dialog closes on MainWindow close & blocks refresh."""
    window = build_test_mainwindow(qtbot, monkeypatch, settings_path=tmp_path / "prefs.ini")
    vmb_exited, list_calls, calls_after_exit = threading.Event(), [0], []
    window.vmb_instance = SimpleNamespace(__exit__=lambda *_a: vmb_exited.set())

    def _quick_list(*, on_update=None, cancel_event=None):
        list_calls[0] += 1
        if vmb_exited.is_set():
            calls_after_exit.append(True)
        if on_update is not None:
            on_update([])
        return []

    monkeypatch.setattr(discovery_mod, "VIMBA_AVAILABLE", True)
    monkeypatch.setattr(discovery_mod.VimbaCam, "list_cameras", staticmethod(_quick_list))

    # 1. Repeated show_camera_discovery_dialog() calls deleteLater closed dialogs without leaking children.
    with monkeypatch.context() as mp:
        mp.setattr(discovery_mod.CameraDiscoveryDialog, "exec", lambda self: (self.reject(), 0)[1])
        for _ in range(2):
            window.camera_controller.show_camera_discovery_dialog()
    qtbot.waitUntil(
        lambda: (
            qapp.processEvents(),
            QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete),
            len(window.findChildren(discovery_mod.CameraDiscoveryDialog)) == 0,
        )[2],
        timeout=3000,
    )

    # 2. Idle open dialog closes/disables on MainWindow close and blocks post-exit refreshes & late dialogs.
    calls_before = list_calls[0]
    dialog = discovery_mod.CameraDiscoveryDialog(window)
    dialog.show()
    qtbot.waitUntil(lambda: not dialog.discovery_active and dialog.refresh_button.isEnabled(), timeout=3000)
    assert dialog.isVisible() and list_calls[0] == calls_before + 1

    window.close()
    qtbot.waitUntil(lambda: window.is_shutdown_complete(), timeout=3000)
    assert vmb_exited.is_set() and not dialog.isVisible() and not dialog.refresh_button.isEnabled() and dialog._closing
    dialog.refresh_button.click()
    dialog.populate_table()
    assert list_calls[0] == calls_before + 1 and calls_after_exit == [] and not dialog.discovery_active

    late_dialog = discovery_mod.CameraDiscoveryDialog(window)
    assert list_calls[0] == calls_before + 1 and calls_after_exit == []
    assert not late_dialog.discovery_active and not late_dialog.refresh_button.isEnabled()
    late_dialog.deleteLater()


def test_camera_discovery_blocks_startup_when_parent_widget_reports_shutdown(qtbot, monkeypatch):
    """CameraDiscoveryDialog checks parentWidget() shutdown via public lifecycle predicate (never self.window())."""
    from PySide6.QtWidgets import QWidget

    class ShuttingDownParent(QWidget):
        def is_shutting_down(self) -> bool:
            return True

    list_calls: list[bool] = []
    monkeypatch.setattr(discovery_mod, "VIMBA_AVAILABLE", True)
    monkeypatch.setattr(
        discovery_mod.VimbaCam,
        "list_cameras",
        staticmethod(lambda **_kw: (list_calls.append(True), [])[1]),
    )
    parent = ShuttingDownParent()
    qtbot.addWidget(parent)
    dialog = discovery_mod.CameraDiscoveryDialog(parent)
    qtbot.addWidget(dialog)
    assert dialog.window() is dialog and dialog.parentWidget() is parent
    assert list_calls == [] and not dialog.discovery_active and not dialog.refresh_button.isEnabled()
