"""PM5020 panel offline controls, units/validators, preferences, redraw coalescing, quarantine UI, and trace export tests."""

from __future__ import annotations

import math
import threading
from contextlib import ExitStack
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import numpy as np
import pytest
from PySide6.QtCore import QLocale, QSettings, QSignalBlocker, QTimer
from PySide6.QtGui import QDoubleValidator
from PySide6.QtTest import QSignalSpy
from PySide6.QtWidgets import QMessageBox

import ui.pm5020_panel as pm_mod
from hardware.dummy_ct400 import DummyCT400
from hardware.dummy_pm5020 import DummyPM5020
from hardware.pm5020 import TLPMXPM5020
from hardware.pm5020_types import ChannelConfig, PM5020State, PowerChannel, PowerReading
from logic.device_lease_registry import (
    DeviceBusyError,
    DeviceRecoveryRequired,
    DeviceResource,
    LeaseState,
)
from logic.shutdown_coordinator import PendingCloseFlag
from tests.pure_helpers import FakeTLPMX, make_in_memory_config
from tests.qt_helpers import (
    build_test_mainwindow,
    make_settings,
    module_widget_scope,
    stub_dialog_exec,
    stub_message_boxes,
)
from ui.app_settings import AppSettings
from ui.pm5020_panel import PM5020Panel
from ui.unsaved_prompts import suppress_unsaved_prompts

_EQ = np.testing.assert_array_equal


def _edit(field, text: str) -> None:
    field.setText(text)
    field.editingFinished.emit()


def _make_panel(qtbot=None, *, worker=None, settings=None, backend_mode="simulation", resource_name=""):
    panel = PM5020Panel(worker=worker, settings=settings, backend_mode=backend_mode, resource_name=resource_name)
    panel.configuration_timer.setInterval(0)
    if qtbot is not None:
        qtbot.addWidget(panel)
    return panel


def _until(qtbot, pred, ms: int = 2000) -> None:
    qtbot.waitUntil(pred, timeout=ms)


def _reloaded(path) -> AppSettings:
    return AppSettings(QSettings(str(path), QSettings.Format.IniFormat))


def _record_offline(p: PM5020Panel, *samples: tuple[PowerChannel, float, float], finish: bool = True) -> None:
    p.action_coordinator.on_monitoring_started(0, 1)
    for ch, watts, t_s in samples:
        p.handle_reading(PowerReading.now(ch, watts), t_s)
    if finish:
        p.handle_activity_state("Connected / idle")


def _reset_pm5020_panel(panel: PM5020Panel) -> None:
    panel.hide()
    panel.configuration_timer.stop()
    panel.traces.redraw_timer.stop()
    for ch, default_wl, default_unit in ((panel.ch1, "1550.0", "mW"), (panel.ch2, "775.0", "nW")):
        with ExitStack() as stack:
            for w in (
                ch.enabled,
                ch.wavelength,
                ch.auto_range,
                ch.manual_range,
                ch.range_unit,
                ch.unit,
                ch.input_filter,
            ):
                stack.enter_context(QSignalBlocker(w))
            ch.enabled.setChecked(True)
            ch.wavelength.setText(default_wl)
            ch.auto_range.setChecked(True)
            ch.range_unit.setCurrentText("mW")
            ch.previous_range_unit = "mW"
            ch.set_range_validator("mW")
            ch.manual_range.setText("1")
            ch.manual_range.setEnabled(False)
            ch.range_unit.setEnabled(False)
            ch.unit.setCurrentText(default_unit)
            ch.input_filter.setChecked(False)
        ch.plot.setLabel("left", "Optical power", units=default_unit, siPrefixEnableRanges=())
        ch.plot.getAxis("left").enableAutoSIPrefix(False)
        ch.rendered_left_unit = default_unit
        ch.plot.getViewBox().enableAutoRange()
        ch.clear_history()

    with QSignalBlocker(panel.interval_unit), QSignalBlocker(panel.interval), QSignalBlocker(panel.history):
        panel.interval_unit.setCurrentText("s")
        v = QDoubleValidator(0.25, 5.0, 3, panel.interval)
        v.setLocale(QLocale.c())
        panel.interval.setValidator(v)
        panel.interval.setText("1")
        panel.history.setCurrentIndex(0)

    panel.reset_for_test_reuse()

    panel.interval.setToolTip("Requested polling interval; actual acquisition rate depends on USB/instrument latency")
    panel.configuration_timer.setInterval(0)
    panel.traces.redraw_timer.setInterval(20)
    s = panel.session
    s.backend_state, s.activity = PM5020State.DISCONNECTED, "Disconnected"
    s.connection_generation = s.next_connection_generation = 0
    s.monitor_session_id = s.settings_revision = 0
    s.configuration_request_id = s.interval_request_id = 0
    s.pending_interval_request = None
    s.in_flight_interval_requests.clear()
    s.resuming_interval_ms = None
    s.monitor_session = s.paused = s.configuration_applied = False
    s.configuration_dirty = True
    s.requested_interval_ms = s.acknowledged_interval_ms = s.starting_interval_ms = 1000
    s.last_elapsed, s.pending_configuration = 0.0, None
    s.pending_start_configs = ()
    t = panel.traces
    t.clear_samples()
    t.configs = ()
    t.started_at_utc = t.completed_at_utc = None
    t.recording_active = False
    t.initial_poll_ms = t.final_poll_ms = 1000
    t.session_generation = 0
    t.saved_generation = t.export_generation = None
    t.overflow_warned = False
    t.last_save_tooltip_dropped = None
    panel.error_label.clear()
    panel.error_label.hide()
    panel.redraw_now()
    t.redraw_pending = True
    panel.update_controls()


