"""Hardware-free GUI acceptance tests for CT400 calibration preview and supervised campaign dialogs."""

from __future__ import annotations

import json
import threading
from types import SimpleNamespace

import numpy as np
import pytest
import shiboken6
from PySide6.QtCore import QCoreApplication, QEvent, Qt, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QMessageBox

from hardware.ct400_types import CT400ScanResultKind, Detector, LaserInput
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
    w.set_ct400_next_connect_speed_override(None)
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
    assert w.effective_ct400_next_connect_speed_nm_s() == 10
    w._handle_ct400_disconnection_success("Disconnected")
    w._set_ct400_operation_state(CT400OperationState.IDLE)
    d._prepare_next_connect_speed()
    assert w.config.scan_defaults.speed_nm_s == 10
    assert w.effective_ct400_next_connect_speed_nm_s() == 5
    w._handle_ct400_connection_success("Reconnected", LaserInput.LI_1)
    w._ct400_connected_speed_nm_s = 5
    d.confirm_safe.setChecked(True)
    d._acknowledge_speed_checkpoint()
    qtbot.waitUntil(lambda: d.state == "completed", timeout=5000)
    assert w.config.scan_defaults.speed_nm_s == 10
    assert w.effective_ct400_next_connect_speed_nm_s() == 10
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
    assert w.effective_ct400_next_connect_speed_nm_s() == 5
    w._handle_ct400_disconnection_success("Disconnected")
    d._prepare_initial_connect_speed()
    assert w.config.scan_defaults.speed_nm_s == 5 and d.state == "ready"
    assert w.effective_ct400_next_connect_speed_nm_s() == 10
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


def test_escape_key_mid_real_scan_aborts_restores_fields_unlocks_panels_and_allows_second_campaign(
    qtbot, monkeypatch, tmp_path
):
    """IOP-003: Pressing Esc mid-scan must abort safely, unlock both panels, and allow a new campaign."""
    window = _fresh_campaign_window(qtbot, monkeypatch, tmp_path)
    monkeypatch.setattr(QMessageBox, "question", lambda *_args, **_kwargs: QMessageBox.StandardButton.Yes)
    entered = threading.Event()
    release = threading.Event()
    stopped, _closed = _install_worker_backed_fake(monkeypatch, window, start_entered=entered, release_start=release)

    window.control_panel.initial_wl.setText("1540")
    window.control_panel.final_wl.setText("1555")
    window.control_panel.resolution.setText("25")
    window.control_panel.motor_speed.setText("10")
    window.control_panel.set_laser_power_input("2.5", "mW")

    try:
        window._show_ct400_supervised_campaign()
        dialog = window._ct400_campaign_dialog
        assert isinstance(dialog, CT400SupervisedCampaignDialog)
        out_dir = tmp_path / "cal_esc_1"
        dialog.export_directory.setText(str(out_dir))
        dialog.confirm_safe.setChecked(True)
        dialog.raise_()
        dialog.activateWindow()

        dialog._start()
        qtbot.waitUntil(entered.is_set, timeout=5000)
        assert dialog._owns_panel is True
        assert window.control_panel._calibration_blocked is True
        assert window.histogram_control._calibration_blocked is True
        assert all(not cb.isEnabled() for cb in window.histogram_control.detector_cbs)

        QTest.keyClick(dialog, Qt.Key.Key_Escape)
        qtbot.waitUntil(lambda: dialog.state == "stopping", timeout=3000)

        assert shiboken6.isValid(dialog)
        assert window._ct400_campaign_dialog is dialog
        assert dialog._owns_panel is True

        release.set()
        qtbot.waitUntil(lambda: window._ct400_campaign_dialog is None, timeout=5000)
        qtbot.waitUntil(lambda: not window.control_panel.scanning and window.control_panel.scan_thread is None)
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

        assert stopped == [True]
        assert not shiboken6.isValid(dialog)
        assert window.control_panel._calibration_blocked is False
        assert window.control_panel._calibration_owner is None
        assert window.histogram_control._calibration_blocked is False
        assert window.control_panel.scan_btn.isEnabled()
        assert window.histogram_control.monitor_btn.isEnabled()
        assert all(cb.isEnabled() for cb in window.histogram_control.detector_cbs)

        assert window.control_panel.initial_wl.text() == "1540"
        assert window.control_panel.final_wl.text() == "1555"
        assert window.control_panel.resolution.text() == "25"
        assert window.control_panel.laser_power.text() == "2.5"
        jsonl_files = list(out_dir.glob("*.jsonl"))
        assert len(jsonl_files) == 1
        records = [json.loads(line) for line in jsonl_files[0].read_text(encoding="utf-8").splitlines()]
        assert len(records) == 1
        assert records[0]["outcome"] == "cancelled"
        assert records[0]["terminal_result_kind"] == "USER_CANCELLED"

        stopped.clear()
        release.set()
        window._show_ct400_supervised_campaign()
        dialog2 = window._ct400_campaign_dialog
        assert isinstance(dialog2, CT400SupervisedCampaignDialog)
        dialog2.export_directory.setText(str(tmp_path / "cal_esc_2"))
        dialog2.confirm_safe.setChecked(True)
        dialog2._start()
        qtbot.waitUntil(lambda: dialog2.state == "paused", timeout=5000)
        assert dialog2.next_index == 1
        dialog2.done(0)
        qtbot.waitUntil(lambda: window._ct400_campaign_dialog is None, timeout=5000)
        assert window.control_panel._calibration_blocked is False
        assert window.histogram_control._calibration_blocked is False
    finally:
        release.set()
        window._ct400_error_reset_timer.stop()
        window.close()
        qtbot.waitUntil(lambda: window._shutdown_complete, timeout=5000)


