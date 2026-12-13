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
from tests.qt_helpers import cleanup_module_widget, make_settings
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
    panel._trace_samples, panel._trace_configs, panel._pending_start_configs = [], (), ()
    panel._trace_started_at_utc = panel._trace_completed_at_utc = None
    panel._trace_recording_active = False
    panel._trace_initial_poll_ms = panel._trace_final_poll_ms = 1000
    panel.error_label.clear()
    panel.error_label.hide()
    panel._redraw()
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


def test_display_units_match_initial_axes_and_rescale_existing_data(shared_panel):
    p = shared_panel
    assert p.ch1.plot.getAxis("left").labelUnits == "mW" and p.ch2.plot.getAxis("left").labelUnits == "nW"
    p._on_reading(PowerReading.now(PowerChannel.CH1, 0.002), 0.3)
    p._on_reading(PowerReading.now(PowerChannel.CH2, 8e-9), 0.3)
    assert p.ch1.reading_label.text() == "2" and p.ch2.reading_label.text() == "8"
    assert p.ch1.curve.getData()[1][-1] == pytest.approx(2) and p.ch2.curve.getData()[1][-1] == pytest.approx(8)

    p.ch1.unit.setCurrentText("µW")
    assert p.ch1.plot.getAxis("left").labelUnits == "µW" and p.ch1.reading_label.text() == "2e+03"
    assert p.ch1.curve.getData()[1][-1] == pytest.approx(2000) and p.ch2.plot.getAxis("left").labelUnits == "nW"
    assert p.ch2.curve.getData()[1][-1] == pytest.approx(8) and p.ch1._rows[-1][1] == pytest.approx(0.002)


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


def test_channel_history_clear_does_not_discard_exportable_session(shared_panel):
    p = shared_panel
    _record_offline(p, (PowerChannel.CH1, 1e-3, 0.12), (PowerChannel.CH2, 1e-9, 0.13), finish=False)
    assert all(not ch.save_traces_button.isEnabled() for ch in (p.ch1, p.ch2)) and len(p._trace_samples) == 2
    p._clear_channel(p.ch1)
    p._clear_history()
    assert not p.ch1._rows and not p.ch2._rows and len(p._trace_samples) == 2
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