@pytest.fixture(scope="module")
def module_pm5020_panel(qapp, tmp_path_factory):
    settings = make_settings(tmp_path_factory.mktemp("pm5020-mod") / "settings.ini")
    with module_widget_scope(qapp, lambda: _make_panel(settings=settings)) as panel:
        yield panel


@pytest.fixture
def shared_panel(module_pm5020_panel: PM5020Panel):
    original_settings = module_pm5020_panel.settings
    _reset_pm5020_panel(module_pm5020_panel)
    try:
        yield module_pm5020_panel
    finally:
        module_pm5020_panel.settings = original_settings
        _reset_pm5020_panel(module_pm5020_panel)


# =============================================================================
# 1. Offline Channel Controls, Units, Redraw Coalescing & Persistent Preferences
# =============================================================================


def test_panel_does_not_start_or_connect_hardware_until_user_action(shared_panel):
    p = shared_panel
    assert not p.task.worker_thread.isRunning() and p.session.backend_state is PM5020State.DISCONNECTED
    assert p.mode_label.text() == "Simulation — readings are simulated" and not p.start_button.isEnabled()
    assert not hasattr(p, "connect_button") and not hasattr(p, "disconnect_button")
    assert math.isclose(float(p.ch1.wavelength.text()), 1550) and math.isclose(float(p.ch2.wavelength.text()), 775)


def test_offline_controls_units_clear_filters_axes_and_cached_icons(qtbot, shared_panel, monkeypatch):
    p = shared_panel
    assert p.ch1.wavelength.text() == "1550.0" and p.ch2.wavelength.text() == "775.0"
    for ch, raw, txt, val in ((p.ch1, "1549", "1549.0", 1549.0), (p.ch2, "775.125", "775.125", 775.125)):
        _edit(ch.wavelength, raw)
        assert ch.wavelength.text() == txt and ch.channel_config().wavelength_nm == pytest.approx(val)

    # Display unit rescaling + independent channel clear.
    p.show()
    assert p.ch1.plot.getAxis("left").labelUnits == "mW" and p.ch2.plot.getAxis("left").labelUnits == "nW"
    p.handle_reading(PowerReading.now(PowerChannel.CH1, 0.002), 0.3)
    p.handle_reading(PowerReading.now(PowerChannel.CH2, 8e-9), 0.3)
    assert p.ch1.reading_label.text() == "2" and p.ch2.reading_label.text() == "8"
    _until(qtbot, lambda: not p.traces.redraw_pending)
    assert p.ch1.curve.getData()[1][-1] == pytest.approx(2) and p.ch2.curve.getData()[1][-1] == pytest.approx(8)
    p.ch1.unit.setCurrentText("µW")
    assert p.ch1.plot.getAxis("left").labelUnits == "µW" and p.ch1.reading_label.text() == "2e+03"
    assert p.ch1.curve.getData()[1][-1] == pytest.approx(2000) and p.ch2.plot.getAxis("left").labelUnits == "nW"
    assert p.ch2.curve.getData()[1][-1] == pytest.approx(8) and p.ch1.trace_view.rows_snapshot()[-1][
        1
    ] == pytest.approx(0.002)
    p.ch1.clear_button.click()
    assert not p.ch1.trace_view.rows_snapshot() and p.ch1.reading_label.text() == "—"
    assert len(p.ch2.trace_view.rows_snapshot()) == 1 and p.ch2.reading_label.text() == "8"
    assert p.ch1.plot.getAxis("bottom").labelUnits == "s" and p.ch2.plot.getAxis("bottom").labelUnits == "s"
    ch1_x, ch2_x = p.ch1.plot.viewRange()[0], p.ch2.plot.viewRange()[0]
    assert ch1_x == pytest.approx(ch2_x, abs=0.05)
    assert all(lo <= 0.0 and hi >= 10.0 and (lo + hi) / 2 == pytest.approx(5.0) for lo, hi in (ch1_x, ch2_x))

    # Input filter toggles independently.
    assert not p.ch1.input_filter.isChecked() and not p.ch2.input_filter.isChecked()
    p.ch1.input_filter.click()
    assert p.ch1.channel_config().input_filter_enabled and not p.ch2.channel_config().input_filter_enabled
    p.ch1.input_filter.click()
    assert not p.ch1.channel_config().input_filter_enabled

    # Axes disable auto-SI prefix across dBm/W ranges & connect='finite'.
    for ch in (p.ch1, p.ch2):
        for unit, power_w in (("dBm", 1e-7), ("W", 5e-3), ("W", 5e-6), ("W", 5e-9)):
            ch.unit.setCurrentText(unit)
            ch.trace_view.replace_rows([(0.001, power_w), (0.002, power_w * 2.0)])
            ch.redraw(elapsed_now=0.002, window_s=10.0)
            for axis in (ch.plot.getAxis("left"), ch.plot.getAxis("bottom")):
                assert axis.autoSIPrefix is False
                for hi in (1e-4, 1e6):
                    axis.setRange(0.0, hi)
                    axis.updateAutoSIPrefix()
                    assert axis.autoSIPrefixScale == pytest.approx(1.0) and axis.labelUnitPrefix == ""
            assert ch.curve.opts["connect"] == "finite"

    # update_controls reuses cached QIcons without per-tick allocation.
    monkeypatch.setattr(pm_mod, "QIcon", lambda *_a, **_kw: pytest.fail("must reuse cached QIcons"))
    for step in range(6):
        p.session.paused = bool(step % 2)
        p.update_controls()
        p.update_controls()


