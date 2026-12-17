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
    panel._clear_telemetry()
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


@pytest.fixture(scope="module")
def module_sim_edfa_panel(qapp):
    panel = EDFAReadOnlyPanel(backend_mode="simulation")
    try:
        yield panel
    finally:
        panel.request_shutdown()
        close_and_delete_widget(panel, qapp)


@pytest.fixture
def sim_edfa_panel(module_sim_edfa_panel: EDFAReadOnlyPanel):
    _reset_edfa_panel(module_sim_edfa_panel, resource_name="")
    try:
        yield module_sim_edfa_panel
    finally:
        _reset_edfa_panel(module_sim_edfa_panel, resource_name="")


def test_format_edfa_power_off_and_dark_offset_rendering():
    off = format_edfa_power(None, nonnumeric_reply="Off")
    assert off.startswith("Off") and off != "0 W" and format_edfa_power(EDFAOpticalPower(0.0, PowerUnit.W)) == "0 W"
    clamped = EDFAOpticalPower.from_measured_linear_or_dbm(-0.01, PowerUnit.MW)
    assert format_edfa_power(clamped) == "0 mW (dark offset: -0.01 mW)"
    assert format_edfa_power(EDFAOpticalPower(0.0, PowerUnit.MW)) == "0 mW"


def test_inert_startup_error_observations_startup_bits_and_utc_rendering(sim_edfa_panel):
    p = sim_edfa_panel
    assert p.backend_mode == "simulation" and p._backend_state is EDFAState.DISCONNECTED
    assert not p.task.worker_thread.isRunning() and not p.read_button.isEnabled()
    assert not any(hasattr(p, attr) for attr in ("connect_button", "disconnect_button", "emission_button"))
    assert "no emission" in p.safety_label.text().lower()

    msgs: list[str] = []
    p.observations_changed.connect(msgs.append)
    try:
        p._on_error("Simulated VISA failure")
        assert msgs[-1] == "EDFA [SIM]: Error — see EDFA tab" and "Simulated VISA failure" in p.error_label.text()

        # Startup bits (bit 5 + bit 14) prominently displayed and cleared cleanly.
        p._backend_state = EDFAState.IDLE
        now = datetime.now(UTC)
        base_word = (1 << 0) | (1 << 21)
        p._on_telemetry(
            EDFATelemetry(EDFAStatus(base_word), None, 0.0, 25.0, now, output_power_non_numeric_reply="Off")
        )
        assert p.startup_banner_label.isHidden() and "Clear" in p.reading_labels["edfaEmissionStartingLabel"].text()
        assert p.reading_labels["edfaThreeSecondStartupLabel"].text() == "Clear"

        p._on_telemetry(
            EDFATelemetry(
                EDFAStatus(base_word | (1 << 5) | (1 << 14)), EDFAOpticalPower(0.1, PowerUnit.W), 0.5, 26.0, now
            )
        )
        assert (
            not p.startup_banner_label.isHidden()
            and "bit 5" in p.startup_banner_label.text().lower()
            and "bit 14" in p.startup_banner_label.text().lower()
        )
        assert (
            "ASSERTED" in p.reading_labels["edfaEmissionStartingLabel"].text()
            and "ASSERTED" in p.reading_labels["edfaThreeSecondStartupLabel"].text()
        )
        assert "Emission starting" in msgs[-1] and "3-second startup" in msgs[-1]

        p._clear_telemetry()
        assert p.startup_banner_label.isHidden() and p.reading_labels["edfaEmissionStartingLabel"].text() == "—"

        # Non-UTC timestamps normalize with astimezone(UTC).
        dt_cest = datetime(2026, 12, 5, 14, 30, 0, tzinfo=timezone(timedelta(hours=2)))
        status = EDFAStatus(AGC_AVAILABLE)
        p._on_telemetry(EDFATelemetry(status, None, 0.02, 24.0, dt_cest, output_power_non_numeric_reply="Off"))
        p._on_configuration(
            EDFAConfiguration(
                status, EDFAOpticalPower(2.0, PowerUnit.W), 0.5, 1.2, dt_cest, gain_setpoint_db=15.0, gain_limit_db=30.0
            )
        )
        assert p.reading_labels["edfaUpdatedLabel"].text() == "2026-12-05 12:30:00 UTC"
        assert p.reading_labels["edfaConfigUpdatedLabel"].text() == "2026-12-05 12:30:00 UTC"
    finally:
        p.observations_changed.disconnect(msgs.append)


def test_simulation_worker_lifecycle_observations_and_extended_config(qtbot):
    thread_ids: list[int] = []
    worker = EDFAMonitorWorker(
        simulator_factory=lambda: (thread_ids.append(threading.get_ident()), DummyEDFA(status_word=AGC_AVAILABLE))[1]
    )
    p, msgs = EDFAReadOnlyPanel(worker=worker), []
    qtbot.addWidget(p)
    p.observations_changed.connect(msgs.append)
    assert not p.configuration_button.isEnabled() and p.reading_labels["edfaPowerLimitLabel"].text() == "—"

    _connect_idle(qtbot, p)
    assert thread_ids and thread_ids[0] != threading.get_ident() and p.backend_mode == "simulation"
    assert not any(hasattr(p, attr) for attr in ("mode_label", "status_label", "identity_label"))
    assert any("Connecting" in m for m in msgs) and msgs[-1] == "EDFA [SIM]: Connected — awaiting telemetry"
    assert p.reading_labels["edfaPowerLimitLabel"].text() == "—"

    p.read_button.click()
    _until(qtbot, lambda: p.reading_labels["edfaRawStatusLabel"].text() != "—")
    assert p.reading_labels["edfaOutputLabel"].text() == "0 W" and "Disconnected" not in msgs[-1]

    p.configuration_button.click()
    _until(qtbot, lambda: p.reading_labels["edfaGainLimitLabel"].text() == "30 dB")
    assert (
        p.reading_labels["edfaCurrentLimitLabel"].text() == "1 A"
        and p.reading_labels["edfaConfigUpdatedLabel"].text() != "—"
    )

    p.start_button.click()
    _until(qtbot, lambda: p._monitoring)
    assert not p.configuration_button.isEnabled() and "Disconnected" not in msgs[-1]
    p.stop_button.click()
    _until(qtbot, lambda: not p._monitoring)
    assert "Disconnected" not in msgs[-1]

    p.request_disconnect()
    _until(qtbot, lambda: p._backend_state is EDFAState.DISCONNECTED)
    assert msgs[-1] == "EDFA [SIM]: Disconnected" and p.reading_labels["edfaGainLimitLabel"].text() == "—"
    p.request_shutdown()
    _until(qtbot, lambda: p.shutdown_finished)


