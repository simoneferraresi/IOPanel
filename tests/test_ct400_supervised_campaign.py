"""Hardware-free GUI acceptance tests for CT400 calibration preview and supervised campaign dialogs."""

from __future__ import annotations

import threading
from types import SimpleNamespace

import numpy as np
import pytest
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QMessageBox

from hardware.ct400_types import CT400ScanResultKind, LaserInput
from logic.device_lease_registry import DeviceLeaseRegistry
from logic.synchronized_owner_leases import SynchronizedOwnerLeases
from tests.qt_helpers import (
    build_test_mainwindow,
    cleanup_module_widget,
    fake_physical_ct400,
    make_in_memory_config,
    make_settings,
)
from tools.qt_test_lifecycle import native_window_roots
from ui.ct400_calibration_campaign import CT400SupervisedCampaignDialog
from ui.ct400_calibration_dialog import CT400CalibrationDialog
from ui.main_window import CT400OperationState


def test_dialog_previews_exact_matrix_and_keeps_physical_start_disabled(qtbot):
    d = CT400CalibrationDialog(make_in_memory_config(), enabled_detectors=("DE_1",))
    qtbot.addWidget(d)
    assert d.matrix.rowCount() == 18
    assert (d.matrix.item(0, 0).text(), d.matrix.item(14, 0).text(), d.matrix.item(15, 0).text()) == ("A", "F", "D")
    assert (d.matrix.item(0, 2).text(), d.matrix.item(15, 2).text()) == ("10 nm/s", "5 nm/s")
    assert d.matrix.item(12, 5).text() == "DE_1, DE_2, DE_3, DE_4"
    assert not d.start_button.isEnabled() and not d.confirm_extra_detectors.isChecked()
    assert "not current instrument readback" in d.instrument_summary.text()
    assert "not physically verified laser limits" in d.instrument_summary.text()


def test_dialog_marks_configuration_range_mismatch_without_claiming_readback(qtbot):
    cfg = make_in_memory_config()
    cfg.scan_defaults.max_wavelength_nm = 1550
    d = CT400CalibrationDialog(cfg)
    qtbot.addWidget(d)
    assert "cases: C, E, F, D" in d.validation.text() and "not connected-laser validation" in d.validation.text()


def _campaign_config():
    ov = {"input_port": 1, "min_wavelength_nm": 1530, "max_wavelength_nm": 1565, "speed_nm_s": 10}
    return make_in_memory_config(scan_defaults_overrides=ov)


def _reset_campaign_window(w) -> None:
    w._ct400_error_reset_timer.stop()
    w._lazy_init_timer.stop()
    w.config = _campaign_config()
    w.device_lease_registry = DeviceLeaseRegistry()
    w.synchronized_owner_leases = SynchronizedOwnerLeases(w.device_lease_registry)
    nulls = (
        "_ct400_campaign_dialog",
        "_ct400_operation_lease",
        "_ct400_connected_laser_input",
        "_ct400_cleanup_laser_input",
        "_ct400_pending_connect_speed",
        "_ct400_connected_speed_nm_s",
        "ct400_device",
    )
    for a in nulls:
        setattr(w, a, None)
    defaults = (
        ("_ct400_operation_state", CT400OperationState.IDLE),
        ("_ct400_scan_state_uncertain", False),
        ("_ct400_recovery_disconnect_completed", False),
        ("_ct400_recovery_input_matches", True),
        ("_ct400_connection_configured", False),
        ("is_ct400_connected_state", False),
    )
    for a, v in defaults:
        setattr(w, a, v)
    w._on_ct400_initialized(fake_physical_ct400())
    for p in (w.control_panel, w.histogram_control):
        p.config, p._calibration_blocked = w.config, False
    w.control_panel.input_port.setCurrentIndex(w.control_panel.input_port.findData(LaserInput.LI_1))
    w._handle_ct400_connection_success("Connected", LaserInput.LI_1)
    w._ct400_connected_speed_nm_s = 10
    w.statusBar().clearMessage()


@pytest.fixture(scope="module")
def shared_campaign_window(qapp, tmp_path_factory):
    prev = native_window_roots(qapp)
    kw = {"config": _campaign_config(), "settings": make_settings(tmp_path_factory.mktemp("mod-camp") / "p.ini")}
    w = build_test_mainwindow(
        qapp, stub_histogram=True, stub_log_console=True, stub_monitor_thread=True, register_qtbot=False, **kw
    )
    _reset_campaign_window(w)
    try:
        yield w
    finally:
        cleanup_module_widget(w, qapp, prev)