def test_manual_range_all_16_unit_switches_validation_and_update_interval_range(shared_panel):
    p, ch = shared_panel, shared_panel.ch1
    ch.auto_range.setChecked(False)
    assert ch.channel_config().power_range_w == pytest.approx(0.001)
    ch.range_unit.setCurrentText("µW")
    assert float(ch.manual_range.text()) == pytest.approx(1000) and ch.channel_config().power_range_w == pytest.approx(
        0.001
    )

    cases = (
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
    )
    for text, src_unit, dst_unit in cases:
        ch.range_unit.setCurrentText(src_unit)
        ch.manual_range.setText(text)
        assert ch.manual_range.hasAcceptableInput()
        before_w = ch.manual_range_w()
        ch.range_unit.setCurrentText(dst_unit)
        assert ch.manual_range.hasAcceptableInput() and ch.channel_config().power_range_w == pytest.approx(
            before_w, rel=1e-12
        )
        ch.range_unit.setCurrentText(src_unit)
        assert ch.manual_range.hasAcceptableInput() and ch.manual_range_w() == pytest.approx(before_w, rel=1e-12)

    ch.range_unit.setCurrentText("W")
    ch.manual_range.setText("1e-15")
    assert ch.manual_range.hasAcceptableInput()
    ch.range_unit.setCurrentText("nW")
    assert ch.manual_range.hasAcceptableInput() and ch.manual_range_w() == pytest.approx(1e-15, rel=1e-12)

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

    # Update interval 250..5000 ms conversion & validation.
    assert p.interval_ms() == 1000
    p.interval_unit.setCurrentText("ms")
    assert (
        float(p.interval.text()) == pytest.approx(1000) and p.interval_ms() == 1000 and p.interval.hasAcceptableInput()
    )
    p.interval.setText("200")
    assert not p.interval.hasAcceptableInput() and not p.start_button.isEnabled()
    for txt, ms, back_val in (("250", 250, 0.25), ("5000", 5000, 5.0)):
        p.interval_unit.setCurrentText("ms")
        p.interval.setText(txt)
        assert p.interval.hasAcceptableInput() and p.interval_ms() == ms
        p.interval_unit.setCurrentText("s")
        assert float(p.interval.text()) == pytest.approx(back_val) and p.interval_ms() == ms


def test_d9_validators_reject_group_separators_and_preserve_scientific_notation(shared_panel):
    p, ch = shared_panel, shared_panel.ch1
    ch.auto_range.setChecked(False)

    # Wavelength validator: rejects thousands group separators while keeping scientific notation.
    wl_val = ch.wavelength.validator()
    assert isinstance(wl_val, QDoubleValidator)
    assert wl_val.notation() is QDoubleValidator.Notation.ScientificNotation
    assert bool(wl_val.locale().numberOptions() & QLocale.NumberOption.RejectGroupSeparator)
    ch.wavelength.setText("1,550.0")
    assert not ch.wavelength.hasAcceptableInput()
    ch.wavelength.setText("1.55e3")
    assert ch.wavelength.hasAcceptableInput()

    # Manual range validator across unit changes: preserves 1e-15..1e3 W scientific notation, rejects "1,000".
    for unit in ("W", "mW", "µW", "nW"):
        ch.range_unit.setCurrentText(unit)
        mr_val = ch.manual_range.validator()
        assert isinstance(mr_val, QDoubleValidator)
        assert mr_val.notation() is QDoubleValidator.Notation.ScientificNotation
        assert bool(mr_val.locale().numberOptions() & QLocale.NumberOption.RejectGroupSeparator)
        ch.manual_range.setText("1,000")
        assert not ch.manual_range.hasAcceptableInput()
    ch.range_unit.setCurrentText("W")
    ch.manual_range.setText("1e-15")
    assert ch.manual_range.hasAcceptableInput() and ch.manual_range_w() == pytest.approx(1e-15, rel=1e-12)
    ch.manual_range.setText("1e-4")
    assert ch.manual_range.hasAcceptableInput() and ch.manual_range_w() == pytest.approx(1e-4, rel=1e-12)

    # Interval validator across s / ms switches: rejects "1,000", accepts scientific notation within bounds.
    for unit, valid_sci in (("ms", "1e3"), ("s", "5e-1")):
        p.interval_unit.setCurrentText(unit)
        iv_val = p.interval.validator()
        assert isinstance(iv_val, QDoubleValidator)
        assert iv_val.notation() is QDoubleValidator.Notation.ScientificNotation
        assert bool(iv_val.locale().numberOptions() & QLocale.NumberOption.RejectGroupSeparator)
        p.interval.setText("1,000")
        assert not p.interval.hasAcceptableInput()
        p.interval.setText(valid_sci)
        assert p.interval.hasAcceptableInput()


