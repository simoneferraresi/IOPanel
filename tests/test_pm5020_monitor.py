"""PM5020 monitor panel, worker serialization/shutdown, preferences, and trace export UI tests."""

from __future__ import annotations

import math
import threading
import time
from contextlib import ExitStack
from types import SimpleNamespace

import numpy as np
import pytest
from PySide6.QtCore import QLocale, QSettings, QSignalBlocker, QThread, QTimer
from PySide6.QtGui import QDoubleValidator
from PySide6.QtTest import QSignalSpy
from PySide6.QtWidgets import QDialog, QMessageBox
from scipy.io import loadmat

from app_settings import AppSettings
from hardware.dummy_pm5020 import DummyPM5020
from hardware.pm5020_types import PM5020State, PowerChannel, PowerReading
from logic.pm5020_monitor import PM5020MonitorWorker, convert_power, format_power
from tests.qt_helpers import build_test_mainwindow, cleanup_module_widget, make_in_memory_config, make_settings
from tools.qt_test_lifecycle import native_window_roots
from ui.pm5020_panel import PM5020Panel

_EQ = np.testing.assert_array_equal


def _edit(field, text: str) -> None:
    field.setText(text)
    field.editingFinished.emit()


def _make_panel(qtbot=None, *, worker=None, settings=None, backend_mode="simulation", resource_name=""):
    panel = PM5020Panel(worker=worker, settings=settings, backend_mode=backend_mode, resource_name=resource_name)
    panel._configuration_timer.setInterval(0)
    if qtbot is not None:
        qtbot.addWidget(panel)
    return panel


def _worker_panel(qtbot, factory=None, **kw) -> PM5020Panel:
    w = PM5020MonitorWorker(simulator_factory=factory) if factory else PM5020MonitorWorker()
    return _make_panel(qtbot, worker=w, **kw)


def _until(qtbot, pred, ms: int = 2000) -> None:
    qtbot.waitUntil(pred, timeout=ms)


def _wait_ready(qtbot, panel: PM5020Panel, *, connect: bool = True, wait_cfg: bool = True) -> None:
    if connect:
        panel._connect()
    _until(qtbot, lambda: panel._backend_state is PM5020State.IDLE, 3000)
    if wait_cfg:
        _until(qtbot, lambda: panel._configuration_applied)


def _shutdown(qtbot, panel: PM5020Panel) -> None:
    panel.request_shutdown()
    _until(qtbot, lambda: panel.shutdown_finished, 3000)


def _reloaded(path) -> AppSettings:
    return AppSettings(QSettings(str(path), QSettings.Format.IniFormat))


def _reset_pm5020_panel(panel: PM5020Panel) -> None:
    panel.hide()
    panel._configuration_timer.stop()
    panel._redraw_timer.stop()
    for ch, default_wl, default_unit in ((panel.ch1, "1550.0", "mW"), (panel.ch2, "775.0", "nW")):
        with ExitStack() as stack:
            ctrls = (ch.enabled, ch.wavelength, ch.auto_range, ch.manual_range, ch.range_unit, ch.unit, ch.input_filter)
            for w in ctrls:
                stack.enter_context(QSignalBlocker(w))
            ch.enabled.setChecked(True)
            ch.wavelength.setText(default_wl)
            ch.auto_range.setChecked(True)
            ch.range_unit.setCurrentText("mW")
            ch._previous_range_unit = "mW"
            ch._set_range_validator("mW")
            ch.manual_range.setText("1")
            ch.manual_range.setEnabled(False)
            ch.range_unit.setEnabled(False)
            ch.unit.setCurrentText(default_unit)
            ch.input_filter.setChecked(False)
        ch.clear_history()

    with QSignalBlocker(panel.interval_unit), QSignalBlocker(panel.interval), QSignalBlocker(panel.history):
        panel.interval_unit.setCurrentText("s")
        panel._previous_interval_unit = "s"
        v = QDoubleValidator(0.25, 5.0, 3, panel.interval)
        v.setLocale(QLocale.c())
        panel.interval.setValidator(v)
        panel.interval.setText("1")
        panel.history.setCurrentIndex(0)

    panel._backend_state, panel._activity = PM5020State.DISCONNECTED, "Disconnected"
    panel._connection_generation = panel._monitor_session_id = panel._settings_revision = 0
    panel._monitor_session = panel._paused = panel._configuration_applied = False
    panel._configuration_dirty = True
    panel._requested_interval_ms = panel._acknowledged_interval_ms = panel._starting_interval_ms = 1000
    panel._last_elapsed, panel._pending_configuration = 0.0, None
    panel._clear_trace_samples_buffer()
    panel._trace_configs, panel._pending_start_configs = (), ()
    panel._trace_started_at_utc = panel._trace_completed_at_utc = None
    panel._trace_recording_active = False
    panel._trace_initial_poll_ms = panel._trace_final_poll_ms = 1000
    panel._trace_session_generation = 0
    panel._saved_trace_generation = panel._export_trace_generation = None
    panel._last_save_tooltip_dropped = None
    panel.error_label.clear()
    panel.error_label.hide()
    panel._redraw_now()
    panel._redraw_pending = True
    panel._update_controls()


@pytest.fixture(scope="module")
def module_pm5020_panel(qapp, tmp_path_factory):
    previous_roots = native_window_roots(qapp)
    panel = _make_panel(settings=make_settings(tmp_path_factory.mktemp("pm5020-mod") / "settings.ini"))
    try:
        yield panel
    finally:
        cleanup_module_widget(panel, qapp, previous_roots)


@pytest.fixture
def shared_panel(module_pm5020_panel: PM5020Panel):
    _reset_pm5020_panel(module_pm5020_panel)
    try:
        yield module_pm5020_panel
    finally:
        _reset_pm5020_panel(module_pm5020_panel)


# 1. Power Unit Conversion & Formatting


@pytest.mark.parametrize(
    ("power_w", "unit", "expected"),
    [
        (1.0, "W", 1.0),
        (1e-3, "mW", 1.0),
        (1e-6, "µW", 1.0),
        (1e-9, "nW", 1.0),
        (1e-3, "dBm", 0.0),
        (1e-6, "dBm", -30.0),
        (1e-15, "nW", 1e-6),
        (1e100, "mW", 1e103),
    ],
)
def test_convert_power_uses_watts_as_backend_representation(power_w, unit, expected):
    assert convert_power(power_w, unit) == pytest.approx(expected)


@pytest.mark.parametrize("power_w", [0.0, -1.0, float("nan"), float("inf"), "invalid"])
def test_dbm_conversion_handles_nonpositive_and_invalid_values(power_w):
    assert convert_power(power_w, "dBm") is None and format_power(power_w, "dBm") == "—"


def test_unknown_display_unit_is_rejected_without_reinterpreting_watts():
    assert convert_power(1.0, "mW-ish") is None


# 2. Asynchronous Worker Thread, Serialization, Shutdown & Config Revisions


def test_simulator_panel_reads_channels_and_plots_independent_units(qtbot):
    created_on: list[int] = []
    lvls = {PowerChannel.CH1: 0.01, PowerChannel.CH2: 8e-7}
    worker = PM5020MonitorWorker(
        simulator_factory=lambda: (created_on.append(threading.get_ident()), DummyPM5020(power_levels_w=lvls))[1]
    )
    p = _make_panel(qtbot, worker=worker)
    p.show()
    readings = QSignalSpy(worker.reading_ready)
    _wait_ready(qtbot, p)
    assert created_on and created_on[0] != threading.get_ident()
    p.interval.setText("0.25")
    p._start()
    _until(qtbot, lambda: readings.count() >= 2, 3000)
    session_id, initial_history = p._monitor_session_id, len(p.ch1._rows)
    _edit(p.interval, "0.5")
    _until(qtbot, lambda: p._acknowledged_interval_ms == 500)
    assert p._monitor_session_id == session_id and len(p.ch1._rows) >= initial_history
    assert p.worker._timer is not None and p.worker._timer.thread() == p.task.worker_thread
    latest_req = p._interval_request_id
    _edit(p.interval, "0.1")
    p.interval_unit.setCurrentText("ms")
    assert p._interval_request_id == latest_req and p._acknowledged_interval_ms == 500
    _edit(p.interval, "1500")
    _until(qtbot, lambda: p._acknowledged_interval_ms == 1500)
    assert (p.ch1.reading_label.text(), p.ch2.reading_label.text()) == ("10", "800")
    _until(qtbot, lambda: not p._redraw_pending)
    assert p.ch1.curve.getData()[1][-1] == pytest.approx(10) and p.ch2.curve.getData()[1][-1] == pytest.approx(800)
    assert p.ch1.plot.getAxis("left").labelText == "Optical power" and p.ch1.plot.getAxis("left").labelUnits == "mW"

    assert p.pause_resume_button.text() == "Pause"
    p.pause_resume_button.click()
    _until(qtbot, lambda: p._paused)
    assert p.pause_resume_button.text() == "Resume"
    req_count = p._interval_request_id
    _edit(p.interval, "2000")
    assert p._interval_request_id == req_count
    resume_requests = QSignalSpy(p.resume_requested)
    p.pause_resume_button.click()
    _until(qtbot, lambda: not p._paused and readings.count() >= 4)
    assert resume_requests.count() == 1 and resume_requests.at(0)[0] == 2000 and p.pause_resume_button.text() == "Pause"
    p.stop_requested.emit()
    _until(qtbot, lambda: not p._monitor_session)
    p._clear_history()
    assert not p.ch1._rows and not p.ch2._rows
    p._disconnect()
    _until(qtbot, lambda: p._backend_state is PM5020State.DISCONNECTED)
    _shutdown(qtbot, p)


def test_slow_simulated_reads_are_serialized_and_gui_remains_responsive(qtbot):
    active, max_active, lock = 0, 0, threading.Lock()

    class SlowMeter(DummyPM5020):
        def read_power(self, channel):
            nonlocal active, max_active
            with lock:
                active += 1
                max_active = max(max_active, active)
            try:
                time.sleep(0.008)
                return super().read_power(channel)
            finally:
                with lock:
                    active -= 1

    p = _worker_panel(qtbot, SlowMeter)
    _wait_ready(qtbot, p)
    p.interval.setText("0.25")
    p._start()
    handled: list[bool] = []
    QTimer.singleShot(2, lambda: handled.append(True))
    _until(qtbot, lambda: bool(handled) and bool(p.ch2._rows), 3000)
    assert max_active == 1 and len(p.ch1._rows) <= 2400 and len(p.ch2._rows) <= 2400
    _shutdown(qtbot, p)