@pytest.fixture
def campaign_window(shared_campaign_window):
    _reset_campaign_window(shared_campaign_window)
    try:
        yield shared_campaign_window
    finally:
        _reset_campaign_window(shared_campaign_window)


def _fresh_campaign_window(qtbot, monkeypatch, tmp_path):
    kw = {"config": _campaign_config(), "settings_path": tmp_path / "p.ini"}
    w = build_test_mainwindow(
        qtbot, monkeypatch, stub_histogram=True, stub_log_console=True, stub_monitor_thread=True, show=True, **kw
    )
    _reset_campaign_window(w)
    return w


def _prepare_dialog(qtbot, monkeypatch, w, tmp_path):
    d = CT400SupervisedCampaignDialog(w)
    w._ct400_campaign_dialog = d
    qtbot.addWidget(d)
    d.export_directory.setText(str(tmp_path / "calibration"))
    d.confirm_safe.setChecked(True)
    monkeypatch.setattr(QMessageBox, "question", lambda *_a, **_kw: QMessageBox.StandardButton.Yes)
    return d


def _fake_payload(run, outcome: str = "success", **extra):
    return {"scan_id": run.run_id, "outcome": outcome, "failed_stages": [], "cleanup_failed": False, **extra}


def _emit_fake_scan_result(w, payload: dict) -> None:
    QTimer.singleShot(
        0, lambda: (w.control_panel.scan_timing_ready.emit(payload), w.control_panel.operation_finished.emit())
    )


def test_confirmed_connect_speed_is_captured_and_cleared(campaign_window):
    w, dev = campaign_window, campaign_window.ct400_device
    w._ct400_connection_operation_token, w._ct400_pending_connect_speed = 41, (41, 10)
    w._handle_ct400_connection_success("Connected at 10", LaserInput.LI_1, 41, dev)
    assert (w._ct400_connected_speed_nm_s, w.control_panel.connected_speed_nm_s) == (10, 10)
    w.config.scan_defaults.speed_nm_s = 5
    assert w.control_panel.connected_speed_nm_s == 10
    w._handle_ct400_disconnection_success("Disconnected", 41, dev)
    assert w.control_panel.connected_speed_nm_s is None


def test_campaign_guard_remains_disabled_without_operator_preflight(qtbot, monkeypatch, campaign_window):
    w, called = campaign_window, []
    d = CT400SupervisedCampaignDialog(w)
    qtbot.addWidget(d)
    monkeypatch.setattr(w.control_panel, "run_calibration_scan", lambda *_a, **_kw: called.append(True))
    assert not d.start_button.isEnabled()
    d._start()
    assert d.state == "ready" and not called
    d.confirm_safe.setChecked(True)
    w._ct400_connected_speed_nm_s = None
    d._start()
    assert d.state == "ready" and not called
    assert not w.control_panel._calibration_blocked and not w.histogram_control._calibration_blocked


def test_full_18_fake_callbacks_require_manual_connect_speed_checkpoint(qtbot, monkeypatch, tmp_path, campaign_window):
    w, calls = campaign_window, []
    d = _prepare_dialog(qtbot, monkeypatch, w, tmp_path)
    d.confirm_extra.setChecked(True)
    d.auto_next.setChecked(True)

    def simulated_ui_scan(_o, *, run, **_kw):
        calls.append((run.case_id, run.speed_block_nm_s, run.run_id))
        extra = {
            "stage_seconds": {},
            "gui_start_to_completion_seconds": run.nominal_sweep_seconds + 0.1,
            "returned_sample_count": run.predicted_sample_count,
        }
        _emit_fake_scan_result(w, _fake_payload(run, **extra))

    monkeypatch.setattr(w.control_panel, "run_calibration_scan", simulated_ui_scan)
    d._start()
    qtbot.waitUntil(lambda: d.state == "checkpoint", timeout=7000)
    assert d.next_index == 15 and len(calls) == 15 and all(s == 10 for _, s, _ in calls)
    d._prepare_next_connect_speed()
    assert w.config.scan_defaults.speed_nm_s == 10
    w._handle_ct400_disconnection_success("Disconnected")
    w._set_ct400_operation_state(CT400OperationState.IDLE)
    d._prepare_next_connect_speed()
    assert w.config.scan_defaults.speed_nm_s == 5
    w._handle_ct400_connection_success("Reconnected", LaserInput.LI_1)
    w._ct400_connected_speed_nm_s = 5
    d.confirm_safe.setChecked(True)
    d._acknowledge_speed_checkpoint()
    qtbot.waitUntil(lambda: d.state == "completed", timeout=5000)
    assert d.next_index == 18 and len(calls) == 18
    assert [s for _, s, _ in calls] == [10] * 15 + [5] * 3 and len({r for _, _, r in calls}) == 18
    assert len(d.campaign.records) == 18
    assert len((tmp_path / "calibration" / f"{d.campaign.campaign_id}.jsonl").read_text().splitlines()) == 18