def test_preferences_save_restore_extremes_and_disabled_recovery(qtbot, shared_panel, tmp_path):
    # 1. Constructor restores saved preferences without starting worker thread or acknowledging.
    s = make_settings(path := tmp_path / "panel-prefs.ini")
    s.set_pm5020_channel_preferences(
        1,
        {
            "enabled": False,
            "wavelength_nm": 1549.123456789,
            "auto_range": False,
            "power_range_w": 2.5e-6,
            "range_unit": "µW",
            "display_unit": "dBm",
            "input_filter_enabled": True,
        },
    )
    s.set_pm5020_channel_preferences(2, {"enabled": True, "wavelength_nm": 777.456789012})
    s.set_pm5020_preferences(monitor_interval_ms=2500, interval_unit="ms", history_seconds=300)
    s.sync()
    p = _make_panel(qtbot, settings=_reloaded(path))
    assert (p.ch1.wavelength.text(), p.ch2.wavelength.text()) == ("1549.123456789", "777.456789012")
    assert p.ch1.manual_range_w() == pytest.approx(2.5e-6) and p.ch1.range_unit.currentText() == "µW"
    assert p.ch1.unit.currentText() == "dBm" and p.ch1.input_filter.isChecked()
    assert not p.ch1.enabled.isChecked() and p.ch2.enabled.isChecked()
    assert (p.session.requested_interval_ms, p.interval_unit.currentText(), p.interval.text()) == (2500, "ms", "2500")
    assert (
        p.history.currentData() == 300
        and not p.session.configuration_applied
        and p.session.pending_configuration is None
    )
    assert not p.task.worker_thread.isRunning() and not p.service_controller.started and not p.start_button.isEnabled()
    p.close()

    # 2. Canonical save, invalid-interval preservation, all-disabled recovery, and binary-float/extreme restore on shared_panel.
    sp = shared_panel
    save_s = make_settings(save_path := tmp_path / "panel-save.ini")
    sp.settings = save_s
    sp.ch1.auto_range.setChecked(False)
    sp.ch1.range_unit.setCurrentText("µW")
    sp.ch1.manual_range.setText("2.5")
    sp.ch1.wavelength.setText("1550.123456789")
    sp.interval_unit.setCurrentText("ms")
    sp.interval.setText("2500")
    sp.history.setCurrentIndex(sp.history.findData(600))
    sp.save_preferences()
    save_s.sync()
    rel = _reloaded(save_path)
    ch1 = rel.pm5020_channel_preferences(1)
    assert ch1["power_range_w"] == pytest.approx(2.5e-6) and ch1["range_unit"] == "µW"
    assert ch1["wavelength_nm"] == pytest.approx(1550.123456789)
    assert rel.pm5020_preferences() == {"monitor_interval_ms": 2500, "interval_unit": "ms", "history_seconds": 600}

    inv_s = make_settings(inv_path := tmp_path / "invalid-interval.ini")
    inv_s.set_pm5020_preferences(monitor_interval_ms=1000, interval_unit="s", history_seconds=10)
    sp.settings = inv_s
    sp.interval_unit.setCurrentText("ms")
    sp.interval.setText("")
    sp.history.setCurrentIndex(sp.history.findData(600))
    sp.save_preferences()
    inv_s.sync()
    assert _reloaded(inv_path).pm5020_preferences() == {
        "monitor_interval_ms": 1000,
        "interval_unit": "ms",
        "history_seconds": 600,
    }

    dis_s = make_settings(tmp_path / "disabled.ini")
    dis_s.set_pm5020_channel_preferences(1, {"enabled": False})
    dis_s.set_pm5020_channel_preferences(2, {"enabled": False})
    sp.restore_preferences(dis_s)
    assert sp.ch1.enabled.isChecked() and not sp.ch2.enabled.isChecked()
    assert not sp.session.configuration_applied and sp.session.pending_configuration is None

    for range_w, unit, expected_txt in ((1e-15, "W", None), (1e3, "W", None), (3.0 * 1e-9, "µW", "0.003")):
        ext_s = make_settings(tmp_path / f"range-{range_w}.ini")
        ext_s.set_pm5020_channel_preferences(1, {"auto_range": False, "power_range_w": range_w, "range_unit": unit})
        sp.restore_preferences(ext_s)
        assert sp.ch1.manual_range.hasAcceptableInput() and sp.ch1.manual_range_w() == pytest.approx(range_w, rel=1e-12)
        if expected_txt is not None:
            assert sp.ch1.manual_range.text() == expected_txt


def test_inflight_poll_interval_revert_and_pause_edit_converge_trace_metadata(shared_panel):
    p = shared_panel
    p.interval_update_requested.disconnect(p.worker.update_monitor_interval)
    emitted: list[tuple[int, int, int, int]] = []
    cb = lambda g, s, r, ms: emitted.append((g, s, r, ms))
    p.interval_update_requested.connect(cb)
    try:
        p.session.backend_state, p.session.connection_generation = PM5020State.IDLE, 1
        p.session.starting_interval_ms = p.session.requested_interval_ms = 1000
        p.action_coordinator.on_monitoring_started(1, 1)
        assert p.session.acknowledged_interval_ms == 1000 and p.traces.final_poll_ms == 1000

        # 1000 -> 500 -> 1000 ms BEFORE ack must NOT suppress the revert request.
        p.interval_unit.setCurrentText("ms")
        _edit(p.interval, "500")
        _edit(p.interval, "1000")
        assert emitted == [(1, 1, 1, 500), (1, 1, 2, 1000)]
        p.handle_monitor_interval_result(1, 1, 1, True, "")
        assert p.session.acknowledged_interval_ms == 500 and p.traces.final_poll_ms == 500
        p.handle_monitor_interval_result(1, 1, 2, True, "")
        assert p.session.acknowledged_interval_ms == 1000 and p.traces.final_poll_ms == 1000
        assert "confirmed at 1000 ms" in p.interval.toolTip()

        # Edit 1000 -> 500 (req 3), pause, edit to 250; req 3 ack records 500, resume converges to 250.
        _edit(p.interval, "500")
        assert emitted[-1] == (1, 1, 3, 500)
        p.session.paused = True
        _edit(p.interval, "250")
        assert len(emitted) == 3
        p.handle_monitor_interval_result(1, 1, 3, True, "")
        assert p.session.acknowledged_interval_ms == 500 and p.traces.final_poll_ms == 500
        assert "confirmed at 500 ms" in p.interval.toolTip()
        p.session.resuming_interval_ms = 250
        p.handle_activity_state("Monitoring")
        assert p.session.acknowledged_interval_ms == 250 and p.traces.final_poll_ms == 250
    finally:
        p.interval_update_requested.disconnect(cb)
        p.interval_update_requested.connect(p.worker.update_monitor_interval)


