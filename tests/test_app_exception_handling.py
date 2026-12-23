"""Regression tests for PR-04: thread-safe exception hooks, startup error surfacing,
AutoOpWorker deleted-panel guards, aboutToQuit safe-state fallback, and receiver-bound signal slots.
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import override

import pytest
import shiboken6
from PySide6.QtCore import QCoreApplication, QEvent, QObject, Signal
from PySide6.QtWidgets import QMessageBox

import app
from hardware.ct400 import CT400
from hardware.ct400_init_worker import CT400InitOutcome, CT400InitWorker
from hardware.ct400_types import Enable, LaserInput
from hardware.dummy_ct400 import DummyCT400
from hardware.piezo_init_worker import PiezoInitWorker
from hardware.simulated_camera import SimulatedCamera
from logic.config_model import AppConfig, CameraConfig
from logic.matlab_engine_manager import MatlabEngineState
from logic.scan_settings import ScanSettings
from logic.task_runner import BaseWorker, TaskRunner
from tests.qt_helpers import build_test_mainwindow, stub_message_boxes
from tools.qt_stall_stress_supervisor import _terminate_process_tree
from ui.camera_widgets import CameraPanel
from ui.plot_widgets import PlotWidget
from ui.plots import matlab_fig_export

REPO_ROOT = Path(__file__).resolve().parents[1]


def _run_bounded_python(script: str, *args: str, timeout: float = 30.0) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "QT_QPA_PLATFORM": "offscreen"}
    with subprocess.Popen(
        [sys.executable, "-c", script, *args],
        cwd=REPO_ROOT,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    ) as child:
        try:
            stdout, stderr = child.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            _terminate_process_tree(child)  # type: ignore[arg-type]
            stdout, stderr = child.communicate(timeout=10)
            pytest.fail(f"Subprocess timed out after {timeout}s:\nSTDOUT:\n{stdout}\nSTDERR:\n{stderr}")
        return subprocess.CompletedProcess(child.args, child.returncode, stdout, stderr)


def _drain_deferred_deletes(qapp) -> None:
    qapp.processEvents()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    qapp.processEvents()


# --- 1. Single bounded subprocess: off-GUI excepthook, AutoOpWorker deleted-panel, real modal, aboutToQuit ---


def test_global_exception_hook_workers_modal_deleted_panel_and_about_to_quit_in_subprocess(tmp_path):
    """Run all QApplication/excepthook/AutoOpWorker/aboutToQuit scenarios inside one isolated subprocess."""
    script = r"""
import logging, sys, threading
from pathlib import Path
from types import SimpleNamespace
from typing import override
from unittest.mock import patch
import shiboken6
from PySide6.QtCore import QCoreApplication, QEvent, QObject, QThread, QThreadPool, QTimer, Signal, Slot
from PySide6.QtWidgets import QApplication, QMessageBox
import app as iopanel_app
from logic.config_model import CameraConfig
from hardware.alignment_worker import AlignmentWorker, MappingSettings
from hardware.dummy_ct400 import DummyCT400
from hardware.simulated_camera import SimulatedCamera
from logic.pm5020_monitor import PM5020MonitorWorker
from logic.task_runner import TaskRunner
from ui import camera_widgets
from ui.camera_widgets import AutoOpWorker, CameraPanel

tmp_dir = Path(sys.argv[1])
qt_app = QApplication([])
iopanel_app.configure_qt_application(qt_app, "IOPanel Alignment Test")
orig_critical, gui_tid = QMessageBox.critical, threading.get_ident()

def _close_logger(lg):
    for h in list(lg.handlers):
        h.flush(); h.close()
    lg.handlers.clear()

# Scenario 1: AlignmentWorker unhandled fault marshals to GUI thread
align_log = tmp_dir / "alignment_crash.log"
align_logger = iopanel_app.setup_logger(logging.INFO, align_log, 1024 * 1024, 1)
sys.excepthook = iopanel_app.global_exception_hook
dialog_calls, safe_calls = [], []
QMessageBox.critical = staticmethod(lambda _p, t, txt, *_a, **_kw: (
    dialog_calls.append((QThread.currentThread() == qt_app.thread(), threading.get_ident() == gui_tid, t, txt)),
    qt_app.quit(), QMessageBox.StandardButton.Ok)[2])