@pytest.mark.parametrize(
    ("outcome", "expected_state"), [("warning", "paused"), ("error", "failed"), ("cancellation", "stopped")]
)
def test_unexpected_fake_worker_outcome_halts_future_scans(
    qtbot, monkeypatch, tmp_path, campaign_window, outcome, expected_state
):
    w, calls = campaign_window, []
    d = _prepare_dialog(qtbot, monkeypatch, w, tmp_path)
    d.auto_next.setChecked(True)
    fn = lambda _o, *, run, **_kw: (calls.append(run.run_id), _emit_fake_scan_result(w, _fake_payload(run, outcome)))
    monkeypatch.setattr(w.control_panel, "run_calibration_scan", fn)
    d._start()
    qtbot.waitUntil(lambda: d.state == expected_state, timeout=3000)
    assert len(calls) == 1 and len(d.campaign.records) == 1
    if outcome == "warning":
        d._stop()


def test_refuses_stale_fake_timing_and_never_starts_next_run(qtbot, monkeypatch, tmp_path, campaign_window):
    w = campaign_window
    d = _prepare_dialog(qtbot, monkeypatch, w, tmp_path)
    d.auto_next.setChecked(True)
    monkeypatch.setattr(
        w.control_panel,
        "run_calibration_scan",
        lambda _o, **_kw: _emit_fake_scan_result(w, {"scan_id": "unrelated", "outcome": "success"}),
    )
    d._start()
    qtbot.waitUntil(lambda: d.state == "stopped", timeout=3000)
    assert d.next_index == 1 and len(d.campaign.records) == 1 and d.campaign.records[0]["outcome"] == "failed"


def test_withdrawing_operator_approval_pauses_journals_and_stop_releases_ownership(
    qtbot, monkeypatch, tmp_path, campaign_window
):
    w, calls = campaign_window, []
    d = _prepare_dialog(qtbot, monkeypatch, w, tmp_path)
    d.auto_next.setChecked(True)

    def fake_scan(owner, *, run, laser_power_mw, laser_input):
        assert owner is d and laser_input is LaserInput.LI_1 and laser_power_mw > 0
        assert w.control_panel._calibration_blocked and w.histogram_control._calibration_blocked
        calls.append(run.run_id)
        d.confirm_safe.setChecked(False)
        p = _fake_payload(
            run,
            stage_seconds={"start_scan_seconds": 0.07},
            gui_start_to_completion_seconds=2.5,
            returned_sample_count=run.predicted_sample_count,
        )
        _emit_fake_scan_result(w, p)

    monkeypatch.setattr(w.control_panel, "run_calibration_scan", fake_scan)
    d._start()
    qtbot.waitUntil(lambda: d.state == "paused", timeout=3000)
    rec = d.campaign.records[0]
    assert len(calls) == 1 and d.next_index == 1 and rec["run_id"] == calls[0]
    assert rec["simulated"] is False and rec["outcome"] == "success"
    assert not w.control_panel.scan_btn.isEnabled() and not w.histogram_control.monitor_btn.isEnabled()
    d._continue()
    assert len(calls) == 1
    d._stop()
    assert d.state == "stopped" and len(d.campaign.records) == 1
    assert not w.control_panel._calibration_blocked and not w.histogram_control._calibration_blocked


def test_initial_connect_speed_preparation_never_calls_hardware(qtbot, monkeypatch, tmp_path, campaign_window):
    w = campaign_window
    d = _prepare_dialog(qtbot, monkeypatch, w, tmp_path)
    w.config.scan_defaults.speed_nm_s = 5
    d._prepare_initial_connect_speed()
    assert w.config.scan_defaults.speed_nm_s == 5
    w._handle_ct400_disconnection_success("Disconnected")
    d._prepare_initial_connect_speed()
    assert w.config.scan_defaults.speed_nm_s == 10 and d.state == "ready"
    assert w._ct400_connected_laser_input is None and not d._owns_panel


