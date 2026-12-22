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
from logic.ct400_state_machine import CT400OperationState
from logic.device_lease_registry import DeviceLeaseRegistry
from logic.laser_power import DEFAULT_MIN_LASER_POWER_MW, validate_laser_power_mw
from logic.synchronized_owner_leases import SynchronizedOwnerLeases
from tests.qt_helpers import (
    build_test_mainwindow,
    fake_physical_ct400,
    make_in_memory_config,
    make_settings,
    module_widget_scope,
    stub_message_boxes,
)
from ui.ct400_calibration_campaign import CT400SupervisedCampaignDialog
from ui.ct400_calibration_dialog import CT400CalibrationDialog


def test_dialog_previews_exact_matrix_and_marks_range_mismatch(qtbot):
    d = CT400CalibrationDialog(make_in_memory_config(), enabled_detectors=("DE_1",))
    qtbot.addWidget(d)
    assert d.matrix.rowCount() == 18
    assert (d.matrix.item(0, 0).text(), d.matrix.item(14, 0).text(), d.matrix.item(15, 0).text()) == ("A", "F", "D")
    assert (d.matrix.item(0, 2).text(), d.matrix.item(15, 2).text()) == ("10 nm/s", "5 nm/s")
    assert d.matrix.item(12, 5).text() == "DE_1, DE_2, DE_3, DE_4"
    assert not d.start_button.isEnabled() and not d.confirm_extra_detectors.isChecked()
    assert "not current instrument readback" in d.instrument_summary.text()
    assert "not physically verified laser limits" in d.instrument_summary.text()

    cfg = make_in_memory_config()
    cfg.scan_defaults.max_wavelength_nm = 1550
    d2 = CT400CalibrationDialog(cfg)
    qtbot.addWidget(d2)
    assert "cases: C, E, F, D" in d2.validation.text() and "not connected-laser validation" in d2.validation.text()


def _campaign_config():
    return make_in_memory_config(
        scan_defaults_overrides={
            "input_port": 1,
            "min_wavelength_nm": 1530,
            "max_wavelength_nm": 1565,
            "speed_nm_s": 10,
        }
    )


def _reset_campaign_window(w) -> None:
    w.ct400_controller.error_reset_timer.stop()
    w._lazy_init_timer.stop()
    w.shutdown_coordinator.shutdown_requested = False
    w.config = _campaign_config()
    w.device_lease_registry = DeviceLeaseRegistry()
    w.synchronized_owner_leases = SynchronizedOwnerLeases(w.device_lease_registry)
    w.ct400_controller.init_coordinator.campaign_dialog = None
    w.ct400_device = None
    for field, val in (
        ("operation_lease", None),
        ("connected_laser_input", None),
        ("cleanup_laser_input", None),
        ("pending_connect_speed", None),
        ("connected_speed_nm_s", None),
        ("operation_state", CT400OperationState.IDLE),
        ("scan_state_uncertain", False),
        ("recovery_disconnect_completed", False),
        ("recovery_input_matches", True),
        ("connection_configured", False),
    ):
        w.ct400_controller.set_fsm_field(field, val)
    w.is_ct400_connected_state = False
    w.ct400_controller.init_coordinator.on_ct400_initialized(fake_physical_ct400())
    for p in (w.control_panel, w.histogram_control):
        p.config, p._calibration_blocked = w.config, False
    w.control_panel._calibration_owner = None
    w.control_panel._calibration_dispatch_armed = False
    w.control_panel.load_defaults_from_config(w.config)
    w.control_panel.input_port.setCurrentIndex(w.control_panel.input_port.findData(LaserInput.LI_1))
    w.ct400_controller.handle_connection_success("Connected", LaserInput.LI_1)
    w.ct400_controller.set_fsm_field("connected_speed_nm_s", 10)
    w.set_ct400_next_connect_speed_override(None)
    w.statusBar().clearMessage()


@pytest.fixture(scope="module")
def shared_campaign_window(qapp, tmp_path_factory):
    def _build():
        kw = {"config": _campaign_config(), "settings": make_settings(tmp_path_factory.mktemp("mod-camp") / "p.ini")}
        w = build_test_mainwindow(qapp, register_qtbot=False, **kw)
        _reset_campaign_window(w)
        return w

    with module_widget_scope(qapp, _build) as w:
        yield w