iopanel_app.register_emergency_safe_state_hook(lambda: safe_calls.append(threading.get_ident()))
piezo = SimpleNamespace(VOLTS_PER_NM=0.001, port="COM_FAKE", get_min_voltage=lambda _a: 0.0,
    get_max_voltage=lambda _a: 75.0, get_voltage=lambda _a: 10.0, set_voltage=lambda _a, _v: None)
aw = AlignmentWorker(DummyCT400(), piezo, piezo)
aw.engine.finish_operation = lambda _s: (_ for _ in ()).throw(RuntimeError("Simulated AlignmentWorker fault"))
at = QThread()
aw.moveToThread(at)
aw.begin_operation()
at.started.connect(lambda: aw.run_mapping(MappingSettings(1550.0, 1.0, "mW", 1, -100, 100, 100, -100, 100, 100, 1, "left", 1)))
QTimer.singleShot(5000, qt_app.quit)
at.start(); qt_app.exec(); at.quit(); assert at.wait(3000)
iopanel_app.unregister_emergency_safe_state_hook()
assert len(dialog_calls) == 1 and dialog_calls[0][0] and dialog_calls[0][1]
assert "IOPanel Alignment Test" in dialog_calls[0][2] and "Fatal Error" not in dialog_calls[0][2]
assert "the application must close" not in dialog_calls[0][3].lower() and "Simulated AlignmentWorker fault" in dialog_calls[0][3]
assert len(safe_calls) == 1
_close_logger(align_logger)
assert "Unhandled exception occurred:" in align_log.read_text("utf-8") and "Simulated AlignmentWorker fault" in align_log.read_text("utf-8")

# Scenario 2: PM5020MonitorWorker.set_channels ValueError on TaskRunner QThread
pm_log = tmp_dir / "pm5020_crash.log"
pm_logger = iopanel_app.setup_logger(logging.INFO, pm_log, 1024 * 1024, 1)
pm_dialogs = []
QMessageBox.critical = staticmethod(lambda _p, t, txt, *_a, **_kw: (
    pm_dialogs.append((QThread.currentThread() == qt_app.thread(), threading.get_ident() == gui_tid, t, txt)),
    pm_task.stop(), QMessageBox.StandardButton.Ok)[2])
class Sender(QObject):
    sig = Signal(object)
pm_worker = PM5020MonitorWorker()
pm_task = TaskRunner(pm_worker, auto_start_run=False)
pm_task.stopped.connect(qt_app.quit)
sender = Sender()
sender.sig.connect(pm_worker.set_channels)
pm_task.start()
QTimer.singleShot(0, lambda: sender.sig.emit(["NOT_A_VALID_CHANNEL"]))
QTimer.singleShot(5000, qt_app.quit)
qt_app.exec(); pm_task.stop()
if shiboken6.isValid(pm_task.worker_thread) and pm_task.worker_thread.isRunning():
    assert pm_task.worker_thread.wait(3000)
qt_app.processEvents()
assert len(pm_dialogs) == 1 and pm_dialogs[0][0] and pm_dialogs[0][1] and "the application must close" not in pm_dialogs[0][3].lower()
_close_logger(pm_logger)
assert "Unhandled exception occurred:" in pm_log.read_text("utf-8") and "ValueError" in pm_log.read_text("utf-8")

# Scenario 3: AutoOpWorker against deleted CameraPanel (before start, mid-ok, mid-error)
hook_calls = []
sys.excepthook = lambda et, v, tb: (hook_calls.append((et, v)), iopanel_app.global_exception_hook(et, v, tb))
camera_widgets.time.sleep = lambda _s: None
CameraPanel._start_conversion_worker = lambda _self: None
pool = QThreadPool.globalInstance()
def del_panel(p):
    p.watchdog_timer.stop(); p.deleteLater(); qt_app.processEvents()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete); qt_app.processEvents()
    assert not shiboken6.isValid(p)