def test_shutdown_waits_for_blocked_fake_vendor_read_without_blocking_gui(qtbot):
    entered, release_read = threading.Event(), threading.Event()

    class BlockingMeter(DummyPM5020):
        def read_power(self, channel):
            entered.set()
            release_read.wait(timeout=2)
            return super().read_power(channel)

    p = _worker_panel(qtbot, BlockingMeter)
    _wait_ready(qtbot, p)
    p._start()
    _until(qtbot, entered.is_set)
    gui_timer_ran, preserved = [], []
    p._shutdown_timer.setInterval(10)
    p.shutdown_timeout.connect(
        lambda _m: (preserved.append(p.task.worker_thread.isRunning()), QTimer.singleShot(0, release_read.set))
    )
    p.request_shutdown()
    QTimer.singleShot(0, lambda: gui_timer_ran.append(True))
    _until(qtbot, lambda: bool(gui_timer_ran) and p.shutdown_finished, 3000)
    assert entered.is_set() and gui_timer_ran and preserved == [True]


def test_panel_does_not_start_or_connect_hardware_until_user_action(shared_panel):
    p = shared_panel
    assert not p.task.worker_thread.isRunning() and p._backend_state is PM5020State.DISCONNECTED
    assert p.mode_label.text() == "Simulation — readings are simulated" and not p.start_button.isEnabled()
    assert not hasattr(p, "connect_button") and not hasattr(p, "disconnect_button")
    assert math.isclose(float(p.ch1.wavelength.text()), 1550) and math.isclose(float(p.ch2.wavelength.text()), 775)


def test_invalid_physical_configuration_restores_menu_operation_state(qtbot):
    p = _worker_panel(qtbot, backend_mode="physical", resource_name="")
    p.request_connect()
    _until(qtbot, lambda: p._activity == "Disconnected")
    assert p._backend_state is PM5020State.DISCONNECTED and not p._connection_request_pending
    assert "resource identifier" in p.error_label.text()
    _shutdown(qtbot, p)


def test_configuration_is_automatic_and_latest_revision_is_acknowledged(qtbot):
    p = _worker_panel(qtbot)
    p._configuration_timer.setInterval(40)
    _wait_ready(qtbot, p, wait_cfg=False)
    assert not p.start_button.isEnabled()
    _until(qtbot, lambda: p._configuration_applied)
    assert not hasattr(p, "apply_button") and p.start_button.isEnabled()
    for wl in ("1549", "1548"):
        _edit(p.ch1.wavelength, wl)
        assert not p._configuration_applied
        _until(qtbot, lambda: p._configuration_applied)
        assert p.start_button.isEnabled()
    p.ch1.unit.setCurrentText("W")
    assert p._configuration_applied
    p._disconnect()
    _until(qtbot, lambda: p._backend_state is PM5020State.DISCONNECTED)
    assert not p._configuration_applied
    _wait_ready(qtbot, p, wait_cfg=False)
    assert not p.start_button.isEnabled()
    _until(qtbot, lambda: p._configuration_applied)
    _shutdown(qtbot, p)


def test_start_ack_clears_only_new_session_and_pause_resume_preserves_history(qtbot):
    p = _worker_panel(qtbot)
    _wait_ready(qtbot, p)
    p.interval.setText("0.25")
    p._start()
    _until(qtbot, lambda: p._monitor_session and bool(p.ch1._rows))
    p.pause_requested.emit()
    _until(qtbot, lambda: p._paused)
    retained = len(p.ch1._rows)
    p.resume_requested.emit(250)
    _until(qtbot, lambda: not p._paused and len(p.ch1._rows) > retained)
    p.stop_requested.emit()
    _until(qtbot, lambda: not p._monitor_session)
    assert len(p.ch1._rows) > 0
    p._start()
    _until(qtbot, lambda: p._monitor_session and bool(p.ch1._rows))
    assert p.ch1._rows[0][0] < 0.1
    p._clear_history()
    assert not p.ch1._rows and p.ch1.reading_label.text() == "—"
    _shutdown(qtbot, p)


@pytest.mark.parametrize("_cycle", range(2))
def test_thread_finished_callback_runs_on_gui_thread_and_is_idempotent(qtbot, _cycle):
    class TrackingPanel(PM5020Panel):
        def __init__(self):
            self.cb_threads: list[tuple[QThread, int]] = []
            super().__init__()
            self._configuration_timer.setInterval(0)

        def _on_thread_finished(self):
            self.cb_threads.append((QThread.currentThread(), threading.get_ident()))
            super()._on_thread_finished()

    p = TrackingPanel()
    qtbot.addWidget(p)
    _wait_ready(qtbot, p, wait_cfg=False)
    p._shutdown_timer.start(2000)
    c_spy = QSignalSpy(p.shutdown_complete)
    p.request_shutdown()
    p.request_shutdown()
    _until(qtbot, lambda: p.shutdown_finished)
    assert p.cb_threads == [(QThread.currentThread(), threading.get_ident())]
    assert not p._shutdown_timer.isActive() and c_spy.count() == 1


def test_configuration_failure_and_stop_preserve_recovery_state(qtbot):
    class FailSecondChannel(DummyPM5020):
        config_calls = 0

        def configure_channel(self, channel, config):
            self.config_calls += 1
            if self.config_calls == 2:
                self._set_state(PM5020State.ERROR)
                raise RuntimeError("simulated CH2 configuration failure")
            return super().configure_channel(channel, config)

    meter = FailSecondChannel()
    p = _worker_panel(qtbot, lambda: meter)
    p._configuration_timer.setInterval(40)
    _wait_ready(qtbot, p, wait_cfg=False)
    _until(qtbot, lambda: p._backend_state is PM5020State.ERROR and p._pending_configuration is None)
    assert not p._configuration_applied and not p.start_button.isEnabled() and meter.config_calls == 2
    p.stop_requested.emit()
    _until(qtbot, lambda: p._activity == "Recovery required")
    assert p._backend_state is PM5020State.ERROR
    p.disconnect_requested.emit(p._connection_generation + 1)
    _until(qtbot, lambda: p._backend_state is PM5020State.DISCONNECTED)
    p.stop_requested.emit()
    _until(qtbot, lambda: p._activity == "Disconnected")
    _shutdown(qtbot, p)


def test_connected_configuration_rejects_invalid_and_both_disabled_settings(qtbot):
    meter = DummyPM5020()
    p = _worker_panel(qtbot, lambda: meter)
    _wait_ready(qtbot, p)
    prev = dict(meter._channel_configs)
    _edit(p.ch1.wavelength, "")
    _until(qtbot, lambda: "Invalid channel settings" in p.error_label.text(), 1000)
    assert meter._channel_configs == prev
    _edit(p.ch1.wavelength, "1550")
    _until(qtbot, lambda: p._configuration_applied)
    p.ch1.enabled.setChecked(False)
    p.ch2.enabled.setChecked(False)
    _until(qtbot, lambda: "Enable at least one channel" in p.error_label.text())
    assert not p.start_button.isEnabled()
    _shutdown(qtbot, p)


def test_edit_during_inflight_configuration_applies_newest_revision(qtbot):
    entered, release = threading.Event(), threading.Event()

    class BlockingConfigMeter(DummyPM5020):
        blocked = False

        def configure_channel(self, channel, config):
            if not self.blocked:
                self.blocked = True
                entered.set()
                assert release.wait(timeout=2)
            return super().configure_channel(channel, config)

    meter = BlockingConfigMeter()
    p = _worker_panel(qtbot, lambda: meter)
    p._connect()
    _until(qtbot, entered.is_set)
    assert not p.start_button.isEnabled()
    _edit(p.ch1.wavelength, "1547")
    latest_rev = p._settings_revision
    release.set()
    _until(qtbot, lambda: p._configuration_applied, 3000)
    assert p._settings_revision == latest_rev and p.start_button.isEnabled()
    assert meter._channel_configs[PowerChannel.CH1].wavelength_nm == pytest.approx(1547)
    _shutdown(qtbot, p)


# 3. Offline Channel Controls, Display Units, Clear & Persistent Preferences


def test_pm5020_wavelength_fields_have_one_decimal_without_rounding_precision(shared_panel):
    p = shared_panel
    assert p.ch1.wavelength.text() == "1550.0" and p.ch2.wavelength.text() == "775.0"
    for ch, raw, txt, val in ((p.ch1, "1549", "1549.0", 1549.0), (p.ch2, "775.125", "775.125", 775.125)):
        _edit(ch.wavelength, raw)
        assert ch.wavelength.text() == txt and ch.channel_config().wavelength_nm == pytest.approx(val)


def test_display_units_match_initial_axes_and_rescale_existing_data(qtbot):
    p = _make_panel(qtbot)
    p.show()
    assert p.ch1.plot.getAxis("left").labelUnits == "mW" and p.ch2.plot.getAxis("left").labelUnits == "nW"
    p._on_reading(PowerReading.now(PowerChannel.CH1, 0.002), 0.3)
    p._on_reading(PowerReading.now(PowerChannel.CH2, 8e-9), 0.3)
    assert p.ch1.reading_label.text() == "2" and p.ch2.reading_label.text() == "8"
    _until(qtbot, lambda: not p._redraw_pending)
    assert p.ch1.curve.getData()[1][-1] == pytest.approx(2) and p.ch2.curve.getData()[1][-1] == pytest.approx(8)

    p.ch1.unit.setCurrentText("µW")
    assert p.ch1.plot.getAxis("left").labelUnits == "µW" and p.ch1.reading_label.text() == "2e+03"
    assert p.ch1.curve.getData()[1][-1] == pytest.approx(2000) and p.ch2.plot.getAxis("left").labelUnits == "nW"
    assert p.ch2.curve.getData()[1][-1] == pytest.approx(8) and p.ch1._rows[-1][1] == pytest.approx(0.002)
    p.close()


def test_channel_clear_erasers_do_not_clear_the_other_channel(shared_panel):
    p = shared_panel
    p._on_reading(PowerReading.now(PowerChannel.CH1, 0.001), 1)
    p._on_reading(PowerReading.now(PowerChannel.CH2, 1e-8), 1)
    p.ch1.clear_button.click()
    assert not p.ch1._rows and p.ch1.reading_label.text() == "—"
    assert len(p.ch2._rows) == 1 and p.ch2.reading_label.text() == "10"
    assert p.ch1.plot.getAxis("bottom").labelUnits == "s" and p.ch2.plot.getAxis("bottom").labelUnits == "s"
    assert p.ch1.plot.viewRange()[0] == pytest.approx(p.ch2.plot.viewRange()[0])