def _install_worker_backed_fake(monkeypatch, w, *, start_entered=None, release_start=None):
    dev, stopped, closed = w.ct400_device, [], []
    for m in ("set_scan", "set_sampling_res", "set_detector_array"):
        monkeypatch.setattr(dev, m, lambda *_a: None)

    def start_scan():
        if start_entered:
            start_entered.set()
        if release_start:
            assert release_start.wait(timeout=4)

    monkeypatch.setattr(dev, "start_scan", start_scan)
    monkeypatch.setattr(dev, "stop_scan", lambda: stopped.append(True))
    monkeypatch.setattr(
        dev,
        "scan_wait_end",
        lambda: SimpleNamespace(
            raw_code=1 if stopped else 0,
            error_message="User stopped scan" if stopped else "",
            kind=CT400ScanResultKind.USER_CANCELLED if stopped else CT400ScanResultKind.SUCCESS,
        ),
    )
    monkeypatch.setattr(
        dev, "get_data_points", lambda _d: (np.array([1550.0, 1550.5, 1551.0]), np.array([[-10.0, -11.0, -12.0]]))
    )
    monkeypatch.setattr(dev, "get_all_powers", lambda: SimpleNamespace(pout=1.0))
    monkeypatch.setattr(dev, "close", lambda: (closed.append(True), setattr(dev, "handle", None))[1])
    w.control_panel.scan_data_ready.disconnect(w._handle_scan_data)
    return stopped, closed


def test_worker_backed_scan_journals_native_result_and_releases(qtbot, monkeypatch, tmp_path, campaign_window):
    w = campaign_window
    d = _prepare_dialog(qtbot, monkeypatch, w, tmp_path)
    stopped, closed = _install_worker_backed_fake(monkeypatch, w)
    try:
        d._start()
        qtbot.waitUntil(lambda: d.state == "paused", timeout=5000)
        assert not stopped and not closed and d.next_index == 1 and w.control_panel.scan_thread is None
        assert w._ct400_operation_state is CT400OperationState.IDLE
        rec = d.campaign.records[0]
        assert rec["run_id"] == d.runs[0].run_id and rec["raw_result_code"] == 0
        assert rec["terminal_result_kind"] == "SUCCESS" and rec["outcome"] == "success"
        assert rec["stage_seconds"]["start_scan_seconds"] >= 0
        assert (tmp_path / "calibration" / f"{d.campaign.campaign_id}.jsonl").exists()
        d._stop()
        assert not d.active
    finally:
        w.control_panel.scan_data_ready.connect(w._handle_scan_data)


def test_parent_close_while_campaign_paused_releases_before_native_close(qtbot, monkeypatch, tmp_path):
    w = _fresh_campaign_window(qtbot, monkeypatch, tmp_path)
    d = _prepare_dialog(qtbot, monkeypatch, w, tmp_path)
    _stopped, closed = _install_worker_backed_fake(monkeypatch, w)
    try:
        d._start()
        qtbot.waitUntil(lambda: d.state == "paused", timeout=5000)
        assert d.active
        w.close()
        qtbot.waitUntil(lambda: not w.isVisible(), timeout=5000)
        assert d.state == "stopped" and len(d.campaign.records) == 1 and not d.active and closed == [True]
    finally:
        w._ct400_error_reset_timer.stop()
        w.close()


def test_parent_close_during_worker_waits_for_journal_before_native_close(qtbot, monkeypatch, tmp_path):
    entered, release = threading.Event(), threading.Event()
    w = _fresh_campaign_window(qtbot, monkeypatch, tmp_path)
    d = _prepare_dialog(qtbot, monkeypatch, w, tmp_path)
    stopped, closed = _install_worker_backed_fake(monkeypatch, w, start_entered=entered, release_start=release)
    try:
        d._start()
        qtbot.waitUntil(entered.is_set, timeout=5000)
        w.close()
        assert w.isVisible() and not closed and d.active
        release.set()
        qtbot.waitUntil(lambda: not w.isVisible(), timeout=5000)
        recs = d.campaign.records
        assert stopped and len(recs) == 1 and recs[0]["outcome"] == "cancelled" and recs[0]["raw_result_code"] == 1
        assert not d.active and closed == [True]
    finally:
        release.set()
        w._ct400_error_reset_timer.stop()
        w.close()


def test_export_probe_failure_blocks_before_reserving_scan(qtbot, monkeypatch, tmp_path, campaign_window):
    d = _prepare_dialog(qtbot, monkeypatch, campaign_window, tmp_path)
    err = lambda **_kw: (_ for _ in ()).throw(PermissionError("read-only"))
    monkeypatch.setattr("ui.ct400_calibration_campaign.tempfile.NamedTemporaryFile", err)
    d._start()
    assert d.state == "ready" and not d.active and not campaign_window.control_panel._calibration_blocked
    assert "Preflight blocked" in d.progress.text()