def test_pm5020_skips_hidden_redraws_flushes_on_show_and_coalesces_multichannel_updates(
    qtbot, shared_panel, monkeypatch
):
    p = shared_panel
    p.traces.redraw_timer.setInterval(5)
    p.show()
    _until(qtbot, lambda: not p.traces.redraw_pending)
    counts = {"ch1": 0, "ch2": 0}
    orig_ch1, orig_ch2 = p.ch1.redraw, p.ch2.redraw
    monkeypatch.setattr(
        p.ch1, "redraw", lambda *a, **kw: (counts.__setitem__("ch1", counts["ch1"] + 1), orig_ch1(*a, **kw))[1]
    )
    monkeypatch.setattr(
        p.ch2, "redraw", lambda *a, **kw: (counts.__setitem__("ch2", counts["ch2"] + 1), orig_ch2(*a, **kw))[1]
    )

    # 1. Hidden panel skips redraws and flushes once when shown.
    p.hide()
    for i in range(5):
        t_s = (i + 1) * 0.25
        p.handle_reading(PowerReading.now(PowerChannel.CH1, 0.003 + i * 1e-4), t_s)
        p.handle_reading(PowerReading.now(PowerChannel.CH2, 5e-9 + i * 1e-10), t_s + 0.01)
        p.handle_activity_state("Monitoring")
    assert not p.traces.redraw_timer.isActive()
    flushed: list[bool] = []
    QTimer.singleShot(0, lambda: flushed.append(True))
    _until(qtbot, lambda: bool(flushed))
    assert counts == {"ch1": 0, "ch2": 0} and p.traces.redraw_pending is True
    p.show()
    assert counts == {"ch1": 1, "ch2": 1} and p.traces.redraw_pending is False
    assert p.ch1.curve.getData()[1][-1] == pytest.approx(3.4) and p.ch2.curve.getData()[1][-1] == pytest.approx(5.4)

    # 2. Visible multichannel cycle flushes once on "Monitoring" and once via timer coalescing.
    p.handle_reading(PowerReading.now(PowerChannel.CH1, 0.004), 2.0)
    p.handle_reading(PowerReading.now(PowerChannel.CH2, 7e-9), 2.01)
    assert counts == {"ch1": 1, "ch2": 1}
    p.handle_activity_state("Monitoring")
    assert counts == {"ch1": 2, "ch2": 2}
    p.handle_reading(PowerReading.now(PowerChannel.CH1, 0.005), 2.25)
    p.handle_reading(PowerReading.now(PowerChannel.CH2, 8e-9), 2.26)
    assert counts == {"ch1": 2, "ch2": 2}
    _until(qtbot, lambda: not p.traces.redraw_pending)
    assert counts == {"ch1": 3, "ch2": 3}


# =============================================================================
# 2. Quarantine / Operator Recovery, Generation Sync & Trace Export UI
# =============================================================================


def test_failed_physical_close_quarantines_lease_and_recovers_via_panel_and_menu(qtbot, monkeypatch, tmp_path):
    window = build_test_mainwindow(
        qtbot,
        monkeypatch,
        config=make_in_memory_config(
            instruments_overrides={
                "pm5020_backend": "physical",
                "pm5020_resource_name": "USB0::0x1313::0x80BB::SIM::INSTR",
            }
        ),
        settings_path=tmp_path / "mw-pm-recovery.ini",
    )
    panel, action, reg = window.pm5020_panel, window.pm5020_connect_action, window.device_lease_registry
    drivers = [FakeTLPMX(fail_close=True), FakeTLPMX(fail_close=True)]
    panel.worker.set_backend_factories(physical_factory=lambda: TLPMXPM5020(driver_factory=lambda: drivers.pop(0)))

    assert not panel.task.worker_thread.isRunning() and action.text() == "Connect PM5020"
    action.trigger()
    _until(qtbot, lambda: panel.session.backend_state is PM5020State.IDLE, 3000)
    assert action.text() == "Disconnect PM5020"

    # Failed close enters ERROR quarantine, blocks SHG sync lease acquisition, and surfaces menu/panel recovery.
    action.trigger()
    _until(qtbot, lambda: panel.session.backend_state is PM5020State.ERROR and panel.is_quarantined, 3000)
    _until(qtbot, lambda: not panel.session.connection_request_pending and action.text() == "Confirm PM5020 Recovery")
    snap = next(item for item in reg.snapshot() if item.resource is DeviceResource.PM5020)
    assert snap.state is LeaseState.UNCERTAIN
    with pytest.raises(DeviceBusyError):
        reg.acquire("shg", (DeviceResource.CT400, DeviceResource.PM5020))
    assert (
        panel.session.activity == "Recovery required"
        and panel.error_label.text() != ""
        and not panel.error_label.isHidden()
    )
    assert (
        panel.can_confirm_recovery
        and not panel.confirm_recovery_button.isHidden()
        and panel.confirm_recovery_button.isEnabled()
    )

    # Spurious "Disconnected" or reconnect while quarantined must never clear error_label.
    saved_error = panel.error_label.text()
    for op in (lambda: panel.handle_activity_state("Disconnected"), panel.request_connect):
        op()
        assert panel.session.activity == "Recovery required" and panel.error_label.text() == saved_error
        assert not panel.error_label.isHidden()

    with pytest.raises(DeviceRecoveryRequired):
        panel.confirm_recovery(operator_confirmed=False)
    stub_message_boxes(monkeypatch, question_result=QMessageBox.StandardButton.No)
    assert panel.prompt_operator_recovery() is False and panel.is_quarantined and not panel.error_label.isHidden()

    # Confirming recovery clears UNCERTAIN lease and allows deliberate reconnect.
    stub_message_boxes(monkeypatch, question_result=QMessageBox.StandardButton.Yes)
    action.trigger()
    _until(qtbot, lambda: not panel.is_quarantined and panel.session.backend_state is PM5020State.DISCONNECTED, 3000)
    _until(qtbot, lambda: action.text() == "Connect PM5020")
    assert panel.session.activity == "Disconnected" and panel.confirm_recovery_button.isHidden()
    snap_after = next(item for item in reg.snapshot() if item.resource is DeviceResource.PM5020)
    assert snap_after.state is None and snap_after.owner is None

    # Reconnect, quarantine again, and verify unconfirmed shutdown preserves UNCERTAIN lease quarantine.
    action.trigger()
    _until(qtbot, lambda: panel.session.backend_state is PM5020State.IDLE, 3000)
    action.trigger()
    _until(qtbot, lambda: panel.session.backend_state is PM5020State.ERROR and panel.is_quarantined, 3000)
    window.close()
    _until(qtbot, lambda: window.is_shutdown_complete(), 5000)
    snap_closed = next(item for item in reg.snapshot() if item.resource is DeviceResource.PM5020)
    assert snap_closed.state is LeaseState.UNCERTAIN
    with pytest.raises(DeviceBusyError):
        reg.acquire("shg", (DeviceResource.CT400, DeviceResource.PM5020))