def test_manual_power_range_unit_switch_preserves_watts_and_requires_valid_range(shared_panel):
    ch = shared_panel.ch1
    ch.auto_range.setChecked(False)
    assert ch.channel_config().power_range_w == pytest.approx(0.001)
    ch.range_unit.setCurrentText("µW")
    assert float(ch.manual_range.text()) == pytest.approx(1000)
    assert ch.channel_config().power_range_w == pytest.approx(0.001)
    ch.manual_range.setText("5")
    assert ch.channel_config().power_range_w == pytest.approx(5e-6)
    ch.manual_range.setText("0")
    assert not ch.manual_range.hasAcceptableInput()
    with pytest.raises(ValueError, match="valid manual power range"):
        ch.channel_config()
    ch.manual_range.setText("5")
    ch.wavelength.setText("")
    with pytest.raises(ValueError, match="valid wavelength"):
        ch.channel_config()
    ch.wavelength.setText("775")
    assert ch.channel_config().wavelength_nm == pytest.approx(775)


def test_update_every_units_and_250_to_5000_ms_range_validation(shared_panel):
    p = shared_panel
    assert p._interval_ms() == 1000
    p.interval_unit.setCurrentText("ms")
    assert float(p.interval.text()) == pytest.approx(1000) and p._interval_ms() == 1000
    assert p.interval.hasAcceptableInput()

    p.interval.setText("200")
    assert not p.interval.hasAcceptableInput() and not p.start_button.isEnabled()

    for txt, ms, unit_back, back_val in (("250", 250, "s", 0.25), ("5000", 5000, "s", 5.0)):
        p.interval_unit.setCurrentText("ms")
        p.interval.setText(txt)
        assert p.interval.hasAcceptableInput() and p._interval_ms() == ms
        p.interval_unit.setCurrentText(unit_back)
        assert float(p.interval.text()) == pytest.approx(back_val) and p._interval_ms() == ms


def test_plot_filter_buttons_toggle_per_channel_configuration(shared_panel):
    p = shared_panel
    assert not p.ch1.input_filter.isChecked() and not p.ch2.input_filter.isChecked()
    p.ch1.input_filter.click()
    assert p.ch1.channel_config().input_filter_enabled and not p.ch2.channel_config().input_filter_enabled
    p.ch1.input_filter.click()
    assert not p.ch1.channel_config().input_filter_enabled


def test_saved_preferences_restore_without_connecting_or_acknowledging(qtbot, tmp_path):
    s = make_settings(path := tmp_path / "panel-prefs.ini")
    ch1 = {
        "enabled": False,
        "wavelength_nm": 1549.123456789,
        "auto_range": False,
        "power_range_w": 2.5e-6,
        "range_unit": "µW",
        "display_unit": "dBm",
        "input_filter_enabled": True,
    }
    s.set_pm5020_channel_preferences(1, ch1)
    s.set_pm5020_channel_preferences(2, {"enabled": True, "wavelength_nm": 777.456789012})
    s.set_pm5020_preferences(monitor_interval_ms=2500, interval_unit="ms", history_seconds=300)
    s.sync()
    p = _make_panel(qtbot, settings=_reloaded(path))
    assert (p.ch1.wavelength.text(), p.ch2.wavelength.text()) == ("1549.123456789", "777.456789012")
    assert p.ch1._manual_range_w() == pytest.approx(2.5e-6) and p.ch1.range_unit.currentText() == "µW"
    assert p.ch1.unit.currentText() == "dBm" and p.ch1.input_filter.isChecked()
    assert not p.ch1.enabled.isChecked() and p.ch2.enabled.isChecked()
    assert (p._requested_interval_ms, p.interval_unit.currentText(), p.interval.text()) == (2500, "ms", "2500")
    assert p.history.currentData() == 300 and not p._configuration_applied and p._pending_configuration is None
    assert not p.task.worker_thread.isRunning() and not p._thread_started and not p.start_button.isEnabled()
    p.close()


def test_panel_saves_manual_range_canonically_and_restores_interval_unit(qtbot, tmp_path):
    s = make_settings(path := tmp_path / "panel-save.ini")
    p = _make_panel(qtbot, settings=s)
    p.ch1.auto_range.setChecked(False)
    p.ch1.range_unit.setCurrentText("µW")
    p.ch1.manual_range.setText("2.5")
    p.ch1.wavelength.setText("1550.123456789")
    p.interval_unit.setCurrentText("ms")
    p.interval.setText("2500")
    p.history.setCurrentIndex(p.history.findData(600))
    p.save_preferences()
    s.sync()
    rel = _reloaded(path)
    ch1 = rel.pm5020_channel_preferences(1)
    assert ch1["power_range_w"] == pytest.approx(2.5e-6) and ch1["range_unit"] == "µW"
    assert ch1["wavelength_nm"] == pytest.approx(1550.123456789)
    assert rel.pm5020_preferences() == {"monitor_interval_ms": 2500, "interval_unit": "ms", "history_seconds": 600}
    p.close()


def test_restored_no_enabled_channels_recovers_one_enabled_without_configuration(qtbot, tmp_path):
    s = make_settings(tmp_path / "disabled.ini")
    s.set_pm5020_channel_preferences(1, {"enabled": False})
    s.set_pm5020_channel_preferences(2, {"enabled": False})
    p = _make_panel(qtbot, settings=s)
    assert p.ch1.enabled.isChecked() and not p.ch2.enabled.isChecked()
    assert not p._configuration_applied and p._pending_configuration is None
    p.close()


@pytest.mark.parametrize("range_w", [1e-15, 1e3])
def test_restored_manual_range_extremes_remain_valid_in_selected_unit(qtbot, tmp_path, range_w):
    s = make_settings(tmp_path / f"range-{range_w}.ini")
    s.set_pm5020_channel_preferences(1, {"auto_range": False, "power_range_w": range_w, "range_unit": "W"})
    p = _make_panel(qtbot, settings=s)
    assert p.ch1.manual_range.hasAcceptableInput() and p.ch1._manual_range_w() == pytest.approx(range_w)
    p.close()


def test_invalid_interval_does_not_discard_valid_shared_preferences(qtbot, tmp_path):
    s = make_settings(path := tmp_path / "invalid-interval-save.ini")
    s.set_pm5020_preferences(monitor_interval_ms=1000, interval_unit="s", history_seconds=10)
    p = _make_panel(qtbot, settings=s)
    p.interval_unit.setCurrentText("ms")
    p.interval.setText("")
    p.history.setCurrentIndex(p.history.findData(600))
    p.save_preferences()
    s.sync()
    assert _reloaded(path).pm5020_preferences() == {
        "monitor_interval_ms": 1000,
        "interval_unit": "ms",
        "history_seconds": 600,
    }
    p.close()


# 4. Full-Session Trace Capture & Background CSV/MAT Export


def _record_offline(p: PM5020Panel, *samples: tuple[PowerChannel, float, float], finish: bool = True) -> None:
    p._on_monitoring_started(0, 1)
    for ch, watts, t_s in samples:
        p._on_reading(PowerReading.now(ch, watts), t_s)
    if finish:
        p._on_activity_state("Connected / idle")


def test_clear_plot_clears_channel_and_session_trace_samples_cleanly(shared_panel):
    p = shared_panel
    _record_offline(p, (PowerChannel.CH1, 1e-3, 0.12), (PowerChannel.CH2, 1e-9, 0.13), finish=False)
    assert all(not ch.save_traces_button.isEnabled() for ch in (p.ch1, p.ch2)) and len(p._trace_samples) == 2

    # Clearing CH1 clears CH1's plot and CH1's buffered trace samples while keeping CH2 intact.
    assert p._clear_channel(p.ch1) is True
    assert not p.ch1._rows
    assert len(p.ch2._rows) == 1
    assert len(p._trace_samples) == 1
    assert next(iter(p._trace_samples))[0].channel is PowerChannel.CH2

    # Clearing all history clears both plots and all retained trace samples.
    assert p._clear_history() is True
    assert not p.ch1._rows and not p.ch2._rows
    assert len(p._trace_samples) == 0

    # Subsequent readings during the active monitoring session continue recording cleanly.
    p._on_reading(PowerReading.now(PowerChannel.CH1, 2e-3), 0.25)
    assert len(p._trace_samples) == 1
    p._on_activity_state("Connected / idle")
    assert p._trace_completed_at_utc is not None and all(ch.save_traces_button.isEnabled() for ch in (p.ch1, p.ch2))
    p._on_monitoring_started(0, 2)
    assert p._trace_recording_active and len(p._trace_samples) == 0
    assert all(not ch.save_traces_button.isEnabled() for ch in (p.ch1, p.ch2))
    p._on_activity_state("Connected / idle")


def test_single_channel_session_records_only_selected_channel(shared_panel):
    p = shared_panel
    p.ch2.enabled.setChecked(False)
    _record_offline(p, (PowerChannel.CH1, 0.0, 0.5))
    assert tuple(ch for ch, _ in p._trace_configs) == (PowerChannel.CH1,) and len(p._trace_samples) == 1
    assert all(ch.save_traces_button.isEnabled() for ch in (p.ch1, p.ch2))


def test_save_traces_writes_csv_and_mat_in_background(qtbot, shared_panel, tmp_path, monkeypatch):
    calls, req = [], SimpleNamespace(directory=tmp_path, base_name="session", csv=True, mat=True, comment="test export")

    class Dialog:
        DialogCode = QDialog.DialogCode

        def __init__(self, _d, _b, _f, _p, *, title):
            assert title == "Save PM5020 Channel Traces"
            calls.append(len(calls))
            self.export_request = req

        exec = lambda self: self.DialogCode.Rejected if len(calls) == 1 else self.DialogCode.Accepted

    monkeypatch.setattr("ui.pm5020_panel.PowerMonitorExportDialog", Dialog)
    monkeypatch.setattr(QMessageBox, "information", lambda *_args: QMessageBox.StandardButton.Ok)
    p, csv_path, mat_path = shared_panel, tmp_path / "session.csv", tmp_path / "session.mat"
    _record_offline(p, (PowerChannel.CH1, 1e-3, 0.25), (PowerChannel.CH2, 2e-9, 0.27))
    p.ch2.save_traces_button.click()
    assert len(calls) == 1
    p.ch1.save_traces_button.click()
    assert len(calls) == 2
    _until(qtbot, lambda: csv_path.is_file() and mat_path.is_file() and not p._trace_export_lifecycle.busy, 10000)
    data = np.loadtxt(csv_path, delimiter=",")
    assert data.shape == (2, 4) and data[0, 2] == 1e-3 and np.isnan(data[0, 3])
    assert np.isnan(data[1, 2]) and data[1, 3] == 2e-9 and "test export" in csv_path.read_text(encoding="utf-8")
    _EQ(loadmat(mat_path)["sample_channel_id"].ravel(), (1, 2))