@pytest.fixture
def campaign_window(shared_campaign_window):
    _reset_campaign_window(shared_campaign_window)
    try:
        yield shared_campaign_window
    finally:
        _reset_campaign_window(shared_campaign_window)


def _fresh_campaign_window(qtbot, monkeypatch, tmp_path):
    kw = {"config": _campaign_config(), "settings_path": tmp_path / "p.ini"}
    w = build_test_mainwindow(qtbot, monkeypatch, show=True, **kw)
    _reset_campaign_window(w)
    return w


def _prepare_dialog(qtbot, monkeypatch, w, tmp_path, *, subdir: str = "calibration"):
    d = CT400SupervisedCampaignDialog(w)
    w.ct400_controller.init_coordinator.campaign_dialog = d
    qtbot.addWidget(d)
    d.export_directory.setText(str(tmp_path / subdir))
    d.confirm_safe.setChecked(True)
    stub_message_boxes(monkeypatch, question_result=QMessageBox.StandardButton.Yes)
    return d


def _fake_payload(run, outcome: str = "success", **extra):
    return {"scan_id": run.run_id, "outcome": outcome, "failed_stages": [], "cleanup_failed": False, **extra}


def _emit_fake_scan_result(w, payload: dict) -> None:
    QTimer.singleShot(
        0, lambda: (w.control_panel.scan_timing_ready.emit(payload), w.control_panel.operation_finished.emit())
    )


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
    w.control_panel.scan_data_ready.disconnect(w.scan_io_controller.handle_scan_data)
    return stopped, closed


def test_connect_speed_preflight_guards_power_cap_and_restore_fields(qtbot, monkeypatch, tmp_path, campaign_window):
    w, dev = campaign_window, campaign_window.ct400_device
    # Connect speed capture & clear.
    w.ct400_controller.set_fsm_field("operation_token", 41)
    w.ct400_controller.set_fsm_field("pending_connect_speed", (41, 10))
    w.ct400_controller.handle_connection_success("Connected at 10", LaserInput.LI_1, 41, dev)
    assert (w.ct400_connection_snapshot().connected_speed_nm_s, w.control_panel.connected_speed_nm_s) == (10, 10)
    w.config.scan_defaults.speed_nm_s = 5
    assert w.control_panel.connected_speed_nm_s == 10
    w.ct400_controller.handle_disconnection_success("Disconnected", 41, dev)
    assert w.control_panel.connected_speed_nm_s is None

    # Restore connected state for preflight & guard checks.
    _reset_campaign_window(w)
    called: list[bool] = []
    d = CT400SupervisedCampaignDialog(w)
    qtbot.addWidget(d)
    monkeypatch.setattr(w.control_panel, "run_calibration_scan", lambda *_a, **_kw: called.append(True))
    assert not d.start_button.isEnabled()
    d._start()
    assert d.state == "ready" and not called

    d.confirm_safe.setChecked(True)
    d.export_directory.setText(str(tmp_path / "preflight"))
    w.ct400_controller.set_fsm_field("connected_speed_nm_s", None)
    d._start()
    assert d.state == "ready" and not called and not w.control_panel._calibration_blocked

    # Power cap enforcement (PR-02) & non-mutating dBm/speed restore (W2-02).
    w.ct400_controller.set_fsm_field("connected_speed_nm_s", 10)
    w.control_panel.set_laser_power_input("50", "dBm")
    with pytest.raises(ValueError):
        d._validate_preflight()
    monkeypatch.setattr(w.control_panel, "_get_laser_power_mw", lambda: 100000.0)
    with pytest.raises(ValueError, match="outside allowed bounds"):
        d._validate_preflight()
    monkeypatch.undo()

    w.control_panel.set_laser_power_input("3", "dBm")
    d._original_fields = {
        "start": "1550.0",
        "end": "1560.0",
        "resolution": "1",
        "speed": "10",
        "power": "-10",
        "power_unit": "dBm",
        "input_port": LaserInput.LI_1,
        "detectors": (Detector.DE_1,),
    }
    w.control_panel.set_laser_power_input("1", "mW")
    w.control_panel.connected_speed_nm_s = 25
    d._restore_fields()
    assert w.control_panel.power_unit.currentText() == "dBm" and w.control_panel.laser_power.text() == "-10"
    assert w.control_panel._get_laser_power_mw() == pytest.approx(DEFAULT_MIN_LASER_POWER_MW)
    assert validate_laser_power_mw(w.control_panel._get_laser_power_mw()) == pytest.approx(0.1)
    assert w.control_panel.motor_speed.text() == "25"
    w.control_panel.connected_speed_nm_s = None
    d._restore_fields()
    assert w.control_panel.motor_speed.text() == "10"

    # Export probe failure blocks before reserving scan.
    d2 = _prepare_dialog(qtbot, monkeypatch, w, tmp_path, subdir="probe")
    monkeypatch.setattr(
        "logic.io.atomic_io.tempfile.NamedTemporaryFile",
        lambda **_kw: (_ for _ in ()).throw(PermissionError("read-only")),
    )
    d2._start()
    assert (
        d2.state == "ready"
        and not d2.active
        and not w.control_panel._calibration_blocked
        and "Preflight blocked" in d2.progress.text()
    )

    # Initial connect speed preparation never calls hardware or mutates config.
    w.config.scan_defaults.speed_nm_s = 5
    d2._prepare_initial_connect_speed()
    assert w.config.scan_defaults.speed_nm_s == 5 and w.effective_ct400_next_connect_speed_nm_s() == 5
    w.ct400_controller.handle_disconnection_success("Disconnected")
    d2._prepare_initial_connect_speed()
    assert (
        w.config.scan_defaults.speed_nm_s == 5
        and w.effective_ct400_next_connect_speed_nm_s() == 10
        and not d2._owns_panel
    )


