"""CameraDiscoveryDialog cancellation, GUI-thread worker destruction, and MainWindow teardown coupling tests."""

from __future__ import annotations

import gc
import threading
from types import SimpleNamespace

import shiboken6
from PySide6.QtCore import QCoreApplication, QEvent, Qt, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QDialogButtonBox

from logic.task_runner import TaskRunner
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


def test_camera_discovery_success_streaming_span_reset_error_recovery_and_repeated_refresh(qtbot, qapp, monkeypatch):
    """Issue #291: Successful discovery, [] -> [cams] GigE span reset, error recovery, and repeated refresh."""
    cam1 = {"name": "Mako G-125B", "model": "Mako G-125B", "serial": "SIM-001", "id": "DEV_SIM_001"}
    cam2 = {"name": "Mako G-125B #2", "model": "Mako G-125B", "serial": "SIM-002", "id": "DEV_SIM_002"}
    cancel_events: list[threading.Event | None] = []
    phase = {"step": 0}
    entered, release = make_gate()

    def _fake_list_cameras(*, on_update=None, cancel_event=None):
        cancel_events.append(cancel_event)
        phase["step"] += 1
        step = phase["step"]
        if step == 1:
            # Simulate GigE settling: initial empty update sets a 4-column span, then cameras arrive.
            if on_update is not None:
                on_update([])
                on_update([cam1, cam2])
            return [cam1, cam2]
        if step == 2:
            entered.set()
            release.wait(3.0)
            raise RuntimeError("simulated discovery transport error")
        if on_update is not None:
            on_update([cam1])
        return [cam1]

    monkeypatch.setattr(discovery_mod, "VIMBA_AVAILABLE", True)
    monkeypatch.setattr(discovery_mod.VimbaCam, "list_cameras", staticmethod(_fake_list_cameras))

    dialog = discovery_mod.CameraDiscoveryDialog()
    qtbot.addWidget(dialog)
    qtbot.waitUntil(lambda: not dialog.discovery_active and dialog.refresh_button.isEnabled(), timeout=3000)

    # Streaming [] -> [cam1, cam2] must clear the 4-column message span so columns 1..3 remain visible.
    assert dialog.table.rowCount() == 2
    assert dialog.table.columnSpan(0, 0) == 1
    assert [dialog.table.item(0, col).text() for col in range(4)] == [
        "Mako G-125B",
        "Mako G-125B",
        "SIM-001",
        "DEV_SIM_001",
    ]
    assert [dialog.table.item(1, col).text() for col in range(4)] == [
        "Mako G-125B #2",
        "Mako G-125B",
        "SIM-002",
        "DEV_SIM_002",
    ]
    id_item = dialog.table.item(0, 3)
    assert id_item is not None and id_item.font().bold()

    # Step 2: Refresh while active suppresses duplicate starts; error displays message and restores controls.
    dialog.refresh_button.click()
    assert entered.wait(timeout=2.0)
    dialog.populate_table()
    dialog.refresh_button.click()
    assert phase["step"] == 2
    release.set()
    qtbot.waitUntil(lambda: not dialog.discovery_active and dialog.refresh_button.isEnabled(), timeout=3000)
    err_item = dialog.table.item(0, 0)
    assert err_item is not None and "simulated discovery transport error" in err_item.text()
    assert dialog.table.columnSpan(0, 0) == 4
    assert dialog.cursor().shape() != Qt.CursorShape.WaitCursor

    # Step 3: Subsequent refresh recovers cleanly with a distinct per-run cancel event and resets spans.
    dialog.refresh_button.click()
    qtbot.waitUntil(lambda: not dialog.discovery_active and dialog.refresh_button.isEnabled(), timeout=3000)
    assert phase["step"] == 3
    assert dialog.table.rowCount() == 1 and dialog.table.columnSpan(0, 0) == 1
    assert dialog.table.item(0, 3) is not None and dialog.table.item(0, 3).text() == "DEV_SIM_001"
    assert len(cancel_events) == 3
    assert cancel_events[0] is not cancel_events[1] and cancel_events[1] is not cancel_events[2]

    qtbot.waitUntil(
        lambda: (
            qapp.processEvents(),
            QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete),
            len(qapp.findChildren(TaskRunner)) == 0,
        )[2],
        timeout=3000,
    )


def test_camera_discovery_repeated_close_and_late_callbacks_while_closing(qtbot, qapp, monkeypatch):
    """Issue #291: Repeated close/reject is idempotent and late updates/errors cannot overwrite closing state."""
    cam1 = {"name": "LateCam", "model": "Mako", "serial": "SIM-LATE", "id": "DEV_LATE"}
    entered, release = make_gate()

    def _late_callback_list(*, on_update=None, cancel_event=None):
        entered.set()
        release.wait(3.0)
        if on_update is not None:
            on_update([cam1])
        raise RuntimeError("late worker error after close")

    monkeypatch.setattr(discovery_mod, "VIMBA_AVAILABLE", True)
    monkeypatch.setattr(discovery_mod.VimbaCam, "list_cameras", staticmethod(_late_callback_list))

    dialog = discovery_mod.CameraDiscoveryDialog()
    qtbot.addWidget(dialog)
    dialog.show()
    rejected_count = 0

    def _on_rejected() -> None:
        nonlocal rejected_count
        rejected_count += 1

    dialog.rejected.connect(_on_rejected)
    assert entered.wait(timeout=2.0)

    # Repeated closeEvent + reject while discovery is active must remain non-blocking and idempotent.
    assert dialog.close() is False
    assert dialog.isVisible() and dialog.discovery_active
    dialog.reject()
    assert dialog.close() is False
    msg_item = dialog.table.item(0, 0)
    assert msg_item is not None and "Cancelling camera discovery" in msg_item.text()

    release.set()
    qtbot.waitUntil(lambda: not dialog.discovery_active and not dialog.isVisible(), timeout=3000)

    # Late update and error emitted after closing must not overwrite the cancelling message or re-enable refresh.
    final_item = dialog.table.item(0, 0)
    assert final_item is not None and "Cancelling camera discovery" in final_item.text()
    assert not dialog.refresh_button.isEnabled()
    assert rejected_count == 1

    # Repeated close while already closed/idle stays idempotent.
    assert dialog.close() is True
    assert rejected_count == 1
    qtbot.waitUntil(
        lambda: (
            qapp.processEvents(),
            QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete),
            len(qapp.findChildren(TaskRunner)) == 0,
        )[2],
        timeout=3000,
    )


