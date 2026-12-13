"""Simulation-only tests for the read-only EDFA tab, extended readback confirmation, and thread ownership."""

from __future__ import annotations

import threading
from datetime import UTC, datetime, timedelta, timezone

import pytest
import shiboken6
from PySide6.QtCore import QCoreApplication, QEvent
from PySide6.QtWidgets import QMessageBox

from hardware.dummy_edfa import DummyEDFA
from hardware.edfa_types import (
    EDFAConfiguration,
    EDFAOpticalPower,
    EDFAState,
    EDFAStatus,
    EDFATelemetry,
    PowerUnit,
)
from logic.edfa_monitor import EDFAMonitorWorker
from logic.task_runner import TaskRunner
from tests.qt_helpers import build_test_mainwindow, close_and_delete_widget, make_in_memory_config
from ui.edfa_panel import EDFAReadOnlyPanel, format_edfa_power

AGC_AVAILABLE = (1 << 0) | (1 << 20) | (1 << 21)
RESOURCE = "GPIB0::12::INSTR"


def _reset_edfa_panel(panel: EDFAReadOnlyPanel, *, resource_name: str = RESOURCE) -> None:
    panel.resource_name = resource_name
    panel._backend_state, panel._activity = EDFAState.DISCONNECTED, "Disconnected"
    panel._operation_pending = panel._monitoring = panel._configuration_pending = False
    panel._last_observations = panel._last_error = panel._last_configuration = None
    panel.error_label.clear()
    panel.error_label.hide()
    panel._update_controls()


def _until(qtbot, pred, ms: int = 3000) -> None:
    qtbot.waitUntil(pred, timeout=ms)


def _connect_idle(qtbot, p: EDFAReadOnlyPanel) -> None:
    p.request_connect()
    _until(qtbot, lambda: p._backend_state is EDFAState.IDLE)


def _disconnect_and_shutdown(qtbot, p: EDFAReadOnlyPanel) -> None:
    p.request_disconnect()
    _until(qtbot, lambda: p._backend_state is EDFAState.DISCONNECTED)
    p.request_shutdown()
    _until(qtbot, lambda: p.shutdown_finished)


def _edfa_window(qtbot, monkeypatch, settings_path, overrides, *, show: bool = False):
    return build_test_mainwindow(
        qtbot,
        monkeypatch,
        config=make_in_memory_config(instruments_overrides=overrides),
        settings_path=settings_path,
        stub_histogram=True,
        stub_log_console=True,
        stub_monitor_thread=True,
        show=show,
    )


@pytest.fixture(scope="module")
def module_phys_edfa_panel(qapp):
    panel = EDFAReadOnlyPanel(backend_mode="physical", resource_name=RESOURCE)
    try:
        yield panel
    finally:
        panel.request_shutdown()
        close_and_delete_widget(panel, qapp)


@pytest.fixture
def phys_edfa_panel(module_phys_edfa_panel: EDFAReadOnlyPanel):
    _reset_edfa_panel(module_phys_edfa_panel, resource_name=RESOURCE)
    try:
        yield module_phys_edfa_panel
    finally:
        _reset_edfa_panel(module_phys_edfa_panel, resource_name=RESOURCE)


def test_tab_starts_inert_and_offline(qtbot):
    p = EDFAReadOnlyPanel()
    qtbot.addWidget(p)
    assert p.backend_mode == "simulation" and p._backend_state is EDFAState.DISCONNECTED
    assert not p.task.worker_thread.isRunning() and not p.read_button.isEnabled()
    assert not any(hasattr(p, attr) for attr in ("connect_button", "disconnect_button", "emission_button"))
    assert "no emission" in p.safety_label.text().lower()
    p.request_shutdown()
    assert p.shutdown_finished


def test_simulation_worker_thread_connect_read_monitor_disconnect_and_shutdown(qtbot):
    thread_ids: list[int] = []
    worker = EDFAMonitorWorker(simulator_factory=lambda: (thread_ids.append(threading.get_ident()), DummyEDFA())[1])
    p = EDFAReadOnlyPanel(worker=worker)
    qtbot.addWidget(p)
    _connect_idle(qtbot, p)
    assert thread_ids and thread_ids[0] != threading.get_ident() and p.backend_mode == "simulation"
    assert not any(hasattr(p, attr) for attr in ("mode_label", "status_label", "identity_label"))
    p.read_button.click()
    _until(qtbot, lambda: p.reading_labels["edfaRawStatusLabel"].text() != "—")
    assert p.reading_labels["edfaOutputLabel"].text() == "0 W"
    p.start_button.click()
    _until(qtbot, lambda: p._monitoring)
    p.stop_button.click()
    _until(qtbot, lambda: not p._monitoring)
    _disconnect_and_shutdown(qtbot, p)