def test_full_18_fake_callbacks_require_manual_connect_speed_checkpoint(qtbot, monkeypatch, tmp_path, campaign_window):
    w, calls = campaign_window, []
    d = _prepare_dialog(qtbot, monkeypatch, w, tmp_path)
    d.confirm_extra.setChecked(True)
    d.auto_next.setChecked(True)

    def simulated_ui_scan(_o, *, run, **_kw):
        calls.append((run.case_id, run.speed_block_nm_s, run.run_id))
        _emit_fake_scan_result(
            w,
            _fake_payload(
                run,
                stage_seconds={},
                gui_start_to_completion_seconds=run.nominal_sweep_seconds + 0.1,
                returned_sample_count=run.predicted_sample_count,
            ),
        )

    monkeypatch.setattr(w.control_panel, "run_calibration_scan", simulated_ui_scan)
    d._start()
    qtbot.waitUntil(lambda: d.state == "checkpoint", timeout=7000)
    assert d.next_index == 15 and len(calls) == 15 and all(s == 10 for _, s, _ in calls)
    d._prepare_next_connect_speed()
    assert w.config.scan_defaults.speed_nm_s == 10 and w.effective_ct400_next_connect_speed_nm_s() == 10
    w.ct400_controller.handle_disconnection_success("Disconnected")
    w.ct400_controller.set_operation_state(CT400OperationState.IDLE)
    d._prepare_next_connect_speed()
    assert w.config.scan_defaults.speed_nm_s == 10 and w.effective_ct400_next_connect_speed_nm_s() == 5
    w.ct400_controller.handle_connection_success("Reconnected", LaserInput.LI_1)
    w.ct400_controller.set_fsm_field("connected_speed_nm_s", 5)
    d.confirm_safe.setChecked(True)
    d._acknowledge_speed_checkpoint()
    qtbot.waitUntil(lambda: d.state == "completed", timeout=5000)
    assert w.config.scan_defaults.speed_nm_s == 10 and w.effective_ct400_next_connect_speed_nm_s() == 10
    assert (
        d.next_index == 18 and [s for _, s, _ in calls] == [10] * 15 + [5] * 3 and len({r for _, _, r in calls}) == 18
    )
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
    monkeypatch.setattr(
        w.control_panel,
        "run_calibration_scan",
        lambda _o, *, run, **_kw: (calls.append(run.run_id), _emit_fake_scan_result(w, _fake_payload(run, outcome))),
    )
    d._start()
    qtbot.waitUntil(lambda: d.state == expected_state, timeout=3000)
    assert len(calls) == 1 and len(d.campaign.records) == 1
    if outcome == "warning":
        d._stop()