def test_campaign_idle_reject_and_close_preserve_single_instance_and_delete_later(qtbot, monkeypatch, tmp_path):
    window = _fresh_campaign_window(qtbot, monkeypatch, tmp_path)
    try:
        window._show_ct400_supervised_campaign()
        dialog = window._ct400_campaign_dialog
        assert isinstance(dialog, CT400SupervisedCampaignDialog)
        window._show_ct400_supervised_campaign()
        assert window._ct400_campaign_dialog is dialog

        dialog.raise_()
        dialog.activateWindow()
        QTest.keyClick(dialog, Qt.Key.Key_Escape)
        qtbot.waitUntil(lambda: window._ct400_campaign_dialog is None, timeout=3000)
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        assert not shiboken6.isValid(dialog)
    finally:
        window._ct400_error_reset_timer.stop()
        window.close()
        qtbot.waitUntil(lambda: window._shutdown_complete, timeout=5000)


def test_post_modal_shutdown_and_closed_handle_block_campaign_start(qtbot, monkeypatch, tmp_path):
    """IOP-009 / BLIND-019 / NEW-004: post-modal shutdown or closed handle never starts a physical scan."""
    window = _fresh_campaign_window(qtbot, monkeypatch, tmp_path)
    dispatched: list[str] = []
    monkeypatch.setattr(
        window.control_panel,
        "run_calibration_scan",
        lambda _owner, *, run, **_kwargs: dispatched.append(run.run_id),
    )

    try:
        window._show_ct400_supervised_campaign()
        dialog = window._ct400_campaign_dialog
        assert isinstance(dialog, CT400SupervisedCampaignDialog)
        dialog.export_directory.setText(str(tmp_path / "post_modal_shutdown"))
        dialog.confirm_safe.setChecked(True)
        assert dialog._physical_ready(10.0) is True

        saved_handle = window.ct400_device.handle
        window.ct400_device.handle = None
        assert dialog._physical_ready(10.0) is False
        window.ct400_device.handle = saved_handle
        assert dialog._physical_ready(10.0) is True

        def accept_after_shutdown(*_args, **_kwargs):
            dialog.request_shutdown()
            return QMessageBox.StandardButton.Yes

        monkeypatch.setattr(QMessageBox, "question", accept_after_shutdown)
        dialog._start()

        assert dialog.state == "stopped"
        assert dialog._owns_panel is False
        assert window.control_panel._calibration_blocked is False
        assert window.histogram_control._calibration_blocked is False
        assert dispatched == []
        assert dialog._physical_ready(10.0) is False

        dialog.close()
        qtbot.waitUntil(lambda: window._ct400_campaign_dialog is None, timeout=3000)

        window._show_ct400_supervised_campaign()
        dialog2 = window._ct400_campaign_dialog
        assert isinstance(dialog2, CT400SupervisedCampaignDialog)
        dialog2.export_directory.setText(str(tmp_path / "post_modal_window_close"))
        dialog2.confirm_safe.setChecked(True)

        def accept_after_window_shutdown(*_args, **_kwargs):
            window._shutdown_requested = True
            window.ct400_device.handle = None
            return QMessageBox.StandardButton.Yes

        monkeypatch.setattr(QMessageBox, "question", accept_after_window_shutdown)
        dialog2._start()

        assert dialog2.state == "ready"
        assert dialog2._owns_panel is False
        assert dispatched == []
        assert dialog2._physical_ready(10.0) is False
        dialog2.close()
    finally:
        window._shutdown_requested = False
        window._ct400_error_reset_timer.stop()
        window.close()
        qtbot.waitUntil(lambda: window._shutdown_complete, timeout=5000)