def test_failed_physical_close_preserves_error_quarantine_and_recovers_via_ui(qtbot, monkeypatch):
    from PySide6.QtWidgets import QMessageBox

    from hardware.pm5020 import TLPMXPM5020
    from logic.device_lease_registry import DeviceLeaseRegistry, DeviceRecoveryRequired, DeviceResource, LeaseState
    from logic.pm5020_monitor import PM5020MonitorWorker

    class FailCloseTLPMX:
        def __init__(self, *, fail_close: bool = True):
            self.fail_close = fail_close
            self.close_calls = 0

        def open(self, *_args):
            return 0

        def close(self):
            self.close_calls += 1
            if self.fail_close:
                raise OSError("VI_ERROR_CONN_LOST")
            return 0

        def setFreqMode(self, *_args):
            return 0

        def setPowerAutoRange(self, *_args):
            return 0

        def setPowerRange(self, *_args):
            return 0

        def setWavelength(self, *_args):
            return 0

        def setInputFilterState(self, *_args):
            return 0

    reg = DeviceLeaseRegistry()
    drivers = [FailCloseTLPMX(fail_close=True), FailCloseTLPMX(fail_close=False)]
    worker = PM5020MonitorWorker(
        physical_factory=lambda: TLPMXPM5020(driver_factory=lambda: drivers.pop(0)),
        lease_registry=reg,
    )
    panel = PM5020Panel(worker=worker, backend_mode="physical", resource_name="USB0::0x1313::0x80BB::SIM::INSTR")
    qtbot.addWidget(panel)

    panel.request_connect()
    qtbot.waitUntil(lambda: panel._backend_state is PM5020State.IDLE, timeout=3000)

    panel.request_disconnect()
    qtbot.waitUntil(lambda: panel._backend_state is PM5020State.ERROR and panel.is_quarantined, timeout=3000)
    qtbot.waitUntil(lambda: not panel._connection_request_pending, timeout=2000)

    snap = next(item for item in reg.snapshot() if item.resource is DeviceResource.PM5020)
    assert snap.state is LeaseState.UNCERTAIN
    assert panel._activity == "Recovery required"
    assert panel.error_label.text() != ""
    assert not panel.error_label.isHidden()
    assert panel.can_confirm_recovery
    assert not panel.confirm_recovery_button.isHidden()
    assert panel.confirm_recovery_button.isEnabled()

    # Spurious "Disconnected" activity or reconnect attempts while quarantined must NEVER clear error_label.
    saved_error = panel.error_label.text()
    panel._on_activity_state("Disconnected")
    assert panel._activity == "Recovery required"
    assert panel.error_label.text() == saved_error
    assert not panel.error_label.isHidden()
    panel.request_connect()
    assert panel._activity == "Recovery required"
    assert panel.error_label.text() == saved_error
    assert not panel.error_label.isHidden()

    # Unconfirmed recovery is rejected fail-closed.
    with pytest.raises(DeviceRecoveryRequired):
        panel.confirm_recovery(operator_confirmed=False)

    # Operator declining the recovery dialog preserves quarantine.
    monkeypatch.setattr(QMessageBox, "question", staticmethod(lambda *_a, **_k: QMessageBox.StandardButton.No))
    assert panel.prompt_operator_recovery() is False
    assert panel.is_quarantined
    assert not panel.error_label.isHidden()

    # Operator confirming recovery clears UNCERTAIN quarantine and allows deliberate reconnect.
    monkeypatch.setattr(QMessageBox, "question", staticmethod(lambda *_a, **_k: QMessageBox.StandardButton.Yes))
    assert panel.prompt_operator_recovery() is True
    qtbot.waitUntil(
        lambda: not panel.is_quarantined and panel._backend_state is PM5020State.DISCONNECTED,
        timeout=3000,
    )
    assert panel._activity == "Disconnected"
    assert panel.confirm_recovery_button.isHidden()
    snap_after = next(item for item in reg.snapshot() if item.resource is DeviceResource.PM5020)
    assert snap_after.state is None and snap_after.owner is None

    panel.request_connect()
    qtbot.waitUntil(lambda: panel._backend_state is PM5020State.IDLE, timeout=3000)
    panel.request_shutdown()
    qtbot.waitUntil(lambda: panel.shutdown_finished, timeout=3000)


def test_mainwindow_pm5020_menu_surfaces_operator_recovery_on_quarantined_close(qtbot, monkeypatch, tmp_path):
    from PySide6.QtWidgets import QMessageBox

    from config_model import AppConfig
    from hardware.pm5020 import TLPMXPM5020
    from logic.device_lease_registry import DeviceResource, LeaseState
    from ui.main_window import MainWindow

    class FailCloseOnceTLPMX:
        def open(self, *_args):
            return 0

        def close(self):
            raise OSError("VI_ERROR_CONN_LOST")

        def setFreqMode(self, *_args):
            return 0

        def setPowerAutoRange(self, *_args):
            return 0

        def setPowerRange(self, *_args):
            return 0

        def setWavelength(self, *_args):
            return 0

        def setInputFilterState(self, *_args):
            return 0

    settings = AppSettings(QSettings(str(tmp_path / "mw-pm-recovery.ini"), QSettings.Format.IniFormat))
    monkeypatch.setattr(MainWindow, "_begin_lazy_init", lambda _self: None)
    config = AppConfig.from_ini_dict(
        {
            "Instruments": {
                "ct400_backend": "simulation",
                "pm5020_backend": "physical",
                "pm5020_resource_name": "USB0::0x1313::0x80BB::SIM::INSTR",
            }
        }
    )
    window = MainWindow(config, settings=settings)
    qtbot.addWidget(window)
    panel = window.pm5020_panel
    panel.worker._physical_factory = lambda: TLPMXPM5020(driver_factory=FailCloseOnceTLPMX)
    action = window.pm5020_connect_action

    # Explicit click-only connection policy preserved at startup.
    assert not panel.task.worker_thread.isRunning()
    assert action.text() == "Connect PM5020"

    action.trigger()
    qtbot.waitUntil(lambda: panel._backend_state is PM5020State.IDLE, timeout=3000)
    assert action.text() == "Disconnect PM5020"

    action.trigger()
    qtbot.waitUntil(lambda: panel._backend_state is PM5020State.ERROR and panel.is_quarantined, timeout=3000)
    qtbot.waitUntil(lambda: action.text() == "Confirm PM5020 Recovery", timeout=2000)
    assert not panel.error_label.isHidden()
    snap = next(item for item in window.device_lease_registry.snapshot() if item.resource is DeviceResource.PM5020)
    assert snap.state is LeaseState.UNCERTAIN

    monkeypatch.setattr(QMessageBox, "question", staticmethod(lambda *_a, **_k: QMessageBox.StandardButton.Yes))
    action.trigger()
    qtbot.waitUntil(
        lambda: not panel.is_quarantined and panel._backend_state is PM5020State.DISCONNECTED,
        timeout=3000,
    )
    qtbot.waitUntil(lambda: action.text() == "Connect PM5020", timeout=2000)
    window.close()


@pytest.mark.parametrize("bad_reading", [float("nan"), float("inf"), float("-inf")])
def test_non_finite_poll_reading_transitions_worker_and_panel_to_error_recovery(qtbot, bad_reading):
    from hardware.pm5020 import TLPMXPM5020
    from logic.pm5020_monitor import PM5020MonitorWorker

    class NonFinitePollTLPMX:
        def open(self, *_args):
            return 0

        def close(self):
            return 0

        def setFreqMode(self, *_args):
            return 0

        def setPowerAutoRange(self, *_args):
            return 0

        def setPowerRange(self, *_args):
            return 0

        def setWavelength(self, *_args):
            return 0

        def setInputFilterState(self, *_args):
            return 0

        def measPower(self, ref, _ch):
            ref._obj.value = bad_reading
            return 0

    worker = PM5020MonitorWorker(physical_factory=lambda: TLPMXPM5020(driver_factory=NonFinitePollTLPMX))
    panel = PM5020Panel(worker=worker, backend_mode="physical", resource_name="USB0::0x1313::0x80BB::SIM::INSTR")
    qtbot.addWidget(panel)
    panel.request_connect()
    qtbot.waitUntil(lambda: panel._backend_state is PM5020State.IDLE, timeout=3000)
    qtbot.waitUntil(lambda: panel._configuration_applied, timeout=2000)

    panel._start()
    qtbot.waitUntil(lambda: panel._backend_state is PM5020State.ERROR, timeout=3000)
    assert panel._activity == "Recovery required"
    assert panel._activity != "Connected / idle"
    assert not panel._monitor_session
    assert "PM5020 measurement failed" in panel.error_label.text()
    assert not panel.error_label.isHidden()

    panel.request_shutdown()
    qtbot.waitUntil(lambda: panel.shutdown_finished, timeout=3000)


