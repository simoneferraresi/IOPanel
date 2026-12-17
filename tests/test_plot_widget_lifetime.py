"""Registered native graphs stay owned until accepted, deferred teardown."""

from __future__ import annotations

import gc
import os
import subprocess
import sys
from pathlib import Path
from weakref import ref

import pytest
import shiboken6
from PySide6.QtCore import QCoreApplication, QEvent, QTimer
from PySide6.QtWidgets import QVBoxLayout, QWidget

from hardware.ct400_types import Detector
from logic.power_monitor_recording import PowerMonitorRecordingSample
from tests.pure_helpers import make_pm_acquisition_settings
from tools.qt_stall_stress_supervisor import _terminate_process_tree
from tools.qt_test_lifecycle import native_window_roots, release_native_windows
from ui.plot_widgets import PowerMonitorTraceWidget


@pytest.mark.parametrize(
    ("parented", "state", "delete_during_test"),
    [
        (False, "visible", False),
        (True, "hidden", False),
        (False, "closed", False),
        (True, "visible", True),
    ],
    ids=["unparented-visible", "parented-hidden", "unparented-closed", "parented-deleted"],
)
def test_registered_plot_survives_collection_until_native_teardown(
    qapp, qtbot, request, parented, state, delete_during_test
):
    assert qtbot.add_widget == qtbot.addWidget
    destroyed = []

    def create():
        owner = QWidget() if parented else PowerMonitorTraceWidget()
        trace = PowerMonitorTraceWidget(parent=owner) if parented else owner
        if parented:
            QVBoxLayout(owner).addWidget(trace)
        qtbot.addWidget(owner)
        settings = make_pm_acquisition_settings((Detector.DE_1,))
        trace.start_recording(settings)
        trace.append_sample(PowerMonitorRecordingSample(0.25, 1.0, settings.detectors, (2.0,)))
        owner.show()
        graph = (owner, trace.plot_widget, trace.plot_widget.scene(), trace.plot_widget.getViewBox().childGroup)
        for index, obj in enumerate(graph):
            obj.destroyed.connect(lambda _obj=None, index=index: destroyed.append(index))
        if state == "hidden":
            owner.hide()
        elif state == "closed":
            assert owner.close()
        return ref(owner), ref(trace), tuple(ref(obj) for obj in graph)

    owner_ref, trace_ref, graph = create()
    gc.collect()
    assert all(reference() is not None and shiboken6.isValid(reference()) for reference in graph)
    assert destroyed == []

    def verify_teardown():
        assert all(reference() is None or not shiboken6.isValid(reference()) for reference in graph)
        assert sorted(destroyed) == list(range(len(graph)))

    request.addfinalizer(verify_teardown)
    owner, trace = owner_ref(), trace_ref()
    owner.show()
    qapp.processEvents()
    paint_collections = []

    def collect_during_paint():
        if paint_collections:
            return
        gc.collect()
        assert all(reference() is not None and shiboken6.isValid(reference()) for reference in graph)
        paint_collections.append(True)

    trace.plot_widget.scene().sigPrepareForPaint.connect(collect_during_paint)
    trace.plot_widget.getViewBox().enableAutoRange()
    assert not trace.plot_widget.grab().isNull()
    assert paint_collections
    owner.hide()
    owner.show()
    qapp.processEvents()
    assert all(shiboken6.isValid(reference()) for reference in graph)
    assert owner.close()
    if delete_during_test:
        owner.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        verify_teardown()


def test_registered_plot_remains_owned_after_helper_raises(qtbot, request):
    graph = []
    closed = []

    def failing_helper():
        widget = PowerMonitorTraceWidget()
        qtbot.addWidget(widget, before_close_func=lambda target: closed.append(shiboken6.isValid(target)))
        graph.extend(ref(obj) for obj in (widget, widget.plot_widget, widget.plot_widget.scene()))
        widget.show()
        raise ValueError("failure after registration")

    with pytest.raises(ValueError, match="failure after registration"):
        failing_helper()
    gc.collect()
    assert all(reference() is not None and shiboken6.isValid(reference()) for reference in graph)

    def verify_teardown():
        assert closed == [True]
        assert all(reference() is None or not shiboken6.isValid(reference()) for reference in graph)

    request.addfinalizer(verify_teardown)