def test_post_modal_shutdown_blocks_speed_checkpoint_and_destroyed_dialog_cancels_singleshot(
    qtbot, monkeypatch, tmp_path
):
    """Post-modal shutdown during checkpoint/speed modals never mutates config or dispatches scans."""
    window = _fresh_campaign_window(qtbot, monkeypatch, tmp_path)
    dispatched: list[str] = []
    monkeypatch.setattr(
        window.control_panel,
        "run_calibration_scan",
        lambda _owner, *, run, **_kwargs: dispatched.append(run.run_id),
    )
    try:
        window._show_ct400_supervised_campaign()
        dialog = window._ct400_campaign_dialog
        assert isinstance(dialog, CT400SupervisedCampaignDialog)
        dialog.export_directory.setText(str(tmp_path / "checkpoint_post_modal"))
        dialog.confirm_safe.setChecked(True)
        dialog.state = "checkpoint"
        dialog.next_index = 15
        window._ct400_connected_speed_nm_s = 5
        window.config.scan_defaults.speed_nm_s = 5

        def accept_after_shutdown(*_args, **_kwargs):
            dialog.request_shutdown()
            return QMessageBox.StandardButton.Yes

        monkeypatch.setattr(QMessageBox, "question", accept_after_shutdown)
        dialog._acknowledge_speed_checkpoint()
        assert dialog.state == "stopped"
        assert dispatched == []

        dialog.active_run = dialog.runs[0]
        dialog._scan_operation_finished()
        dialog.active_run = None
        dialog.close()
        qtbot.waitUntil(lambda: window._ct400_campaign_dialog is None, timeout=3000)
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        assert not shiboken6.isValid(dialog)
        QCoreApplication.processEvents()
    finally:
        window._ct400_error_reset_timer.stop()
        window.close()
        qtbot.waitUntil(lambda: window._shutdown_complete, timeout=5000)


