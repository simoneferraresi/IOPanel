"""Regression tests for PR-04: thread-safe exception hooks, startup error surfacing,
AutoOpWorker deleted-panel guards, and receiver-bound signal slots.

All standalone QApplication/excepthook lifecycle checks run in bounded,
driver-free subprocesses per AGENTS.md and docs/qt-test-lifecycle-guidelines.md.
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
import shiboken6
from PySide6.QtCore import QCoreApplication, QEvent, QObject, QSettings, Signal
from PySide6.QtWidgets import QMessageBox

import app
from app_settings import AppSettings
from config_model import AppConfig, CameraConfig
from hardware.ct400 import CT400
from hardware.ct400_init_worker import CT400InitOutcome, CT400InitWorker
from hardware.ct400_types import Enable, LaserInput
from hardware.dummy_ct400 import DummyCT400
from hardware.piezo_init_worker import PiezoInitWorker
from hardware.simulated_camera import SimulatedCamera
from logic.matlab_engine_manager import MatlabEngineState
from logic.scan_settings import ScanSettings
from logic.task_runner import BaseWorker, TaskRunner
from tools.qt_stall_stress_supervisor import _terminate_process_tree
from ui import main_window as main_window_module
from ui import plot_widgets as plot_widgets_module
from ui.camera_widgets import CameraPanel
from ui.main_window import MainWindow
from ui.plot_widgets import PlotWidget

REPO_ROOT = Path(__file__).resolve().parents[1]


def _run_bounded_python(script: str, *args: str, timeout: float = 30.0) -> subprocess.CompletedProcess[str]:
    """Run an isolated driver-free Qt subprocess with explicit process-tree reaping on timeout."""
    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["QT_QPA_PLATFORM"] = "offscreen"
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
            _terminate_process_tree(child)
            stdout, stderr = child.communicate(timeout=10)
            pytest.fail(f"Subprocess timed out after {timeout}s:\nSTDOUT:\n{stdout}\nSTDERR:\n{stderr}")
        return subprocess.CompletedProcess(
            args=[sys.executable, "-c", script, *args],
            returncode=child.returncode,
            stdout=stdout,
            stderr=stderr,
        )


def _drain_deferred_deletes(qapp) -> None:
    qapp.processEvents()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    qapp.processEvents()


def _make_isolated_window(qtbot, monkeypatch, tmp_path: Path, config: AppConfig | None = None) -> MainWindow:
    monkeypatch.setattr(MainWindow, "_begin_lazy_init", lambda _self: None)
    cfg = config if config is not None else AppConfig.from_ini_dict({"Instruments": {"ct400_backend": "simulation"}})
    settings = AppSettings(QSettings(str(tmp_path / "prefs.ini"), QSettings.Format.IniFormat))
    window = MainWindow(cfg, settings=settings)
    qtbot.addWidget(window)
    return window


# ---------------------------------------------------------------------------
# 1. Bounded subprocess tests for global_exception_hook off-GUI marshaling
#    and AutoOpWorker.run() deleted-panel safety (IOP-007 / NEW-001)
# ---------------------------------------------------------------------------


def test_global_exception_hook_alignment_worker_marshals_to_gui_thread(tmp_path):
    """Unhandled exception inside real AlignmentWorker.run_mapping on a worker QThread
    logs traceback, invokes safe-state hook, marshals alert onto GUI thread, and exits 0.
    """
    log_path = tmp_path / "alignment_crash.log"
    script = r"""
import logging
import sys
import threading
from pathlib import Path
from PySide6.QtCore import QThread, QTimer
from PySide6.QtWidgets import QApplication, QMessageBox
import app as iopanel_app
from hardware.alignment_worker import AlignmentWorker, MappingSettings
from hardware.dummy_ct400 import DummyCT400

log_path = Path(sys.argv[1])
logger = iopanel_app.setup_logger(logging.INFO, log_path, 1024 * 1024, 1)
qt_app = QApplication([])
iopanel_app.configure_qt_application(qt_app, "IOPanel Alignment Test")
sys.excepthook = iopanel_app.global_exception_hook

gui_tid = threading.get_ident()
dialog_calls = []
safe_state_calls = []

def spy_critical(parent, title, text, *args, **kwargs):
    dialog_calls.append(
        (
            QThread.currentThread() == qt_app.thread(),
            threading.get_ident() == gui_tid,
            title,
            text,
        )
    )
    qt_app.quit()
    return QMessageBox.StandardButton.Ok

QMessageBox.critical = staticmethod(spy_critical)
iopanel_app.register_emergency_safe_state_hook(lambda: safe_state_calls.append(threading.get_ident()))

class StubPiezo:
    VOLTS_PER_NM = 0.001
    port = "COM_FAKE"
    def get_min_voltage(self, _a): return 0.0
    def get_max_voltage(self, _a): return 75.0
    def get_voltage(self, _a): return 10.0
    def set_voltage(self, _a, _v): return None

