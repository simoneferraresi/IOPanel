"""Offline-only lifecycle tests for the Issue #140 calibration simulator."""

import json
from dataclasses import replace

import pytest

from logic.ct400_calibration import (
    CalibrationCampaign,
    CalibrationCase,
    build_calibration_matrix,
    predicted_sample_count,
    restore_campaign_journal,
)
from logic.ct400_calibration_simulation import SimulatedCalibrationCoordinator, SimulationState


def _running(tmp_path):
    coordinator = SimulatedCalibrationCoordinator(tmp_path)
    coordinator.start()
    assert coordinator.state is SimulationState.SPEED_CHECKPOINT
    assert coordinator.pending_speed_nm_s == 10
    coordinator.acknowledge_simulated_speed(10)
    return coordinator


def test_complete_18_run_simulation_observes_speed_boundary_and_durable_records(tmp_path):
    coordinator = _running(tmp_path)
    completed_ids = []
    for index in range(18):
        if index == 15:
            assert coordinator.state is SimulationState.SPEED_CHECKPOINT
            assert coordinator.pending_speed_nm_s == 5
            with pytest.raises(ValueError, match="requires 5"):
                coordinator.acknowledge_simulated_speed(10)
            coordinator.acknowledge_simulated_speed(5)
        assert coordinator.state is SimulationState.RUNNING
        run = coordinator.begin_next_run()
        completed_ids.append(run.run_id)
        coordinator.complete_run(
            run.run_id,
            simulated_gui_duration_seconds=run.nominal_sweep_seconds + 0.5,
            stage_seconds={"scan_wait_end_seconds": run.nominal_sweep_seconds},
        )
    assert (
        coordinator.state is SimulationState.COMPLETED
        and coordinator.completed_count == 18
        and coordinator.next_index == 18
    )
    assert coordinator.active_run is None and len(set(completed_ids)) == 18
    assert coordinator.campaign.analysis_summary["successful_measurements"] == 18
    assert [record["run_id"] for record in coordinator.campaign.records] == completed_ids
    assert all(record["simulation_only"] is True for record in coordinator.campaign.records)
    assert [record["speed_block_nm_s"] for record in coordinator.campaign.records] == [10] * 15 + [5] * 3
    cid = coordinator.campaign.campaign_id
    assert len((tmp_path / f"{cid}.jsonl").read_text(encoding="utf-8").splitlines()) == 18
    assert [
        r["run_id"] for r in json.loads((tmp_path / f"{cid}.json").read_text(encoding="utf-8"))["records"]
    ] == completed_ids
    assert (tmp_path / f"{cid}.csv").read_bytes().startswith(bytes((239, 187, 191)))
    with pytest.raises(RuntimeError, match="completed"):
        coordinator.begin_next_run()


def test_no_run_overlaps_and_stale_or_duplicate_completion_cannot_advance(tmp_path):
    coordinator = _running(tmp_path)
    run = coordinator.begin_next_run()
    assert coordinator.state is SimulationState.IN_RUN
    with pytest.raises(RuntimeError, match="in_run"):
        coordinator.begin_next_run()
    with pytest.raises(ValueError, match="Stale"):
        coordinator.complete_run("different-run")
    assert coordinator.completed_count == 0
    coordinator.complete_run(run.run_id)
    assert coordinator.completed_count == 1
    with pytest.raises(RuntimeError, match="running"):
        coordinator.complete_run(run.run_id)
    assert coordinator.completed_count == 1


def test_pause_during_active_and_between_runs_and_invalid_resume(tmp_path):
    coordinator = _running(tmp_path)
    run = coordinator.begin_next_run()
    coordinator.pause()
    assert coordinator.state is SimulationState.IN_RUN
    coordinator.complete_run(run.run_id)
    assert coordinator.state is SimulationState.PAUSED and coordinator.completed_count == 1
    with pytest.raises(RuntimeError, match="paused"):
        coordinator.begin_next_run()
    coordinator.resume()
    with pytest.raises(RuntimeError, match="running"):
        coordinator.resume()
    assert coordinator.state is SimulationState.RUNNING
    coordinator.pause()
    assert coordinator.state is SimulationState.PAUSED
    with pytest.raises(RuntimeError, match="paused"):
        coordinator.begin_next_run()
    coordinator.resume()
    run2 = coordinator.begin_next_run()
    assert run2.case_id == "A"
    coordinator.complete_run(run2.run_id)
    assert coordinator.state is SimulationState.RUNNING