def test_reject_physical_connection_without_operator_confirmation(phys_edfa_panel, monkeypatch):
    p = phys_edfa_panel
    monkeypatch.setattr(QMessageBox, "question", lambda *_a, **_kw: QMessageBox.StandardButton.No)
    p.request_connect()
    assert p._backend_state is EDFAState.DISCONNECTED and not p.task.worker_thread.isRunning()


def test_missing_physical_resource_never_creates_worker_thread(phys_edfa_panel):
    phys_edfa_panel.resource_name = ""
    phys_edfa_panel.request_connect()
    assert "resource" in phys_edfa_panel.error_label.text() and not phys_edfa_panel.task.worker_thread.isRunning()


def test_off_reply_is_not_rendered_as_a_measured_zero():
    off = format_edfa_power(None, nonnumeric_reply="Off")
    assert off.startswith("Off") and off != "0 W" and format_edfa_power(EDFAOpticalPower(0.0, PowerUnit.W)) == "0 W"


def test_failed_simulated_telemetry_stops_monitoring_without_blocking_gui(qtbot):
    class FailingEDFA(DummyEDFA):
        def read_telemetry(self):
            raise OSError("simulated EDFA communication failure")

    p = EDFAReadOnlyPanel(worker=EDFAMonitorWorker(simulator_factory=FailingEDFA))
    qtbot.addWidget(p)
    _connect_idle(qtbot, p)
    p.start_button.click()
    _until(qtbot, lambda: "telemetry failed" in p.error_label.text().lower())
    assert not p._monitoring
    _disconnect_and_shutdown(qtbot, p)


def test_mainwindow_edfa_tab_does_not_autoconnect_even_if_configured_physical(qtbot, monkeypatch, tmp_path):
    overrides = {"edfa_backend": "physical", "edfa_gpib_resource_name": RESOURCE}
    w = _edfa_window(qtbot, monkeypatch, tmp_path / "prefs.ini", overrides)
    assert w._edfa_panel is None and w.tab_widget.widget(4).objectName() == "DeferredTab4"
    w.tab_widget.setCurrentIndex(4)
    assert w.tab_widget.widget(4) is w.edfa_panel and w.tab_widget.tabText(4) == "IPG EDFA"
    assert w.edfa_panel.backend_mode == "physical"
    assert w.edfa_observations_status_label.text() == "EDFA [GPIB]: Disconnected"
    assert not w.edfa_panel.task.worker_thread.isRunning() and w.edfa_panel._backend_state is EDFAState.DISCONNECTED
    w.close()


def test_mainwindow_close_waits_for_edfa_thread(qtbot, monkeypatch, tmp_path):
    w = _edfa_window(qtbot, monkeypatch, tmp_path / "close.ini", {"edfa_backend": "simulation"}, show=True)
    p = w.edfa_panel
    _connect_idle(qtbot, p)
    assert p.task.worker_thread.isRunning()
    w.close()
    _until(qtbot, lambda: p.shutdown_finished and not w.isVisible(), 4000)


def test_status_observations_follow_connect_monitoring_error_disconnect(qtbot):
    p, msgs = EDFAReadOnlyPanel(), []
    qtbot.addWidget(p)
    p.observations_changed.connect(msgs.append)
    _connect_idle(qtbot, p)
    assert any("Connecting" in m for m in msgs) and msgs[-1] == "EDFA [SIM]: Connected — awaiting telemetry"
    p.request_read()
    _until(qtbot, lambda: p.reading_labels["edfaRawStatusLabel"].text() != "—")
    assert "Disconnected" not in msgs[-1] and "EDFA [SIM]" in msgs[-1]
    p.request_monitoring()
    _until(qtbot, lambda: p._monitoring)
    assert "Disconnected" not in msgs[-1]
    p.request_stop()
    _until(qtbot, lambda: not p._monitoring)
    assert "Disconnected" not in msgs[-1]
    p.request_disconnect()
    _until(qtbot, lambda: p._backend_state is EDFAState.DISCONNECTED)
    assert msgs[-1] == "EDFA [SIM]: Disconnected"
    p.request_shutdown()
    _until(qtbot, lambda: p.shutdown_finished)