def test_stale_timing_approval_withdrawal_and_pre_worker_dispatch_failure(
    qtbot, monkeypatch, tmp_path, campaign_window
):
    w = campaign_window
    # Stale timing refuses to advance.
    d1 = _prepare_dialog(qtbot, monkeypatch, w, tmp_path, subdir="stale")
    d1.auto_next.setChecked(True)
    monkeypatch.setattr(
        w.control_panel,
        "run_calibration_scan",
        lambda _o, **_kw: _emit_fake_scan_result(w, {"scan_id": "unrelated", "outcome": "success"}),
    )
    d1._start()
    qtbot.waitUntil(lambda: d1.state == "stopped", timeout=3000)
    assert d1.next_index == 1 and d1.campaign.records[0]["outcome"] == "failed"

    # Withdrawing approval pauses, journals, and stop releases ownership.
    _reset_campaign_window(w)
    calls: list[str] = []
    d2 = _prepare_dialog(qtbot, monkeypatch, w, tmp_path, subdir="withdraw")
    d2.auto_next.setChecked(True)

    def fake_scan(owner, *, run, laser_power_mw, laser_input):
        assert owner is d2 and laser_input is LaserInput.LI_1 and laser_power_mw > 0
        assert w.control_panel._calibration_blocked and w.histogram_control._calibration_blocked
        calls.append(run.run_id)
        d2.confirm_safe.setChecked(False)
        _emit_fake_scan_result(
            w,
            _fake_payload(
                run,
                stage_seconds={"start_scan_seconds": 0.07},
                gui_start_to_completion_seconds=2.5,
                returned_sample_count=run.predicted_sample_count,
            ),
        )

    monkeypatch.setattr(w.control_panel, "run_calibration_scan", fake_scan)
    d2._start()
    qtbot.waitUntil(lambda: d2.state == "paused", timeout=3000)
    assert (
        len(calls) == 1 and d2.campaign.records[0]["outcome"] == "success" and not w.control_panel.scan_btn.isEnabled()
    )
    d2._continue()
    assert len(calls) == 1
    d2._stop()
    assert (
        d2.state == "stopped"
        and not w.control_panel._calibration_blocked
        and not w.histogram_control._calibration_blocked
    )

    # Pre-worker dispatch failure clears active_run so later normal scan never journals.
    _reset_campaign_window(w)
    out_dir = tmp_path / "pre_worker_fail"
    monkeypatch.setattr(
        w.control_panel,
        "run_calibration_scan",
        lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("pre-worker dispatch failure")),
    )
    stub_message_boxes(monkeypatch, question_result=QMessageBox.StandardButton.Yes)
    w.ct400_controller.init_coordinator.show_supervised_campaign_dialog()
    d3 = w.ct400_controller.init_coordinator.campaign_dialog
    assert isinstance(d3, CT400SupervisedCampaignDialog)
    d3.export_directory.setText(str(out_dir))
    d3.confirm_safe.setChecked(True)
    d3._start()
    assert d3.state == "failed" and d3.active_run is None and d3._timing is None and not d3._owns_panel
    assert not w.control_panel._calibration_blocked and not w.histogram_control._calibration_blocked
    w.control_panel.scan_timing_ready.emit({"scan_id": "unrelated-normal-scan", "outcome": "success"})
    w.control_panel.operation_finished.emit()
    QCoreApplication.processEvents()
    assert d3.campaign is not None and d3.campaign.records == []
    assert all(p.read_text(encoding="utf-8").strip() == "" for p in out_dir.glob("*.jsonl"))
    d3.close()
    qtbot.waitUntil(lambda: w.ct400_controller.init_coordinator.campaign_dialog is None, timeout=3000)