def test_stop_while_fake_run_in_flight_prevents_subsequent_scheduling(tmp_path):
    coordinator = _running(tmp_path)
    run = coordinator.begin_next_run()
    coordinator.stop()
    coordinator.stop()
    assert coordinator.state is SimulationState.STOPPING
    with pytest.raises(RuntimeError, match="stopping"):
        coordinator.begin_next_run()
    coordinator.complete_run(run.run_id, outcome="cancelled", reason="simulated user stop")
    assert coordinator.state is SimulationState.STOPPED
    assert coordinator.campaign.records[-1]["outcome"] == "cancelled"
    assert coordinator.completed_count == 1
    with pytest.raises(RuntimeError, match="stopped"):
        coordinator.resume()


@pytest.mark.parametrize("stop_state", ["running", "paused", "checkpoint"])
def test_stop_between_runs_never_creates_a_record(tmp_path, stop_state):
    coordinator = _running(tmp_path)
    if stop_state == "paused":
        coordinator.pause()
    elif stop_state == "checkpoint":
        coordinator = SimulatedCalibrationCoordinator(tmp_path)
        coordinator.start()
    coordinator.stop()
    assert coordinator.state is SimulationState.STOPPED
    assert coordinator.completed_count == 0


def test_abort_failure_and_warning_transitions(tmp_path):
    coord = _running(tmp_path)
    run = coord.begin_next_run()
    coord.abort("fake CT400 disconnect")
    assert coord.state is SimulationState.ABORTING
    coord.complete_run(run.run_id, outcome="failed")
    assert coord.state is SimulationState.ABORTED and coord.campaign.records[0]["reason"] == "fake CT400 disconnect"
    assert coord.campaign.records[0]["simulation_only"] is True
    with pytest.raises(RuntimeError, match="aborted"):
        coord.begin_next_run()

    idle = _running(tmp_path / "idle")
    with pytest.raises(ValueError, match="requires a reason"):
        idle.abort(" ")
    idle.abort("simulated preflight rejection")
    assert idle.state is SimulationState.ABORTED and idle.completed_count == 0

    failed = _running(tmp_path / "fail")
    f_run = failed.begin_next_run()
    failed.complete_run(f_run.run_id, outcome="failed", reason="synthetic timeout")
    assert (
        failed.state is SimulationState.FAILED
        and failed.failure_reason == "synthetic timeout"
        and failed.completed_count == 1
    )
    with pytest.raises(RuntimeError, match="failed"):
        failed.resume()

    warned = _running(tmp_path / "warn")
    w_run = warned.begin_next_run()
    warned.complete_run(w_run.run_id, outcome="warning")
    assert warned.state is SimulationState.PAUSED and warned.campaign.records[0]["outcome"] == "warning"
    warned.resume()
    assert warned.state is SimulationState.RUNNING


def test_skip_records_reason_without_fake_hardware_execution(tmp_path):
    coordinator = _running(tmp_path)
    coordinator.skip_next_run("detector not connected in simulated plan")
    record = coordinator.campaign.records[0]
    assert coordinator.next_index == 1 and coordinator.active_run is None
    assert (
        record["outcome"],
        record["gui_start_to_completion_seconds"],
        record["stage_seconds"],
        record["simulation_only"],
    ) == ("skipped", None, {}, True)
    with pytest.raises(ValueError, match="requires a reason"):
        coordinator.skip_next_run(" ")


def test_invalid_fake_timings_do_not_persist_or_release_active_run(tmp_path):
    coordinator = _running(tmp_path)
    run = coordinator.begin_next_run()
    for kwargs, match in (
        ({"simulated_gui_duration_seconds": float("nan")}, "finite and nonnegative"),
        ({"stage_seconds": {"bad": -1}}, "stage timings"),
    ):
        with pytest.raises(ValueError, match=match):
            coordinator.complete_run(run.run_id, **kwargs)
    assert coordinator.state is SimulationState.IN_RUN and coordinator.completed_count == 0
    coordinator.complete_run(run.run_id)
    assert coordinator.completed_count == 1


def test_simulated_checkpoint_cannot_be_skipped_by_pause_resume_or_start(tmp_path):
    coordinator = SimulatedCalibrationCoordinator(tmp_path)
    coordinator.start()
    for method in (coordinator.begin_next_run, coordinator.pause, coordinator.resume, coordinator.start):
        with pytest.raises(RuntimeError, match="speed_checkpoint"):
            method()
    assert coordinator.completed_count == 0