ct400 = DummyCT400()
piezo = StubPiezo()
worker = AlignmentWorker(ct400, piezo, piezo)

def exploding_finish(_settings):
    raise RuntimeError("Simulated unhandled fault in AlignmentWorker._finish_operation")

worker._finish_operation = exploding_finish
thread = QThread()
worker.moveToThread(thread)
settings = MappingSettings(1550.0, 1.0, "mW", 1, -100, 100, 100, -100, 100, 100, 1, "left", 1)
worker.begin_operation()
thread.started.connect(lambda: worker.run_mapping(settings))
QTimer.singleShot(5000, qt_app.quit)
thread.start()
qt_app.exec()

thread.quit()
assert thread.wait(3000), "Alignment worker QThread did not stop cleanly"
sys.excepthook = sys.__excepthook__
iopanel_app.unregister_emergency_safe_state_hook()

assert len(dialog_calls) == 1, f"Expected 1 GUI dialog call, got {dialog_calls!r}"
on_gui_qthread, on_gui_tid, title, text = dialog_calls[0]
assert on_gui_qthread and on_gui_tid, f"Dialog ran off GUI thread: {dialog_calls[0]!r}"
assert "IOPanel Alignment Test" in title, title
assert "Fatal Error" not in title, title
assert "the application must close" not in text.lower(), text
assert "Simulated unhandled fault in AlignmentWorker._finish_operation" in text, text
assert len(safe_state_calls) == 1, safe_state_calls
for handler in list(logger.handlers):
    handler.flush()
    handler.close()
log_text = log_path.read_text(encoding="utf-8")
assert "Unhandled exception occurred:" in log_text, log_text
assert "Simulated unhandled fault in AlignmentWorker._finish_operation" in log_text, log_text
print("ALIGNMENT_SUBPROCESS_OK")
"""
    result = _run_bounded_python(script, str(log_path))
    assert result.returncode == 0, f"RC={result.returncode}\nSTDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"
    assert "ALIGNMENT_SUBPROCESS_OK" in result.stdout
    assert "Cannot create a QWidget" not in result.stderr


def test_global_exception_hook_pm5020_worker_marshals_to_gui_thread(tmp_path):
    """Unhandled ValueError inside real PM5020MonitorWorker.set_channels on a TaskRunner
    QThread logs cleanly, marshals GUI alert safely, and exits 0 (no 0xC0000005).
    """
    log_path = tmp_path / "pm5020_crash.log"
    script = r"""
import logging
import sys
import threading
from pathlib import Path
import shiboken6
from PySide6.QtCore import QObject, QThread, QTimer, Signal
from PySide6.QtWidgets import QApplication, QMessageBox
import app as iopanel_app
from logic.pm5020_monitor import PM5020MonitorWorker
from logic.task_runner import TaskRunner

log_path = Path(sys.argv[1])
logger = iopanel_app.setup_logger(logging.INFO, log_path, 1024 * 1024, 1)
qt_app = QApplication([])
sys.excepthook = iopanel_app.global_exception_hook

gui_tid = threading.get_ident()
dialog_calls = []

def spy_critical(parent, title, text, *args, **kwargs):
    dialog_calls.append((QThread.currentThread() == qt_app.thread(), threading.get_ident() == gui_tid, title, text))
    task.stop()
    return QMessageBox.StandardButton.Ok

QMessageBox.critical = staticmethod(spy_critical)

class Sender(QObject):
    sig = Signal(object)

worker = PM5020MonitorWorker()
task = TaskRunner(worker, auto_start_run=False)
task.stopped.connect(qt_app.quit)
sender = Sender()
sender.sig.connect(worker.set_channels)
task.start()
QTimer.singleShot(30, lambda: sender.sig.emit(["NOT_A_VALID_CHANNEL"]))
QTimer.singleShot(5000, qt_app.quit)
qt_app.exec()

task.stop()
if shiboken6.isValid(task.worker_thread) and task.worker_thread.isRunning():
    assert task.worker_thread.wait(3000)
qt_app.processEvents()
sys.excepthook = sys.__excepthook__

assert len(dialog_calls) == 1, f"Expected 1 GUI dialog call, got {dialog_calls!r}"
assert dialog_calls[0][0] and dialog_calls[0][1], dialog_calls[0]
assert "the application must close" not in dialog_calls[0][3].lower()
for handler in list(logger.handlers):
    handler.flush()
    handler.close()
log_text = log_path.read_text(encoding="utf-8")
assert "Unhandled exception occurred:" in log_text, log_text
assert "ValueError" in log_text, log_text
print("PM5020_SUBPROCESS_OK")
"""
    result = _run_bounded_python(script, str(log_path))
    assert result.returncode == 0, f"RC={result.returncode}\nSTDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"
    assert "PM5020_SUBPROCESS_OK" in result.stdout
    assert "Cannot create a QWidget" not in result.stderr


def test_global_exception_hook_real_qmessagebox_from_worker_qthread_exits_cleanly():
    """Real (un-monkeypatched) QMessageBox.critical marshaled from a worker QThread
    opens on the GUI thread without Qt fatal abort and closes cleanly on app.quit().
    """
    script = r"""