def test_all_16_manual_range_unit_switches_and_preference_restore_preserve_exact_watts(qtbot):
    from ui.pm5020_panel import PM5020ChannelControls

    ctrl = PM5020ChannelControls(PowerChannel.CH1, default_wavelength_nm=1550.0, default_unit="mW")
    qtbot.addWidget(ctrl)
    ctrl.auto_range.setChecked(False)

    # All 16 cases including all 9 previously failing nW values (0.3, 0.6, 1.1, 1.2, 3, 6, 7, 12, 300 nW).
    cases = [
        ("0.3", "nW", "µW"),
        ("0.6", "nW", "µW"),
        ("0.7", "nW", "µW"),
        ("1.1", "nW", "µW"),
        ("1.2", "nW", "µW"),
        ("2.3", "nW", "µW"),
        ("3", "nW", "µW"),
        ("6", "nW", "µW"),
        ("7", "nW", "µW"),
        ("12", "nW", "µW"),
        ("30", "nW", "mW"),
        ("300", "nW", "mW"),
        ("0.3", "µW", "mW"),
        ("0.07", "µW", "mW"),
        ("0.3", "mW", "W"),
        ("0.03", "mW", "W"),
    ]
    for text, src_unit, dst_unit in cases:
        ctrl.range_unit.setCurrentText(src_unit)
        ctrl.manual_range.setText(text)
        assert ctrl.manual_range.hasAcceptableInput(), f"{text} {src_unit} should be acceptable"
        before_w = ctrl._manual_range_w()

        ctrl.range_unit.setCurrentText(dst_unit)
        assert ctrl.manual_range.hasAcceptableInput(), (
            f"{text} {src_unit} -> {dst_unit} produced invalid {ctrl.manual_range.text()!r}"
        )
        cfg = ctrl.channel_config()
        assert cfg.power_range_w == pytest.approx(before_w, rel=1e-12)

        ctrl.range_unit.setCurrentText(src_unit)
        assert ctrl.manual_range.hasAcceptableInput()
        assert ctrl._manual_range_w() == pytest.approx(before_w, rel=1e-12)

    # Extreme 1e-15 W <-> nW boundary stays valid under QDoubleValidator.
    ctrl.range_unit.setCurrentText("W")
    ctrl.manual_range.setText("1e-15")
    assert ctrl.manual_range.hasAcceptableInput()
    ctrl.range_unit.setCurrentText("nW")
    assert ctrl.manual_range.hasAcceptableInput()
    assert ctrl._manual_range_w() == pytest.approx(1e-15, rel=1e-12)
    ctrl.close()

    # _restore_preferences() with binary-float 3.0 * 1e-9 W (= 3.0000000000000004e-09) in µW remains acceptable.
    class _StubSettings:
        def pm5020_channel_preferences(self, ch: int):
            return {
                "enabled": True,
                "wavelength_nm": 1550.0 if ch == 1 else 775.0,
                "auto_range": False,
                "power_range_w": 3.0 * 1e-9,
                "range_unit": "µW",
                "display_unit": "nW",
                "input_filter_enabled": False,
            }

        def pm5020_preferences(self):
            return {"monitor_interval_ms": 1000, "interval_unit": "s", "history_seconds": 60}

    restored = PM5020Panel(backend_mode="simulation", settings=_StubSettings())  # type: ignore[arg-type]
    qtbot.addWidget(restored)
    assert restored.ch1.manual_range.hasAcceptableInput()
    assert restored.ch1.manual_range.text() == "0.003"
    assert restored.ch1._manual_range_w() == pytest.approx(3e-9, rel=1e-12)
    restored.close()


def test_rejected_connect_does_not_overwrite_active_connection_generation():
    from hardware.pm5020_types import ChannelConfig
    from logic.pm5020_monitor import ConfigurationRequest, PM5020MonitorWorker

    worker = PM5020MonitorWorker()
    config_results: list[tuple[int, int, int, bool, str]] = []
    errors: list[str] = []
    worker.configuration_result.connect(lambda *args: config_results.append(args))
    worker.error_occurred.connect(errors.append)
    worker.initialize()

    # Generation 1 connects cleanly.
    worker.connect_instrument("Simulator", "", 1)
    assert worker._connection_generation == 1

    # Duplicate connect at generation 2 is rejected and MUST preserve generation 1.
    worker.connect_instrument("Simulator", "", 2)
    assert worker._connection_generation == 1
    assert any("Disconnect the current PM5020" in msg for msg in errors)

    # Configuration request for active generation 1 is STILL accepted (not silently dropped!).
    worker.configure_channels(ConfigurationRequest(1, 1, 1, ((PowerChannel.CH1, ChannelConfig()),)))
    assert config_results == [(1, 1, 1, True, "")]

    # Disconnect, then test invalid mode / missing physical resource preserve prior generation too.
    worker.disconnect_instrument(3)
    assert worker._connection_generation == 3
    worker.connect_instrument("InvalidBackend", "", 4)
    assert worker._connection_generation == 3
    worker.connect_instrument("Physical PM5020", "   ", 5)
    assert worker._connection_generation == 3
    worker.shutdown()


def test_inflight_poll_interval_revert_and_pause_edit_converge_trace_metadata(qtbot):
    panel = PM5020Panel(backend_mode="simulation")
    qtbot.addWidget(panel)
    # Hold requests in flight so we can deterministically exercise pre-ack edits.
    panel.interval_update_requested.disconnect(panel.worker.update_monitor_interval)
    emitted: list[tuple[int, int, int, int]] = []
    panel.interval_update_requested.connect(lambda g, s, r, ms: emitted.append((g, s, r, ms)))

    panel._backend_state = PM5020State.IDLE
    panel._connection_generation = 1
    panel._starting_interval_ms = 1000
    panel._requested_interval_ms = 1000
    panel._on_monitoring_started(1, 1)
    assert panel._acknowledged_interval_ms == 1000
    assert panel._trace_final_poll_ms == 1000

    # Scenario A: 1000 -> 500 -> 1000 ms BEFORE ack must NOT suppress the revert request!
    panel.interval_unit.setCurrentText("ms")
    panel.interval.setText("500")
    panel._interval_edit_finished()
    assert emitted == [(1, 1, 1, 500)]

    panel.interval.setText("1000")
    panel._interval_edit_finished()
    assert emitted == [(1, 1, 1, 500), (1, 1, 2, 1000)]

    # Ack for req 1 reflects what req 1 actually applied (500 ms), then req 2 converges back to 1000 ms.
    panel._on_monitor_interval_result(1, 1, 1, True, "")
    assert panel._acknowledged_interval_ms == 500
    assert panel._trace_final_poll_ms == 500
    panel._on_monitor_interval_result(1, 1, 2, True, "")
    assert panel._acknowledged_interval_ms == 1000
    assert panel._trace_final_poll_ms == 1000
    assert "confirmed at 1000 ms" in panel.interval.toolTip()

    # Scenario B: Edit 1000 -> 500 (req 3), pause, edit to 250, then req 3 ack arrives.
    panel.interval.setText("500")
    panel._interval_edit_finished()
    assert emitted[-1] == (1, 1, 3, 500)
    panel._paused = True
    panel.interval.setText("250")
    panel._interval_edit_finished()
    assert len(emitted) == 3  # no update sent while paused

    # Req 3 applied 500 ms on the worker; panel MUST record 500 ms, never the unapplied 250 ms!
    panel._on_monitor_interval_result(1, 1, 3, True, "")
    assert panel._acknowledged_interval_ms == 500
    assert panel._trace_final_poll_ms == 500
    assert "confirmed at 500 ms" in panel.interval.toolTip()

    # Resuming applies 250 ms and converges _trace_final_poll_ms to 250 ms.
    panel._resuming_interval_ms = 250
    panel._on_activity_state("Monitoring")
    assert panel._acknowledged_interval_ms == 250
    assert panel._trace_final_poll_ms == 250
    panel.close()


def test_real_worker_poll_interval_revert_converges_timer_and_trace_metadata(qtbot):
    panel = PM5020Panel(backend_mode="simulation")
    qtbot.addWidget(panel)
    panel._connect()
    qtbot.waitUntil(lambda: panel._backend_state is PM5020State.IDLE, timeout=3000)
    qtbot.waitUntil(lambda: panel._configuration_applied, timeout=2000)
    panel._start()
    qtbot.waitUntil(lambda: panel._monitor_session, timeout=2000)

    panel.interval_unit.setCurrentText("ms")
    panel.interval.setText("500")
    panel.interval.editingFinished.emit()
    panel.interval.setText("1000")
    panel.interval.editingFinished.emit()
    qtbot.waitUntil(
        lambda: panel._pending_interval_request is None and panel._acknowledged_interval_ms == 1000,
        timeout=3000,
    )
    assert panel._trace_final_poll_ms == 1000
    assert panel.worker._timer is not None
    assert panel.worker._timer.interval() == 1000

    panel.request_shutdown()
    qtbot.waitUntil(lambda: panel.shutdown_finished, timeout=3000)


def test_worker_set_channels_rejects_python_and_numpy_bool():
    import numpy as np

    from logic.pm5020_monitor import PM5020MonitorWorker

    worker = PM5020MonitorWorker()
    for bad_channel in (True, False, np.bool_(True), np.bool_(False)):
        with pytest.raises(TypeError):
            worker.set_channels([bad_channel])  # type: ignore[list-item]


def test_recover_synchronized_invokes_tlpmx_discard_after_close_failure():
    from hardware.pm5020 import TLPMXPM5020
    from logic.device_lease_registry import DeviceLeaseRegistry, DeviceResource
    from logic.pm5020_monitor import PM5020MonitorWorker

    class FailCloseTLPMX:
        def __init__(self):
            self.close_calls = 0

        def open(self, *_args):
            return 0

        def close(self):
            self.close_calls += 1
            raise OSError("VI_ERROR_CONN_LOST")

    released_handles: list[str] = []

    class FakeDllHandle:
        def close(self):
            released_handles.append("closed")

    reg = DeviceLeaseRegistry()
    lease = reg.acquire("synchronized-acquisition", (DeviceResource.CT400, DeviceResource.PM5020))
    reg.mark_uncertain(lease, "PM cleanup close failed")
    backend = TLPMXPM5020(driver_factory=FailCloseTLPMX)
    backend.connect("USB0::0x1313::0x80BB::SIM::INSTR")
    backend._dll_directory_handle = (FakeDllHandle(),)

    discard_calls: list[bool] = []
    orig_discard = backend.discard_after_operator_recovery

    def spy_discard(*, operator_confirmed: bool = False) -> None:
        discard_calls.append(operator_confirmed)
        orig_discard(operator_confirmed=operator_confirmed)

    backend.discard_after_operator_recovery = spy_discard  # type: ignore[method-assign]

    worker = PM5020MonitorWorker(lease_registry=reg)
    worker._backend = backend
    worker._sync_lease = lease
    worker._sync_token = 7
    worker._sync_generation = 1
    states: list[PM5020State] = []
    activities: list[str] = []
    worker.instrument_state.connect(states.append)
    worker.activity_state.connect(activities.append)

    worker.recover_synchronized(True)
    assert discard_calls == [True]
    assert released_handles == ["closed"]
    assert backend.state is PM5020State.DISCONNECTED
    assert not backend.is_connected()
    assert worker._backend is None
    assert worker._sync_lease is None
    assert worker._sync_token is None
    assert states[-1] is PM5020State.DISCONNECTED
    assert activities[-1] == "Disconnected"
    reg.confirm_recovery(lease, operator_confirmed=True)


