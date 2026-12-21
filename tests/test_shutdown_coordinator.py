"""Exhaustive zero-Qt state-machine unit tests for ShutdownCoordinator and UI facade boundaries.

Intentionally imports ZERO Qt/OpenGL/UI modules so it executes in the ``pure``
pytest partition (``-p no:pytest-qt``).
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from logic.shutdown_coordinator import (
    CLEAR_ON_RESUME_FLAGS,
    STICKY_UNTIL_COMPLETE_FLAGS,
    ActiveWorkReason,
    ActiveWorkSnapshot,
    PendingCloseFlag,
    ShutdownCoordinator,
    ShutdownPhase,
    ShutdownStageAction,
    ShutdownStageSnapshot,
)

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]


def test_initial_state_and_reset_invariants() -> None:
    coord = ShutdownCoordinator()
    assert coord.phase is ShutdownPhase.OPEN
    assert not coord.is_shutting_down
    assert not coord.is_shutdown_in_progress
    assert coord.can_admit_operation
    assert coord.can_admit_init
    assert coord.can_admit_piezo_operation
    assert coord.can_admit_piezo_init
    assert coord.can_admit_camera_recovery
    assert coord.can_admit_scan_import
    assert not coord.should_suppress_modals
    assert coord.can_run_emergency_safe_state
    assert coord.pending_flags == frozenset()
    assert CLEAR_ON_RESUME_FLAGS | STICKY_UNTIL_COMPLETE_FLAGS == set(PendingCloseFlag)
    assert CLEAR_ON_RESUME_FLAGS.isdisjoint(STICKY_UNTIL_COMPLETE_FLAGS)

    # Mutate every category of state, then verify reset() restores a clean OPEN state.
    coord.request_shutdown()
    for flag in PendingCloseFlag:
        coord.set_pending(flag, True)
    coord.enter_close_event()
    coord.request_deferred_close()
    coord.mark_panel_retirement_requested()
    coord.mark_camera_cleanup_requested()
    coord.mark_camera_cleanup_complete()
    coord.mark_hardware_cleanup_complete()
    coord.record_deferral_timeout(ActiveWorkReason.PM5020, "pm timeout")
    coord.record_matlab_shutdown_failure("matlab native quit failed")
    coord.record_hardware_cleanup_error("piezo-left", "disconnect failed")
    coord.mark_shutdown_complete()
    assert coord.phase is ShutdownPhase.COMPLETE

    coord.reset()
    assert coord.phase is ShutdownPhase.OPEN
    assert not coord.is_shutdown_in_progress
    assert coord.pending_flags == frozenset()
    assert coord.deferral_timeouts == {}
    assert not coord.matlab_shutdown_failed
    assert coord.matlab_shutdown_error == ""
    assert coord.hardware_cleanup_errors == ()
    assert coord.can_run_emergency_safe_state


def test_unsaved_prompt_gating_reentrancy_and_confirmation() -> None:
    coord = ShutdownCoordinator()
    assert not coord.should_prompt_unsaved(has_unsaved=False)
    assert coord.should_prompt_unsaved(has_unsaved=True)

    assert coord.begin_unsaved_prompt() is True
    assert coord.phase is ShutdownPhase.PROMPTING_UNSAVED
    assert coord.begin_unsaved_prompt() is False  # blocks re-entrant close while modal open
    assert not coord.should_prompt_unsaved(has_unsaved=True)

    # Operator cancels close -> stays OPEN, can prompt again on next close attempt.
    assert coord.finish_unsaved_prompt(confirmed=False) is False
    assert coord.phase is ShutdownPhase.OPEN
    assert not coord.unsaved_close_confirmed
    assert coord.should_prompt_unsaved(has_unsaved=True)

    # Operator confirms discard -> unsaved_close_confirmed prevents re-prompting.
    assert coord.begin_unsaved_prompt() is True
    assert coord.finish_unsaved_prompt(confirmed=True) is True
    assert coord.unsaved_close_confirmed is True
    assert not coord.should_prompt_unsaved(has_unsaved=True)

    # If shutdown completed while prompt was open, finish_unsaved_prompt returns True even if cancelled.
    coord.reset()
    assert coord.begin_unsaved_prompt() is True
    coord.mark_shutdown_complete()
    assert coord.finish_unsaved_prompt(confirmed=False) is True
    assert not coord.prompting_unsaved_on_close


def test_every_active_work_reason_priority_order_and_flag_latching() -> None:
    """When all 15 work sources are simultaneously active, clearing each in order drains deterministically."""
    coord = ShutdownCoordinator()
    coord.request_shutdown()
    assert coord.phase is ShutdownPhase.DEFERRING_ACTIVE_WORK

    state: dict[str, object] = {
        "campaign_active": True,
        "shg_active": True,
        "edfa_present": True,
        "edfa_shutdown_finished": False,
        "pm5020_present": True,
        "pm5020_shutdown_finished": False,
        "camera_discovery_running": True,
        "scan_in_progress": True,
        "scan_thread_running": True,
        "scan_import_active": True,
        "scan_export_busy": True,
        "power_monitor_export_busy": True,
        "camera_lifecycle_busy": True,
        "ct400_operation_state_name": "CONNECTING",
        "init_tasks_active": True,
        "piezo_operations_active": True,
    }

    expected_sequence: list[tuple[ActiveWorkReason, frozenset[PendingCloseFlag], dict[str, object]]] = [
        (ActiveWorkReason.CAMPAIGN, frozenset(), {"campaign_active": False}),
        (ActiveWorkReason.SHG, frozenset(), {"shg_active": False}),
        (ActiveWorkReason.EDFA, frozenset({PendingCloseFlag.EDFA}), {"edfa_shutdown_finished": True}),
        (ActiveWorkReason.PM5020, frozenset({PendingCloseFlag.PM5020}), {"pm5020_shutdown_finished": True}),
        (
            ActiveWorkReason.CAMERA_DISCOVERY,
            frozenset({PendingCloseFlag.CAMERA_DISCOVERY}),
            {"camera_discovery_running": False},
        ),
        (
            ActiveWorkReason.SCAN,
            frozenset({PendingCloseFlag.CT400_OPERATION, PendingCloseFlag.SCAN}),
            {"scan_in_progress": False, "scan_thread_running": False},
        ),
        (
            ActiveWorkReason.SCAN_IMPORT,
            frozenset({PendingCloseFlag.SCAN_IMPORT}),
            {"scan_import_active": False},
        ),
        (
            ActiveWorkReason.SCAN_EXPORT,
            frozenset({PendingCloseFlag.SCAN_EXPORT}),
            {"scan_export_busy": False},
        ),
        (
            ActiveWorkReason.POWER_MONITOR_EXPORT,
            frozenset({PendingCloseFlag.POWER_MONITOR_EXPORT}),
            {"power_monitor_export_busy": False},
        ),
        (
            ActiveWorkReason.CAMERA_LIFECYCLE,
            frozenset({PendingCloseFlag.CAMERA_LIFECYCLE}),
            {"camera_lifecycle_busy": False},
        ),
        (
            ActiveWorkReason.CT400_CONNECTION,
            frozenset({PendingCloseFlag.CT400_OPERATION}),
            {"ct400_operation_state_name": "DISCONNECTING"},
        ),
        (
            ActiveWorkReason.CT400_CONNECTION,
            frozenset({PendingCloseFlag.CT400_OPERATION}),
            {"ct400_operation_state_name": "MONITORING"},
        ),
        (
            ActiveWorkReason.CT400_MONITORING,
            frozenset({PendingCloseFlag.CT400_OPERATION}),
            {"ct400_operation_state_name": "ALIGNMENT"},
        ),
        (
            ActiveWorkReason.CT400_ALIGNMENT,
            frozenset({PendingCloseFlag.CT400_OPERATION}),
            {"ct400_operation_state_name": "IDLE"},
        ),
        (ActiveWorkReason.INIT_TASKS, frozenset({PendingCloseFlag.INIT}), {"init_tasks_active": False}),
        (
            ActiveWorkReason.PIEZO_OPERATIONS,
            frozenset({PendingCloseFlag.PIEZO_OPERATION}),
            {"piezo_operations_active": False},
        ),
    ]

    for expected_reason, expected_flags, updates in expected_sequence:
        decision = coord.evaluate_active_work(ActiveWorkSnapshot(**state))  # type: ignore[arg-type]
        assert decision.should_defer is True
        assert decision.reason is expected_reason
        assert decision.latched_flags == expected_flags
        assert decision.status_message
        assert expected_flags <= coord.pending_flags
        state.update(updates)

    final_decision = coord.evaluate_active_work(ActiveWorkSnapshot(**state))  # type: ignore[arg-type]
    assert final_decision.should_defer is False
    assert final_decision.reason is None


def test_scan_deferral_distinguishes_running_thread_vs_queued_scanning_state() -> None:
    """IOP-035/BLIND-016: SCANNING with stopped scan_thread defers on CT400_OPERATION without SCAN flag."""
    coord = ShutdownCoordinator()
    d_queued = coord.evaluate_active_work(
        ActiveWorkSnapshot(scan_in_progress=False, scan_thread_running=False, ct400_operation_state_name="SCANNING")
    )
    assert d_queued.should_defer is True
    assert d_queued.reason is ActiveWorkReason.SCAN
    assert d_queued.latched_flags == frozenset({PendingCloseFlag.CT400_OPERATION})
    assert coord.is_pending(PendingCloseFlag.CT400_OPERATION)
    assert not coord.is_pending(PendingCloseFlag.SCAN)

    coord.reset()
    d_running = coord.evaluate_active_work(
        ActiveWorkSnapshot(scan_in_progress=True, scan_thread_running=True, ct400_operation_state_name="SCANNING")
    )
    assert d_running.latched_flags == frozenset({PendingCloseFlag.CT400_OPERATION, PendingCloseFlag.SCAN})


@pytest.mark.parametrize("flag", list(PendingCloseFlag))
def test_every_pending_flag_blocks_scan_imports_and_respects_resume_semantics(flag: PendingCloseFlag) -> None:
    coord = ShutdownCoordinator()
    assert not coord.is_shutdown_in_progress
    assert coord.notify_work_finished(flag) is False  # no-op when not pending

    coord.set_pending(flag, True)
    assert coord.is_shutdown_in_progress is True
    assert coord.can_admit_scan_import is False
    assert coord.should_suppress_modals is True

    # While still_busy=True, completion does not resume or clear the flag.
    assert coord.notify_work_finished(flag, still_busy=True) is False
    assert coord.is_pending(flag) is True

    # When still_busy=False outside closeEvent, caller must schedule deferred close.
    assert coord.notify_work_finished(flag, still_busy=False) is True
    if flag in CLEAR_ON_RESUME_FLAGS:
        assert coord.is_pending(flag) is False
        # Repeat notification is strictly idempotent.
        assert coord.notify_work_finished(flag, still_busy=False) is False
    else:
        # Sticky flags remain latched to block new admissions until final shutdown completion.
        assert coord.is_pending(flag) is True
        coord.mark_shutdown_complete()
        assert coord.is_pending(flag) is False


def test_specific_admission_gates_per_pending_flag() -> None:
    coord = ShutdownCoordinator()

    coord.set_pending(PendingCloseFlag.INIT, True)
    assert not coord.can_admit_init
    assert not coord.can_admit_piezo_init
    assert coord.can_admit_piezo_operation
    coord.reset()

    coord.set_pending(PendingCloseFlag.PIEZO_OPERATION, True)
    assert coord.can_admit_init
    assert not coord.can_admit_piezo_operation
    assert not coord.can_admit_piezo_init
    coord.reset()

    coord.set_pending(PendingCloseFlag.CAMERA_LIFECYCLE, True)
    assert not coord.can_admit_camera_recovery
    assert coord.can_admit_init
    coord.reset()

    coord.request_shutdown()
    assert not coord.can_admit_operation
    assert not coord.can_admit_init
    assert not coord.can_admit_piezo_operation
    assert not coord.can_admit_piezo_init
    assert not coord.can_admit_camera_recovery
    assert not coord.can_admit_scan_import


def test_nested_close_event_reentry_coalesces_synchronous_deferred_close() -> None:
    """BLIND-018 Mode B: synchronous resume during closeEvent must defer until exit_close_event."""
    coord = ShutdownCoordinator()
    coord.request_shutdown()
    coord.set_pending(PendingCloseFlag.PIEZO_OPERATION, True)

    coord.enter_close_event()
    assert coord.in_close_event is True
    # Synchronous worker completion while closeEvent is on the C++ stack returns False and latches deferred_close_needed.
    assert coord.notify_work_finished(PendingCloseFlag.PIEZO_OPERATION, still_busy=False) is False
    assert coord.deferred_close_needed is True
    # Multiple synchronous notifications coalesce cleanly.
    assert coord.request_deferred_close() is False
    assert coord.exit_close_event(event_accepted=False) is True
    assert not coord.in_close_event
    assert not coord.deferred_close_needed

    # When closeEvent was accepted, exit_close_event must NOT schedule another close.
    coord.enter_close_event()
    coord.request_deferred_close()
    assert coord.exit_close_event(event_accepted=True) is False

    # Once shutdown completes, request_deferred_close and notify_retirement_progress are strict no-ops.
    coord.mark_shutdown_complete()
    assert coord.request_deferred_close() is False
    assert coord.notify_retirement_progress() is False


def test_hardware_first_ordering_before_matlab_shutdown_failed_and_idempotency() -> None:
    """PR-05 / IOP-010: Cameras, piezos, CT400, and Vimba MUST clean up before MATLAB SHUTDOWN_FAILED gates close."""
    coord = ShutdownCoordinator()
    assert coord.request_shutdown() is True

    # MATLAB is already SHUTDOWN_FAILED and power monitor / alignment / cameras are still running.
    s1 = ShutdownStageSnapshot(
        power_monitor_shutdown_finished=False,
        alignment_shutdown_finished=False,
        camera_cleanup_complete=False,
        matlab_shutdown_finished=False,
        matlab_shutdown_failed=True,
    )
    assert coord.evaluate_post_active_work(s1).action is ShutdownStageAction.INITIATE_PANEL_RETIREMENT
    assert coord.mark_panel_retirement_requested() is True
    assert coord.mark_panel_retirement_requested() is False  # idempotent
    assert coord.phase is ShutdownPhase.RETIRING_PANELS

    # Wait on power monitor first, then alignment.
    assert coord.evaluate_post_active_work(s1).action is ShutdownStageAction.WAIT_POWER_MONITOR
    s2 = ShutdownStageSnapshot(
        power_monitor_shutdown_finished=True,
        alignment_shutdown_finished=False,
        camera_cleanup_complete=False,
        matlab_shutdown_finished=False,
        matlab_shutdown_failed=True,
    )
    assert coord.evaluate_post_active_work(s2).action is ShutdownStageAction.WAIT_ALIGNMENT

    # Cameras clean up asynchronously BEFORE MATLAB check.
    s3 = ShutdownStageSnapshot(
        power_monitor_shutdown_finished=True,
        alignment_shutdown_finished=True,
        camera_cleanup_complete=False,
        matlab_shutdown_finished=False,
        matlab_shutdown_failed=True,
    )
    assert coord.evaluate_post_active_work(s3).action is ShutdownStageAction.RUN_CAMERA_CLEANUP
    assert coord.mark_camera_cleanup_requested() is True
    assert coord.mark_camera_cleanup_requested() is False
    assert coord.phase is ShutdownPhase.CLEANING_HARDWARE
    assert coord.evaluate_post_active_work(s3).action is ShutdownStageAction.WAIT_CAMERA_CLEANUP

    # Once cameras finish, hardware cleanup MUST run even though MATLAB is SHUTDOWN_FAILED.
    coord.mark_camera_cleanup_complete()
    s4 = ShutdownStageSnapshot(
        power_monitor_shutdown_finished=True,
        alignment_shutdown_finished=True,
        camera_cleanup_complete=True,
        matlab_shutdown_finished=False,
        matlab_shutdown_failed=True,
    )
    assert coord.evaluate_post_active_work(s4).action is ShutdownStageAction.RUN_HARDWARE_CLEANUP
    assert coord.can_run_emergency_safe_state is True
    coord.mark_hardware_cleanup_complete()
    assert coord.can_run_emergency_safe_state is False
    assert coord.phase is ShutdownPhase.WAITING_MATLAB

    # ONLY AFTER hardware cleanup completes does MATLAB SHUTDOWN_FAILED defer close.
    d_matlab = coord.evaluate_post_active_work(s4)
    assert d_matlab.action is ShutdownStageAction.WAIT_MATLAB
    assert d_matlab.matlab_shutdown_failed is True
    assert "MATLAB shutdown failed" in d_matlab.status_message
    assert coord.matlab_shutdown_failed is True

    # Repeated close re-entry stays on WAIT_MATLAB and never re-runs hardware cleanup.
    assert coord.evaluate_post_active_work(s4).action is ShutdownStageAction.WAIT_MATLAB

    # Once MATLAB retires, shutdown completes idempotently.
    s5 = ShutdownStageSnapshot(
        power_monitor_shutdown_finished=True,
        alignment_shutdown_finished=True,
        camera_cleanup_complete=True,
        matlab_shutdown_finished=True,
        matlab_shutdown_failed=False,
    )
    assert coord.evaluate_post_active_work(s5).action is ShutdownStageAction.COMPLETE_SHUTDOWN
    coord.mark_shutdown_complete()
    assert coord.phase is ShutdownPhase.COMPLETE
    assert coord.request_shutdown() is False
    assert coord.evaluate_post_active_work(s5).action is ShutdownStageAction.ACCEPT_ALREADY_COMPLETE


def test_timeout_and_failure_diagnostics_preserve_safety_gates() -> None:
    coord = ShutdownCoordinator()
    coord.request_shutdown()
    coord.evaluate_active_work(ActiveWorkSnapshot(pm5020_present=True, pm5020_shutdown_finished=False))
    coord.record_deferral_timeout(ActiveWorkReason.PM5020, "PM5020 worker did not exit within 5s")
    coord.record_deferral_timeout(ActiveWorkReason.EDFA, "EDFA worker did not exit within 5s")
    coord.record_matlab_shutdown_failure("native engine quit failed")
    coord.record_hardware_cleanup_error("piezo_left", "Close rc=-1")

    assert coord.deferral_timeouts == {
        ActiveWorkReason.PM5020: "PM5020 worker did not exit within 5s",
        ActiveWorkReason.EDFA: "EDFA worker did not exit within 5s",
    }
    # Timeout diagnostic must not silently clear pending deferral gate or accept close.
    assert coord.is_pending(PendingCloseFlag.PM5020)
    assert not coord.shutdown_complete
    assert coord.matlab_shutdown_failed is True
    assert coord.matlab_shutdown_error == "native engine quit failed"
    assert coord.hardware_cleanup_errors == (("piezo_left", "Close rc=-1"),)


def test_campaign_and_shg_panels_have_zero_cross_object_private_accesses() -> None:
    """IOP-056 / ARCH-009: campaign and SHG UI modules must use public host/panel facades only."""
    targets = (
        REPOSITORY_ROOT / "ui" / "ct400_calibration_campaign.py",
        REPOSITORY_ROOT / "ui" / "shg_synchronized_panel.py",
        REPOSITORY_ROOT / "ui" / "ct400_calibration_dialog.py",
    )
    violations: list[str] = []
    for path in targets:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Attribute):
                continue
            attr = node.attr
            if not attr.startswith("_") or (attr.startswith("__") and attr.endswith("__")):
                continue
            if isinstance(node.value, ast.Name) and node.value.id in {"self", "cls"}:
                continue
            violations.append(f"{path.name}:{node.lineno}: {ast.unparse(node)}")
    assert violations == [], f"Unexpected cross-object private accesses: {violations}"


def test_every_active_work_rule_exact_status_messages_and_dynamic_toggles() -> None:
    """Verify exact Unicode-ellipsis messages across all 15 rules plus SHG archiving and SCAN toggles."""
    cases: tuple[tuple[ActiveWorkSnapshot, ActiveWorkReason, frozenset[PendingCloseFlag], str], ...] = (
        (
            ActiveWorkSnapshot(campaign_active=True),
            ActiveWorkReason.CAMPAIGN,
            frozenset(),
            "Stopping CT400 ETA campaign and saving its final record\u2026",
        ),
        (
            ActiveWorkSnapshot(shg_active=True, shg_archiving=False),
            ActiveWorkReason.SHG,
            frozenset(),
            "Cancelling synchronized simulation; waiting for both owner cleanups\u2026",
        ),
        (
            ActiveWorkSnapshot(shg_active=True, shg_archiving=True),
            ActiveWorkReason.SHG,
            frozenset(),
            "Waiting for synchronized SHG background archive to finish\u2026",
        ),
        (
            ActiveWorkSnapshot(edfa_present=True, edfa_shutdown_finished=False),
            ActiveWorkReason.EDFA,
            frozenset({PendingCloseFlag.EDFA}),
            "Releasing EDFA session before application shutdown\u2026",
        ),
        (
            ActiveWorkSnapshot(pm5020_present=True, pm5020_shutdown_finished=False),
            ActiveWorkReason.PM5020,
            frozenset({PendingCloseFlag.PM5020}),
            "Closing PM5020 safely before application shutdown\u2026",
        ),
        (
            ActiveWorkSnapshot(camera_discovery_running=True),
            ActiveWorkReason.CAMERA_DISCOVERY,
            frozenset({PendingCloseFlag.CAMERA_DISCOVERY}),
            "Cancelling camera discovery before Vimba shutdown\u2026",
        ),
        (
            ActiveWorkSnapshot(scan_in_progress=True, scan_thread_running=False),
            ActiveWorkReason.SCAN,
            frozenset({PendingCloseFlag.CT400_OPERATION}),
            "Stopping/waiting for CT400 scan to finish\u2026",
        ),
        (
            ActiveWorkSnapshot(scan_in_progress=True, scan_thread_running=True),
            ActiveWorkReason.SCAN,
            frozenset({PendingCloseFlag.CT400_OPERATION, PendingCloseFlag.SCAN}),
            "Stopping/waiting for CT400 scan to finish\u2026",
        ),
        (
            ActiveWorkSnapshot(scan_import_active=True),
            ActiveWorkReason.SCAN_IMPORT,
            frozenset({PendingCloseFlag.SCAN_IMPORT}),
            "Waiting for the scan file reader to finish before closing\u2026",
        ),
        (
            ActiveWorkSnapshot(scan_export_busy=True),
            ActiveWorkReason.SCAN_EXPORT,
            frozenset({PendingCloseFlag.SCAN_EXPORT}),
            "Waiting for scan data file writing to complete before closing\u2026",
        ),
        (
            ActiveWorkSnapshot(power_monitor_export_busy=True),
            ActiveWorkReason.POWER_MONITOR_EXPORT,
            frozenset({PendingCloseFlag.POWER_MONITOR_EXPORT}),
            "Waiting for Power Monitor file writing to finish\u2026",
        ),
        (
            ActiveWorkSnapshot(camera_lifecycle_busy=True),
            ActiveWorkReason.CAMERA_LIFECYCLE,
            frozenset({PendingCloseFlag.CAMERA_LIFECYCLE}),
            "Waiting for camera operation to finish\u2026",
        ),
        (
            ActiveWorkSnapshot(ct400_operation_state_name="CONNECTING"),
            ActiveWorkReason.CT400_CONNECTION,
            frozenset({PendingCloseFlag.CT400_OPERATION}),
            "Waiting for CT400 connection operation to finish\u2026",
        ),
        (
            ActiveWorkSnapshot(ct400_operation_state_name="DISCONNECTING"),
            ActiveWorkReason.CT400_CONNECTION,
            frozenset({PendingCloseFlag.CT400_OPERATION}),
            "Waiting for CT400 connection operation to finish\u2026",
        ),
        (
            ActiveWorkSnapshot(ct400_operation_state_name="MONITORING"),
            ActiveWorkReason.CT400_MONITORING,
            frozenset({PendingCloseFlag.CT400_OPERATION}),
            "Stopping power monitoring before CT400 shutdown\u2026",
        ),
        (
            ActiveWorkSnapshot(ct400_operation_state_name="ALIGNMENT"),
            ActiveWorkReason.CT400_ALIGNMENT,
            frozenset({PendingCloseFlag.CT400_OPERATION}),
            "Stopping/waiting for alignment CT400 cleanup\u2026",
        ),
        (
            ActiveWorkSnapshot(init_tasks_active=True),
            ActiveWorkReason.INIT_TASKS,
            frozenset({PendingCloseFlag.INIT}),
            "Waiting for hardware initialization to finish\u2026",
        ),
        (
            ActiveWorkSnapshot(piezo_operations_active=True),
            ActiveWorkReason.PIEZO_OPERATIONS,
            frozenset({PendingCloseFlag.PIEZO_OPERATION}),
            "Waiting for piezo operation to finish\u2026",
        ),
    )
    for snapshot, expected_reason, expected_flags, expected_message in cases:
        coord = ShutdownCoordinator()
        decision = coord.evaluate_active_work(snapshot)
        assert decision.should_defer is True
        assert decision.reason is expected_reason
        assert decision.latched_flags == expected_flags
        assert decision.status_message == expected_message
        assert coord.pending_flags == expected_flags