import sys
from PySide6.QtCore import QObject, QThread, QTimer, Slot
from PySide6.QtWidgets import QApplication
import app as iopanel_app

qt_app = QApplication([])
sys.excepthook = iopanel_app.global_exception_hook

class BoomWorker(QObject):
    @Slot()
    def run(self):
        raise RuntimeError("real modal worker failure")

thread = QThread()
worker = BoomWorker()
worker.moveToThread(thread)
thread.started.connect(worker.run)

saw_modal = []
def check_and_quit():
    modal = QApplication.activeModalWidget()
    if modal is not None:
        saw_modal.append(type(modal).__name__)
        qt_app.quit()

poll = QTimer()
poll.setInterval(25)
poll.timeout.connect(check_and_quit)
poll.start()
QTimer.singleShot(4000, qt_app.quit)

thread.start()
qt_app.exec()
poll.stop()
thread.quit()
assert thread.wait(3000)
sys.excepthook = sys.__excepthook__
assert saw_modal == ["QMessageBox"], f"Expected real QMessageBox on GUI thread, got {saw_modal!r}"
print("REAL_MODAL_SUBPROCESS_OK")
"""
    result = _run_bounded_python(script)
    assert result.returncode == 0, f"RC={result.returncode}\nSTDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"
    assert "REAL_MODAL_SUBPROCESS_OK" in result.stdout
    assert "Cannot create a QWidget" not in result.stderr


def test_auto_op_worker_against_deleted_camera_panel_never_leaks_exception():
    """NEW-001: AutoOpWorker.run() against a CameraPanel deleted before start or
    mid-execution (success and error paths) never leaks RuntimeError into excepthook.
    """
    script = r"""
import sys
import threading
import time
import shiboken6
from PySide6.QtCore import QCoreApplication, QEvent, QThreadPool
from PySide6.QtWidgets import QApplication
import app as iopanel_app
from config_model import CameraConfig
from hardware.simulated_camera import SimulatedCamera
from ui import camera_widgets
from ui.camera_widgets import AutoOpWorker, CameraPanel

qt_app = QApplication([])
hook_calls = []
def spy_hook(exctype, value, tb):
    hook_calls.append((exctype, value))
    iopanel_app.global_exception_hook(exctype, value, tb)
sys.excepthook = spy_hook

camera_widgets.time.sleep = lambda _s: None

def make_and_delete_panel(name: str) -> CameraPanel:
    cfg = CameraConfig(identifier=name, enabled=True, name=name, backend="simulation")
    panel = CameraPanel(None, name, cfg)
    panel.watchdog_timer.stop()
    panel.close()
    qt_app.processEvents()
    deadline = time.monotonic() + 3.0
    while not panel._conversion_shutdown_complete and time.monotonic() < deadline:
        qt_app.processEvents()
        time.sleep(0.01)
    panel.deleteLater()
    qt_app.processEvents()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    qt_app.processEvents()
    assert not shiboken6.isValid(panel)
    return panel

pool = QThreadPool.globalInstance()

# Case 1: Panel already deleted before AutoOpWorker starts on QThreadPool.
cam1 = SimulatedCamera(identifier="del-before", width=8, height=8)
dead_panel = make_and_delete_panel("del-before")
pool.start(AutoOpWorker(cam1, "auto_exposure", dead_panel))
assert pool.waitForDone(3000)

# Case 2: Panel deleted mid-run on success path (hits try + finally).
cam2 = SimulatedCamera(identifier="del-mid-ok", width=8, height=8)
entered_ok = threading.Event()
deleted_ok = threading.Event()
def slow_auto_exp():
    entered_ok.set()
    deleted_ok.wait(3.0)
    return True
cam2.set_auto_exposure_once = slow_auto_exp
cam2.get_exposure = lambda: 1234.0

cfg2 = CameraConfig(identifier="del-mid-ok", enabled=True, name="del-mid-ok", backend="simulation")
panel2 = CameraPanel(None, "del-mid-ok", cfg2)
panel2.watchdog_timer.stop()
pool.start(AutoOpWorker(cam2, "auto_exposure", panel2))
assert entered_ok.wait(3.0)
panel2.close()
deadline = time.monotonic() + 3.0
while not panel2._conversion_shutdown_complete and time.monotonic() < deadline:
    qt_app.processEvents()
    time.sleep(0.01)
panel2.deleteLater()
qt_app.processEvents()
QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
qt_app.processEvents()
assert not shiboken6.isValid(panel2)
deleted_ok.set()
assert pool.waitForDone(3000)

