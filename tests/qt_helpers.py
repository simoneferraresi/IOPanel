"""Shared Qt test fixtures, MainWindow builders, lightweight stubs, and hardware/future doubles.

Reusable catalog (import from ``tests.qt_helpers`` instead of re-implementing per test file):
- Window & settings: ``make_settings``, ``build_test_mainwindow`` (stubs histogram/log/monitor thread by default),
  ``StubHistogramWidget``, ``StubLogConsole``, ``FastSimulatedCamera`` (lazy PEP 562 export).
- Lifecycle & reuse: ``reset_mainwindow_for_reuse``, ``reset_plot_widget``, ``reset_ct400_panel``,
  ``close_and_delete_widget``, ``cleanup_module_widget``, ``ensure_histogram_worker_stopped``,
  ``qt_thread_stopped``, ``runner_stopped``.
- Doubles & UI hooks: ``GatedDummyCT400``, ``NonSubclassProtocolCT400``, ``fake_physical_ct400``,
  ``FakeFuture``, ``ControlledFuture``, ``FakeEngine``, ``stub_dialog_exec``, ``fake_left_click``.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterable, Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast, override

import pytest
import shiboken6
from PySide6.QtCore import QCoreApplication, QEvent, QSettings, Qt, QThread, QTimer
from PySide6.QtWidgets import QComboBox, QDialog, QMessageBox, QWidget

from app_settings import AppSettings
from hardware.ct400_types import Detector, Enable, LaserInput, LaserSource, PowerData, ScanWaitResult
from hardware.dummy_ct400 import DummyCT400
from hardware.interfaces import AbstractCT400
from tests._qt_lifecycle import close_native_widget, native_window_roots, release_native_windows
from tests.pure_helpers import FakeAlignmentPiezo, make_in_memory_config, make_sim_camera_config

if TYPE_CHECKING:
    from config_model import AppConfig
    from hardware.ct400 import CT400
    from hardware.simulated_camera import SimulatedCamera
    from ui.control_panel import CT400ControlPanel
    from ui.main_window import MainWindow
    from ui.plot_widgets import PlotWidget

    class FastSimulatedCamera(SimulatedCamera): ...


__all__ = [
    "ControlledFuture",
    "FakeAlignmentPiezo",
    "FakeEngine",
    "FakeFuture",
    "FastSimulatedCamera",
    "GatedDummyCT400",
    "MessageBoxRecorder",
    "NonSubclassProtocolCT400",
    "StubHistogramWidget",
    "StubLogConsole",
    "build_test_mainwindow",
    "cleanup_module_widget",
    "close_and_delete_widget",
    "close_native_widget",
    "ensure_histogram_worker_stopped",
    "fake_left_click",
    "fake_physical_ct400",
    "make_in_memory_config",
    "make_settings",
    "make_sim_camera_config",
    "native_window_roots",
    "qt_thread_stopped",
    "release_native_windows",
    "reset_ct400_panel",
    "reset_mainwindow_for_reuse",
    "reset_plot_widget",
    "runner_stopped",
    "stub_dialog_exec",
    "stub_message_boxes",
]


def __getattr__(name: str) -> Any:
    if name == "FastSimulatedCamera":
        from hardware.simulated_camera import SimulatedCamera

        class FastSimulatedCamera(SimulatedCamera):
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                if len(args) < 6:
                    kwargs.setdefault("frame_interval", 0.005)
                super().__init__(*args, **kwargs)

        globals()[name] = FastSimulatedCamera
        return FastSimulatedCamera
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def make_settings(path: Path) -> AppSettings:
    exists = path.exists()
    backend = QSettings(str(path), QSettings.Format.IniFormat)
    if exists:
        backend.clear()
        backend.sync()
    return AppSettings(backend)


class StubHistogramWidget(QWidget):
    def __init__(self, control_panel: Any = None, detector_keys: Sequence[str] = (), parent: QWidget | None = None):
        super().__init__(parent)
        self.control_panel, self.detector_keys = control_panel, list(detector_keys)
        self.scheduled_updates: list[dict[str, Any]] = []

    def schedule_update(self, power_data: dict[str, Any]) -> None:
        self.scheduled_updates.append(power_data)

    def reset_maxima(self) -> None:
        pass


class StubLogConsole(QWidget):
    def __init__(self, logger: Any = None, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.logger = logger
        self.level_filter = QComboBox(self)
        self.level_filter.addItems(["All", "INFO+", "WARNING+", "ERROR+", "CRITICAL"])
        self.handler = SimpleNamespace(snapshot=lambda: ([], 0))
        self.log_file: Path | None = None
        self.config_path: Path | None = None
        self.updates_stopped = False

    def stop_updates(self) -> None:
        self.updates_stopped = True


_NO_THREAD_HISTOGRAM_PANEL_CLS: type[Any] | None = None


def _no_thread_histogram_panel_cls() -> type[Any]:
    global _NO_THREAD_HISTOGRAM_PANEL_CLS
    if _NO_THREAD_HISTOGRAM_PANEL_CLS is None:
        from ui.constants import MONITOR_TIMER_INTERVAL_MS
        from ui.control_panel import HistogramControlPanel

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

        _NO_THREAD_HISTOGRAM_PANEL_CLS = _NoThreadHistogramControlPanel
    return _NO_THREAD_HISTOGRAM_PANEL_CLS


def build_test_mainwindow(
    qtbot_or_qapp: Any,
    monkeypatch: pytest.MonkeyPatch | None = None,
    *,
    config: AppConfig | None = None,
    settings: AppSettings | None = None,
    settings_path: Path | None = None,
    disable_lazy_init: bool = True,
    stub_histogram: bool = True,
    stub_log_console: bool = True,
    stub_monitor_thread: bool = True,
    stub_vimba: bool = True,
    show: bool = False,
    register_qtbot: bool = True,
    suppress_unsaved_prompts: bool | None = None,
) -> MainWindow:
    from hardware import ct400_init_worker
    from ui import main_window as main_window_module
    from ui.shell.app_services import AppServices, UiWidgetFactories

    cfg = config if config is not None else make_in_memory_config()
    resolved_settings = (
        settings if settings is not None else (make_settings(settings_path) if settings_path else AppSettings())
    )
    if monkeypatch is not None:
        if disable_lazy_init:
            monkeypatch.setattr(main_window_module.MainWindow, "_begin_lazy_init", lambda _self: None)
        if stub_vimba:
            monkeypatch.setattr(ct400_init_worker.CT400InitWorker, "_find_dll", lambda _self: None)

    factories = UiWidgetFactories(
        histogram_widget_cls=StubHistogramWidget if stub_histogram else None,
        histogram_control_cls=_no_thread_histogram_panel_cls() if stub_monitor_thread else None,
        log_console_cls=StubLogConsole if stub_log_console else None,
        enable_vimba_startup=not stub_vimba,
        enable_lazy_init_timer=not disable_lazy_init,
    )
    services = AppServices.create(cfg, settings=resolved_settings, factories=factories)
    kwargs: dict[str, Any] = {"settings": resolved_settings, "services": services}
    if suppress_unsaved_prompts is not None:
        kwargs["suppress_unsaved_prompts"] = suppress_unsaved_prompts
    window = main_window_module.MainWindow(cfg, **kwargs)

    if disable_lazy_init and monkeypatch is None:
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
    for attr, val in (
        ("_last_crosshair_text", None),
        ("_user_adjusted_view", False),
        ("_completion_reported", False),
        ("_closing_for_export", False),
        ("_pending_matlab_fig", None),
        ("_matlab_fig_retry_count", 0),
        ("_saved_measurement_ref", None),
        ("_export_measurement", None),
        ("pending_saves", 0),
    ):
        setattr(widget, attr, val)
    widget.saved_files_list, widget.error_list = [], []
    widget.plot_widget.setToolTip("")
    widget.plot_widget.getViewBox().enableAutoRange()
    widget.set_plot_title("Wavelength Scan")


def reset_ct400_panel(panel: CT400ControlPanel, device: Any = None) -> None:
    from ui.constants import MSG_SCAN_READY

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
    for attr, val in (
        ("initial_wl", "1550"),
        ("final_wl", "1550.004"),
        ("resolution", "1"),
        ("motor_speed", "10"),
        ("laser_power", "1"),
    ):
        getattr(panel, attr).setText(val)
    panel.power_unit.setCurrentIndex(0)
    panel.input_port.setCurrentIndex(0)
    for detector, cb in panel.scan_detector_cbs.items():
        cb.setChecked(detector is Detector.DE_1)
    panel.on_instrument_connected(True)


_MW_FALSE_FLAGS = (
    "_shutdown_requested",
    "_shutdown_complete",
    "_hardware_cleanup_complete",
    "_in_close_event",
    "_deferred_close_needed",
    "_prompting_unsaved_on_close",
    "_unsaved_close_confirmed",
    "_pending_ct400_operation_close",
    "_pending_scan_close",
    "_pending_init_close",
    "_pending_camera_lifecycle_close",
    "_pending_camera_discovery_close",
    "_pending_piezo_operation_close",
    "_pending_edfa_close",
    "_pending_pm5020_close",
    "_pending_scan_import_close",
    "_pending_scan_export_close",
    "_pending_power_monitor_export_close",
    "_ct400_connection_configured",
    "_ct400_scan_state_uncertain",
    "_ct400_recovery_disconnect_completed",
    "is_ct400_connected_state",
)
_MW_NONE_ATTRS = (
    "_ct400_operation_lease",
    "ct400_device",
    "_pending_ct400_device_replacement",
    "ct400_task",
    "vmb_instance",
    "_active_ct400_init_attempt_id",
    "_ct400_connected_laser_input",
    "_ct400_cleanup_laser_input",
    "_ct400_pending_connect_speed",
    "_ct400_connected_speed_nm_s",
    "_ct400_next_connect_speed_override_nm_s",
)


def reset_mainwindow_for_reuse(window: MainWindow) -> None:
    from logic.device_lease_registry import DeviceLeaseRegistry
    from logic.synchronized_owner_leases import SynchronizedOwnerLeases
    from ui import main_window as main_window_module
    from ui.constants import MSG_SCAN_READY

    window._ct400_error_reset_timer.stop()
    window.shutdown_coordinator.reset()
    for attr in _MW_FALSE_FLAGS:
        setattr(window, attr, False)
    for attr in _MW_NONE_ATTRS:
        setattr(window, attr, None)
    for col in ("cameras", "_ct400_disposed_candidates"):
        getattr(window, col).clear()
    pm = window.initialized_panel("pm5020")
    if (
        pm is not None
        and shiboken6.isValid(pm)
        and pm.worker._lease_registry is window.device_lease_registry
        and all(item.owner is None and item.state is None for item in window.device_lease_registry.snapshot())
    ):
        window.synchronized_owner_leases = SynchronizedOwnerLeases(window.device_lease_registry)
    else:
        window.device_lease_registry = DeviceLeaseRegistry()
        window.synchronized_owner_leases = SynchronizedOwnerLeases(window.device_lease_registry)
        if pm is not None and shiboken6.isValid(pm):
            pm.worker._lease_registry = window.device_lease_registry
    window._ct400_latest_finished_attempt_id = window._ct400_connection_operation_token = 0
    window._ct400_uncertain_reason = ""
    window._ct400_recovery_input_matches = True
    window._ct400_operation_state = main_window_module.CT400OperationState.IDLE

    cp = window.initialized_panel("scan")
    if cp is not None and shiboken6.isValid(cp):
        for attr, val in (
            ("_shutdown_requested", False),
            ("_calibration_owner", None),
            ("_calibration_dispatch_armed", False),
            ("_calibration_blocked", False),
            ("connected_speed_nm_s", None),
            ("scan_worker", None),
            ("scan_thread", None),
            ("_scan_warning_received", False),
        ):
            setattr(cp, attr, val)
        cp.clear_next_scan_id()
        cp.set_instrument(None)
        cp.set_ct400_operation_state("IDLE")
        cp._reset_scan_ui()
        cp.load_defaults_from_config(window.config)
        cp.scan_status_label.setText(MSG_SCAN_READY)

    plot = window.initialized_panel("plot")
    if plot is not None and shiboken6.isValid(plot):
        reset_plot_widget(plot)

    hc = getattr(window, "histogram_control", None)
    if hc is not None and shiboken6.isValid(hc):
        for attr, val in (
            ("_shutdown_requested", False),
            ("_worker_shutdown_requested", False),
            ("_monitor_stop_pending", False),
            ("_monitor_starting", False),
            ("monitoring", False),
            ("_active_monitor_device", None),
            ("_active_monitor_laser_input", None),
            ("_monitor_laser_active", False),
            ("_calibration_blocked", False),
        ):
            setattr(hc, attr, val)
        hc.clear_safety_quarantine()
        hc.discard_last_recording()
        hc._clear_recording_state()
        hc._clear_recording_error_banner()
        hc.timer.stop()
        hc.set_instrument(None)
        hc.set_ct400_operation_state("IDLE")
        hc.load_defaults_from_config(window.config)

    align = window.initialized_panel("alignment")
    if align is not None and shiboken6.isValid(align):
        align._active_mode, align._ct400_operation_state = None, "IDLE"
        align._shutdown_requested = align._shutdown_complete_emitted = align._close_pending = False
        align.clear_safety_quarantine()
        align.clear_hardware()
        align.input_port_combo.setCurrentIndex(0)

    if pm is not None and shiboken6.isValid(pm):
        for tmr in (pm._redraw_timer, pm._shutdown_timer, pm._configuration_timer):
            tmr.stop()
        for attr in (
            "_shutdown_requested",
            "_shutdown_dispatched",
            "_shutdown_complete",
            "_pending_widget_close",
            "_trace_recording_active",
            "_monitor_session",
            "_paused",
            "_sync_active",
        ):
            setattr(pm, attr, False)
        pm.clear_trace_recording(confirm=False)

    window.reset_shell_controllers_for_reuse()
    window._update_ct400_visuals(main_window_module.CT400Status.UNKNOWN, "Initializing...")
    window._ct400_error_reset_timer.stop()
    window._update_ct400_retry_action()
    window.statusBar().clearMessage()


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


class NonSubclassProtocolCT400(AbstractCT400):
    """Strict AbstractCT400 test double (NOT a CT400 subclass and NOT DummyCT400)."""

    def __init__(
        self,
        *,
        fail_disable: bool = False,
        fail_disable_on_call: int | None = None,
        simulated: bool = False,
        connected: bool = True,
    ) -> None:
        self.fail_disable, self.fail_disable_on_call = fail_disable, fail_disable_on_call
        self._simulated, self._connected = simulated, connected
        self.disable_attempts = self.stop_scan_calls = self.close_calls = 0
        self.cmd_laser_calls: list[tuple[LaserInput, Enable, float, float]] = []
        self.set_detector_array_calls: list[tuple[Enable, Enable, Enable, Enable]] = []
        self.set_laser_calls: list[dict[str, object]] = []

    @property
    @override
    def is_simulated(self) -> bool:
        return self._simulated

    @override
    def is_connected(self) -> bool:
        return self._connected

    @override
    def set_laser(
        self,
        laser_input: LaserInput,
        enable: Enable,
        gpib_address: int,
        laser_type: LaserSource,
        min_wavelength: float,
        max_wavelength: float,
        speed: int,
    ) -> None:
        self.set_laser_calls.append(
            {
                "laser_input": laser_input,
                "enable": enable,
                "gpib_address": gpib_address,
                "laser_type": laser_type,
                "min_wavelength": min_wavelength,
                "max_wavelength": max_wavelength,
                "speed": speed,
            }
        )

    @override
    def cmd_laser(self, laser_input: LaserInput, enable: Enable, wavelength: float, power: float) -> None:
        from hardware.ct400 import CT400CommunicationError

        self.cmd_laser_calls.append((laser_input, enable, wavelength, power))
        if enable is Enable.DISABLE:
            self.disable_attempts += 1
            if self.fail_disable_on_call is not None:
                if self.disable_attempts == self.fail_disable_on_call:
                    raise CT400CommunicationError("simulated targeted CmdLaser(DISABLE) failure")
            elif self.fail_disable:
                raise CT400CommunicationError("simulated CmdLaser(DISABLE) failure")

    @override
    def set_sampling_res(self, resolution_pm: int) -> None:
        pass

    @override
    def set_detector_array(self, det2: Enable, det3: Enable, det4: Enable, ext: Enable) -> None:
        self.set_detector_array_calls.append((det2, det3, det4, ext))

    @override
    def set_external_synchronization(self, enable: Enable) -> None:
        pass

    @override
    def set_scan(self, laser_power: float, min_wavelength: float, max_wavelength: float) -> None:
        pass

    @override
    def start_scan(self) -> None:
        pass

    @override
    def stop_scan(self) -> None:
        self.stop_scan_calls += 1

    @override
    def scan_wait_end(self) -> ScanWaitResult:
        return ScanWaitResult(0, "")

    @override
    def get_data_points(self, dets_used: list[Detector]) -> tuple[Any, Any]:
        import numpy as np

        wl = np.array([1550.0, 1550.5, 1551.0])
        return wl, np.full((len(dets_used), len(wl)), -25.0)

    @override
    def get_all_powers(self) -> PowerData:
        return PowerData(
            -20.0, {Detector.DE_1: -30.0, Detector.DE_2: -40.0, Detector.DE_3: -50.0, Detector.DE_4: -60.0}
        )

    @override
    def close(self) -> None:
        self.close_calls += 1


def fake_physical_ct400(events: list[Any] | None = None, *, handle: int = 73) -> CT400:
    from hardware.ct400 import CT400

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
    def __init__(self, *, cancel_result: bool = False, complete: bool = False, value: Any = None) -> None:
        self.complete, self.value, self.error = complete, value, None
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
    def __init__(self, *, quit_error: BaseException | None = None) -> None:
        self.eval_calls = self.quit_calls = 0
        self._quit_error = quit_error

    def eval(self, *_args: Any, **_kwargs: Any) -> None:
        self.eval_calls += 1

    def quit(self) -> None:
        self.quit_calls += 1
        if self._quit_error is not None:
            raise self._quit_error


def stub_dialog_exec(
    monkeypatch: pytest.MonkeyPatch,
    target_module: Any,
    attr_name: str,
    *,
    accepted: bool = True,
    request_factory: Callable[..., Any] | None = None,
    on_exec: Callable[[], Any] | None = None,
) -> None:
    class _StubDialog:
        DialogCode = QDialog.DialogCode

        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self.export_request = (
                request_factory(*args, **kwargs) if (accepted and request_factory is not None) else None
            )

        def exec(self) -> int:
            if on_exec is not None:
                on_exec()
            return int(self.DialogCode.Accepted if accepted else self.DialogCode.Rejected)

    monkeypatch.setattr(target_module, attr_name, _StubDialog)


class MessageBoxRecorder:
    """Recorded invocations intercepted by ``stub_message_boxes`` across all Qt callers."""

    def __init__(self) -> None:
        self.warnings: list[tuple[Any, str, str]] = []
        self.questions: list[tuple[Any, str, str]] = []
        self.informations: list[tuple[Any, str, str]] = []
        self.criticals: list[tuple[Any, str, str]] = []
        self.calls: list[tuple[str, Any, str, str]] = []


def stub_message_boxes(
    monkeypatch: pytest.MonkeyPatch,
    *,
    question_result: (
        QMessageBox.StandardButton | Sequence[QMessageBox.StandardButton] | Callable[..., QMessageBox.StandardButton]
    ) = QMessageBox.StandardButton.Yes,
) -> MessageBoxRecorder:
    """Patch ``PySide6.QtWidgets.QMessageBox`` static modal entrypoints across all controllers."""
    recorder = MessageBoxRecorder()
    queued_answers = list(question_result) if isinstance(question_result, Sequence) else None

    def _record(kind: str, bucket: list[tuple[Any, str, str]], *args: Any) -> QMessageBox.StandardButton:
        parent = args[0] if len(args) >= 1 else None
        title = str(args[1]) if len(args) >= 2 else ""
        text = str(args[2]) if len(args) >= 3 else ""
        entry = (parent, title, text)
        bucket.append(entry)
        recorder.calls.append((kind, parent, title, text))
        return QMessageBox.StandardButton.Ok

    def _question(*args: Any, **_kwargs: Any) -> QMessageBox.StandardButton:
        _record("question", recorder.questions, *args)
        if callable(question_result):
            return question_result(*args)
        if queued_answers is not None:
            return queued_answers.pop(0) if queued_answers else QMessageBox.StandardButton.No
        return question_result

    monkeypatch.setattr(
        QMessageBox, "warning", staticmethod(lambda *a, **_kw: _record("warning", recorder.warnings, *a))
    )
    monkeypatch.setattr(QMessageBox, "question", staticmethod(_question))
    monkeypatch.setattr(
        QMessageBox, "information", staticmethod(lambda *a, **_kw: _record("information", recorder.informations, *a))
    )
    monkeypatch.setattr(
        QMessageBox, "critical", staticmethod(lambda *a, **_kw: _record("critical", recorder.criticals, *a))
    )
    return recorder


def fake_left_click() -> SimpleNamespace:
    return SimpleNamespace(button=lambda: Qt.MouseButton.LeftButton, accept=lambda: None)