def test_shg_cleanup_close_failure_and_arm_timeout_recover_pm5020_ui_and_actions(qtbot, monkeypatch, tmp_path):
    from config_model import AppConfig
    from hardware.dummy_ct400 import DummyCT400
    from ui.main_window import MainWindow

    settings = AppSettings(QSettings(str(tmp_path / "shg-pm-f02.ini"), QSettings.Format.IniFormat))
    monkeypatch.setattr(MainWindow, "_begin_lazy_init", lambda _self: None)
    config = AppConfig.from_ini_dict(
        {
            "Instruments": {
                "ct400_backend": "simulation",
                "pm5020_backend": "simulation",
                "edfa_backend": "simulation",
            }
        }
    )
    window = MainWindow(config, settings=settings)
    qtbot.addWidget(window)
    window._on_ct400_initialized(DummyCT400(scan_duration=0.0))

    shg = window.shg_tab
    pm_panel = window.pm5020_panel
    action = window.pm5020_connect_action

    # 1) Organic SHG cleanup_synchronized() close failure -> quarantine -> confirm_operator_recovery(True).
    class FailCloseOnceDummyPM(DummyPM5020):
        def __init__(self):
            super().__init__()
            self.fail_next_close = True
            self.discard_calls: list[bool] = []

        def close(self) -> None:
            if self.fail_next_close:
                self.fail_next_close = False
                self._set_state(PM5020State.ERROR)
                raise OSError("simulated PM sync close failure")
            super().close()

        def discard_after_operator_recovery(self, *, operator_confirmed: bool = False) -> None:
            self.discard_calls.append(operator_confirmed)
            super().close()

    fail_pm = FailCloseOnceDummyPM()
    use_fail = {"once": True}

    def sim_factory():
        if use_fail["once"]:
            use_fail["once"] = False
            return fail_pm
        return DummyPM5020()

    pm_panel.worker._simulator_factory = sim_factory
    finished_spy = QSignalSpy(shg.finished)
    shg.start_capture(destination_root=tmp_path / "run1")
    qtbot.waitUntil(lambda: finished_spy.count() == 1, timeout=5000)
    assert finished_spy.at(0)[0] is False
    assert shg.quarantined is True
    assert pm_panel.is_quarantined is True
    assert not action.isEnabled()
    assert window.pm5020_status_label.text() == "PM5020: Error"
    assert not pm_panel.error_label.isHidden()

    # Zero manual refresh calls: confirm_operator_recovery restores PM5020 menu, status bar, and connectability.
    assert shg.confirm_operator_recovery(operator_confirmed=True) is True
    qtbot.waitUntil(lambda: pm_panel.worker._sync_token is None and pm_panel.worker._backend is None, timeout=3000)
    assert action.isEnabled()
    assert action.text() == "Connect PM5020"
    assert window.pm5020_status_label.text() != "PM5020: Error"
    assert pm_panel.error_label.isHidden()

    # Ordinary PM5020 connect/disconnect works cleanly after SHG recovery.
    pm_panel.request_connect()
    qtbot.waitUntil(lambda: pm_panel._backend_state is PM5020State.IDLE, timeout=3000)
    pm_panel.request_disconnect()
    qtbot.waitUntil(lambda: pm_panel._backend_state is PM5020State.DISCONNECTED, timeout=3000)

    # A second SHG capture succeeds cleanly.
    shg.start_capture(destination_root=tmp_path / "run2")
    qtbot.waitUntil(lambda: finished_spy.count() == 2, timeout=5000)
    assert finished_spy.at(1)[0] is True

    # 2) Organic post-quiesce SHG arm timeout -> confirm_operator_recovery(True) restores PM5020 UI & SHG.
    arm_entered = threading.Event()
    release_arm = threading.Event()

    class SlowArmDummyPM(DummyPM5020):
        def start_burst(self) -> None:
            arm_entered.set()
            release_arm.wait(timeout=3.0)
            super().start_burst()

    use_slow = {"once": True}

    def slow_arm_factory():
        if use_slow["once"]:
            use_slow["once"] = False
            return SlowArmDummyPM()
        return DummyPM5020()

    pm_panel.worker._simulator_factory = slow_arm_factory
    shg.start_capture(destination_root=tmp_path / "run3")
    qtbot.waitUntil(arm_entered.is_set, timeout=3000)
    shg._on_timeout()
    release_arm.set()
    qtbot.waitUntil(lambda: finished_spy.count() == 3, timeout=5000)
    assert finished_spy.at(2)[0] is False
    assert shg.quarantined is True
    assert not action.isEnabled()
    assert window.pm5020_status_label.text() == "PM5020: Error"

    assert shg.confirm_operator_recovery(operator_confirmed=True) is True
    qtbot.waitUntil(lambda: pm_panel.worker._sync_token is None and pm_panel.worker._backend is None, timeout=3000)
    assert action.isEnabled()
    assert action.text() == "Connect PM5020"
    assert window.pm5020_status_label.text() != "PM5020: Error"
    assert pm_panel.error_label.isHidden()

    pm_panel.request_connect()
    qtbot.waitUntil(lambda: pm_panel._backend_state is PM5020State.IDLE, timeout=3000)
    pm_panel.request_disconnect()
    qtbot.waitUntil(lambda: pm_panel._backend_state is PM5020State.DISCONNECTED, timeout=3000)

    shg.start_capture(destination_root=tmp_path / "run4")
    qtbot.waitUntil(lambda: finished_spy.count() == 4, timeout=5000)
    assert finished_spy.at(3)[0] is True

    window.close()
    qtbot.waitUntil(lambda: window._shutdown_complete, timeout=5000)


def test_double_resume_race_disables_second_resume_and_converges_interval(qtbot):
    from logic.pm5020_monitor import PM5020MonitorWorker

    panel = PM5020Panel(worker=PM5020MonitorWorker(simulator_factory=DummyPM5020))
    qtbot.addWidget(panel)
    panel._connect()
    qtbot.waitUntil(lambda: panel._backend_state is PM5020State.IDLE, timeout=3000)
    qtbot.waitUntil(lambda: panel._configuration_applied, timeout=2000)

    panel._start()
    qtbot.waitUntil(lambda: panel._monitor_session and panel._acknowledged_interval_ms == 1000, timeout=3000)
    panel.pause_resume_button.click()
    qtbot.waitUntil(lambda: panel._paused, timeout=2000)

    # Set resume target to 500 ms and hold worker resume in flight so we can edit before Monitoring ack arrives.
    panel.interval_unit.setCurrentText("ms")
    panel.interval.setText("500")
    panel.interval.editingFinished.emit()
    assert panel._requested_interval_ms == 500

    resume_spy = QSignalSpy(panel.resume_requested)
    panel.resume_requested.disconnect(panel.worker.resume_monitoring)
    dispatched_resumes: list[int] = []
    panel.resume_requested.connect(dispatched_resumes.append)

    # First Resume click records 500 ms in flight and immediately disables pause_resume_button.
    panel.pause_resume_button.click()
    assert dispatched_resumes == [500]
    assert panel._resuming_interval_ms == 500
    assert not panel.pause_resume_button.isEnabled()

    # Edit interval to 750 ms while resume is still in flight; button stays disabled and duplicate Resume is ignored.
    panel.interval.setText("750")
    panel.interval.editingFinished.emit()
    assert panel._requested_interval_ms == 750
    assert panel._resuming_interval_ms == 500
    assert not panel.pause_resume_button.isEnabled()
    panel._toggle_pause_resume()
    assert dispatched_resumes == [500]
    assert resume_spy.count() == 1

    # Deliver the original 500 ms resume to the real worker; panel detects 750 != 500 and converges.
    panel.resume_requested.disconnect(dispatched_resumes.append)
    panel.resume_requested.connect(panel.worker.resume_monitoring)
    panel.resume_requested.emit(500)
    qtbot.waitUntil(
        lambda: (
            not panel._paused
            and panel._resuming_interval_ms is None
            and panel._pending_interval_request is None
            and panel._acknowledged_interval_ms == 750
        ),
        timeout=3000,
    )
    assert panel._trace_final_poll_ms == 750
    assert panel.worker._timer is not None
    assert panel.worker._timer.interval() == 750
    assert panel.pause_resume_button.isEnabled()
    assert panel.pause_resume_button.text() == "Pause"

    panel.request_shutdown()
    qtbot.waitUntil(lambda: panel.shutdown_finished, timeout=3000)