# Case 3: Panel deleted mid-run on error path (hits except + finally).
cam3 = SimulatedCamera(identifier="del-mid-err", width=8, height=8)
entered_err = threading.Event()
deleted_err = threading.Event()
def fail_auto_gain():
    entered_err.set()
    deleted_err.wait(3.0)
    raise RuntimeError("injected auto gain failure")
cam3.set_auto_gain_once = fail_auto_gain

cfg3 = CameraConfig(identifier="del-mid-err", enabled=True, name="del-mid-err", backend="simulation")
panel3 = CameraPanel(None, "del-mid-err", cfg3)
panel3.watchdog_timer.stop()
pool.start(AutoOpWorker(cam3, "auto_gain", panel3))
assert entered_err.wait(3.0)
panel3.close()
deadline = time.monotonic() + 3.0
while not panel3._conversion_shutdown_complete and time.monotonic() < deadline:
    qt_app.processEvents()
    time.sleep(0.01)
panel3.deleteLater()
qt_app.processEvents()
QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
qt_app.processEvents()
assert not shiboken6.isValid(panel3)
deleted_err.set()
assert pool.waitForDone(3000)

sys.excepthook = sys.__excepthook__
assert hook_calls == [], f"AutoOpWorker leaked exception to global_exception_hook: {hook_calls!r}"
print("AUTO_OP_DELETED_PANEL_OK")
"""
    result = _run_bounded_python(script)
    assert result.returncode == 0, f"RC={result.returncode}\nSTDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"
    assert "AUTO_OP_DELETED_PANEL_OK" in result.stdout


# ---------------------------------------------------------------------------
# 2. Startup exception logging + global_exception_hook invocation in app.main()
#    and aboutToQuit emergency fallback (IOP-026 / BLIND-020)
# ---------------------------------------------------------------------------


def test_app_main_logs_and_invokes_hook_on_startup_exception(tmp_path, monkeypatch):
    ini = tmp_path / "sim.ini"
    ini.write_text("[Instruments]\nct400_backend = simulation\n", encoding="utf-8")
    log_file = tmp_path / "startup_boom.log"

    hook_calls: list[tuple[object, object, object]] = []
    lab_logger = logging.getLogger("LabApp")
    orig_handlers = list(lab_logger.handlers)
    orig_level = lab_logger.level
    orig_sys_hook = sys.excepthook
    orig_thread_hook = threading.excepthook

    class CrashingMainWindow:
        def __init__(self, *args, **kwargs):
            raise RuntimeError("SIMULATED_STARTUP_MAINWINDOW_BOOM")

    lab_logger.handlers.clear()
    try:
        monkeypatch.setattr(sys, "argv", ["app.py", "--config", str(ini), "--log-file", str(log_file)])
        monkeypatch.setattr(app, "QApplication", lambda _argv: SimpleNamespace(aboutToQuit=SimpleNamespace()))
        monkeypatch.setattr(app, "configure_qt_application", lambda *_args, **_kwargs: None)
        monkeypatch.setattr(app, "install_log_handler", lambda _logger: None)
        monkeypatch.setattr(app, "MainWindow", CrashingMainWindow)
        monkeypatch.setattr(app, "global_exception_hook", lambda *exc_args: hook_calls.append(exc_args))

        rc = app.main()
        assert sys.excepthook is app.global_exception_hook
        assert threading.excepthook is app.threading_exception_hook
    finally:
        sys.excepthook = orig_sys_hook
        threading.excepthook = orig_thread_hook
        for handler in list(lab_logger.handlers):
            handler.flush()
            handler.close()
        lab_logger.handlers[:] = orig_handlers
        lab_logger.setLevel(orig_level)

    assert rc == 1
    assert len(hook_calls) == 1
    assert hook_calls[0][0] is RuntimeError
    assert "SIMULATED_STARTUP_MAINWINDOW_BOOM" in str(hook_calls[0][1])
    log_text = log_file.read_text(encoding="utf-8")
    assert "Unhandled exception during application startup or execution:" in log_text
    assert "SIMULATED_STARTUP_MAINWINDOW_BOOM" in log_text


def test_about_to_quit_runs_emergency_safe_state_only_when_shutdown_incomplete(tmp_path):
    """aboutToQuit triggers idempotent emergency_hardware_safe_state() if closeEvent did
    not complete (e.g. app.exit()), and skips it when _shutdown_complete is already True.
    """
    script = r"""
import sys
from pathlib import Path
from unittest.mock import patch
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication
import app as iopanel_app

tmp_dir = Path(sys.argv[1])
ini = tmp_dir / "sim.ini"
ini.write_text("[Instruments]\nct400_backend = simulation\n", encoding="utf-8")
log_file = tmp_dir / "quit.log"

qt_app = QApplication([])
calls = []