def test_status_observations_error_does_not_claim_connected_or_safe(qtbot):
    p, msgs = EDFAReadOnlyPanel(), []
    qtbot.addWidget(p)
    p.observations_changed.connect(msgs.append)
    p._on_error("Simulated VISA failure")
    assert msgs[-1] == "EDFA [SIM]: Error — see EDFA tab" and "Simulated VISA failure" in p.error_label.text()
    p.request_shutdown()
    assert p.shutdown_finished


def test_gui_configuration_is_on_demand_and_does_not_start_emission(qtbot) -> None:
    p = EDFAReadOnlyPanel(worker=EDFAMonitorWorker(simulator_factory=lambda: DummyEDFA(status_word=AGC_AVAILABLE)))
    qtbot.addWidget(p)
    assert not p.configuration_button.isEnabled() and p.reading_labels["edfaPowerLimitLabel"].text() == "—"
    _connect_idle(qtbot, p)
    assert p.reading_labels["edfaPowerLimitLabel"].text() == "—"
    p.configuration_button.click()
    _until(qtbot, lambda: p.reading_labels["edfaGainLimitLabel"].text() == "30 dB")
    assert p.reading_labels["edfaCurrentLimitLabel"].text() == "1 A"
    assert p.reading_labels["edfaConfigUpdatedLabel"].text() != "—"
    p.start_button.click()
    _until(qtbot, lambda: p._monitoring)
    assert not p.configuration_button.isEnabled()
    p.stop_button.click()
    _until(qtbot, lambda: not p._monitoring)
    p.request_disconnect()
    _until(qtbot, lambda: p._backend_state is EDFAState.DISCONNECTED)
    assert p.reading_labels["edfaGainLimitLabel"].text() == "—"
    p.request_shutdown()
    _until(qtbot, lambda: p.shutdown_finished)


def test_physical_gui_requires_separate_confirmation_for_extended_readback(phys_edfa_panel, monkeypatch) -> None:
    p = phys_edfa_panel
    p._backend_state = EDFAState.IDLE
    p._update_controls()
    monkeypatch.setattr(QMessageBox, "question", lambda *_a, **_kw: QMessageBox.StandardButton.No)
    requested: list[bool] = []
    p.configuration_requested.connect(lambda: requested.append(True))
    p.request_configuration()
    assert requested == [] and not p.task.worker_thread.isRunning()


def test_format_edfa_power_displays_dark_offset_distinct_from_true_zero():
    clamped = EDFAOpticalPower.from_measured_linear_or_dbm(-0.01, PowerUnit.MW)
    assert format_edfa_power(clamped) == "0 mW (dark offset: -0.01 mW)"
    assert format_edfa_power(EDFAOpticalPower(0.0, PowerUnit.MW)) == "0 mW"


def test_emission_starting_and_three_second_startup_bits_are_prominently_displayed(qtbot):
    panel = EDFAReadOnlyPanel()
    qtbot.addWidget(panel)
    panel._backend_state = EDFAState.IDLE
    observations: list[str] = []
    panel.observations_changed.connect(observations.append)

    now = datetime.now(UTC)
    base_word = (1 << 0) | (1 << 21)

    # Clear startup bits: banner stays hidden and labels show clear state.
    panel._on_telemetry(
        EDFATelemetry(
            status=EDFAStatus(base_word),
            output_power=None,
            output_power_non_numeric_reply="Off",
            diode_current_a=0.0,
            case_temperature_c=25.0,
            acquired_at_utc=now,
        )
    )
    assert panel.startup_banner_label.isHidden()
    assert "Clear" in panel.reading_labels["edfaEmissionStartingLabel"].text()
    assert panel.reading_labels["edfaThreeSecondStartupLabel"].text() == "Clear"

    # Bit 5 (emission_starting) + bit 14 (three_second_startup) asserted: banner visible and observations flagged.
    panel._on_telemetry(
        EDFATelemetry(
            status=EDFAStatus(base_word | (1 << 5) | (1 << 14)),
            output_power=EDFAOpticalPower(0.1, PowerUnit.W),
            diode_current_a=0.5,
            case_temperature_c=26.0,
            acquired_at_utc=now,
        )
    )
    assert not panel.startup_banner_label.isHidden()
    assert "bit 5" in panel.startup_banner_label.text().lower()
    assert "bit 14" in panel.startup_banner_label.text().lower()
    assert "ASSERTED" in panel.reading_labels["edfaEmissionStartingLabel"].text()
    assert "ASSERTED" in panel.reading_labels["edfaThreeSecondStartupLabel"].text()
    assert "Emission starting" in observations[-1]
    assert "3-second startup" in observations[-1]

    # Clearing telemetry resets labels and hides startup banner.
    panel._clear_telemetry()
    assert panel.startup_banner_label.isHidden()
    assert panel.reading_labels["edfaEmissionStartingLabel"].text() == "—"
    assert panel.reading_labels["edfaThreeSecondStartupLabel"].text() == "—"
    panel.request_shutdown()