def test_connection_generation_stays_synced_across_failed_connect_sync_reject_and_failed_recovery(
    qtbot, monkeypatch, tmp_path
):
    from config_model import AppConfig
    from hardware.dummy_ct400 import DummyCT400
    from ui.main_window import MainWindow

    settings = AppSettings(QSettings(str(tmp_path / "shg-pm-r206.ini"), QSettings.Format.IniFormat))
    monkeypatch.setattr(MainWindow, "_begin_lazy_init", lambda _self: None)
    config = AppConfig.from_ini_dict(
        {
            "Instruments": {
                "ct400_backend": "simulation",
                "pm5020_backend": "simulation",
                "edfa_backend": "simulation",
            }
        }
    )
    window = MainWindow(config, settings=settings)
    qtbot.addWidget(window)
    window._on_ct400_initialized(DummyCT400(scan_duration=0.0))

    shg = window.shg_tab
    pm_panel = window.pm5020_panel
    finished_spy = QSignalSpy(shg.finished)

    # (a) Failed request_connect() must NOT drift panel._connection_generation ahead of worker.
    fail_connect = {"once": True}

    def factory_fail_connect_once():
        if fail_connect["once"]:
            fail_connect["once"] = False
            return DummyPM5020(fail_operations={"connect"})
        return DummyPM5020()

    pm_panel.worker._simulator_factory = factory_fail_connect_once
    pm_panel.request_connect()
    qtbot.waitUntil(
        lambda: not pm_panel._connection_request_pending and "connection failed" in pm_panel.error_label.text().lower(),
        timeout=3000,
    )
    assert pm_panel._backend_state is PM5020State.DISCONNECTED
    assert pm_panel._connection_generation == pm_panel.worker._connection_generation == 0
    assert pm_panel._next_connection_generation == 1

    shg.start_capture(destination_root=tmp_path / "run_after_failed_connect")
    qtbot.waitUntil(lambda: finished_spy.count() == 1, timeout=5000)
    assert finished_spy.at(0)[0] is True

    # (b) F-05 connect rejected while _sync_token is held must NOT drift panel._connection_generation.
    gen_before_sync_reject = pm_panel.worker._connection_generation
    pm_panel.worker._sync_token = 777
    pm_panel.request_connect()
    qtbot.waitUntil(
        lambda: (
            not pm_panel._connection_request_pending
            and "reserved for synchronized acquisition" in pm_panel.error_label.text().lower()
        ),
        timeout=3000,
    )
    assert pm_panel._connection_generation == pm_panel.worker._connection_generation == gen_before_sync_reject
    pm_panel.worker._sync_token = None

    shg.start_capture(destination_root=tmp_path / "run_after_sync_reject")
    qtbot.waitUntil(lambda: finished_spy.count() == 2, timeout=5000)
    assert finished_spy.at(1)[0] is True

    # (c) Failed confirm_recovery() must keep panel and worker generations aligned, and subsequent recovery + SHG work.
    class FailCloseOnceDummyPM(DummyPM5020):
        def __init__(self):
            super().__init__()
            self.fail_next_close = True

        def close(self) -> None:
            if self.fail_next_close:
                self.fail_next_close = False
                self._set_state(PM5020State.ERROR)
                raise OSError("simulated disconnect close failure")
            super().close()

    use_fail_close = {"once": True}

    def factory_fail_close_once():
        if use_fail_close["once"]:
            use_fail_close["once"] = False
            return FailCloseOnceDummyPM()
        return DummyPM5020()

    pm_panel.worker._simulator_factory = factory_fail_close_once
    pm_panel.request_connect()
    qtbot.waitUntil(lambda: pm_panel._backend_state is PM5020State.IDLE, timeout=3000)
    assert pm_panel._connection_generation == pm_panel.worker._connection_generation

    pm_panel.request_disconnect()
    qtbot.waitUntil(
        lambda: pm_panel.is_quarantined and not pm_panel._connection_request_pending,
        timeout=3000,
    )
    gen_after_quarantine = pm_panel.worker._connection_generation
    assert pm_panel._connection_generation == gen_after_quarantine

    real_confirm = window.device_lease_registry.confirm_recovery

    def fail_recovery_once(lease, *, operator_confirmed=False):
        raise RuntimeError("simulated recovery failure")

    monkeypatch.setattr(window.device_lease_registry, "confirm_recovery", fail_recovery_once)
    assert pm_panel.confirm_recovery(operator_confirmed=True) is True
    qtbot.waitUntil(
        lambda: not pm_panel._connection_request_pending and "recovery failed" in pm_panel.error_label.text().lower(),
        timeout=3000,
    )
    assert pm_panel.is_quarantined is True
    assert pm_panel._connection_generation == pm_panel.worker._connection_generation == gen_after_quarantine

    monkeypatch.setattr(window.device_lease_registry, "confirm_recovery", real_confirm)
    assert pm_panel.confirm_recovery(operator_confirmed=True) is True
    qtbot.waitUntil(
        lambda: (
            not pm_panel.is_quarantined
            and not pm_panel._connection_request_pending
            and pm_panel._backend_state is PM5020State.DISCONNECTED
        ),
        timeout=3000,
    )
    assert pm_panel._connection_generation == pm_panel.worker._connection_generation
    assert pm_panel._connection_generation > gen_after_quarantine

    shg.start_capture(destination_root=tmp_path / "run_after_recovery")
    qtbot.waitUntil(lambda: finished_spy.count() == 3, timeout=5000)
    assert finished_spy.at(2)[0] is True

    window.close()
    qtbot.waitUntil(lambda: window._shutdown_complete, timeout=5000)


def test_pm5020_axes_disable_auto_si_prefix_across_units_and_ranges(qtbot):
    panel = PM5020Panel()
    qtbot.addWidget(panel)

    for channel in (panel.ch1, panel.ch2):
        # Test dBm and W scaling paths (mW, uW, nW) plus elapsed time axis.
        for unit, power_w in (("dBm", 1e-7), ("W", 5e-3), ("W", 5e-6), ("W", 5e-9)):
            channel.unit.setCurrentText(unit)
            channel._rows = [(0.001, power_w), (0.002, power_w * 2.0)]
            channel.redraw(elapsed_now=0.002, window_s=10.0)
            for axis in (channel.plot.getAxis("left"), channel.plot.getAxis("bottom")):
                assert axis.autoSIPrefix is False
                axis.setRange(0.0, 1e-4)
                axis.updateAutoSIPrefix()
                assert axis.autoSIPrefixScale == pytest.approx(1.0)
                assert axis.labelUnitPrefix == ""
                axis.setRange(0.0, 1e6)
                axis.updateAutoSIPrefix()
                assert axis.autoSIPrefixScale == pytest.approx(1.0)
                assert axis.labelUnitPrefix == ""
            assert channel.curve.opts["connect"] == "finite"
    panel.close()


def test_pm5020_save_traces_succeeds_after_backward_ntp_step_and_marks_saved(qtbot, tmp_path, monkeypatch):
    from datetime import UTC, datetime, timedelta

    from hardware.pm5020_types import ChannelConfig

    class Dialog:
        DialogCode = QDialog.DialogCode

        def __init__(self, _directory, _basename, _formats, _parent, *, title):
            self.export_request = SimpleNamespace(
                directory=tmp_path,
                base_name="ntp_session",
                csv=True,
                mat=True,
                comment="ntp test",
            )

        def exec(self):
            return self.DialogCode.Accepted

    warnings = []
    monkeypatch.setattr("ui.pm5020_panel.PowerMonitorExportDialog", Dialog)
    monkeypatch.setattr(QMessageBox, "warning", lambda *_args: warnings.append(_args))
    monkeypatch.setattr(QMessageBox, "information", lambda *_args: QMessageBox.StandardButton.Ok)

    panel = PM5020Panel()
    qtbot.addWidget(panel)
    t0 = datetime(2026, 12, 5, 12, 0, 10, 500000, tzinfo=UTC)
    panel._trace_session_generation = 1
    panel._trace_samples = [
        (PowerReading(PowerChannel.CH1, 0.005, t0), 0.0),
        (PowerReading(PowerChannel.CH1, 0.0051, t0 + timedelta(seconds=1)), 1.0),
    ]
    panel._trace_configs = ((PowerChannel.CH1, ChannelConfig(wavelength_nm=1550.0)),)
    panel._trace_started_at_utc = t0
    panel._trace_completed_at_utc = t0 - timedelta(seconds=2)
    panel._trace_recording_active = False
    panel._monitor_session = False
    panel._update_controls()
    assert panel.has_unsaved_acquisition() is True

    panel._save_traces()
    qtbot.waitUntil(
        lambda: (tmp_path / "ntp_session.csv").is_file() and not panel._trace_export_lifecycle.busy,
        timeout=10000,
    )

    assert warnings == []
    csv_text = (tmp_path / "ntp_session.csv").read_text(encoding="utf-8")
    assert "# WallClockStepDetected: True" in csv_text
    assert panel.has_unsaved_acquisition() is False
    panel.request_shutdown()
    assert panel.shutdown_finished


def test_pm5020_unsaved_traces_confirm_before_overwrite_and_clear(qtbot, monkeypatch):
    from ui.unsaved_prompts import suppress_unsaved_prompts

    panel = PM5020Panel()
    qtbot.addWidget(panel)
    panel._backend_state = PM5020State.IDLE
    panel._configuration_applied = True
    panel._on_monitoring_started(0, 1)
    panel._on_reading(PowerReading.now(PowerChannel.CH1, 1e-3), 0.1)
    panel._on_activity_state("Connected / idle")
    assert panel.has_unsaved_acquisition() is True

    start_requests = []
    panel.start_requested.connect(start_requests.append)
    prompts = []
    answers = [
        QMessageBox.StandardButton.No,
        QMessageBox.StandardButton.No,
        QMessageBox.StandardButton.Yes,
    ]
    monkeypatch.setattr(
        QMessageBox,
        "question",
        lambda _parent, title, _msg, *_args: prompts.append(title) or answers.pop(0),
    )

    with suppress_unsaved_prompts(False):
        panel._start()
        assert start_requests == []
        assert len(panel._trace_samples) == 1

        assert panel.clear_trace_recording() is False
        assert len(panel._trace_samples) == 1

        assert panel.clear_trace_recording() is True
        assert len(panel._trace_samples) == 0
        assert panel.has_unsaved_acquisition() is False

        # Once cleared (no unsaved traces), starting no longer prompts.
        panel._start()
        assert len(start_requests) == 1
        assert len(prompts) == 3

    panel.request_shutdown()
    assert panel.shutdown_finished


def test_pm5020_clear_plot_button_prompts_for_unsaved_trace_and_respects_cancel(qtbot, monkeypatch):
    from ui.unsaved_prompts import suppress_unsaved_prompts

    panel = PM5020Panel()
    qtbot.addWidget(panel)
    panel._on_monitoring_started(0, 1)
    panel._on_reading(PowerReading.now(PowerChannel.CH1, 1e-3), 0.1)
    panel._on_reading(PowerReading.now(PowerChannel.CH2, 2e-9), 0.2)
    panel._on_activity_state("Connected / idle")
    assert panel.has_unsaved_acquisition() is True
    assert "captured CH1 trace samples" in panel.ch1.clear_button.toolTip()

    prompts: list[str] = []
    answers = [QMessageBox.StandardButton.No, QMessageBox.StandardButton.Yes, QMessageBox.StandardButton.Yes]
    monkeypatch.setattr(
        QMessageBox,
        "question",
        lambda _parent, title, _msg, *_args: prompts.append(title) or answers.pop(0),
    )

    with suppress_unsaved_prompts(False):
        panel.ch1.clear_button.click()
        assert len(panel.ch1._rows) == 1
        assert len(panel._trace_samples) == 2

        panel.ch1.clear_button.click()
        assert len(panel.ch1._rows) == 0
        assert len(panel._trace_samples) == 1
        assert panel.has_unsaved_acquisition() is True

        panel.ch2.clear_button.click()
        assert len(panel.ch2._rows) == 0
        assert len(panel._trace_samples) == 0
        assert panel.has_unsaved_acquisition() is False
        assert not panel.ch1.save_traces_button.isEnabled()
        assert len(prompts) == 3

    panel.request_shutdown()
    assert panel.shutdown_finished