@pytest.mark.parametrize("mode", ["idle", "paused", "running"])
def test_mainwindow_close_closes_and_deletes_campaign_dialog(qtbot, monkeypatch, tmp_path, mode):
    """MainWindow.close() must close, clear, and delete the campaign dialog in idle, paused, and running states."""
    window = _fresh_campaign_window(qtbot, monkeypatch, tmp_path)
    monkeypatch.setattr(QMessageBox, "question", lambda *_args, **_kwargs: QMessageBox.StandardButton.Yes)
    entered = threading.Event()
    release = threading.Event()
    stopped, closed = _install_worker_backed_fake(monkeypatch, window, start_entered=entered, release_start=release)
    out_dir = tmp_path / f"close_campaign_{mode}"
    try:
        window._show_ct400_supervised_campaign()
        dialog = window._ct400_campaign_dialog
        assert isinstance(dialog, CT400SupervisedCampaignDialog)
        finished_signals: list[int] = []
        dialog.finished.connect(finished_signals.append)
        dialog.export_directory.setText(str(out_dir))
        dialog.confirm_safe.setChecked(True)
        assert dialog.isVisible()

        if mode == "paused":
            release.set()
            dialog._start()
            qtbot.waitUntil(lambda: dialog.state == "paused", timeout=5000)
            assert dialog.active is True
        elif mode == "running":
            dialog._start()
            qtbot.waitUntil(entered.is_set, timeout=5000)
            assert dialog.active is True

        window.close()
        if mode == "running":
            assert window.isVisible()
            assert not closed
            release.set()

        qtbot.waitUntil(lambda: window._shutdown_complete, timeout=5000)
        assert window._ct400_campaign_dialog is None
        assert len(finished_signals) == 1
        if shiboken6.isValid(dialog):
            assert not dialog.isVisible()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        assert not shiboken6.isValid(dialog)
        assert closed == [True]
        if mode == "running":
            assert stopped == [True]
            jsonl_files = list(out_dir.glob("*.jsonl"))
            assert len(jsonl_files) == 1
            records = [json.loads(line) for line in jsonl_files[0].read_text(encoding="utf-8").splitlines()]
            assert len(records) == 1
            assert records[0]["outcome"] == "cancelled"
        elif mode == "paused":
            jsonl_files = list(out_dir.glob("*.jsonl"))
            assert len(jsonl_files) == 1
            records = [json.loads(line) for line in jsonl_files[0].read_text(encoding="utf-8").splitlines()]
            assert len(records) == 1
            assert records[0]["outcome"] == "success"
    finally:
        release.set()
        window._ct400_error_reset_timer.stop()
        if not window._shutdown_complete:
            window.close()
            qtbot.waitUntil(lambda: window._shutdown_complete, timeout=5000)


def test_pre_worker_dispatch_failure_clears_active_run_so_later_scan_does_not_journal(qtbot, monkeypatch, tmp_path):
    """Pre-worker run_calibration_scan() error must clear active_run so later normal scans never write JSONL."""
    window = _fresh_campaign_window(qtbot, monkeypatch, tmp_path)
    monkeypatch.setattr(QMessageBox, "question", lambda *_args, **_kwargs: QMessageBox.StandardButton.Yes)

    def fail_before_worker(*_args, **_kwargs):
        raise RuntimeError("pre-worker dispatch failure")

    monkeypatch.setattr(window.control_panel, "run_calibration_scan", fail_before_worker)
    out_dir = tmp_path / "pre_worker_dispatch_failure"
    try:
        window._show_ct400_supervised_campaign()
        dialog = window._ct400_campaign_dialog
        assert isinstance(dialog, CT400SupervisedCampaignDialog)
        dialog.export_directory.setText(str(out_dir))
        dialog.confirm_safe.setChecked(True)

        dialog._start()

        assert dialog.state == "failed"
        assert dialog.active_run is None
        assert dialog._timing is None
        assert dialog._owns_panel is False
        assert window.control_panel._calibration_blocked is False
        assert window.histogram_control._calibration_blocked is False

        window.control_panel.scan_timing_ready.emit({"scan_id": "unrelated-normal-scan", "outcome": "success"})
        window.control_panel.operation_finished.emit()
        QCoreApplication.processEvents()

        assert dialog.campaign is not None
        assert dialog.campaign.records == []
        jsonl_files = list(out_dir.glob("*.jsonl"))
        assert all(path.read_text(encoding="utf-8").strip() == "" for path in jsonl_files)
    finally:
        window._ct400_error_reset_timer.stop()
        window.close()
        qtbot.waitUntil(lambda: window._shutdown_complete, timeout=5000)