class FakeWindow:
    def __init__(self, *args, **kwargs):
        self._shutdown_complete = False
        self.log_console = type("LC", (), {"log_file": None})()
        self.matlab_engine_manager = type("MM", (), {"schedule_prewarm": lambda _self: None})()

    def show(self):
        pass

    def emergency_hardware_safe_state(self):
        calls.append("emergency")
        return True

# 1. Incomplete shutdown -> aboutToQuit must invoke emergency_hardware_safe_state().
QTimer.singleShot(25, lambda: qt_app.exit(0))
with (
    patch.object(sys, "argv", ["app.py", "--config", str(ini), "--log-file", str(log_file)]),
    patch.object(iopanel_app, "QApplication", return_value=qt_app),
    patch.object(iopanel_app, "MainWindow", FakeWindow),
    patch.object(iopanel_app, "configure_qt_application"),
    patch.object(iopanel_app, "install_log_handler"),
):
    rc1 = iopanel_app.main()

assert rc1 == 0, rc1
assert calls == ["emergency"], f"Expected emergency fallback on incomplete shutdown, got {calls!r}"

# 2. Already completed shutdown -> aboutToQuit must NOT re-invoke emergency_hardware_safe_state().
calls.clear()
class AlreadyClosedWindow(FakeWindow):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._shutdown_complete = True

QTimer.singleShot(25, lambda: qt_app.exit(0))
with (
    patch.object(sys, "argv", ["app.py", "--config", str(ini), "--log-file", str(log_file)]),
    patch.object(iopanel_app, "QApplication", return_value=qt_app),
    patch.object(iopanel_app, "MainWindow", AlreadyClosedWindow),
    patch.object(iopanel_app, "configure_qt_application"),
    patch.object(iopanel_app, "install_log_handler"),
):
    rc2 = iopanel_app.main()