def test_pm5020_trace_buffer_is_bounded_and_exports_off_gui_thread_with_shutdown_deferral(qtbot, tmp_path, monkeypatch):
    import ui.pm5020_panel as pm_mod

    class Dialog:
        DialogCode = QDialog.DialogCode

        def __init__(self, _directory, _basename, _formats, _parent, *, title):
            self.export_request = SimpleNamespace(
                directory=tmp_path,
                base_name="bounded_async",
                csv=True,
                mat=True,
                comment="async test",
            )

        def exec(self):
            return self.DialogCode.Accepted

    builder_threads: list[int] = []
    builder_entered = threading.Event()
    release_builder = threading.Event()
    original_builder = pm_mod.build_pm5020_trace_export_from_columns

    def _blocked_builder(*args, **kwargs):
        builder_threads.append(threading.get_ident())
        builder_entered.set()
        assert release_builder.wait(timeout=5.0)
        return original_builder(*args, **kwargs)

    info_calls: list[object] = []
    monkeypatch.setattr(pm_mod, "PowerMonitorExportDialog", Dialog)
    monkeypatch.setattr(pm_mod, "build_pm5020_trace_export_from_columns", _blocked_builder)
    monkeypatch.setattr(QMessageBox, "information", lambda *args: info_calls.append(args))

    gui_thread_id = threading.get_ident()
    panel = PM5020Panel(max_trace_samples=6)
    qtbot.addWidget(panel)
    panel._on_monitoring_started(0, 1)
    for index in range(10):
        ch = PowerChannel.CH1 if index % 2 == 0 else PowerChannel.CH2
        panel._on_reading(PowerReading.now(ch, (index + 1) * 1e-3), index * 0.25)
    panel._on_activity_state("Connected / idle")

    assert len(panel._trace_samples) == 6
    assert panel._trace_dropped_count() == 4
    assert "CH1 and CH2" in panel.ch1.save_traces_button.toolTip()
    assert "4 older samples dropped" in panel.ch1.save_traces_button.toolTip()

    panel.ch1.save_traces_button.click()
    qtbot.waitUntil(builder_entered.is_set, timeout=5000)
    assert builder_threads == [builder_threads[0]]
    assert builder_threads[0] != gui_thread_id
    assert panel._trace_export_lifecycle.busy is True

    # Requesting close/shutdown while export is in flight defers cleanly until worker retirement.
    assert panel.close() is False
    assert panel._shutdown_requested is True
    assert panel.shutdown_finished is False
    assert panel._shutdown_complete is False

    release_builder.set()
    qtbot.waitUntil(lambda: panel.shutdown_finished and panel._shutdown_complete, timeout=10000)
    assert not panel._trace_export_lifecycle.busy
    assert info_calls == []
    csv_text = (tmp_path / "bounded_async.csv").read_text(encoding="utf-8")
    assert "# SampleCount: 6" in csv_text
    assert "# DroppedSampleCount: 4" in csv_text
    assert (tmp_path / "bounded_async.mat").is_file()


def test_pm5020_skips_hidden_redraws_and_flushes_on_show(qtbot, monkeypatch):
    panel = PM5020Panel()
    panel._redraw_timer.setInterval(5)
    qtbot.addWidget(panel)
    panel.show()
    _until(qtbot, lambda: not panel._redraw_pending)
    panel.hide()

    redraw_counts = {"ch1": 0, "ch2": 0}
    orig_ch1 = panel.ch1.redraw
    orig_ch2 = panel.ch2.redraw

    def _count_ch1(*args, **kwargs):
        redraw_counts["ch1"] += 1
        return orig_ch1(*args, **kwargs)

    def _count_ch2(*args, **kwargs):
        redraw_counts["ch2"] += 1
        return orig_ch2(*args, **kwargs)

    monkeypatch.setattr(panel.ch1, "redraw", _count_ch1)
    monkeypatch.setattr(panel.ch2, "redraw", _count_ch2)

    for index in range(5):
        t_s = (index + 1) * 0.25
        panel._on_reading(PowerReading.now(PowerChannel.CH1, 0.003 + index * 1e-4), t_s)
        panel._on_reading(PowerReading.now(PowerChannel.CH2, 5e-9 + index * 1e-10), t_s + 0.01)
        panel._on_activity_state("Monitoring")
    assert not panel._redraw_timer.isActive()
    qtbot.wait(20)

    assert redraw_counts == {"ch1": 0, "ch2": 0}
    assert panel._redraw_pending is True

    # Restoring visibility flushes once with the latest readings rendered.
    panel.show()
    assert redraw_counts == {"ch1": 1, "ch2": 1}
    assert panel._redraw_pending is False
    assert panel.ch1.curve.getData()[1][-1] == pytest.approx(3.4)
    assert panel.ch2.curve.getData()[1][-1] == pytest.approx(5.4)
    panel.close()


def test_pm5020_coalesces_multichannel_updates_into_single_redraw_per_cycle(qtbot, monkeypatch):
    panel = PM5020Panel()
    qtbot.addWidget(panel)
    panel.show()
    _until(qtbot, lambda: not panel._redraw_pending)

    redraw_counts = {"ch1": 0, "ch2": 0}
    orig_ch1 = panel.ch1.redraw
    orig_ch2 = panel.ch2.redraw

    def _count_ch1(*args, **kwargs):
        redraw_counts["ch1"] += 1
        return orig_ch1(*args, **kwargs)

    def _count_ch2(*args, **kwargs):
        redraw_counts["ch2"] += 1
        return orig_ch2(*args, **kwargs)

    monkeypatch.setattr(panel.ch1, "redraw", _count_ch1)
    monkeypatch.setattr(panel.ch2, "redraw", _count_ch2)

    # 1) Full worker cycle: CH1 + CH2 followed by "Monitoring" activity flushes exactly once.
    panel._on_reading(PowerReading.now(PowerChannel.CH1, 0.004), 0.25)
    panel._on_reading(PowerReading.now(PowerChannel.CH2, 7e-9), 0.26)
    assert redraw_counts == {"ch1": 0, "ch2": 0}
    panel._on_activity_state("Monitoring")
    assert redraw_counts == {"ch1": 1, "ch2": 1}

    # 2) Back-to-back readings without activity transition coalesce through the single-shot timer.
    panel._on_reading(PowerReading.now(PowerChannel.CH1, 0.005), 0.50)
    panel._on_reading(PowerReading.now(PowerChannel.CH2, 8e-9), 0.51)
    assert redraw_counts == {"ch1": 1, "ch2": 1}
    _until(qtbot, lambda: not panel._redraw_pending)
    assert redraw_counts == {"ch1": 2, "ch2": 2}
    panel.close()


def test_pm5020_update_controls_reuses_cached_icons_without_per_tick_regeneration(qtbot, monkeypatch):
    import ui.pm5020_panel as pm_mod

    panel = PM5020Panel()
    qtbot.addWidget(panel)

    icon_calls = 0

    def _fail_qicon(*_args, **_kwargs):
        nonlocal icon_calls
        icon_calls += 1
        raise AssertionError("PM5020Panel._update_controls() must reuse cached QIcons")

    monkeypatch.setattr(pm_mod, "QIcon", _fail_qicon)
    for step in range(10):
        panel._paused = bool(step % 2)
        panel._update_controls()
        panel._update_controls()
    assert icon_calls == 0
    panel.close()


def test_mainwindow_defers_close_for_active_pm5020_async_export(qtbot, monkeypatch, tmp_path):
    import ui.pm5020_panel as pm_mod

    class Dialog:
        DialogCode = QDialog.DialogCode

        def __init__(self, _directory, _basename, _formats, _parent, *, title):
            self.export_request = SimpleNamespace(
                directory=tmp_path,
                base_name="mw_deferred",
                csv=True,
                mat=False,
                comment="mw close test",
            )

        def exec(self):
            return self.DialogCode.Accepted

    entered = threading.Event()
    release = threading.Event()
    original_builder = pm_mod.build_pm5020_trace_export_from_columns

    def _slow_builder(*args, **kwargs):
        entered.set()
        assert release.wait(timeout=5.0)
        return original_builder(*args, **kwargs)

    monkeypatch.setattr(pm_mod, "PowerMonitorExportDialog", Dialog)
    monkeypatch.setattr(pm_mod, "build_pm5020_trace_export_from_columns", _slow_builder)
    monkeypatch.setattr(QMessageBox, "information", lambda *_args: QMessageBox.StandardButton.Ok)

    window = build_test_mainwindow(
        qtbot,
        monkeypatch,
        config=make_in_memory_config(instruments_overrides={"pm5020_backend": "simulation"}),
        settings_path=tmp_path / "mw-pm-export.ini",
        stub_histogram=True,
        stub_log_console=True,
        stub_monitor_thread=True,
    )
    panel = window.pm5020_panel
    panel._on_monitoring_started(0, 1)
    panel._on_reading(PowerReading.now(PowerChannel.CH1, 1e-3), 0.1)
    panel._on_activity_state("Connected / idle")

    panel._save_traces()
    qtbot.waitUntil(entered.is_set, timeout=5000)
    assert panel.shutdown_finished is False

    assert window.close() is False
    assert window._pending_pm5020_close is True
    assert window._shutdown_complete is False

    release.set()
    qtbot.waitUntil(lambda: window._shutdown_complete, timeout=10000)
    assert panel.shutdown_finished is True
    assert (tmp_path / "mw_deferred.csv").is_file()


def test_unstarted_pm5020_panel_does_not_leak_task_runner_on_delete(qtbot) -> None:
    """Closing/deleting an unstarted PM5020Panel must not leak TaskRunner under QCoreApplication (QT-010)."""
    from PySide6.QtCore import QCoreApplication
    from shiboken6 import isValid

    from logic.task_runner import TaskRunner

    core_app = QCoreApplication.instance()
    assert core_app is not None

    panel = PM5020Panel(backend_mode="simulation")
    runner = panel.task
    assert runner.parent() is panel
    assert runner not in core_app.children()

    panel.request_shutdown()
    assert panel.shutdown_finished is True
    assert isValid(runner)
    assert not runner.worker_thread.isRunning()

    panel.close()
    panel.deleteLater()
    qtbot.waitUntil(lambda: not isValid(runner), timeout=3000)
    assert runner not in core_app.children()

    # Starting a panel reparents its TaskRunner to QCoreApplication and retires cleanly.
    started_panel = PM5020Panel(backend_mode="simulation")
    qtbot.addWidget(started_panel)
    started_runner = started_panel.task
    assert started_runner.parent() is started_panel
    started_panel.request_connect()
    qtbot.waitUntil(lambda: started_panel._backend_state is PM5020State.IDLE, timeout=5000)
    assert started_runner.parent() is core_app
    assert isinstance(started_runner, TaskRunner)
    started_panel.request_shutdown()
    qtbot.waitUntil(lambda: started_panel.shutdown_finished and not isValid(started_runner), timeout=5000)
    assert started_runner not in core_app.children()