def mk_panel(i):
    p = CameraPanel(None, i, CameraConfig(identifier=i, enabled=True, name=i, backend="simulation"))
    p.watchdog_timer.stop(); return p

p1 = mk_panel("del-before"); del_panel(p1)
pool.start(AutoOpWorker(SimulatedCamera(identifier="del-before", width=8, height=8), "auto_exposure", p1))
assert pool.waitForDone(3000)

for op, fail in (("auto_exposure", False), ("auto_gain", True)):
    ident = f"del-mid-{op}"
    cam = SimulatedCamera(identifier=ident, width=8, height=8)
    ent, dlt = threading.Event(), threading.Event()
    if fail:
        cam.set_auto_gain_once = lambda e=ent, d=dlt: (e.set(), d.wait(3.0), (_ for _ in ()).throw(RuntimeError("auto gain fail")))[2]
    else:
        cam.set_auto_exposure_once = lambda e=ent, d=dlt: (e.set(), d.wait(3.0), True)[2]
        cam.get_exposure = lambda: 1234.0
    p = mk_panel(ident)
    pool.start(AutoOpWorker(cam, op, p))
    assert ent.wait(3.0); del_panel(p); dlt.set(); assert pool.waitForDone(3000)
assert hook_calls == [], f"AutoOpWorker leaked exception: {hook_calls!r}"

# Scenario 4: Real (un-monkeypatched) QMessageBox.critical from worker QThread
QMessageBox.critical, sys.excepthook = orig_critical, iopanel_app.global_exception_hook
class BoomWorker(QObject):
    @Slot()
    def run(self): raise RuntimeError("real modal worker failure")
bt, bw, saw_modal = QThread(), BoomWorker(), []
bw.moveToThread(bt); bt.started.connect(bw.run)
poll = QTimer(); poll.setInterval(1)
poll.timeout.connect(lambda: (m := QApplication.activeModalWidget()) is not None and (saw_modal.append(type(m).__name__), m.done(0), qt_app.quit()))
poll.start(); QTimer.singleShot(4000, qt_app.quit)
bt.start(); qt_app.exec(); poll.stop(); bt.quit(); assert bt.wait(3000)
assert saw_modal == ["QMessageBox"], saw_modal

# Scenario 5: aboutToQuit runs emergency_hardware_safe_state() iff _shutdown_complete is False
ini = tmp_dir / "sim.ini"
ini.write_text("[Instruments]\nct400_backend = simulation\n", encoding="utf-8")
quit_calls = []
for already_closed, expected in ((False, ["emergency"]), (True, [])):
    quit_calls.clear()
    class FakeWindow:
        def __init__(self, *_a, **_kw):
            self._shutdown_complete = already_closed
            self.log_file = None
            self.config_path = None
            self.matlab_engine_manager = SimpleNamespace(schedule_prewarm=lambda: None)
        def configure_log_paths(self, *, log_file=None, config_path=None):
            self.log_file, self.config_path = log_file, config_path
        def show(self): pass
        def is_shutdown_complete(self) -> bool:
            return self._shutdown_complete
        def emergency_hardware_safe_state(self):
            quit_calls.append("emergency"); return True
    QTimer.singleShot(0, lambda: qt_app.exit(0))
    with (
        patch.object(sys, "argv", ["app.py", "--config", str(ini), "--log-file", str(tmp_dir / "quit.log")]),
        patch.object(iopanel_app, "QApplication", return_value=qt_app),
        patch.object(iopanel_app, "MainWindow", FakeWindow),
        patch.object(iopanel_app, "configure_qt_application"),
        patch.object(iopanel_app, "install_log_handler"),
    ):
        assert iopanel_app.main() == 0 and quit_calls == expected