def test_worker_backed_scan_esc_abort_single_instance_and_speed_override(qtbot, monkeypatch, tmp_path, campaign_window):
    """IOP-003 / IOP-056 / ARCH-009: worker-backed scan, Esc abort, single-instance deleteLater, non-mutating speed override."""
    w = campaign_window
    stub_message_boxes(monkeypatch, question_result=QMessageBox.StandardButton.Yes)

    # 1. Idle single-instance & Esc deleteLater.
    w.ct400_controller.init_coordinator.show_supervised_campaign_dialog()
    idle_d = w.ct400_controller.init_coordinator.campaign_dialog
    assert isinstance(idle_d, CT400SupervisedCampaignDialog)
    w.ct400_controller.init_coordinator.show_supervised_campaign_dialog()
    assert w.ct400_controller.init_coordinator.campaign_dialog is idle_d
    idle_d.raise_()
    idle_d.activateWindow()
    QTest.keyClick(idle_d, Qt.Key.Key_Escape)
    qtbot.waitUntil(lambda: w.ct400_controller.init_coordinator.campaign_dialog is None, timeout=3000)
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    assert not shiboken6.isValid(idle_d)

    # 2. Worker-backed scan journals native result & Esc mid-scan aborts, unlocks panels, restores fields, allows 2nd campaign.
    entered, release = threading.Event(), threading.Event()
    stopped, _closed = _install_worker_backed_fake(monkeypatch, w, start_entered=entered, release_start=release)
    w.control_panel.initial_wl.setText("1540")
    w.control_panel.final_wl.setText("1555")
    w.control_panel.resolution.setText("25")
    w.control_panel.motor_speed.setText("10")
    w.control_panel.set_laser_power_input("2.5", "mW")
    try:
        w.ct400_controller.init_coordinator.show_supervised_campaign_dialog()
        d = w.ct400_controller.init_coordinator.campaign_dialog
        assert isinstance(d, CT400SupervisedCampaignDialog)
        out_dir = tmp_path / "cal_esc_1"
        d.export_directory.setText(str(out_dir))
        d.confirm_safe.setChecked(True)
        d.raise_()
        d.activateWindow()
        d._start()
        qtbot.waitUntil(entered.is_set, timeout=5000)
        assert d._owns_panel and w.control_panel._calibration_blocked and w.histogram_control._calibration_blocked
        assert all(not cb.isEnabled() for cb in w.histogram_control.detector_cbs)

        QTest.keyClick(d, Qt.Key.Key_Escape)
        qtbot.waitUntil(lambda: d.state == "stopping", timeout=3000)
        assert shiboken6.isValid(d) and w.ct400_controller.init_coordinator.campaign_dialog is d and d._owns_panel
        release.set()
        qtbot.waitUntil(lambda: w.ct400_controller.init_coordinator.campaign_dialog is None, timeout=5000)
        qtbot.waitUntil(lambda: not w.control_panel.scanning and w.control_panel.scan_thread is None)
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        assert stopped == [True] and not shiboken6.isValid(d)
        assert not w.control_panel._calibration_blocked and not w.histogram_control._calibration_blocked
        assert w.control_panel.scan_btn.isEnabled() and w.histogram_control.monitor_btn.isEnabled()
        assert (
            w.control_panel.initial_wl.text(),
            w.control_panel.final_wl.text(),
            w.control_panel.resolution.text(),
            w.control_panel.laser_power.text(),
        ) == ("1540", "1555", "25", "2.5")
        recs = [json.loads(line) for line in next(out_dir.glob("*.jsonl")).read_text(encoding="utf-8").splitlines()]
        assert (
            len(recs) == 1 and recs[0]["outcome"] == "cancelled" and recs[0]["terminal_result_kind"] == "USER_CANCELLED"
        )

        # 3. Second campaign succeeds & journals native result; then speed-override checkpoint works without mutating AppConfig.
        stopped.clear()
        w.ct400_controller.init_coordinator.show_supervised_campaign_dialog()
        d2 = w.ct400_controller.init_coordinator.campaign_dialog
        assert isinstance(d2, CT400SupervisedCampaignDialog)
        d2.export_directory.setText(str(tmp_path / "cal_esc_2"))
        d2.confirm_safe.setChecked(True)
        d2._start()
        qtbot.waitUntil(lambda: d2.state == "paused", timeout=5000)
        rec0 = d2.campaign.records[0]
        assert (
            d2.next_index == 1
            and rec0["raw_result_code"] == 0
            and rec0["terminal_result_kind"] == "SUCCESS"
            and rec0["stage_seconds"]["start_scan_seconds"] >= 0
        )

        for bad_speed in (0, 101, True):
            with pytest.raises(ValueError, match="between 1 and 100"):
                w.set_ct400_next_connect_speed_override(bad_speed)  # type: ignore[arg-type]

        set_laser_speeds: list[int] = []
        monkeypatch.setattr(w.ct400_device, "set_laser", lambda **kw: set_laser_speeds.append(kw["speed"]))
        d2.state, d2.next_index = "checkpoint", 15
        w.ct400_controller.handle_disconnection_success("Disconnected")
        w.ct400_controller.set_operation_state(CT400OperationState.IDLE)
        d2._prepare_next_connect_speed()
        assert w.config.scan_defaults.speed_nm_s == 10 and w.effective_ct400_next_connect_speed_nm_s() == 5
        w.ct400_controller.handle_connect_action_triggered(True)
        qtbot.waitUntil(
            lambda: (
                w.ct400_connection_snapshot().connection_configured
                and w.ct400_connection_snapshot().operation_state_name == "IDLE"
            ),
            timeout=5000,
        )
        assert (
            set_laser_speeds == [5]
            and w.ct400_connection_snapshot().connected_speed_nm_s == 5
            and w.config.scan_defaults.speed_nm_s == 10
        )

        d2.confirm_safe.setChecked(True)
        d2._acknowledge_speed_checkpoint()
        qtbot.waitUntil(lambda: d2.state == "paused", timeout=5000)
        assert (
            d2.campaign.records[-1]["case_id"] == "D" and d2.campaign.records[-1]["configured_connect_speed_nm_s"] == 5
        )
        d2._stop()
        assert (
            d2.state == "stopped"
            and w.effective_ct400_next_connect_speed_nm_s() == 10
            and w.control_panel.motor_speed.text() == "5"
        )
        d2.done(0)
        qtbot.waitUntil(lambda: w.ct400_controller.init_coordinator.campaign_dialog is None, timeout=5000)
    finally:
        release.set()
        w.control_panel.scan_data_ready.connect(w.scan_io_controller.handle_scan_data)


