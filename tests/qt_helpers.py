"""Shared Qt test fixtures, MainWindow builders, lightweight stubs, and hardware/future doubles."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterable, Sequence
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal, cast, override
from unittest.mock import patch

import pytest
import shiboken6
from PySide6 import QtGui
from PySide6.QtCore import QCoreApplication, QEvent, QSettings, Qt, QThread, QTimer
from PySide6.QtWidgets import QComboBox, QDialog, QWidget

from app_settings import AppSettings
from config_model import AppConfig, CameraConfig, HistogramDefaults, InstrumentsConfig, ScanDefaults
from hardware import ct400_init_worker
from hardware.ct400 import CT400
from hardware.ct400_types import Detector
from hardware.dummy_ct400 import DummyCT400
from hardware.simulated_camera import SimulatedCamera
from tools.qt_test_lifecycle import close_native_widget, native_window_roots
from ui import main_window as main_window_module
from ui.constants import MONITOR_TIMER_INTERVAL_MS, MSG_SCAN_READY
from ui.control_panel import CT400ControlPanel, HistogramControlPanel
from ui.plot_widgets import PlotWidget


def make_settings(path: Path) -> AppSettings:
    exists = path.exists()
    backend = QSettings(str(path), QSettings.Format.IniFormat)
    if exists:
        backend.clear()
        backend.sync()
    return AppSettings(backend)


def make_in_memory_config(
    *,
    ct400_backend: Literal["physical", "simulation"] = "simulation",
    cameras: dict[str, dict[str, Any] | CameraConfig] | None = None,
    instruments_overrides: dict[str, Any] | None = None,
    scan_defaults_overrides: dict[str, Any] | None = None,
    histogram_defaults_overrides: dict[str, Any] | None = None,
    app_name: str = "IOPanel Test",
) -> AppConfig:
    inst = {"ct400_backend": ct400_backend, **(instruments_overrides or {})}
    cams: dict[str, CameraConfig] = {}
    for key, val in (cameras or {}).items():
        if isinstance(val, CameraConfig):
            cams[val.identifier] = val
        else:
            cam_dict = {"identifier": key, "name": key, **val}
            cams[cam_dict["identifier"]] = CameraConfig(**cam_dict)
    return AppConfig(
        name=app_name,
        instruments=InstrumentsConfig(**inst),
        scandefaults=ScanDefaults(**(scan_defaults_overrides or {})),
        histogramdefaults=HistogramDefaults(**(histogram_defaults_overrides or {})),
        cameras=cams,
    )


def make_sim_camera_config(
    camera_count: int = 1,
    *,
    ct400_backend: Literal["physical", "simulation"] = "simulation",
    app_name: str = "IOPanel integration test",
) -> AppConfig:
    if camera_count not in (0, 1, 2):
        raise ValueError("camera_count must be 0, 1, or 2")
    cams = {
        ident: {
            "identifier": ident,
            "enabled": True,
            "name": label,
            "backend": "simulation",
            "simulation_width": 16,
            "simulation_height": 12,
        }
        for ident, label in (("simulated-top", "Top camera"), ("simulated-bottom", "Bottom camera"))[:camera_count]
    }
    return make_in_memory_config(
        ct400_backend=ct400_backend,
        instruments_overrides={"ct400_dll_path": "unavailable-in-test-environment.dll"},
        cameras=cams,
        app_name=app_name,
    )


class FastSimulatedCamera(SimulatedCamera):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        if len(args) < 6:
            kwargs.setdefault("frame_interval", 0.005)
        super().__init__(*args, **kwargs)


class StubHistogramWidget(QWidget):
    def __init__(self, control_panel: Any = None, detector_keys: Sequence[str] = (), parent: QWidget | None = None):
        super().__init__(parent)
        self.control_panel, self.detector_keys = control_panel, list(detector_keys)
        self.scheduled_updates: list[dict[str, Any]] = []

    def schedule_update(self, power_data: dict[str, Any]) -> None:
        self.scheduled_updates.append(power_data)

    def reset_maxima(self) -> None:
        pass

    @override
    def showEvent(self, event: QtGui.QShowEvent) -> None:
        super().showEvent(event)

    @override
    def hideEvent(self, event: QtGui.QHideEvent) -> None:
        super().hideEvent(event)


class StubLogConsole(QWidget):
    def __init__(self, logger: Any = None, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.logger = logger
        self.level_filter = QComboBox(self)
        self.level_filter.addItems(["All", "INFO+", "WARNING+", "ERROR+", "CRITICAL"])
        self.handler = SimpleNamespace(snapshot=lambda: ([], 0))
        self.log_file: Path | None = None
        self.updates_stopped = False

    def stop_updates(self) -> None:
        self.updates_stopped = True


class _NoThreadHistogramControlPanel(HistogramControlPanel):
    @override
    def _setup_worker_and_timer(self) -> None:
        self.power_fetch_worker.setParent(self)
        self.timer.setInterval(MONITOR_TIMER_INTERVAL_MS)
        self.timer.timeout.connect(self._request_power_fetch_from_worker)
        self.power_fetch_thread.start = lambda *_args, **_kwargs: None  # type: ignore[method-assign]
        self._worker_shutdown_complete = True

    @override
    def cleanup_worker_thread(self) -> None:
        if self._worker_shutdown_requested:
            return
        self._worker_shutdown_requested = True
        self.timer.stop()
        self._worker_shutdown_complete = True
        self.shutdown_complete.emit()
        if self._close_pending:
            QTimer.singleShot(0, self, self.close)


def build_test_mainwindow(
    qtbot_or_qapp: Any,
    monkeypatch: pytest.MonkeyPatch | None = None,
    *,
    config: AppConfig | None = None,
    settings: AppSettings | None = None,
    settings_path: Path | None = None,
    disable_lazy_init: bool = True,
    stub_histogram: bool = False,
    stub_log_console: bool = False,
    stub_monitor_thread: bool = False,
    stub_vimba: bool = True,
    show: bool = False,
    register_qtbot: bool = True,
) -> main_window_module.MainWindow:
    cfg = config if config is not None else make_in_memory_config()
    resolved_settings = (
        settings if settings is not None else (make_settings(settings_path) if settings_path else AppSettings())
    )
    if monkeypatch is not None:
        if disable_lazy_init:
            monkeypatch.setattr(main_window_module.MainWindow, "_begin_lazy_init", lambda _self: None)
        if stub_vimba:
            monkeypatch.setattr(main_window_module.MainWindow, "_start_vimbasystem", lambda _self: None)
            monkeypatch.setattr(ct400_init_worker.CT400InitWorker, "_find_dll", lambda _self: None)

    with ExitStack() as stack:
        if stub_histogram:
            stack.enter_context(patch.object(main_window_module, "HistogramWidget", StubHistogramWidget))
        if stub_log_console:
            stack.enter_context(patch.object(main_window_module, "LogConsole", StubLogConsole))
        if stub_monitor_thread:
            stack.enter_context(
                patch.object(main_window_module, "HistogramControlPanel", _NoThreadHistogramControlPanel)
            )
        window = main_window_module.MainWindow(cfg, settings=resolved_settings)

    if disable_lazy_init:
        window._lazy_init_timer.stop()
        if monkeypatch is None:
            window._begin_lazy_init = lambda: None  # type: ignore[method-assign]
    if register_qtbot and hasattr(qtbot_or_qapp, "addWidget"):
        qtbot_or_qapp.addWidget(window)
    if show:
        window.show()
    return window


class _AppWaitHelper:
    def __init__(self, app: Any, timeout_ms: int = 5000) -> None:
        self._app, self._timeout_ms = app, timeout_ms

    def waitUntil(self, callback: Callable[[], Any], *, timeout: int | None = None) -> None:
        limit = self._timeout_ms if timeout is None else timeout
        deadline = time.monotonic() + limit / 1000.0
        while not callback():
            if time.monotonic() >= deadline:
                raise TimeoutError(f"waitUntil timed out after {limit} ms")
            self._app.processEvents()
            QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
            time.sleep(0.005)


def close_and_delete_widget(widget: QWidget, app: Any, *, timeout_ms: int = 5000) -> None:
    if shiboken6.isValid(widget):
        close_native_widget(widget, _AppWaitHelper(app, timeout_ms=timeout_ms), timeout=timeout_ms)
        if shiboken6.isValid(widget):
            widget.deleteLater()
    app.processEvents()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def cleanup_module_widget(widget: QWidget, app: Any, previous_roots: Iterable[Any]) -> None:
    prev_ids = {item if isinstance(item, int) else id(item) for item in previous_roots}
    close_and_delete_widget(widget, app)
    for root in native_window_roots(app):
        if id(root) not in prev_ids:
            close_and_delete_widget(root, app)


def ensure_histogram_worker_stopped(window: Any, *, timeout_ms: int = 5000) -> None:
    panel = getattr(window, "histogram_control", None)
    if panel is None or not shiboken6.isValid(panel):
        return
    thread = getattr(panel, "power_fetch_thread", None)
    if thread is None or not shiboken6.isValid(thread) or not thread.isRunning():
        return
    panel.cleanup_worker_thread()
    app = QCoreApplication.instance()
    deadline = time.monotonic() + timeout_ms / 1000.0
    while not panel.shutdown_finished or (shiboken6.isValid(thread) and thread.isRunning()):
        if time.monotonic() >= deadline:
            break
        if app is not None:
            app.processEvents()
            QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        time.sleep(0.005)


def reset_plot_widget(widget: PlotWidget) -> None:
    widget._status_clear_timer.stop()
    widget._crosshair_refresh_timer.stop()
    widget._latest_mouse_position = None
    widget.clear_plot(confirm=False)
    for mapping in (widget.detector_plot_items, widget.reference_detector_plot_items):
        for item in mapping.values():
            widget.plot_widget.removeItem(item)
        mapping.clear()
    for curve in (widget.plot_data_item, widget.reference_plot_item):
        curve.setClipToView(False)
        curve.setDownsampling(auto=False)
    widget._clear_matlab_status()
    widget.load_btn.setEnabled(True)
    widget.output_power_btn.setChecked(False)
    widget.output_power_btn.setEnabled(False)
    widget._refresh_output_power_display()
    widget.cursor_label.setText("")
    widget._last_crosshair_text = None
    widget._user_adjusted_view = False
    widget._completion_reported = False
    widget._closing_for_export = False
    widget._pending_matlab_fig = None
    widget._matlab_fig_retry_count = 0
    widget._saved_measurement_ref = None
    widget._export_measurement = None
    widget.saved_files_list, widget.error_list, widget.pending_saves = [], [], 0
    widget.plot_widget.setToolTip("")
    widget.plot_widget.getViewBox().enableAutoRange()
    widget.set_plot_title("Wavelength Scan")


def reset_ct400_panel(panel: CT400ControlPanel, device: Any = None) -> None:
    if panel.scan_thread is not None and shiboken6.isValid(panel.scan_thread):
        panel.scan_thread.wait(3000)
    panel.config = make_in_memory_config()
    panel.set_instrument(device if device is not None else DummyCT400(scan_duration=0))
    panel.ct400_operation_state = "IDLE"
    panel._calibration_owner, panel._calibration_dispatch_armed = None, False
    panel.clear_next_scan_id()
    panel._reset_scan_ui()
    panel.scan_status_label.setText(MSG_SCAN_READY)
    panel._scan_warning_received = False
    panel.initial_wl.setText("1550")
    panel.final_wl.setText("1550.004")
    panel.resolution.setText("1")
    panel.motor_speed.setText("10")
    panel.laser_power.setText("1")
    panel.power_unit.setCurrentIndex(0)
    panel.input_port.setCurrentIndex(0)
    for detector, cb in panel.scan_detector_cbs.items():
        cb.setChecked(detector is Detector.DE_1)
    panel.on_instrument_connected(True)


def qt_thread_stopped(thread: QThread | None) -> bool:
    try:
        return thread is None or not thread.isRunning()
    except RuntimeError:
        return True


def runner_stopped(task: Any) -> bool:
    try:
        return task is None or not task.worker_thread.isRunning()
    except RuntimeError:
        return True


class GatedDummyCT400(DummyCT400):
    def __init__(self, progression_gate: threading.Event, scan_error: str | None = None) -> None:
        super().__init__(scan_duration=0, scan_error=scan_error, wait_gate=progression_gate)
        self.progression_gate = progression_gate


class FakeAlignmentPiezo:
    VOLTS_PER_NM = 0.001

    def __init__(self, port: str = "fake-piezo") -> None:
        self.port = port

    def get_voltage(self, _axis: Any) -> float:
        return 0.0

    def set_voltage(self, _axis: Any, _value: float) -> None:
        return None

    def move_nm(self, _axis: Any, _distance: Any) -> None:
        return None

    def get_min_voltage(self, _axis: Any) -> float:
        return -100.0

    def get_max_voltage(self, _axis: Any) -> float:
        return 100.0


def fake_physical_ct400(events: list[Any] | None = None, *, handle: int = 73) -> CT400:
    device = CT400.__new__(CT400)
    device.handle = handle
    device.laser_calls = []  # type: ignore[attr-defined]

    def _close(dev_handle: int) -> int:
        if events is not None:
            events.append(("close", dev_handle))
        return 0

    def _cmd_laser(**kwargs: Any) -> None:
        device.laser_calls.append(kwargs)  # type: ignore[attr-defined]
        if events is not None:
            events.append(("cmd_laser", kwargs))

    device.dll = cast(Any, SimpleNamespace(CT400_Close=_close))
    device.cmd_laser = _cmd_laser  # type: ignore[method-assign]
    return device


class FakeFuture:
    def __init__(self, *, cancel_result: bool = False) -> None:
        self.complete, self.value, self.error = False, None, None
        self.cancel_result = cancel_result
        self.done_calls = self.result_calls = self.cancel_calls = 0

    def done(self) -> bool:
        self.done_calls += 1
        return self.complete

    def result(self) -> Any:
        self.result_calls += 1
        if not self.complete:
            raise AssertionError("result() was called before done()")
        if self.error is not None:
            raise self.error
        return self.value

    def cancel(self) -> bool:
        self.cancel_calls += 1
        return self.cancel_result


class ControlledFuture(FakeFuture):
    def __init__(self, *, cancel_result: bool, block_cancel: bool = False, block_result: bool = False) -> None:
        super().__init__(cancel_result=cancel_result)
        self.block_cancel, self.block_result = block_cancel, block_result
        self.cancel_started, self.release_cancel = threading.Event(), threading.Event()
        self.result_started, self.release_result = threading.Event(), threading.Event()
        if not block_cancel:
            self.release_cancel.set()
        if not block_result:
            self.release_result.set()

    @override
    def cancel(self) -> bool:
        self.cancel_calls += 1
        self.cancel_started.set()
        assert self.release_cancel.wait(5), "fake cancellation was not released"
        return self.cancel_result

    @override
    def result(self) -> Any:
        self.result_calls += 1
        self.result_started.set()
        assert self.release_result.wait(5), "fake result was not released"
        if self.error is not None:
            raise self.error
        return self.value


class FakeEngine:
    def __init__(self) -> None:
        self.eval_calls = self.quit_calls = 0

    def eval(self, *_args: Any, **_kwargs: Any) -> None:
        self.eval_calls += 1

    def quit(self) -> None:
        self.quit_calls += 1


def stub_dialog_exec(
    monkeypatch: pytest.MonkeyPatch,
    target_module: Any,
    attr_name: str,
    *,
    accepted: bool = True,
    request_factory: Callable[..., Any] | None = None,
) -> None:
    class _StubDialog:
        DialogCode = QDialog.DialogCode

        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self.export_request = (
                request_factory(*args, **kwargs) if (accepted and request_factory is not None) else None
            )

        def exec(self) -> int:
            return int(self.DialogCode.Accepted if accepted else self.DialogCode.Rejected)

    monkeypatch.setattr(target_module, attr_name, _StubDialog)


def fake_left_click() -> SimpleNamespace:
    return SimpleNamespace(button=lambda: Qt.MouseButton.LeftButton, accept=lambda: None)