def test_scope_destroys_unregistered_native_window_and_handles_invalid_wrapper(qapp, qtbot):
    previous = native_window_roots(qapp)
    widget = QWidget()
    widget.show()
    release_native_windows(qapp, previous, qtbot)
    assert not shiboken6.isValid(widget)

    registered = QWidget()
    qtbot.addWidget(registered)
    registered.deleteLater()
    release_native_windows(qapp, (), qtbot)
    assert not shiboken6.isValid(registered)


def test_scope_and_registered_teardown_wait_for_accepted_asynchronous_close(qapp, qtbot, request):
    class DeferredWidget(QWidget):
        ready = False

        def __init__(self, states=None):
            super().__init__()
            self.states = states

        def closeEvent(self, event):
            if not self.ready:
                if self.states is not None:
                    self.states.append("deferred")
                QTimer.singleShot(0, self, self.finish)
                event.ignore()
            else:
                if self.states is not None:
                    self.states.append("accepted")
                event.accept()

        def finish(self):
            assert shiboken6.isValid(self)
            self.ready = True

    previous = native_window_roots(qapp)
    states = []
    unregistered = DeferredWidget(states)
    release_native_windows(qapp, previous, qtbot)
    assert states[0] == "deferred"
    assert states[-1] == "accepted"
    assert not shiboken6.isValid(unregistered)

    callbacks = []
    registered = DeferredWidget()
    qtbot.addWidget(registered, before_close_func=lambda target: callbacks.append(target))

    def verify_native_teardown():
        assert callbacks == [registered]
        assert not shiboken6.isValid(registered)

    request.addfinalizer(verify_native_teardown)


def test_native_plot_paint_gc_and_clean_process_exit(tmp_path):
    """Exercise GC inside native ViewBox.updateMatrix and real Py_FinalizeEx exit."""
    program = """
import gc
import pyqtgraph as pg
import shiboken6
from PySide6.QtCore import QCoreApplication, QEvent
from PySide6.QtWidgets import QApplication
from hardware.ct400_types import Detector, LaserInput
from logic.power_monitor_recording import PowerMonitorAcquisitionSettings, PowerMonitorRecordingSample
from ui.plot_widgets import PowerMonitorTraceWidget

app = QApplication([])
original = pg.ViewBox.updateMatrix
collections = []
armed = False

def update_matrix(self, *args, **kwargs):
    global armed
    if armed:
        armed = False
        gc.collect()
        collections.append(True)
    return original(self, *args, **kwargs)

pg.ViewBox.updateMatrix = update_matrix
owned = []
def build():
    trace = PowerMonitorTraceWidget()
    owned.append(trace)
    settings = PowerMonitorAcquisitionSettings(1550.0, "1.0", "mW", 1.0, LaserInput.LI_1, (Detector.DE_1,), 250)
    trace.start_recording(settings)
    trace.append_sample(PowerMonitorRecordingSample(0.25, 1.0, settings.detectors, (2.0,)))
    trace.resize(320, 240)
    trace.show()

build()
armed = True
owned[0].plot_widget.getViewBox().enableAutoRange()
assert not owned[0].plot_widget.grab().isNull()
app.processEvents()
assert collections, "Native ViewBox.updateMatrix GC boundary was not exercised"
assert shiboken6.isValid(owned[0])
assert owned[0].close()
owned[0].deleteLater()
app.processEvents()
QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
owned.clear()
gc.collect()
app.processEvents()
print("NATIVE_PAINT_EXIT_OK")
"""
    root = Path(__file__).resolve().parents[1]
    env = os.environ.copy()
    env["PYTHONPATH"] = str(root)
    env["QT_QPA_PLATFORM"] = "offscreen"
    command = [sys.executable, "-X", "faulthandler", "-c", program]
    stdout_path, stderr_path = tmp_path / "child.stdout.log", tmp_path / "child.stderr.log"
    with stdout_path.open("wb") as stdout, stderr_path.open("wb") as stderr:
        process = subprocess.Popen(command, cwd=root, env=env, stdout=stdout, stderr=stderr)
        try:
            returncode = process.wait(timeout=30)
        except subprocess.TimeoutExpired:
            _terminate_process_tree(process)
            raise
    output = stdout_path.read_text(encoding="utf-8") + stderr_path.read_text(encoding="utf-8")
    assert returncode == 0, f"Native paint child exited {returncode}:\n{output}"
    assert "NATIVE_PAINT_EXIT_OK" in output