def test_post_modal_shutdown_closed_handle_and_checkpoint_blocks_dispatch(
    qtbot, monkeypatch, tmp_path, campaign_window
):
    """IOP-009 / BLIND-019 / NEW-004: post-modal shutdown or closed handle never starts a physical scan."""
    w = campaign_window
    dispatched: list[str] = []
    monkeypatch.setattr(
        w.control_panel, "run_calibration_scan", lambda _o, *, run, **_kw: dispatched.append(run.run_id)
    )

    try:
        w.ct400_controller.init_coordinator.show_supervised_campaign_dialog()
        d1 = w.ct400_controller.init_coordinator.campaign_dialog
        assert isinstance(d1, CT400SupervisedCampaignDialog)
        d1.export_directory.setText(str(tmp_path / "post_modal_1"))
        d1.confirm_safe.setChecked(True)
        assert d1._physical_ready(10.0) is True
        saved_handle = w.ct400_device.handle
        w.ct400_device.handle = None
        assert d1._physical_ready(10.0) is False
        w.ct400_device.handle = saved_handle

        stub_message_boxes(
            monkeypatch,
            question_result=lambda *_a: (d1.request_shutdown(), QMessageBox.StandardButton.Yes)[1],
        )
        d1._start()
        assert (
            d1.state == "stopped"
            and not d1._owns_panel
            and not w.control_panel._calibration_blocked
            and dispatched == []
        )
        d1.close()
        qtbot.waitUntil(lambda: w.ct400_controller.init_coordinator.campaign_dialog is None, timeout=3000)

        # Post-modal window shutdown + closed handle during start.
        w.ct400_controller.init_coordinator.show_supervised_campaign_dialog()
        d2 = w.ct400_controller.init_coordinator.campaign_dialog
        assert isinstance(d2, CT400SupervisedCampaignDialog)
        d2.export_directory.setText(str(tmp_path / "post_modal_2"))
        d2.confirm_safe.setChecked(True)

        def _win_shut(*_a):
            w.shutdown_coordinator.shutdown_requested = True
            w.ct400_device.handle = None
            return QMessageBox.StandardButton.Yes

        stub_message_boxes(monkeypatch, question_result=_win_shut)
        d2._start()
        assert d2.state == "ready" and not d2._owns_panel and dispatched == [] and not d2._physical_ready(10.0)
        d2.close()
        qtbot.waitUntil(lambda: w.ct400_controller.init_coordinator.campaign_dialog is None, timeout=3000)

        # Post-modal shutdown during speed checkpoint & destroyed dialog cancels singleshot cleanly.
        w.shutdown_coordinator.shutdown_requested = False
        w.ct400_device.handle = saved_handle
        w.ct400_controller.init_coordinator.show_supervised_campaign_dialog()
        d3 = w.ct400_controller.init_coordinator.campaign_dialog
        assert isinstance(d3, CT400SupervisedCampaignDialog)
        d3.export_directory.setText(str(tmp_path / "post_modal_chk"))
        d3.confirm_safe.setChecked(True)
        d3.state, d3.next_index = "checkpoint", 15
        w.config.scan_defaults.speed_nm_s = 5
        w.ct400_controller.set_fsm_field("connected_speed_nm_s", 5)
        stub_message_boxes(
            monkeypatch,
            question_result=lambda *_a: (d3.request_shutdown(), QMessageBox.StandardButton.Yes)[1],
        )
        d3._acknowledge_speed_checkpoint()
        assert d3.state == "stopped" and dispatched == []
        d3.active_run = d3.runs[0]
        d3._scan_operation_finished()
        d3.active_run = None
        d3.close()
        qtbot.waitUntil(lambda: w.ct400_controller.init_coordinator.campaign_dialog is None, timeout=3000)
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        assert not shiboken6.isValid(d3)
        QCoreApplication.processEvents()
    finally:
        w.shutdown_coordinator.shutdown_requested = False