def test_connection_generation_stays_synced_across_failed_connect_sync_reject_and_failed_recovery(
    qtbot, monkeypatch, tmp_path
):
    window = build_test_mainwindow(
        qtbot,
        monkeypatch,
        config=make_in_memory_config(
            instruments_overrides={"pm5020_backend": "simulation", "edfa_backend": "simulation"}
        ),
        settings_path=tmp_path / "shg-pm-r206.ini",
    )
    window.ct400_controller.init_coordinator.on_ct400_initialized(DummyCT400(scan_duration=0.0))
    shg, pm_panel = window.shg_tab, window.pm5020_panel
    finished_spy = QSignalSpy(shg.finished)

    # (a) Failed connect must not drift panel.session.connection_generation ahead of worker.
    fail_connect = {"once": True}
    pm_panel.worker.set_backend_factories(
        simulator_factory=lambda: (
            (fail_connect.__setitem__("once", False), DummyPM5020(fail_operations={"connect"}))[1]
            if fail_connect["once"]
            else DummyPM5020()
        )
    )
    pm_panel.request_connect()
    _until(
        qtbot,
        lambda: (
            not pm_panel.session.connection_request_pending
            and "connection failed" in pm_panel.error_label.text().lower()
        ),
        3000,
    )
    assert pm_panel.session.backend_state is PM5020State.DISCONNECTED
    assert pm_panel.session.connection_generation == pm_panel.worker.connection_generation == 0
    assert pm_panel.session.next_connection_generation == 1
    shg.start_capture(destination_root=tmp_path / "run_after_failed_connect")
    _until(qtbot, lambda: finished_spy.count() == 1, 5000)
    assert finished_spy.at(0)[0] is True

    # (b) F-05 connect rejected while sync_handoff.token is held must not drift generation.
    gen_before = pm_panel.worker.connection_generation
    pm_panel.worker.sync_handoff.token = 777
    pm_panel.request_connect()
    _until(
        qtbot,
        lambda: (
            not pm_panel.session.connection_request_pending
            and "reserved for synchronized acquisition" in pm_panel.error_label.text().lower()
        ),
        3000,
    )
    assert pm_panel.session.connection_generation == pm_panel.worker.connection_generation == gen_before
    pm_panel.worker.sync_handoff.token = None

    # (c) Failed confirm_recovery keeps generations aligned, and subsequent recovery + SHG capture succeed.
    class FailCloseOnceDummyPM(DummyPM5020):
        fail_next_close = True

        def close(self) -> None:
            if self.fail_next_close:
                self.fail_next_close = False
                self._set_state(PM5020State.ERROR)
                raise OSError("simulated disconnect close failure")
            super().close()

    use_fail_close = {"once": True}
    pm_panel.worker.set_backend_factories(
        simulator_factory=lambda: (
            (use_fail_close.__setitem__("once", False), FailCloseOnceDummyPM())[1]
            if use_fail_close["once"]
            else DummyPM5020()
        )
    )
    pm_panel.request_connect()
    _until(qtbot, lambda: pm_panel.session.backend_state is PM5020State.IDLE, 3000)
    assert pm_panel.session.connection_generation == pm_panel.worker.connection_generation
    pm_panel.request_disconnect()
    _until(qtbot, lambda: pm_panel.is_quarantined and not pm_panel.session.connection_request_pending, 3000)
    gen_after_q = pm_panel.worker.connection_generation
    assert pm_panel.session.connection_generation == gen_after_q

    real_confirm = window.device_lease_registry.confirm_recovery
    monkeypatch.setattr(
        window.device_lease_registry,
        "confirm_recovery",
        lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("simulated recovery failure")),
    )
    assert pm_panel.confirm_recovery(operator_confirmed=True) is True
    _until(
        qtbot,
        lambda: (
            not pm_panel.session.connection_request_pending and "recovery failed" in pm_panel.error_label.text().lower()
        ),
        3000,
    )
    assert (
        pm_panel.is_quarantined
        and pm_panel.session.connection_generation == pm_panel.worker.connection_generation == gen_after_q
    )

    monkeypatch.setattr(window.device_lease_registry, "confirm_recovery", real_confirm)
    assert pm_panel.confirm_recovery(operator_confirmed=True) is True
    _until(
        qtbot,
        lambda: (
            not pm_panel.is_quarantined
            and not pm_panel.session.connection_request_pending
            and pm_panel.session.backend_state is PM5020State.DISCONNECTED
        ),
        3000,
    )
    assert pm_panel.session.connection_generation == pm_panel.worker.connection_generation > gen_after_q
    shg.start_capture(destination_root=tmp_path / "run_after_recovery")
    _until(qtbot, lambda: finished_spy.count() == 2, 5000)
    assert finished_spy.at(1)[0] is True
    window.close()
    _until(qtbot, lambda: window.is_shutdown_complete(), 5000)