sys.excepthook = sys.__excepthook__
assert rc2 == 0, rc2
assert calls == [], f"Expected idempotent no-op when already shut down, got {calls!r}"
print("ABOUT_TO_QUIT_FALLBACK_OK")
"""
    result = _run_bounded_python(script, str(tmp_path))
    assert result.returncode == 0, f"RC={result.returncode}\nSTDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"
    assert "ABOUT_TO_QUIT_FALLBACK_OK" in result.stdout


# ---------------------------------------------------------------------------
# 3. configure_qt_application honors app_name while preserving QSettings key
# ---------------------------------------------------------------------------


def test_configure_qt_application_honors_app_name_and_preserves_qsettings_identity(qapp, monkeypatch):
    monkeypatch.setattr(app, "install_application_fonts", lambda _qt_app: None)
    original_display_name = qapp.applicationDisplayName()
    original_app_name = qapp.applicationName()
    original_org_name = qapp.organizationName()
    try:
        app.configure_qt_application(qapp, "Custom Photonics Rig")
        assert qapp.applicationDisplayName() == "Custom Photonics Rig"
        assert qapp.applicationName() == app.APP_NAME
        assert qapp.organizationName() == "IOPLab"

        app.configure_qt_application(qapp, "   ")
        assert qapp.applicationDisplayName() == app.APP_NAME
    finally:
        qapp.setApplicationDisplayName(original_display_name)
        qapp.setApplicationName(original_app_name)
        qapp.setOrganizationName(original_org_name)


# ---------------------------------------------------------------------------
# 4. threading.excepthook, reentrancy guard, and emergency safe-state hooks
# ---------------------------------------------------------------------------


def test_threading_excepthook_logs_marshals_and_preserves_system_exit(qtbot, qapp, monkeypatch, caplog):
    gui_tid = threading.get_ident()
    dialog_calls: list[tuple[bool, str, str]] = []
    safe_state_calls: list[int] = []
    default_calls: list[object] = []

    def spy_critical(_parent, title, text, *_args, **_kwargs):
        dialog_calls.append((threading.get_ident() == gui_tid, title, text))
        return QMessageBox.StandardButton.Ok

    monkeypatch.setattr(app.QMessageBox, "critical", spy_critical)
    monkeypatch.setattr(threading, "__excepthook__", lambda args: default_calls.append(args.exc_type))
    monkeypatch.setattr(threading, "excepthook", app.threading_exception_hook)

    def emergency_cb():
        safe_state_calls.append(threading.get_ident())

    app.register_emergency_safe_state_hook(emergency_cb)
    try:
        # Regular exception in a Python thread: logged, safe-state invoked, GUI dialog marshaled.
        with caplog.at_level(logging.CRITICAL, logger="LabApp"):

            def boom():
                raise RuntimeError("python worker thread boom")

            t_err = threading.Thread(target=boom, name="bg-test-thread")
            t_err.start()
            t_err.join(timeout=3.0)
            assert not t_err.is_alive()
            qtbot.waitUntil(lambda: len(dialog_calls) == 1, timeout=3000)

        assert dialog_calls[0][0] is True, "Dialog was not marshaled to GUI thread"
        assert "bg-test-thread" in dialog_calls[0][2]
        assert "python worker thread boom" in dialog_calls[0][2]
        assert len(safe_state_calls) == 1
        assert default_calls == [RuntimeError]
        assert any("bg-test-thread" in rec.getMessage() for rec in caplog.records)

        # SystemExit in a Python thread must remain silent (standard Python contract).
        dialog_calls.clear()
        safe_state_calls.clear()
        default_calls.clear()

        def exit_cleanly():
            raise SystemExit(0)

        t_exit = threading.Thread(target=exit_cleanly, name="sys-exit-thread")
        t_exit.start()
        t_exit.join(timeout=3.0)
        qapp.processEvents()
        assert dialog_calls == []
        assert safe_state_calls == []
        assert default_calls == []

        # KeyboardInterrupt delegates to threading.__excepthook__ without dialog or safe-state.
        kb_args = SimpleNamespace(
            exc_type=KeyboardInterrupt,
            exc_value=KeyboardInterrupt(),
            exc_traceback=None,
            thread=threading.current_thread(),
        )
        app.threading_exception_hook(kb_args)  # type: ignore[arg-type]
        qapp.processEvents()
        assert dialog_calls == []
        assert safe_state_calls == []
        assert default_calls == [KeyboardInterrupt]
    finally:
        app.unregister_emergency_safe_state_hook(emergency_cb)


def test_global_exception_hook_reentrancy_guard_and_reset(monkeypatch):
    stderr_calls: list[str] = []
    dialog_calls: list[str] = []
    hook_runs: list[str] = []

    monkeypatch.setattr(sys, "__excepthook__", lambda _t, val, _tb: stderr_calls.append(str(val)))
    monkeypatch.setattr(
        app.QMessageBox,
        "critical",
        lambda _p, _title, text, *_a, **_kw: (dialog_calls.append(text), QMessageBox.StandardButton.Ok)[1],
    )

    def recursive_emergency_hook():
        hook_runs.append("entered")
        # Trigger a recursive call to global_exception_hook on the same thread.
        app.global_exception_hook(RuntimeError, RuntimeError("inner recursive error"), None)

    app.register_emergency_safe_state_hook(recursive_emergency_hook)
    try:
        app.global_exception_hook(RuntimeError, RuntimeError("outer error"), None)
        assert hook_runs == ["entered"], "Reentrancy guard failed to block recursive hook execution"
        assert len(dialog_calls) == 1
        assert stderr_calls == ["inner recursive error", "outer error"]

        # Verify guard was cleanly reset in finally: a subsequent call must work normally.
        hook_runs.clear()
        dialog_calls.clear()
        stderr_calls.clear()
        app.global_exception_hook(RuntimeError, RuntimeError("second outer error"), None)
        assert hook_runs == ["entered"]
        assert len(dialog_calls) == 1
        assert stderr_calls == ["inner recursive error", "second outer error"]
    finally:
        app.unregister_emergency_safe_state_hook(recursive_emergency_hook)


def test_emergency_safe_state_hook_registration_and_mainwindow_disable(qtbot, monkeypatch, tmp_path):
    """Emergency safe-state hooks isolate failures and MainWindow.emergency_hardware_safe_state()
    disables a physical CT400 safely from a background thread without touching Qt widgets.
    """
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
            "HistogramDefaults": {
                "wavelength_nm": "1310.0",
            },
        }
    )
    window = _make_isolated_window(qtbot, monkeypatch, tmp_path, config=config)

    class FakePhysicalCT400(CT400):
        def __init__(self):
            self.handle = 42
            self.disable_calls: list[tuple[LaserInput, Enable, float, float]] = []

        def cmd_laser(self, laser_input, enable, wavelength, power):
            self.disable_calls.append((laser_input, enable, wavelength, power))

        def close(self):
            self.handle = None

    device = FakePhysicalCT400()
    window.ct400_device = device
    window.is_ct400_connected_state = True
    window._ct400_connection_configured = True
    window._ct400_cleanup_laser_input = LaserInput.LI_1

    # Invoke MainWindow.emergency_hardware_safe_state() from a background Python thread.
    def failing_hook():
        raise RuntimeError("earlier hook failed")

    app.register_emergency_safe_state_hook(failing_hook)
    app.register_emergency_safe_state_hook(window.emergency_hardware_safe_state)
    monkeypatch.setattr(sys, "__excepthook__", lambda *_a: None)
    monkeypatch.setattr(app.QMessageBox, "critical", lambda *_a, **_kw: QMessageBox.StandardButton.Ok)
    try:
        bg_thread = threading.Thread(
            target=lambda: app.global_exception_hook(RuntimeError, RuntimeError("bg crash"), None)
        )
        bg_thread.start()
        bg_thread.join(timeout=3.0)
        assert not bg_thread.is_alive()

        assert len(device.disable_calls) == 1
        laser_input, enable, wavelength, power_mw = device.disable_calls[0]
        assert laser_input is LaserInput.LI_1
        assert enable is Enable.DISABLE
        assert wavelength == pytest.approx(1310.0)
        assert power_mw == pytest.approx(0.1)

        # Idempotent no-op once shutdown is complete or handle is closed.
        device.disable_calls.clear()
        window._shutdown_complete = True
        assert window.emergency_hardware_safe_state() is False
        assert device.disable_calls == []
        window._shutdown_complete = False

        # Simulated CT400 is not treated as a physical handle owner.
        sim = DummyCT400()
        window.ct400_device = sim
        assert window.emergency_hardware_safe_state() is False
        assert sim.cmd_laser_calls == []
        window.ct400_device = None
    finally:
        app.unregister_emergency_safe_state_hook(failing_hook)
        app.unregister_emergency_safe_state_hook(window.emergency_hardware_safe_state)


# ---------------------------------------------------------------------------
# 5. Receiver-bound signal slots & deleted-receiver auto-disconnect (IOP-037 A)
# ---------------------------------------------------------------------------


def test_ct400_status_updated_runs_on_gui_thread_and_auto_disconnects_on_delete(qtbot, qapp, monkeypatch, tmp_path):
    """worker.status_updated must execute on the GUI thread (not the background worker
    thread) and auto-disconnect cleanly when MainWindow is destroyed.
    """
    gui_tid = threading.get_ident()
    observed_tids: list[int] = []
    release_worker = threading.Event()
    status_emitted = threading.Event()

    class ControlledCT400InitWorker(CT400InitWorker):
        def run(self) -> None:
            self.status_updated.emit("CONNECTING", "Starting simulated init")
            status_emitted.set()
            release_worker.wait(timeout=3.0)
            self.initialization_completed.emit(CT400InitOutcome(DummyCT400(), "SIMULATED", "Simulated CT400 ready"))
            self.finished.emit()

    monkeypatch.setattr(main_window_module, "CT400InitWorker", ControlledCT400InitWorker)
    window = _make_isolated_window(qtbot, monkeypatch, tmp_path)
    window._ct400_attempt_status.connect(lambda *_args: observed_tids.append(threading.get_ident()))

    window._init_ct400_lazy()
    assert status_emitted.wait(timeout=3.0)
    qtbot.waitUntil(lambda: len(observed_tids) == 1, timeout=3000)
    assert observed_tids == [gui_tid], f"status_updated executed off GUI thread: {observed_tids!r}"

    release_worker.set()
    qtbot.waitUntil(lambda: window.ct400_task is None and not window._init_tasks, timeout=3000)

    # Deleted receiver safety: emit worker.status_updated & finished after MainWindow deletion.
    class FakeThread(QObject):
        finished = Signal()

    class FakeTask:
        def __init__(self, worker):
            self.worker = worker
            self.worker_thread = FakeThread()

        def start(self):
            pass

    monkeypatch.setattr(main_window_module, "TaskRunner", FakeTask)
    cfg = AppConfig.from_ini_dict({"Instruments": {"ct400_backend": "simulation"}})
    settings = AppSettings(QSettings(str(tmp_path / "deleted.ini"), QSettings.Format.IniFormat))
    ephemeral = MainWindow(cfg, settings=settings)
    ephemeral._init_ct400_lazy()
    ct_task = ephemeral.ct400_task
    assert ct_task is not None

    ephemeral._init_piezos_lazy()
    pz_task = ephemeral.piezo_task
    assert pz_task is not None

    # Release synthetic tasks so real close completes cleanly, then destroy MainWindow.
    ephemeral._init_tasks.clear()
    ephemeral.close()
    qtbot.waitUntil(lambda: ephemeral._shutdown_complete, timeout=3000)
    ephemeral.deleteLater()
    _drain_deferred_deletes(qapp)
    assert not shiboken6.isValid(ephemeral)

    # Emitting on all replaced signal sources after MainWindow destruction must not raise!
    ct_task.worker.status_updated.emit("UNAVAILABLE", "late status after delete")
    ct_task.worker_thread.finished.emit()
    pz_task.worker_thread.finished.emit()
    qapp.processEvents()


def test_vimba_camera_recovery_and_matlab_save_finished_auto_disconnect_on_delete(qtbot, qapp, monkeypatch, tmp_path):
    """All remaining replaced worker_thread.finished connections (Vimba init, Camera
    recovery, and PlotWidget MATLAB FIG save) auto-disconnect when their receiver is deleted.
    """

    class FakeThread(QObject):
        finished = Signal()

    class FakeTask:
        def __init__(self, worker):
            self.worker = worker
            self.worker_thread = FakeThread()

        def start(self):
            pass

    monkeypatch.setattr(MainWindow, "_begin_lazy_init", lambda _self: None)
    monkeypatch.setattr(main_window_module, "TaskRunner", FakeTask)
    monkeypatch.setattr(main_window_module, "VIMBA_AVAILABLE", True)
    monkeypatch.setattr(main_window_module, "VmbSystem", SimpleNamespace(get_instance=lambda: None))
    monkeypatch.setattr(CameraPanel, "_start_conversion_worker", lambda _panel: None)

    cfg = AppConfig.from_ini_dict({"Instruments": {"ct400_backend": "simulation"}})
    settings = AppSettings(QSettings(str(tmp_path / "deleted2.ini"), QSettings.Format.IniFormat))
    window = MainWindow(cfg, settings=settings)

    # Wire Vimba init finished slot
    window._start_vimbasystem()
    vimba_task = window._vimba_init_task
    assert vimba_task is not None

    # Wire Camera recovery finished slot
    cam_cfg = CameraConfig(identifier="cam-del", enabled=True, name="cam-del", backend="simulation")
    panel = window._create_camera_panel(None, cam_cfg)
    camera = SimulatedCamera(identifier="cam-del", width=8, height=8)
    panel.set_camera(camera)
    window.camera_panels["cam-del"] = panel
    window.cameras.append(camera)
    window._request_camera_recovery("cam-del")
    recovery_task = window._camera_recovery_tasks["cam-del"]

    # Release synthetic tasks so real close completes cleanly, then destroy MainWindow.
    window._init_tasks.clear()
    window._camera_recovery_tasks.clear()
    window.close()
    qtbot.waitUntil(lambda: window._shutdown_complete, timeout=3000)
    window.deleteLater()
    _drain_deferred_deletes(qapp)
    assert not shiboken6.isValid(window)

    # Late worker_thread.finished signals after MainWindow deletion must auto-disconnect cleanly.
    vimba_task.worker_thread.finished.emit()
    recovery_task.worker_thread.finished.emit()
    qapp.processEvents()

    # PlotWidget MATLAB save thread.finished receiver-bound auto-disconnect.
    class FakeMatlabThread(QObject):
        started = Signal()
        finished = Signal()

        def __init__(self, _parent=None):
            super().__init__()

        def isRunning(self) -> bool:
            return False

        def start(self) -> None:
            pass

        def quit(self) -> None:
            pass

    class FakeMatlabWorker(QObject):
        finished_saving = Signal(str, bool, str)
        engine_unhealthy = Signal(str)

        def __init__(self, **_kwargs):
            super().__init__()

        def moveToThread(self, _thread) -> None:
            pass

    monkeypatch.setattr(plot_widgets_module, "QThread", FakeMatlabThread)
    monkeypatch.setattr(plot_widgets_module, "MatlabSaveWorker", FakeMatlabWorker)
    monkeypatch.setattr(plot_widgets_module, "retire_worker_on_thread_finish", lambda *_a, **_kw: None)
    monkeypatch.setattr(plot_widgets_module.QMetaObject, "invokeMethod", lambda *_a, **_kw: True)

    plot = PlotWidget(ScanSettings())
    plot.matlab_engine_manager._engine = object()
    plot.matlab_engine_manager._set_state(MatlabEngineState.READY)
    plot._pending_matlab_fig = ("{}", str(tmp_path / "out.fig"), "Title", "X", "Y")
    plot._start_pending_matlab_fig()
    fake_fig_thread = plot.matlab_save_thread
    assert isinstance(fake_fig_thread, FakeMatlabThread)

    plot.matlab_save_thread = None
    plot.matlab_save_worker = None
    plot._fig_engine_lease = None
    plot.matlab_engine_manager._engine = None
    plot.matlab_engine_manager._set_state(MatlabEngineState.SHUT_DOWN)
    plot.close()
    plot.deleteLater()
    _drain_deferred_deletes(qapp)
    assert not shiboken6.isValid(plot)

    # Emitting finished after PlotWidget deletion must not raise RuntimeError.
    fake_fig_thread.finished.emit()
    qapp.processEvents()


def test_receiver_bound_slot_still_relays_real_piezo_init_and_tracked_task(qtbot, monkeypatch, tmp_path):
    """Sanity check: replaced receiver-bound slots deliver live signals end-to-end."""
    window = _make_isolated_window(qtbot, monkeypatch, tmp_path)
    task = TaskRunner(BaseWorker())
    window._track_init_task(task)
    assert task in window._init_tasks

    task.worker_thread.finished.emit()
    assert task not in window._init_tasks
    task.deleteLater()

    # Piezo init task still completes and clears piezo_task via bound slot.
    monkeypatch.setattr(
        PiezoInitWorker, "run", lambda self: (self.piezos_initialized.emit(None, None), self.finished.emit())
    )
    window._init_piezos_lazy()
    assert window.piezo_task is not None
    qtbot.waitUntil(lambda: window.piezo_task is None and not window._init_tasks, timeout=3000)