def test_campaign_speed_override_connects_and_dispatches_without_mutating_app_config(qtbot, monkeypatch, tmp_path):
    """IOP-056 / ARCH-009: campaign Connect speed uses explicit override instead of mutating AppConfig."""
    window = _fresh_campaign_window(qtbot, monkeypatch, tmp_path)
    dialog = _prepare_dialog(qtbot, monkeypatch, window, tmp_path)
    set_laser_speeds: list[int] = []
    _stopped, _closed = _install_worker_backed_fake(monkeypatch, window)
    monkeypatch.setattr(window.ct400_device, "set_laser", lambda **kwargs: set_laser_speeds.append(kwargs["speed"]))

    try:
        with pytest.raises(ValueError, match="between 1 and 100"):
            window.set_ct400_next_connect_speed_override(0)
        with pytest.raises(ValueError, match="between 1 and 100"):
            window.set_ct400_next_connect_speed_override(101)
        with pytest.raises(ValueError, match="between 1 and 100"):
            window.set_ct400_next_connect_speed_override(True)  # type: ignore[arg-type]

        assert window.config.scan_defaults.speed_nm_s == 10
        assert window.effective_ct400_next_connect_speed_nm_s() == 10

        # Enter the 5 nm/s speed-block checkpoint cleanly.
        dialog.state = "checkpoint"
        dialog.next_index = 15  # Case D (5 nm/s)
        dialog._owns_panel = True
        dialog._device = window.ct400_device
        dialog._laser_input = LaserInput.LI_1
        dialog._power_mw = 1.0
        window.control_panel.reserve_calibration(dialog)
        window.histogram_control.set_calibration_blocked(True)

        # Disconnect normally, stage 5 nm/s override, and connect via MainWindow's real Connect path.
        window._handle_ct400_disconnection_success("Disconnected")
        window._set_ct400_operation_state(CT400OperationState.IDLE)
        dialog._prepare_next_connect_speed()

        assert window.config.scan_defaults.speed_nm_s == 10
        assert window.effective_ct400_next_connect_speed_nm_s() == 5

        window._handle_ct400_connect_action_triggered(True)
        qtbot.waitUntil(
            lambda: window._ct400_connection_configured and window._ct400_operation_state is CT400OperationState.IDLE,
            timeout=5000,
        )

        assert set_laser_speeds == [5]
        assert window._ct400_connected_speed_nm_s == 5
        assert window.control_panel.connected_speed_nm_s == 5
        assert window.config.scan_defaults.speed_nm_s == 10

        # Acknowledge checkpoint and run one real ScanWorker Case D (5 nm/s) scan.
        dialog.confirm_safe.setChecked(True)
        dialog._acknowledge_speed_checkpoint()
        qtbot.waitUntil(lambda: dialog.state == "paused", timeout=5000)

        assert len(dialog.campaign.records) == 1
        assert dialog.campaign.records[0]["case_id"] == "D"
        assert dialog.campaign.records[0]["speed_block_nm_s"] == 5.0
        assert dialog.campaign.records[0]["configured_connect_speed_nm_s"] == 5
        assert window.config.scan_defaults.speed_nm_s == 10

        # Stopping/closing the campaign clears the temporary Connect speed override.
        dialog._stop()
        assert dialog.state == "stopped"
        assert window.effective_ct400_next_connect_speed_nm_s() == 10
        assert window.config.scan_defaults.speed_nm_s == 10
        # W2-02: physical read-only motor_speed must reflect the live connected speed (5), not stale pre-campaign (10).
        assert window.control_panel.connected_speed_nm_s == 5
        assert window.control_panel.motor_speed.text() == "5"
    finally:
        window._ct400_error_reset_timer.stop()
        window.close()
        qtbot.waitUntil(lambda: window._shutdown_complete, timeout=5000)


def test_restore_fields_preserves_live_connected_speed_and_falls_back_when_disconnected(qtbot, campaign_window):
    """W2-02: _restore_fields must prefer panel.connected_speed_nm_s over stale captured pre-campaign speed."""
    panel = campaign_window.control_panel
    panel.motor_speed.setText("10")
    dialog = CT400SupervisedCampaignDialog(campaign_window)
    qtbot.addWidget(dialog)
    dialog._original_fields = {
        "start": "1530",
        "end": "1565",
        "resolution": "10",
        "speed": "10",
        "power": "1.0",
        "power_unit": "mW",
        "input_port": LaserInput.LI_1,
        "detectors": (Detector.DE_1,),
    }
    try:
        # Physical mode connected at 25 nm/s: must restore "25", not stale "10".
        panel.connected_speed_nm_s = 25
        dialog._restore_fields()
        assert panel.motor_speed.text() == "25"

        # Disconnected / simulated (connected_speed_nm_s is None): must restore captured "10".
        panel.connected_speed_nm_s = None
        dialog._restore_fields()
        assert panel.motor_speed.text() == "10"
    finally:
        dialog.close()