def test_trace_clearing_single_channel_and_unsaved_overwrite_prompts(shared_panel, monkeypatch):
    p = shared_panel
    _record_offline(p, (PowerChannel.CH1, 1e-3, 0.12), (PowerChannel.CH2, 1e-9, 0.13), finish=False)
    assert all(not ch.save_traces_button.isEnabled() for ch in (p.ch1, p.ch2)) and len(p.traces.samples) == 2
    assert (
        p.action_coordinator.clear_channel(p.ch1, confirm=True) is True
        and not p.ch1.trace_view.rows_snapshot()
        and len(p.ch2.trace_view.rows_snapshot()) == 1
    )
    assert len(p.traces.samples) == 1 and next(iter(p.traces.samples))[0].channel is PowerChannel.CH2
    assert (
        p.clear_history() is True
        and not p.ch1.trace_view.rows_snapshot()
        and not p.ch2.trace_view.rows_snapshot()
        and len(p.traces.samples) == 0
    )
    p.handle_reading(PowerReading.now(PowerChannel.CH1, 2e-3), 0.25)
    assert len(p.traces.samples) == 1
    p.handle_activity_state("Connected / idle")
    assert p.traces.completed_at_utc is not None and all(ch.save_traces_button.isEnabled() for ch in (p.ch1, p.ch2))
    p.action_coordinator.on_monitoring_started(0, 2)
    assert p.traces.recording_active and len(p.traces.samples) == 0
    assert all(not ch.save_traces_button.isEnabled() for ch in (p.ch1, p.ch2))
    p.handle_activity_state("Connected / idle")

    # Single-channel session records only selected channel.
    p.ch2.enabled.setChecked(False)
    _record_offline(p, (PowerChannel.CH1, 0.0, 0.5))
    assert tuple(ch for ch, _ in p.traces.configs) == (PowerChannel.CH1,) and len(p.traces.samples) == 1
    assert all(ch.save_traces_button.isEnabled() for ch in (p.ch1, p.ch2))

    # Unsaved trace confirmation prompts for start_button, clear_trace_recording(), and channel clear buttons.
    p.ch2.enabled.setChecked(True)
    p.session.backend_state, p.session.configuration_applied = PM5020State.IDLE, True
    _record_offline(p, (PowerChannel.CH1, 1e-3, 0.1), (PowerChannel.CH2, 2e-9, 0.2))
    assert p.has_unsaved_acquisition() and "captured CH1 trace samples" in p.ch1.clear_button.toolTip()
    start_reqs: list[object] = []
    p.start_requested.connect(start_reqs.append)
    boxes = stub_message_boxes(
        monkeypatch,
        question_result=[
            QMessageBox.StandardButton.No,  # start cancel
            QMessageBox.StandardButton.No,  # clear_trace_recording() cancel
            QMessageBox.StandardButton.No,  # ch1 clear cancel
            QMessageBox.StandardButton.Yes,  # ch1 clear confirm
            QMessageBox.StandardButton.Yes,  # ch2 clear confirm (clears last channel)
        ],
    )
    try:
        with suppress_unsaved_prompts(False):
            p.start_button.click()
            assert start_reqs == [] and len(p.traces.samples) == 2
            assert p.clear_trace_recording() is False and len(p.traces.samples) == 2
            p.ch1.clear_button.click()
            assert len(p.ch1.trace_view.rows_snapshot()) == 1 and len(p.traces.samples) == 2
            p.ch1.clear_button.click()
            assert (
                len(p.ch1.trace_view.rows_snapshot()) == 0
                and len(p.traces.samples) == 1
                and p.has_unsaved_acquisition()
            )
            p.ch2.clear_button.click()
            assert (
                len(p.ch2.trace_view.rows_snapshot()) == 0
                and len(p.traces.samples) == 0
                and not p.has_unsaved_acquisition()
            )
            assert not p.ch1.save_traces_button.isEnabled()
            p.start_button.click()
            assert len(start_reqs) == 1 and len(boxes.questions) == 5
    finally:
        p.start_requested.disconnect(start_reqs.append)