def test_edfa_panel_converts_non_utc_timestamps_with_astimezone_utc(qtbot):
    panel = EDFAReadOnlyPanel()
    qtbot.addWidget(panel)
    cest = timezone(timedelta(hours=2))
    dt_cest = datetime(2026, 12, 5, 14, 30, 0, tzinfo=cest)
    status = EDFAStatus((1 << 0) | (1 << 20) | (1 << 21))
    panel._on_telemetry(
        EDFATelemetry(
            status=status,
            output_power=None,
            output_power_non_numeric_reply="Off",
            diode_current_a=0.02,
            case_temperature_c=24.0,
            acquired_at_utc=dt_cest,
        )
    )
    panel._on_configuration(
        EDFAConfiguration(
            status=status,
            power_limit=EDFAOpticalPower(2.0, PowerUnit.W),
            diode_current_setpoint_a=0.5,
            diode_current_limit_a=1.2,
            gain_setpoint_db=15.0,
            gain_limit_db=30.0,
            acquired_at_utc=dt_cest,
        )
    )
    assert panel.reading_labels["edfaUpdatedLabel"].text() == "2026-12-05 12:30:00 UTC"
    assert panel.reading_labels["edfaConfigUpdatedLabel"].text() == "2026-12-05 12:30:00 UTC"
    panel.request_shutdown()


def test_edfa_panel_handles_dark_offset_telemetry_without_error_state(qtbot):
    panel = EDFAReadOnlyPanel(
        worker=EDFAMonitorWorker(simulator_factory=lambda: DummyEDFA(output_off=True, input_dark_offset_mw=-0.01))
    )
    qtbot.addWidget(panel)
    panel.request_connect()
    qtbot.waitUntil(lambda: panel._backend_state is EDFAState.IDLE, timeout=3000)
    panel.read_button.click()
    qtbot.waitUntil(lambda: panel.reading_labels["edfaRawStatusLabel"].text() != "—", timeout=3000)
    assert panel._backend_state is EDFAState.IDLE
    assert panel.error_label.text() == ""
    assert "dark offset: -0.01 mW" in panel.reading_labels["edfaInputLabel"].text()
    assert panel.reading_labels["edfaOutputLabel"].text().startswith("Off")
    panel.request_disconnect()
    qtbot.waitUntil(lambda: panel._backend_state is EDFAState.DISCONNECTED, timeout=3000)
    panel.request_shutdown()
    qtbot.waitUntil(lambda: panel.shutdown_finished, timeout=3000)


def test_unstarted_edfa_panel_does_not_leak_task_runner_under_qapp(qapp, qtbot):
    before = set(qapp.findChildren(TaskRunner))
    panel = EDFAReadOnlyPanel(backend_mode="simulation")
    runner = panel.task
    panel.request_shutdown()
    assert panel.shutdown_finished
    assert not runner.worker_thread.isRunning()
    panel.close()
    panel.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    qapp.processEvents()
    qtbot.waitUntil(lambda: not shiboken6.isValid(runner), timeout=3000)
    after = set(qapp.findChildren(TaskRunner))
    assert after == before


def test_standalone_visible_edfa_panel_recloses_after_async_shutdown(qtbot):
    panel = EDFAReadOnlyPanel(backend_mode="simulation")
    qtbot.addWidget(panel)
    panel.show()
    qtbot.waitUntil(panel.isVisible, timeout=3000)

    panel.request_connect()
    qtbot.waitUntil(lambda: panel._backend_state is EDFAState.IDLE, timeout=3000)
    assert panel.task.worker_thread.isRunning()

    panel.close()
    assert not panel.shutdown_finished
    assert panel._pending_widget_close
    assert panel.isVisible()

    qtbot.waitUntil(lambda: panel.shutdown_finished, timeout=3000)
    qtbot.waitUntil(lambda: not panel.isVisible(), timeout=3000)
    assert not panel._pending_widget_close