@pytest.mark.parametrize("mode", ["idle", "paused", "running"])
def test_mainwindow_close_closes_and_deletes_campaign_dialog(qtbot, monkeypatch, tmp_path, mode):
    """MainWindow.close() releases/journals and deletes the campaign dialog before native close in idle/paused/running."""
    w = _fresh_campaign_window(qtbot, monkeypatch, tmp_path)
    stub_message_boxes(monkeypatch, question_result=QMessageBox.StandardButton.Yes)
    entered, release = threading.Event(), threading.Event()
    stopped, closed = _install_worker_backed_fake(monkeypatch, w, start_entered=entered, release_start=release)
    out_dir = tmp_path / f"close_campaign_{mode}"
    try:
        w.ct400_controller.init_coordinator.show_supervised_campaign_dialog()
        dialog = w.ct400_controller.init_coordinator.campaign_dialog
        assert isinstance(dialog, CT400SupervisedCampaignDialog)
        finished_signals: list[int] = []
        dialog.finished.connect(finished_signals.append)
        dialog.export_directory.setText(str(out_dir))
        dialog.confirm_safe.setChecked(True)

        if mode == "paused":
            release.set()
            dialog._start()
            qtbot.waitUntil(lambda: dialog.state == "paused", timeout=5000)
            assert dialog.active
        elif mode == "running":
            dialog._start()
            qtbot.waitUntil(entered.is_set, timeout=5000)
            assert dialog.active

        w.close()
        if mode == "running":
            assert w.isVisible() and not closed
            release.set()

        qtbot.waitUntil(w.is_shutdown_complete, timeout=5000)
        assert (
            w.ct400_controller.init_coordinator.campaign_dialog is None
            and len(finished_signals) == 1
            and closed == [True]
        )
        if shiboken6.isValid(dialog):
            assert not dialog.isVisible()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        assert not shiboken6.isValid(dialog)
        if mode in {"running", "paused"}:
            recs = [json.loads(line) for line in next(out_dir.glob("*.jsonl")).read_text(encoding="utf-8").splitlines()]
            assert len(recs) == 1 and recs[0]["outcome"] == ("cancelled" if mode == "running" else "success")
            if mode == "running":
                assert stopped == [True] and recs[0]["raw_result_code"] == 1
    finally:
        release.set()
        w.ct400_controller.error_reset_timer.stop()
        if not w.is_shutdown_complete():
            w.close()
            qtbot.waitUntil(w.is_shutdown_complete, timeout=5000)