def test_duplicate_plan_or_existing_campaign_files_rejected(tmp_path):
    coordinator = SimulatedCalibrationCoordinator(tmp_path)
    plan = coordinator.runs
    with pytest.raises(ValueError, match="unique"):
        SimulatedCalibrationCoordinator(tmp_path, (plan[0], plan[0]))
    coordinator.start()
    coordinator.acknowledge_simulated_speed(10)
    run = coordinator.begin_next_run()
    coordinator.complete_run(run.run_id)
    conflicting = SimulatedCalibrationCoordinator(tmp_path, plan)
    with pytest.raises(FileExistsError, match="already exists"):
        conflicting.start()
    assert conflicting.state is SimulationState.READY


def test_persistence_failure_halts_and_preserves_prior_record(tmp_path, monkeypatch):
    coordinator = _running(tmp_path)
    run = coordinator.begin_next_run()
    monkeypatch.setattr(
        "logic.ct400_calibration_simulation.append_calibration_record",
        lambda *_a, **_k: (_ for _ in ()).throw(OSError("fake disk full")),
    )
    coordinator.complete_run(run.run_id)
    assert coordinator.state is SimulationState.FAILED
    assert (
        "fake disk full" in coordinator.failure_reason
        and coordinator.next_index == 0
        and coordinator.active_run is None
    )
    with pytest.raises(RuntimeError, match="failed"):
        coordinator.begin_next_run()


def test_interrupted_simulation_journal_restores_without_automatic_resume(tmp_path):
    coordinator = _running(tmp_path)
    first = coordinator.begin_next_run()
    coordinator.complete_run(first.run_id)
    second = coordinator.begin_next_run()
    assert second.run_id != first.run_id
    restored = CalibrationCampaign(
        coordinator.campaign.campaign_id, coordinator.campaign.created_at_utc, {"simulation_only": True}
    )
    assert restore_campaign_journal(tmp_path, restored) == 1
    assert restored.records[0]["run_id"] == first.run_id and restored.records[0]["simulation_only"] is True
    assert second.run_id not in {record["run_id"] for record in restored.records} and not hasattr(restored, "resume")


def test_simulation_records_and_checks_returned_sample_count(tmp_path):
    case = CalibrationCase("X_decimal", 1550.1, 1550.7, 10.0, 1, ("DE_1",), 2)
    runs = build_calibration_matrix((case,))
    coordinator = SimulatedCalibrationCoordinator(tmp_path, runs)
    coordinator.start()
    coordinator.acknowledge_simulated_speed(10.0)

    first = coordinator.begin_next_run()
    with pytest.raises(ValueError, match="returned sample count"):
        coordinator.complete_run(first.run_id, returned_sample_count=-1)
    with pytest.raises(ValueError, match="returned sample count"):
        coordinator.complete_run(first.run_id, returned_sample_count=True)  # type: ignore[arg-type]

    coordinator.complete_run(first.run_id)
    assert coordinator.campaign.records[0]["returned_sample_count"] == predicted_sample_count(1550.1, 1550.7, 1) == 601
    assert coordinator.campaign.analysis_summary["timing_valid_measurements"] == 1
    assert coordinator.campaign.analysis_summary["sample_count_mismatch_count"] == 0

    second = coordinator.begin_next_run()
    coordinator.complete_run(second.run_id, returned_sample_count=600)
    assert coordinator.campaign.records[1]["returned_sample_count"] == 600
    assert coordinator.campaign.analysis_summary["timing_valid_measurements"] == 1
    assert coordinator.campaign.analysis_summary["sample_count_mismatch_count"] == 1
    assert coordinator.campaign.analysis_summary["sample_count_mismatches"][0]["run_id"] == second.run_id


def test_simulation_catches_stale_predicted_sample_count_on_run_plan(tmp_path):
    case = CalibrationCase("X_decimal", 1550.1, 1550.7, 10.0, 1, ("DE_1",), 1)
    mispredicted_run = replace(build_calibration_matrix((case,))[0], predicted_sample_count=602)
    coordinator = SimulatedCalibrationCoordinator(tmp_path, (mispredicted_run,))
    coordinator.start()
    coordinator.acknowledge_simulated_speed(10.0)
    run = coordinator.begin_next_run()
    coordinator.complete_run(run.run_id)

    assert coordinator.campaign.records[0]["predicted_sample_count"] == 602
    assert coordinator.campaign.records[0]["returned_sample_count"] == 601
    assert coordinator.campaign.analysis_summary["timing_valid_measurements"] == 0
    assert coordinator.campaign.analysis_summary["sample_count_mismatch_count"] == 1