def test_save_traces_csv_mat_and_backward_ntp_step(qtbot, shared_panel, tmp_path, monkeypatch):
    p = shared_panel
    seen_titles: list[str] = []
    boxes = stub_message_boxes(monkeypatch)

    # 1. Cancel then accept background CSV+MAT export.
    _record_offline(p, (PowerChannel.CH1, 1e-3, 0.25), (PowerChannel.CH2, 2e-9, 0.27))
    stub_dialog_exec(
        monkeypatch, pm_mod, "PowerMonitorExportDialog", accepted=False, on_exec=lambda: seen_titles.append("rejected")
    )
    p.ch2.save_traces_button.click()
    assert seen_titles == ["rejected"] and not p.traces.lifecycle.busy

    req = SimpleNamespace(directory=tmp_path, base_name="session", csv=True, mat=True, comment="test export")
    stub_dialog_exec(
        monkeypatch,
        pm_mod,
        "PowerMonitorExportDialog",
        request_factory=lambda *_a, title="", **_kw: (seen_titles.append(title), req)[1],
    )
    p.ch1.save_traces_button.click()
    csv_path, mat_path = tmp_path / "session.csv", tmp_path / "session.mat"
    _until(qtbot, lambda: csv_path.is_file() and mat_path.is_file() and not p.traces.lifecycle.busy, 10000)
    assert seen_titles == ["rejected", "Save PM5020 Channel Traces"]
    data = np.loadtxt(csv_path, delimiter=",")
    assert data.shape == (2, 4) and data[0, 2] == 1e-3 and np.isnan(data[0, 3])
    assert np.isnan(data[1, 2]) and data[1, 3] == 2e-9 and "test export" in csv_path.read_text(encoding="utf-8")
    from scipy.io import loadmat

    _EQ(loadmat(mat_path)["sample_channel_id"].ravel(), (1, 2))

    # 2. Backward NTP wall-clock step saves cleanly with warning metadata and marks saved.
    t0 = datetime(2026, 12, 5, 12, 0, 10, 500000, tzinfo=UTC)
    p.traces.session_generation = 2
    p.traces.samples = [
        (PowerReading(PowerChannel.CH1, 0.005, t0), 0.0),
        (PowerReading(PowerChannel.CH1, 0.0051, t0 + timedelta(seconds=1)), 1.0),
    ]
    p.traces.configs = ((PowerChannel.CH1, ChannelConfig(wavelength_nm=1550.0)),)
    p.traces.started_at_utc, p.traces.completed_at_utc = t0, t0 - timedelta(seconds=2)
    p.traces.recording_active = p.session.monitor_session = False
    p.update_controls()
    assert p.has_unsaved_acquisition() is True
    ntp_req = SimpleNamespace(directory=tmp_path, base_name="ntp_session", csv=True, mat=True, comment="ntp test")
    stub_dialog_exec(monkeypatch, pm_mod, "PowerMonitorExportDialog", request_factory=lambda *_a, **_kw: ntp_req)
    p.ch1.save_traces_button.click()
    _until(qtbot, lambda: (tmp_path / "ntp_session.csv").is_file() and not p.traces.lifecycle.busy, 10000)
    assert boxes.warnings == [] and "# WallClockStepDetected: True" in (tmp_path / "ntp_session.csv").read_text(
        encoding="utf-8"
    )
    assert p.has_unsaved_acquisition() is False


def test_pm5020_trace_buffer_is_bounded_and_exports_off_gui_thread_with_shutdown_deferral(qtbot, tmp_path, monkeypatch):
    req = SimpleNamespace(directory=tmp_path, base_name="bounded_async", csv=True, mat=True, comment="async test")
    stub_dialog_exec(monkeypatch, pm_mod, "PowerMonitorExportDialog", request_factory=lambda *_a, **_kw: req)
    builder_threads: list[int] = []
    entered, release = threading.Event(), threading.Event()
    orig_builder = pm_mod.build_pm5020_trace_export_from_columns

    def _blocked_builder(*args, **kwargs):
        builder_threads.append(threading.get_ident())
        entered.set()
        assert release.wait(timeout=5.0)
        return orig_builder(*args, **kwargs)

    monkeypatch.setattr(pm_mod, "build_pm5020_trace_export_from_columns", _blocked_builder)
    boxes = stub_message_boxes(monkeypatch)

    gui_tid = threading.get_ident()
    panel = PM5020Panel(max_trace_samples=6)
    qtbot.addWidget(panel)
    panel.action_coordinator.on_monitoring_started(0, 1)
    for i in range(10):
        ch = PowerChannel.CH1 if i % 2 == 0 else PowerChannel.CH2
        panel.handle_reading(PowerReading.now(ch, (i + 1) * 1e-3), i * 0.25)
    panel.handle_activity_state("Connected / idle")

    assert len(panel.traces.samples) == 6 and panel.traces.dropped_count() == 4
    tip = panel.ch1.save_traces_button.toolTip()
    assert "CH1 and CH2" in tip and "4 older samples dropped" in tip

    panel.ch1.save_traces_button.click()
    _until(qtbot, entered.is_set, 5000)
    assert len(builder_threads) == 1 and builder_threads[0] != gui_tid and panel.traces.lifecycle.busy
    assert (
        panel.close() is False
        and panel.shutdown_flag_set
        and not panel.shutdown_finished
        and not panel.shutdown_completed
    )

    release.set()
    _until(qtbot, lambda: panel.shutdown_finished and panel.shutdown_completed, 10000)
    assert not panel.traces.lifecycle.busy and boxes.informations == []
    csv_text = (tmp_path / "bounded_async.csv").read_text(encoding="utf-8")
    assert "# SampleCount: 6" in csv_text and "# DroppedSampleCount: 4" in csv_text
    assert (tmp_path / "bounded_async.mat").is_file()


def test_mainwindow_defers_close_for_active_pm5020_async_export(qtbot, monkeypatch, tmp_path):
    req = SimpleNamespace(directory=tmp_path, base_name="mw_deferred", csv=True, mat=False, comment="mw close test")
    stub_dialog_exec(monkeypatch, pm_mod, "PowerMonitorExportDialog", request_factory=lambda *_a, **_kw: req)
    entered, release = threading.Event(), threading.Event()
    orig_builder = pm_mod.build_pm5020_trace_export_from_columns
    monkeypatch.setattr(
        pm_mod,
        "build_pm5020_trace_export_from_columns",
        lambda *a, **kw: (entered.set(), release.wait(timeout=5.0), orig_builder(*a, **kw))[2],
    )
    stub_message_boxes(monkeypatch)

    window = build_test_mainwindow(
        qtbot,
        monkeypatch,
        config=make_in_memory_config(instruments_overrides={"pm5020_backend": "simulation"}),
        settings_path=tmp_path / "mw-pm-export.ini",
    )
    panel = window.pm5020_panel
    _record_offline(panel, (PowerChannel.CH1, 1e-3, 0.1))
    panel.ch1.save_traces_button.click()
    _until(qtbot, entered.is_set, 5000)
    assert not panel.shutdown_finished and window.close() is False
    assert window.shutdown_coordinator.is_pending(PendingCloseFlag.PM5020) and not window.is_shutdown_complete()
    release.set()
    _until(qtbot, lambda: window.is_shutdown_complete(), 10000)
    assert panel.shutdown_finished and (tmp_path / "mw_deferred.csv").is_file()