sys.excepthook = sys.__excepthook__
print("BATCHED_EXCEPTION_HOOK_SUBPROCESS_OK")
"""
    res = _run_bounded_python(script, str(tmp_path))
    assert res.returncode == 0, f"RC={res.returncode}\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
    assert "BATCHED_EXCEPTION_HOOK_SUBPROCESS_OK" in res.stdout and "Cannot create a QWidget" not in res.stderr


# --- 2. Startup exception surfacing, configure_qt_application, threading hook, reentrancy guard ---


def test_app_main_logs_and_invokes_hook_on_startup_exception(tmp_path, monkeypatch):
    ini = tmp_path / "sim.ini"
    ini.write_text("[Instruments]\nct400_backend = simulation\n", encoding="utf-8")
    log_file = tmp_path / "startup_boom.log"
    hook_calls: list[tuple[object, object, object]] = []
    lab_logger = logging.getLogger("LabApp")
    orig_handlers, orig_level = list(lab_logger.handlers), lab_logger.level
    orig_sys_hook, orig_thread_hook = sys.excepthook, threading.excepthook

    class CrashingMainWindow:
        def __init__(self, *_a, **_kw):
            raise RuntimeError("SIMULATED_STARTUP_MAINWINDOW_BOOM")

    lab_logger.handlers.clear()
    try:
        monkeypatch.setattr(sys, "argv", ["app.py", "--config", str(ini), "--log-file", str(log_file)])
        monkeypatch.setattr(app, "QApplication", lambda _argv: SimpleNamespace(aboutToQuit=SimpleNamespace()))
        monkeypatch.setattr(app, "configure_qt_application", lambda *_a, **_kw: None)
        monkeypatch.setattr(app, "install_log_handler", lambda _logger: None)
        monkeypatch.setattr(app, "MainWindow", CrashingMainWindow)
        monkeypatch.setattr(app, "global_exception_hook", lambda *exc_args: hook_calls.append(exc_args))
        rc = app.main()
        assert sys.excepthook is app.global_exception_hook and threading.excepthook is app.threading_exception_hook
    finally:
        sys.excepthook, threading.excepthook = orig_sys_hook, orig_thread_hook
        for h in list(lab_logger.handlers):
            h.flush()
            h.close()
        lab_logger.handlers[:] = orig_handlers
        lab_logger.setLevel(orig_level)

    assert rc == 1 and len(hook_calls) == 1 and hook_calls[0][0] is RuntimeError
    assert "SIMULATED_STARTUP_MAINWINDOW_BOOM" in str(hook_calls[0][1])
    log_text = log_file.read_text(encoding="utf-8")
    assert "Unhandled exception during application startup or execution:" in log_text
    assert "SIMULATED_STARTUP_MAINWINDOW_BOOM" in log_text


def test_configure_qt_application_honors_app_name_and_preserves_qsettings_identity(qapp, monkeypatch):
    monkeypatch.setattr(app, "install_application_fonts", lambda _qt_app: None)
    orig = (qapp.applicationDisplayName(), qapp.applicationName(), qapp.organizationName())
    try:
        app.configure_qt_application(qapp, "Custom Photonics Rig")
        assert (qapp.applicationDisplayName(), qapp.applicationName(), qapp.organizationName()) == (
            "Custom Photonics Rig",
            app.APP_NAME,
            "IOPLab",
        )
        app.configure_qt_application(qapp, "   ")
        assert qapp.applicationDisplayName() == app.APP_NAME
    finally:
        qapp.setApplicationDisplayName(orig[0])
        qapp.setApplicationName(orig[1])
        qapp.setOrganizationName(orig[2])


def test_threading_excepthook_and_reentrancy_guard(qtbot, qapp, monkeypatch, caplog):
    gui_tid = threading.get_ident()
    dialog_calls, safe_calls, default_calls = [], [], []
    monkeypatch.setattr(
        app.QMessageBox,
        "critical",
        lambda _p, t, txt, *_a, **_kw: (
            dialog_calls.append((threading.get_ident() == gui_tid, t, txt)),
            QMessageBox.StandardButton.Ok,
        )[1],
    )
    monkeypatch.setattr(threading, "__excepthook__", lambda args: default_calls.append(args.exc_type))
    monkeypatch.setattr(threading, "excepthook", app.threading_exception_hook)
    emergency_cb = lambda: safe_calls.append(threading.get_ident())
    app.register_emergency_safe_state_hook(emergency_cb)
    try:
        with caplog.at_level(logging.CRITICAL, logger="LabApp"):
            t_err = threading.Thread(
                target=lambda: (_ for _ in ()).throw(RuntimeError("python worker thread boom")), name="bg-test-thread"
            )
            t_err.start()
            t_err.join(timeout=3.0)
            assert not t_err.is_alive()
            qtbot.waitUntil(lambda: len(dialog_calls) == 1, timeout=3000)
        assert dialog_calls[0][0] is True and "bg-test-thread" in dialog_calls[0][2]
        assert "python worker thread boom" in dialog_calls[0][2] and len(safe_calls) == 1
        assert default_calls == [RuntimeError] and any("bg-test-thread" in r.getMessage() for r in caplog.records)

        dialog_calls.clear()
        safe_calls.clear()
        default_calls.clear()
        t_exit = threading.Thread(target=lambda: (_ for _ in ()).throw(SystemExit(0)), name="sys-exit-thread")
        t_exit.start()
        t_exit.join(timeout=3.0)
        qapp.processEvents()
        assert dialog_calls == [] and safe_calls == [] and default_calls == []

        kb = SimpleNamespace(
            exc_type=KeyboardInterrupt,
            exc_value=KeyboardInterrupt(),
            exc_traceback=None,
            thread=threading.current_thread(),
        )
        app.threading_exception_hook(kb)  # type: ignore[arg-type]
        qapp.processEvents()
        assert dialog_calls == [] and safe_calls == [] and default_calls == [KeyboardInterrupt]
    finally:
        app.unregister_emergency_safe_state_hook(emergency_cb)

    stderr_calls, hook_runs = [], []
    monkeypatch.setattr(sys, "__excepthook__", lambda _t, val, _tb: stderr_calls.append(str(val)))

    def recursive_hook():
        hook_runs.append("entered")
        app.global_exception_hook(RuntimeError, RuntimeError("inner recursive error"), None)

    app.register_emergency_safe_state_hook(recursive_hook)
    try:
        for label in ("outer error", "second outer error"):
            hook_runs.clear()
            dialog_calls.clear()
            stderr_calls.clear()
            app.global_exception_hook(RuntimeError, RuntimeError(label), None)
            assert hook_runs == ["entered"] and len(dialog_calls) == 1
            assert stderr_calls == ["inner recursive error", label]
    finally:
        app.unregister_emergency_safe_state_hook(recursive_hook)


# --- 3. Live MainWindow emergency safe-state & receiver-bound slots + deleted auto-disconnect ---


def test_emergency_safe_state_and_live_receiver_bound_init_slots(qtbot, monkeypatch, tmp_path):
    """Single MainWindow verifying GUI-thread status_updated, live piezo/task slots, and off-GUI emergency disable."""
    config = AppConfig.from_ini_dict(
        {
            "Instruments": {"ct400_backend": "simulation"},
            "ScanDefaults": {
                "laser_power": "-10.0",
                "power_unit": "dBm",
                "safe_parking_wavelength": "1310.0",
                "min_wavelength_nm": "1260.0",
                "max_wavelength_nm": "1360.0",
                "start_wavelength_nm": "1280.0",
                "end_wavelength_nm": "1340.0",
            },
            "HistogramDefaults": {"wavelength_nm": "1310.0"},
        }
    )
    window = build_test_mainwindow(qtbot, monkeypatch, config=config, settings_path=tmp_path / "prefs.ini")

    gui_tid, observed_tids = threading.get_ident(), []
    release_worker, status_emitted = threading.Event(), threading.Event()

    class ControlledCT400InitWorker(CT400InitWorker):
        @override
        def run(self) -> None:
            self.status_updated.emit("CONNECTING", "Starting simulated init")
            status_emitted.set()
            release_worker.wait(timeout=3.0)
            self.initialization_completed.emit(CT400InitOutcome(DummyCT400(), "SIMULATED", "Simulated CT400 ready"))
            self.finished.emit()

    from hardware import ct400_init_worker as ct400_init_worker_module

    monkeypatch.setattr(ct400_init_worker_module, "CT400InitWorker", ControlledCT400InitWorker)
    window.ct400_controller.attempt_status.connect(lambda *_a: observed_tids.append(threading.get_ident()))
    window.ct400_controller.init_coordinator.init_ct400_lazy()
    assert status_emitted.wait(timeout=3.0)
    qtbot.waitUntil(lambda: len(observed_tids) == 1, timeout=3000)
    assert observed_tids == [gui_tid]
    release_worker.set()
    qtbot.waitUntil(lambda: window.ct400_task is None and not window.services.init_tasks.has_active, timeout=3000)

    task = TaskRunner(BaseWorker())
    window.shutdown_orchestrator.track_init_task(task)
    assert window.services.init_tasks.contains(task)
    task.worker_thread.finished.emit()
    assert not window.services.init_tasks.contains(task)
    task.deleteLater()

    monkeypatch.setattr(
        PiezoInitWorker, "run", lambda self: (self.piezos_initialized.emit(None, None), self.finished.emit())
    )
    window.piezo_alignment_controller.init_piezos_lazy()
    assert window.piezo_task is not None
    qtbot.waitUntil(lambda: window.piezo_task is None and not window.services.init_tasks.has_active, timeout=3000)

    class FakePhysicalCT400(CT400):
        def __init__(self):
            self.handle, self.disable_calls = 42, []

        @override
        def cmd_laser(self, laser_input, enable, wavelength, power):
            self.disable_calls.append((laser_input, enable, wavelength, power))

        @override
        def close(self):
            self.handle = None

    device = FakePhysicalCT400()
    window.ct400_device = device
    window.is_ct400_connected_state = True
    window.ct400_controller.set_fsm_field("connection_configured", True)
    window.ct400_controller.set_fsm_field("cleanup_laser_input", LaserInput.LI_1)
    failing_hook = lambda: (_ for _ in ()).throw(RuntimeError("earlier hook failed"))
    app.register_emergency_safe_state_hook(failing_hook)
    app.register_emergency_safe_state_hook(window.emergency_hardware_safe_state)
    monkeypatch.setattr(sys, "__excepthook__", lambda *_a: None)
    stub_message_boxes(monkeypatch)
    try:
        bg = threading.Thread(target=lambda: app.global_exception_hook(RuntimeError, RuntimeError("bg crash"), None))
        bg.start()
        bg.join(timeout=3.0)
        assert not bg.is_alive() and len(device.disable_calls) == 1
        li, en, wl, p_mw = device.disable_calls[0]
        assert (
            li is LaserInput.LI_1
            and en is Enable.DISABLE
            and wl == pytest.approx(1310.0)
            and p_mw == pytest.approx(0.1)
        )

        device.disable_calls.clear()
        window.shutdown_coordinator.shutdown_complete = True
        assert window.emergency_hardware_safe_state() is False and device.disable_calls == []
        window.shutdown_coordinator.shutdown_complete = False
        sim = DummyCT400()
        window.ct400_device = sim
        assert window.emergency_hardware_safe_state() is False and sim.cmd_laser_calls == []
        window.ct400_device = None
    finally:
        app.unregister_emergency_safe_state_hook(failing_hook)
        app.unregister_emergency_safe_state_hook(window.emergency_hardware_safe_state)


def test_deleted_mainwindow_and_plotwidget_receiver_bound_slots_auto_disconnect(qtbot, qapp, monkeypatch, tmp_path):
    """All replaced status_updated / worker_thread.finished slots auto-disconnect cleanly on receiver deletion."""

    class FakeThread(QObject):
        started = Signal()
        finished = Signal()

        def __init__(self, _parent=None):
            super().__init__()

        isRunning = lambda self: False
        start = quit = lambda self: None

    class FakeTask:
        def __init__(self, worker):
            self.worker, self.worker_thread = worker, FakeThread()

        start = lambda self: None

    from hardware import camera as camera_module
    from ui import ct400_init_coordinator as ct400_init_coord_module
    from ui.shell import camera_controller as camera_ctrl_module
    from ui.shell import piezo_alignment_controller as piezo_ctrl_module

    monkeypatch.setattr(ct400_init_coord_module, "TaskRunner", FakeTask)
    monkeypatch.setattr(piezo_ctrl_module, "TaskRunner", FakeTask)
    monkeypatch.setattr(camera_ctrl_module, "TaskRunner", FakeTask)
    monkeypatch.setattr(camera_module, "VIMBA_AVAILABLE", True)
    monkeypatch.setattr(camera_module, "VmbSystem", SimpleNamespace(get_instance=lambda: None))
    monkeypatch.setattr(CameraPanel, "_start_conversion_worker", lambda _p: None)

    window = build_test_mainwindow(
        qtbot,
        monkeypatch,
        settings_path=tmp_path / "deleted.ini",
        stub_vimba=False,
        register_qtbot=False,
    )
    window.ct400_controller.init_coordinator.init_ct400_lazy()
    window.piezo_alignment_controller.init_piezos_lazy()
    window.camera_controller.start_vimbasystem()
    ct_task, pz_task, vimba_task = window.ct400_task, window.piezo_task, window.camera_controller.vimba_init_task
    assert ct_task is not None and pz_task is not None and vimba_task is not None

    panel = window.camera_controller.create_camera_panel(
        None, CameraConfig(identifier="cam-del", enabled=True, name="cam-del", backend="simulation")
    )
    cam = SimulatedCamera(identifier="cam-del", width=8, height=8)
    panel.set_camera(cam)
    window.camera_panels["cam-del"] = panel
    window.cameras.append(cam)
    window.camera_controller.request_camera_recovery("cam-del")
    recovery_task = window.camera_controller.camera_recovery_tasks["cam-del"]

    window.services.init_tasks.clear()
    window.camera_controller.camera_recovery_tasks.clear()
    window.close()
    qtbot.waitUntil(window.is_shutdown_complete, timeout=3000)
    window.deleteLater()
    _drain_deferred_deletes(qapp)
    assert not shiboken6.isValid(window)

    ct_task.worker.status_updated.emit("UNAVAILABLE", "late status after delete")  # type: ignore[attr-defined]
    for t in (ct_task, pz_task, vimba_task, recovery_task):
        t.worker_thread.finished.emit()
    qapp.processEvents()

    class FakeMatlabWorker(QObject):
        finished_saving = Signal(str, bool, str)
        engine_unhealthy = Signal(str)

        def __init__(self, **_kw):
            super().__init__()

        @override
        def moveToThread(self, _t):
            return True

    monkeypatch.setattr(matlab_fig_export, "QThread", FakeThread)
    monkeypatch.setattr(matlab_fig_export, "MatlabSaveWorker", FakeMatlabWorker)
    monkeypatch.setattr(matlab_fig_export, "retire_worker_on_thread_finish", lambda *_a, **_kw: None)
    monkeypatch.setattr(matlab_fig_export.QMetaObject, "invokeMethod", lambda *_a, **_kw: True)

    plot = PlotWidget(ScanSettings())
    plot.matlab_engine_manager._engine = object()
    plot.matlab_engine_manager._set_state(MatlabEngineState.READY)
    plot.matlab_controller.pending_fig = ("{}", str(tmp_path / "out.fig"), "Title", "X", "Y")
    plot.matlab_controller.start_pending()
    fake_fig_thread = plot.matlab_save_thread
    assert isinstance(fake_fig_thread, FakeThread)

    plot.matlab_save_thread = plot.matlab_save_worker = plot.matlab_controller.fig_engine_lease = None
    plot.matlab_engine_manager.reset_for_test_reuse(available=False)
    plot.close()
    plot.deleteLater()
    _drain_deferred_deletes(qapp)
    assert not shiboken6.isValid(plot)
    fake_fig_thread.finished.emit()
    qapp.processEvents()