def test_camera_discovery_abandoned_dialog_late_callbacks_and_gui_native_destruction(qtbot, qapp, monkeypatch):
    """Issue #291: Direct deleteLater cancels active polling, drops late callbacks, and retires all QObjects on GUI thread."""
    cam1 = {"name": "GhostCam", "model": "Mako", "serial": "SIM-GHOST", "id": "DEV_GHOST"}
    gui_tid = threading.get_ident()
    worker_tids: list[int] = []
    cancel_events: list[threading.Event | None] = []
    entered, release = make_gate()

    def _abandoned_list(*, on_update=None, cancel_event=None):
        worker_tids.append(threading.get_ident())
        cancel_events.append(cancel_event)
        entered.set()
        release.wait(3.0)
        if on_update is not None:
            on_update([cam1])
        raise RuntimeError("error emitted after dialog destruction")

    monkeypatch.setattr(discovery_mod, "VIMBA_AVAILABLE", True)
    monkeypatch.setattr(discovery_mod.VimbaCam, "list_cameras", staticmethod(_abandoned_list))

    dialog = discovery_mod.CameraDiscoveryDialog()
    assert entered.wait(timeout=2.0)
    assert worker_tids and worker_tids[0] != gui_tid

    runners = [r for r in qapp.findChildren(TaskRunner) if r.worker_thread.objectName() == "CameraDiscovery"]
    assert len(runners) == 1
    runner = runners[0]
    destroyed_on_gui: dict[str, bool] = {}

    runner.worker.destroyed.connect(
        lambda *_a: destroyed_on_gui.__setitem__("worker", threading.get_ident() == gui_tid)
    )
    runner.worker_thread.destroyed.connect(
        lambda *_a: destroyed_on_gui.__setitem__("thread", threading.get_ident() == gui_tid)
    )
    runner.destroyed.connect(lambda *_a: destroyed_on_gui.__setitem__("runner", threading.get_ident() == gui_tid))

    # Destroy the dialog directly while discovery is in-flight (temporary owner lifetime).
    dialog.deleteLater()
    qtbot.waitUntil(
        lambda: (
            qapp.processEvents(),
            QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete),
            not shiboken6.isValid(dialog),
        )[2],
        timeout=3000,
    )
    assert cancel_events[-1] is not None and cancel_events[-1].is_set()

    # Release worker so late update + exception emit after dialog C++ destruction.
    release.set()
    qtbot.waitUntil(
        lambda: (
            qapp.processEvents(),
            QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete),
            set(destroyed_on_gui.keys()) == {"worker", "thread", "runner"} and len(qapp.findChildren(TaskRunner)) == 0,
        )[2],
        timeout=3000,
    )
    assert destroyed_on_gui == {"worker": True, "thread": True, "runner": True}


def test_mainwindow_modal_exec_discovery_close_defers_vimba_exit_and_disables_action(
    qtbot, qapp, monkeypatch, tmp_path
):
    """Issue #291: Real modal dialog.exec() defers VmbSystem.__exit__, disables menu action, and cleans up on close."""
    window = build_test_mainwindow(qtbot, monkeypatch, settings_path=tmp_path / "prefs.ini")
    vmb_exited, observed, close_results, action_enabled_during_defer = threading.Event(), [], [], []
    cancel_events: list[threading.Event | None] = []
    entered, release = make_gate()
    window.vmb_instance = SimpleNamespace(__exit__=lambda *_a: vmb_exited.set())

    def _modal_list(*, on_update=None, cancel_event=None):
        cancel_events.append(cancel_event)
        entered.set()
        release.wait(3.0)
        observed.append((vmb_exited.is_set(), cancel_event.is_set() if cancel_event is not None else False))
        return []

    monkeypatch.setattr(discovery_mod, "VIMBA_AVAILABLE", True)
    monkeypatch.setattr(discovery_mod.VimbaCam, "list_cameras", staticmethod(_modal_list))

    driver = QTimer(window)
    driver.setInterval(5)

    def _drive_shutdown() -> None:
        if not entered.is_set():
            return
        driver.stop()
        close_results.append(window.close())
        action_enabled_during_defer.append(window.discover_cameras_action.isEnabled())
        release.set()

    driver.timeout.connect(_drive_shutdown)
    driver.start()
    try:
        window.camera_controller.show_camera_discovery_dialog()
    finally:
        driver.stop()
        release.set()

    qtbot.waitUntil(lambda: window.is_shutdown_complete(), timeout=3000)
    qtbot.waitUntil(
        lambda: (
            qapp.processEvents(),
            QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete),
            len(window.findChildren(discovery_mod.CameraDiscoveryDialog)) == 0
            and len(qapp.findChildren(TaskRunner)) == 0,
        )[2],
        timeout=3000,
    )
    assert close_results == [False]
    assert action_enabled_during_defer == [False]
    assert observed == [(False, True)]
    assert vmb_exited.is_set()
    assert not window.discover_cameras_action.isEnabled()
