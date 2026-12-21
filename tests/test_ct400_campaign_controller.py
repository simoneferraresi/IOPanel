"""Zero-Qt pure unit tests for logic.ct400_campaign_controller and preflight_atomic_directory."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from hardware.ct400_types import LaserInput
from logic.ct400_calibration import CalibrationCase, build_calibration_matrix
from logic.ct400_campaign_controller import (
    TERMINAL_CAMPAIGN_STATES,
    CampaignPreflightInput,
    CampaignRecordContext,
    DispatchContext,
    PhysicalReadinessCheck,
    build_campaign_record,
    classify_run_timing,
    compute_campaign_controls,
    decide_post_run_transition,
    evaluate_next_dispatch,
    format_campaign_finish_summary,
    format_checkpoint_approval_message,
    is_ct400_disconnected_for_speed_change,
    is_physical_ct400_ready,
    is_stop_ignored_state,
    pause_transition,
    validate_campaign_preflight,
)
from logic.ct400_state_machine import CT400ConnectionSnapshot
from logic.io import atomic_io
from logic.io.atomic_io import preflight_atomic_directory


def _snapshot(**overrides: object) -> CT400ConnectionSnapshot:
    base: dict[str, object] = {
        "device": SimpleNamespace(handle=73),
        "operation_state_name": "IDLE",
        "connection_configured": True,
        "scan_state_uncertain": False,
        "recovery_disconnect_completed": False,
        "connected_laser_input": LaserInput.LI_1,
        "cleanup_laser_input": LaserInput.LI_1,
        "connected_speed_nm_s": 10,
        "next_connect_speed_nm_s": 10,
    }
    base.update(overrides)
    return CT400ConnectionSnapshot(**base)  # type: ignore[arg-type]


def _readiness(
    *,
    snap_overrides: dict[str, object] | None = None,
    panel_overrides: dict[str, object] | None = None,
    **overrides: object,
) -> PhysicalReadinessCheck:
    snap = _snapshot(**(snap_overrides or {}))
    panel_base: dict[str, object] = {
        "ct400": snap.device,
        "connected_laser_input": LaserInput.LI_1,
        "scanning": False,
        "scan_thread": None,
    }
    panel_base.update(panel_overrides or {})
    base: dict[str, object] = {
        "snapshot": snap,
        "panel": SimpleNamespace(**panel_base),
        "required_speed_nm_s": 10.0,
        "closing_or_shutting_down": False,
        "is_physical_ct400": True,
        "selected_input": LaserInput.LI_1,
        "pinned_device": None,
        "pinned_laser_input": None,
    }
    base.update(overrides)
    return PhysicalReadinessCheck(**base)  # type: ignore[arg-type]


def test_preflight_atomic_directory_creates_verifies_cleans_and_propagates_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "nested" / "eta-out"
    resolved = preflight_atomic_directory(target, prefix=".probe-")
    assert resolved == target and target.is_dir()
    assert list(target.iterdir()) == []

    with pytest.raises(ValueError, match="directory is required"):
        preflight_atomic_directory("   ")

    monkeypatch.setattr(
        atomic_io.tempfile,
        "NamedTemporaryFile",
        lambda **_kw: (_ for _ in ()).throw(PermissionError("read-only")),
    )
    with pytest.raises(PermissionError, match="read-only"):
        preflight_atomic_directory(target)
    assert list(target.iterdir()) == []


def test_is_physical_ct400_ready_and_disconnect_for_speed_change() -> None:
    assert is_physical_ct400_ready(_readiness()) is True

    for kwargs in (
        {"closing_or_shutting_down": True},
        {"is_physical_ct400": False},
        {"snap_overrides": {"device": SimpleNamespace(handle=None)}},
        {"pinned_device": object()},
        {"panel_overrides": {"ct400": object()}},
        {"panel_overrides": {"connected_laser_input": LaserInput.LI_2}},
        {"panel_overrides": {"scanning": True}},
        {"panel_overrides": {"scan_thread": object()}},
        {"selected_input": "not-an-enum"},
        {"selected_input": LaserInput.LI_2},
        {"pinned_laser_input": LaserInput.LI_2},
        {"snap_overrides": {"connection_configured": False}},
        {"snap_overrides": {"scan_state_uncertain": True}},
        {"snap_overrides": {"recovery_disconnect_completed": True}},
        {"snap_overrides": {"connected_laser_input": None}},
        {"snap_overrides": {"cleanup_laser_input": LaserInput.LI_2}},
        {"snap_overrides": {"connected_speed_nm_s": 5}},
        {"snap_overrides": {"next_connect_speed_nm_s": 5}},
        {"snap_overrides": {"operation_state_name": "SCANNING"}},
    ):
        assert is_physical_ct400_ready(_readiness(**kwargs)) is False, kwargs

    assert (
        is_physical_ct400_ready(_readiness(pinned_laser_input=LaserInput.LI_1, selected_input=LaserInput.LI_2)) is True
    )

    disconnected = _snapshot(
        connection_configured=False,
        connected_laser_input=None,
        cleanup_laser_input=None,
        recovery_disconnect_completed=True,
    )
    assert is_ct400_disconnected_for_speed_change(disconnected, require_no_recovery_disconnect=False) is True
    assert is_ct400_disconnected_for_speed_change(disconnected, require_no_recovery_disconnect=True) is False


def test_validate_campaign_preflight_checks_bounds_conflicts_and_atomic_probe(tmp_path: Path) -> None:
    runs = build_calibration_matrix()
    out_dir = tmp_path / "campaign_preflight"

    def _input(**overrides: object) -> CampaignPreflightInput:
        base: dict[str, object] = {
            "closing_or_shutting_down": False,
            "confirm_safe": True,
            "physical_ready": True,
            "min_wavelength_nm": 1530.0,
            "max_wavelength_nm": 1565.0,
            "runs": runs,
            "laser_power_mw": 1.0,
            "export_directory_text": str(out_dir),
            "campaign_id": runs[0].campaign_id,
        }
        base.update(overrides)
        return CampaignPreflightInput(**base)  # type: ignore[arg-type]

    power, resolved = validate_campaign_preflight(_input())
    assert power == pytest.approx(1.0) and resolved == out_dir and out_dir.is_dir()

    for overrides, exc_type, match in (
        ({"closing_or_shutting_down": True}, ValueError, "shutdown"),
        ({"confirm_safe": False}, ValueError, "confirm physical"),
        ({"physical_ready": False}, ValueError, "explicitly connected"),
        ({"max_wavelength_nm": 1550.0}, ValueError, "wavelength limits"),
        ({"laser_power_mw": 5000.0}, ValueError, "outside allowed bounds"),
        ({"export_directory_text": "   "}, ValueError, "export directory"),
    ):
        with pytest.raises(exc_type, match=match):
            validate_campaign_preflight(_input(**overrides))

    (out_dir / f"{runs[0].campaign_id}.jsonl").write_text("", encoding="utf-8")
    with pytest.raises(FileExistsError, match="already exists"):
        validate_campaign_preflight(_input())


def test_dispatch_fsm_transitions_and_checkpoint_precedes_physical_ready() -> None:
    runs = build_calibration_matrix(
        (
            CalibrationCase("A", 1530.0, 1535.0, 10.0, 1, ("DE_1",), 1),
            CalibrationCase("F", 1530.0, 1535.0, 10.0, 1, ("DE_1", "DE_2", "DE_3", "DE_4"), 1),
            CalibrationCase("D", 1530.0, 1535.0, 5.0, 1, ("DE_1",), 1),
        )
    )
    checked_speeds: list[float] = []

    def _ready(speed: float) -> bool:
        checked_speeds.append(speed)
        return speed == 10.0

    def _ctx(**overrides: object) -> DispatchContext:
        base: dict[str, object] = {
            "state": "running",
            "owns_panel": True,
            "active_run_present": False,
            "stop_requested": False,
            "closing_or_shutting_down": False,
            "confirm_safe": True,
            "confirm_extra": False,
            "next_index": 0,
            "runs": runs,
            "speed_checkpoint_approved": 10.0,
        }
        base.update(overrides)
        return DispatchContext(**base)  # type: ignore[arg-type]

    assert evaluate_next_dispatch(_ctx(state="paused"), is_physical_ready=_ready).action == "noop"
    assert evaluate_next_dispatch(_ctx(owns_panel=False), is_physical_ready=_ready).action == "noop"
    assert evaluate_next_dispatch(_ctx(active_run_present=True), is_physical_ready=_ready).action == "noop"
    assert evaluate_next_dispatch(_ctx(stop_requested=True), is_physical_ready=_ready).action == "noop"

    withdrawn = evaluate_next_dispatch(_ctx(confirm_safe=False), is_physical_ready=_ready)
    assert withdrawn.action == "pause" and withdrawn.next_state == "paused"

    done = evaluate_next_dispatch(_ctx(next_index=len(runs)), is_physical_ready=_ready)
    assert done.action == "finish" and done.next_state == "completed"

    run_dec = evaluate_next_dispatch(_ctx(next_index=0), is_physical_ready=_ready)
    assert run_dec.action == "run" and run_dec.next_state == "in_run" and run_dec.run == runs[0]

    skip_dec = evaluate_next_dispatch(_ctx(next_index=1, confirm_extra=False), is_physical_ready=_ready)
    assert skip_dec.action == "skip" and skip_dec.run == runs[1]
    run_f = evaluate_next_dispatch(_ctx(next_index=1, confirm_extra=True), is_physical_ready=_ready)
    assert run_f.action == "run" and run_f.run == runs[1]

    checked_speeds.clear()
    chk = evaluate_next_dispatch(_ctx(next_index=2, speed_checkpoint_approved=10.0), is_physical_ready=_ready)
    assert chk.action == "checkpoint" and chk.next_state == "checkpoint" and chk.clear_confirm_safe is True
    assert checked_speeds == []

    lost = evaluate_next_dispatch(_ctx(next_index=2, speed_checkpoint_approved=5.0), is_physical_ready=_ready)
    assert lost.action == "finish" and lost.next_state == "failed" and checked_speeds == [5.0]


def test_classify_timing_post_run_transitions_controls_and_ledger() -> None:
    run = build_calibration_matrix()[0]
    assert classify_run_timing(run.run_id, None).outcome == "failed"
    assert classify_run_timing(run.run_id, {"scan_id": "other", "outcome": "success"}).outcome == "failed"
    assert classify_run_timing(run.run_id, {"scan_id": run.run_id, "outcome": "success"}).outcome == "success"
    assert classify_run_timing(run.run_id, {"scan_id": run.run_id, "outcome": "warning"}).outcome == "warning"
    assert classify_run_timing(run.run_id, {"scan_id": run.run_id, "outcome": "cancellation"}).outcome == "cancelled"
    assert classify_run_timing(run.run_id, {"scan_id": run.run_id, "outcome": "error"}).outcome == "failed"
    assert (
        classify_run_timing(run.run_id, {"scan_id": run.run_id, "outcome": "success", "cleanup_failed": True}).outcome
        == "failed"
    )
    assert (
        classify_run_timing(run.run_id, {"scan_id": run.run_id, "outcome": "success", "failed_stages": ["x"]}).outcome
        == "failed"
    )

    assert (
        decide_post_run_transition(
            outcome="success", reason="", stop_requested=True, state="in_run", auto_next=True
        ).next_state
        == "stopped"
    )
    assert (
        decide_post_run_transition(
            outcome="failed", reason="boom", stop_requested=False, state="in_run", auto_next=True
        ).next_state
        == "failed"
    )
    assert (
        decide_post_run_transition(
            outcome="cancelled", reason="cancel", stop_requested=False, state="in_run", auto_next=True
        ).next_state
        == "stopped"
    )
    assert (
        decide_post_run_transition(
            outcome="warning", reason="warn", stop_requested=False, state="in_run", auto_next=True
        ).next_state
        == "paused"
    )
    assert (
        decide_post_run_transition(
            outcome="success", reason="", stop_requested=False, state="pausing", auto_next=True
        ).next_state
        == "paused"
    )
    assert (
        decide_post_run_transition(
            outcome="success", reason="", stop_requested=False, state="in_run", auto_next=False
        ).next_state
        == "paused"
    )
    sched = decide_post_run_transition(
        outcome="success", reason="", stop_requested=False, state="in_run", auto_next=True
    )
    assert sched.action == "schedule_next" and sched.next_state == "running"

    assert pause_transition("running") == ("paused", True)
    assert pause_transition("in_run") == ("pausing", False)
    assert pause_transition("ready") == ("ready", False)
    assert all(is_stop_ignored_state(s) for s in TERMINAL_CAMPAIGN_STATES | {"stopping"})
    assert not is_stop_ignored_state("running")

    for st in (
        "ready",
        "running",
        "in_run",
        "pausing",
        "paused",
        "checkpoint",
        "stopping",
        "completed",
        "failed",
        "stopped",
    ):
        avail = compute_campaign_controls(state=st, closing=False, confirm_safe=True)
        assert avail.start_enabled is (st == "ready")
        assert avail.continue_enabled is (st == "paused")
        assert avail.pause_enabled is (st in ("running", "in_run"))
        assert avail.stop_enabled is (st not in ("ready", "stopping", "completed", "failed", "stopped"))
        assert avail.prepare_initial_speed_enabled is (st == "ready")
        assert avail.prepare_speed_enabled is (st == "checkpoint")
        assert avail.ack_speed_enabled is (st == "checkpoint")
        closing_avail = compute_campaign_controls(state=st, closing=True, confirm_safe=True)
        assert not closing_avail.start_enabled and not closing_avail.auto_next_enabled

    row_empty = build_campaign_record(
        run,
        "skipped",
        None,
        "case F skipped",
        CampaignRecordContext("LI_1", 1.5, 10.0, recorded_at_utc="2026-01-01T00:00:00+00:00"),
    )
    assert row_empty["run_id"] == run.run_id and row_empty["stage_seconds"] == {} and row_empty["failed_stages"] == []

    row_full = build_campaign_record(
        run,
        "success",
        {"stage_seconds": {"sweep": 1.2}, "raw_result_code": 0, "terminal_result_kind": "SUCCESS"},
        "",
        CampaignRecordContext("LI_1", 1.5, 10.0, recorded_at_utc="2026-01-01T00:00:00+00:00"),
    )
    assert row_full["stage_seconds"] == {"sweep": 1.2} and row_full["raw_result_code"] == 0

    summary = format_campaign_finish_summary(
        state="completed", recorded_count=18, total_runs=18, reason="", export_directory="/tmp/cal"
    )
    assert summary == "Campaign completed: 18/18 results recorded.  Files: /tmp/cal"
    assert "5 nm/s" in format_checkpoint_approval_message(5.0)
    assert (
        dict(compute_campaign_controls(state="ready", closing=False, confirm_safe=True).as_widget_flags())[
            "start_button"
        ]
        is True
    )