def test_physical_confirmation_missing_resource_and_extended_confirmation(phys_edfa_panel, monkeypatch):
    p = phys_edfa_panel
    monkeypatch.setattr(QMessageBox, "question", lambda *_a, **_kw: QMessageBox.StandardButton.No)
    p.request_connect()
    assert p._backend_state is EDFAState.DISCONNECTED and not p.task.worker_thread.isRunning()

    p.resource_name = ""
    p.request_connect()
    assert "resource" in p.error_label.text() and not p.task.worker_thread.isRunning()

    p.resource_name = RESOURCE
    p._backend_state = EDFAState.IDLE
    p._update_controls()
    requested: list[bool] = []
    p.configuration_requested.connect(lambda: requested.append(True))
    p.request_configuration()
    assert requested == [] and not p.task.worker_thread.isRunning()


def test_failed_telemetry_and_dark_offset_telemetry_on_worker(qtbot):
    class FailingEDFA(DummyEDFA):
        def read_telemetry(self):
            raise OSError("simulated EDFA communication failure")

    p_fail = EDFAReadOnlyPanel(worker=EDFAMonitorWorker(simulator_factory=FailingEDFA))
    qtbot.addWidget(p_fail)
    _connect_idle(qtbot, p_fail)
    p_fail.start_button.click()
    _until(qtbot, lambda: "telemetry failed" in p_fail.error_label.text().lower())
    assert not p_fail._monitoring
    _disconnect_and_shutdown(qtbot, p_fail)

    p_dark = EDFAReadOnlyPanel(
        worker=EDFAMonitorWorker(simulator_factory=lambda: DummyEDFA(output_off=True, input_dark_offset_mw=-0.01))
    )
    qtbot.addWidget(p_dark)
    _connect_idle(qtbot, p_dark)
    p_dark.read_button.click()
    _until(qtbot, lambda: p_dark.reading_labels["edfaRawStatusLabel"].text() != "—")
    assert p_dark._backend_state is EDFAState.IDLE and p_dark.error_label.text() == ""
    assert "dark offset: -0.01 mW" in p_dark.reading_labels["edfaInputLabel"].text()
    assert p_dark.reading_labels["edfaOutputLabel"].text().startswith("Off")
    _disconnect_and_shutdown(qtbot, p_dark)


def test_mainwindow_edfa_tab_lazy_no_autoconnect_and_close_wait(qtbot, monkeypatch, tmp_path):
    w_phys = _edfa_window(
        qtbot, monkeypatch, tmp_path / "phys.ini", {"edfa_backend": "physical", "edfa_gpib_resource_name": RESOURCE}
    )
    assert w_phys._edfa_panel is None and w_phys.tab_widget.widget(4).objectName() == "DeferredTab4"
    w_phys.tab_widget.setCurrentIndex(4)
    assert w_phys.tab_widget.widget(4) is w_phys.edfa_panel and w_phys.tab_widget.tabText(4) == "IPG EDFA"
    assert (
        w_phys.edfa_panel.backend_mode == "physical"
        and w_phys.edfa_observations_status_label.text() == "EDFA [GPIB]: Disconnected"
    )
    assert (
        not w_phys.edfa_panel.task.worker_thread.isRunning()
        and w_phys.edfa_panel._backend_state is EDFAState.DISCONNECTED
    )
    w_phys.close()

    w_sim = _edfa_window(qtbot, monkeypatch, tmp_path / "sim.ini", {"edfa_backend": "simulation"}, show=True)
    p = w_sim.edfa_panel
    _connect_idle(qtbot, p)
    assert p.task.worker_thread.isRunning()
    w_sim.close()
    _until(qtbot, lambda: p.shutdown_finished and not w_sim.isVisible(), 4000)


def test_unstarted_task_runner_non_leak_and_standalone_visible_reclose(qapp, qtbot):
    before = set(qapp.findChildren(TaskRunner))
    p1 = EDFAReadOnlyPanel(backend_mode="simulation")
    runner = p1.task
    p1.request_shutdown()
    assert p1.shutdown_finished and not runner.worker_thread.isRunning()
    p1.close()
    p1.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    qapp.processEvents()
    _until(qtbot, lambda: not shiboken6.isValid(runner))
    assert set(qapp.findChildren(TaskRunner)) == before

    p2 = EDFAReadOnlyPanel(backend_mode="simulation")
    qtbot.addWidget(p2)
    p2.show()
    _until(qtbot, p2.isVisible)
    _connect_idle(qtbot, p2)
    assert p2.task.worker_thread.isRunning()
    p2.close()
    assert not p2.shutdown_finished and p2._pending_widget_close and p2.isVisible()
    _until(qtbot, lambda: p2.shutdown_finished and not p2.isVisible())
    assert not p2._pending_widget_close
