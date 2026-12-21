"""Zero-Qt CT400 calibration matrix, journal persistence, summary, and offline simulation tests."""

from __future__ import annotations

import csv
import decimal
import json
import logging
import math
import shutil
from dataclasses import replace
from pathlib import Path

import pytest

from hardware.ct400_types import Detector
from hardware.dummy_ct400 import DummyCT400
from logic import ct400_calibration as calibration_module
from logic.ct400_calibration import (
    ISSUE_140_CASES,
    CalibrationCampaign,
    CalibrationCase,
    append_calibration_record,
    build_calibration_matrix,
    load_calibration_campaign,
    predicted_sample_count,
    restore_campaign_journal,
    summarize_calibration,
)
from logic.ct400_calibration_simulation import SimulatedCalibrationCoordinator, SimulationState


def _rec(run_id: str, **overrides) -> dict:
    return {
        "run_id": run_id,
        "case_id": "A",
        "outcome": "success",
        "speed_block_nm_s": 10,
        "nominal_sweep_seconds": 2,
        "gui_start_to_completion_seconds": 4,
        **overrides,
    }


# =============================================================================
# 1. Issue #140 Matrix, Exact Decimal Sample Counts & Summary Math
# =============================================================================


def test_issue_140_matrix_is_exactly_18_runs_and_grouped_by_connect_speed():
    runs = build_calibration_matrix()
    assert len(runs) == 18
    assert [run.case_id for run in runs] == [c for c in ("A", "B", "C", "E", "F") for _ in range(3)] + ["D"] * 3
    assert [run.speed_block_nm_s for run in runs] == [10] * 15 + [5] * 3
    assert [run.repetition for run in runs] == [1, 2, 3] * 6
    assert len({run.run_id for run in runs}) == 18
    by_case = {case.case_id: case for case in ISSUE_140_CASES}
    for run in runs:
        case = by_case[run.case_id]
        assert (run.start_wavelength_nm, run.end_wavelength_nm, run.resolution_pm, run.detectors) == (
            case.start_wavelength_nm,
            case.end_wavelength_nm,
            case.resolution_pm,
            case.detectors,
        )
        assert run.nominal_sweep_seconds == (case.end_wavelength_nm - case.start_wavelength_nm) / case.speed_nm_s
    assert (runs[0].predicted_sample_count, runs[-1].predicted_sample_count) == (5001, 35001)

    with pytest.raises(ValueError):
        CalibrationCase("bad", 1502, 1500, 10, 1)
    with pytest.raises(ValueError):
        build_calibration_matrix((CalibrationCase("a", 1500, 1501, 10, 1),) * 2)
    with pytest.raises(ValueError, match="contiguous"):
        build_calibration_matrix(
            (
                CalibrationCase("a", 1500, 1501, 10, 1),
                CalibrationCase("b", 1500, 1501, 5, 1),
                CalibrationCase("c", 1500, 1501, 10, 1),
            )
        )


@pytest.mark.parametrize(
    ("start_nm", "end_nm", "resolution_pm", "expected"),
    [
        (1530.0, 1535.0, 1, 5001),
        (1550.0, 1550.3, 1, 301),
        (1550.1, 1550.7, 1, 601),
        (1530.0, 1530.2, 1, 201),
        (1530.0, 1535.0, 3, 1667),
        (1530.0, 1565.0, 7, 5001),
        (1549.9, 1550.2, 10, 31),
        (1550.0, 1550.004, 1, 5),
    ],
)
def test_predicted_sample_count_matches_exact_decimal_and_dummy_ct400(start_nm, end_nm, resolution_pm, expected):
    assert predicted_sample_count(start_nm, end_nm, resolution_pm) == expected
    run = build_calibration_matrix((CalibrationCase("X", start_nm, end_nm, 10.0, resolution_pm),))[0]
    assert run.predicted_sample_count == expected
    device = DummyCT400(scan_duration=0)
    device.set_scan(1.0, start_nm, end_nm)
    device.set_sampling_res(resolution_pm)
    wavelengths, _ = device.get_data_points([Detector.DE_1])
    assert len(wavelengths) == expected and wavelengths[-1] <= end_nm + 1e-12


def test_predicted_sample_count_zero_float_overshoot_precision_and_validation():
    # Exact decimal math across all 390 spans (<2ms), plus DummyCT400 parity on 12 representative spans.
    device = DummyCT400(scan_duration=0)
    dummy_check_starts = {15300, 15301, 15307}
    dummy_check_widths = {1, 3, 7, 39}
    for start_tenths in range(15300, 15310):
        for width_tenths in range(1, 40):
            start, end, exact = start_tenths / 10, (start_tenths + width_tenths) / 10, width_tenths * 100 + 1
            assert predicted_sample_count(start, end, 1) == exact
            if start_tenths in dummy_check_starts and width_tenths in dummy_check_widths:
                assert (
                    build_calibration_matrix((CalibrationCase("X", start, end, 10.0, 1),))[0].predicted_sample_count
                    == exact
                )
                device.set_scan(1.0, start, end)
                device.set_sampling_res(1)
                assert len(device.get_data_points([Detector.DE_1])[0]) == exact

    with decimal.localcontext() as ctx:
        ctx.prec = 4
        assert predicted_sample_count(1550.1, 1550.7, 1) == 601
    for args in (
        (1550.0, 1550.0, 1),
        (1551.0, 1550.0, 1),
        (math.nan, 1551.0, 1),
        (1550.0, math.inf, 1),
        (True, 1551.0, 1),
        (1550.0, 1551.0, 0),
        (1550.0, 1551.0, -1),
        (1550.0, 1551.0, True),
        (1550.0, 1551.0, 1.5),
    ):
        with pytest.raises(ValueError):
            predicted_sample_count(*args)  # type: ignore[arg-type]


def test_summary_metrics_warnings_sample_counts_and_stdev(tmp_path, caplog):
    summary = summarize_calibration(
        [
            _rec("1", stage_seconds={"scan_wait_end_seconds": 3}),
            _rec("2", gui_start_to_completion_seconds=6, stage_seconds={"scan_wait_end_seconds": 5}),
            _rec("3", case_id=None, outcome="failed", gui_start_to_completion_seconds=8),
        ]
    )
    res = summary["by_speed_nm_s"]["10"]
    assert summary["successful_measurements"] == 2 and res["median_error_seconds"] == 3
    assert res["run_to_run_sd_seconds"] == pytest.approx(math.sqrt(2))
    assert summary["by_case"]["A"]["median_stage_seconds"]["scan_wait_end_seconds"] == 4
    assert (
        summarize_calibration(
            [_rec("p", nominal_sweep_seconds=1, gui_start_to_completion_seconds=2, stage_seconds=None)]
        )["by_case"]["A"]["median_stage_seconds"]
        == {}
    )

    # Timing-valid warnings vs invalid warnings, offline simulated successes, and missing real samples.
    base_d = {
        "case_id": "D",
        "outcome": "warning",
        "raw_result_code": 101,
        "speed_block_nm_s": 5,
        "nominal_sweep_seconds": 7,
        "gui_start_to_completion_seconds": 17.4,
        "predicted_sample_count": 35001,
        "returned_sample_count": 35001,
    }
    warn_sum = summarize_calibration(
        [
            _rec(
                "ok",
                **base_d,
                failed_stages=[],
                cleanup_failed=False,
                simulated=False,
                stage_seconds={"scan_wait_end_seconds": 12.5},
            ),
            _rec(
                "low",
                outcome="warning",
                raw_result_code=117,
                nominal_sweep_seconds=0.5,
                gui_start_to_completion_seconds=6.4,
                predicted_sample_count=5001,
                returned_sample_count=5001,
                failed_stages=[],
                cleanup_failed=False,
            ),
            _rec("bad-n", **base_d | {"returned_sample_count": 35000}),
            _rec("other", **base_d | {"raw_result_code": 121}),
            _rec("cleanup", **base_d, cleanup_failed=True),
        ]
    )
    assert (
        warn_sum["successful_measurements"],
        warn_sum["timing_valid_measurements"],
        warn_sum["timing_valid_warnings"],
    ) == (0, 2, 2)
    assert (
        warn_sum["outcome_counts"]["warning"] == 5
        and warn_sum["by_speed_nm_s"]["5"]["count"] == 1
        and warn_sum["by_speed_nm_s"]["10"]["count"] == 1
    )
    assert warn_sum["by_case"]["D"]["median_stage_seconds"]["scan_wait_end_seconds"] == 12.5

    sim_sum = summarize_calibration(
        [
            _rec(
                "syn",
                simulation_only=True,
                nominal_sweep_seconds=0.5,
                gui_start_to_completion_seconds=1.0,
                predicted_sample_count=5001,
            )
        ]
    )
    assert (
        sim_sum["successful_measurements"],
        sim_sum["timing_valid_measurements"],
        sim_sum["timing_valid_warnings"],
    ) == (1, 1, 0)

    miss_sum = summarize_calibration(
        [_rec("miss", simulated=False, predicted_sample_count=5001, returned_sample_count=None)]
    )
    assert (
        miss_sum["successful_measurements"],
        miss_sum["timing_valid_measurements"],
        miss_sum["sample_count_mismatch_count"],
    ) == (0, 0, 1)

    runs = build_calibration_matrix((CalibrationCase("X_decimal", 1550.1, 1550.7, 10.0, 1, ("DE_1",), 3),))
    dec_sum = summarize_calibration(
        [
            _rec(
                run.run_id,
                case_id=run.case_id,
                simulated=False,
                speed_block_nm_s=run.speed_block_nm_s,
                nominal_sweep_seconds=run.nominal_sweep_seconds,
                gui_start_to_completion_seconds=5.5 + 0.1 * i,
                predicted_sample_count=run.predicted_sample_count,
                returned_sample_count=601,
                failed_stages=[],
                cleanup_failed=False,
            )
            for i, run in enumerate(runs)
        ]
    )
    assert dec_sum["timing_valid_measurements"] == 3 and dec_sum["sample_count_mismatch_count"] == 0
    assert dec_sum["by_speed_nm_s"]["10.0"]["run_to_run_sd_seconds"] == pytest.approx(0.1)

    # Single run -> None stdev (JSON-clean); 3 runs -> sample stdev 1.0.
    solo = CalibrationCampaign.create({"test": True})
    append_calibration_record(
        tmp_path,
        solo,
        _rec("solo", speed_block_nm_s=10.0, nominal_sweep_seconds=0.5, gui_start_to_completion_seconds=1.5),
    )
    assert solo.analysis_summary["by_speed_nm_s"]["10.0"]["run_to_run_sd_seconds"] is None
    assert (
        load_calibration_campaign(tmp_path / f"{solo.campaign_id}.json").analysis_summary["by_speed_nm_s"]["10.0"][
            "run_to_run_sd_seconds"
        ]
        is None
    )
    assert summarize_calibration(
        [
            _rec(
                f"r{i}",
                case_id="D",
                speed_block_nm_s=5.0,
                nominal_sweep_seconds=1.0,
                gui_start_to_completion_seconds=1.0 + e,
            )
            for i, e in enumerate((1.0, 2.0, 3.0))
        ]
    )["by_speed_nm_s"]["5.0"]["run_to_run_sd_seconds"] == pytest.approx(1.0)

    # Mismatch & bool returned_sample_count diagnostics.
    with caplog.at_level(logging.WARNING, logger="LabApp.ct400_calibration"):
        mm = summarize_calibration(
            [
                _rec("mismatch-1", case_id="X", simulated=False, predicted_sample_count=601, returned_sample_count=600),
                _rec(
                    "bool-returned", case_id="X", simulated=False, predicted_sample_count=1, returned_sample_count=True
                ),
            ]
        )
    assert mm["timing_valid_measurements"] == 0 and mm["sample_count_mismatch_count"] == 2
    assert [m["run_id"] for m in mm["sample_count_mismatches"]] == ["mismatch-1", "bool-returned"]
    assert "sample-count mismatch" in caplog.text


# =============================================================================
# 2. Durable Journal Persistence, Fsync Recovery, Strict JSON & Example Schema
# =============================================================================


def test_records_persist_restore_and_reject_non_finite_json(tmp_path):
    campaign = CalibrationCampaign.create({"laser_input": 1})
    first = {
        "run_id": "one",
        "outcome": "success",
        "nominal_sweep_seconds": 2.0,
        "gui_start_to_completion_seconds": 3.4,
        "stage_seconds": {"scan": 2.5},
    }
    append_calibration_record(tmp_path, campaign, first)
    append_calibration_record(tmp_path, campaign, {"run_id": "two", "outcome": "failed", "error": "test"})
    with (tmp_path / f"{campaign.campaign_id}.csv").open(encoding="utf-8-sig", newline="") as stream:
        rows = list(csv.DictReader(stream))
    assert [r["run_id"] for r in rows] == ["one", "two"] and json.loads(rows[0]["stage_seconds"]) == {"scan": 2.5}
    manifest = json.loads((tmp_path / f"{campaign.campaign_id}.json").read_text(encoding="utf-8"))
    assert manifest["records"] == campaign.records and manifest["analysis_summary"]["successful_measurements"] == 1
    assert len((tmp_path / f"{campaign.campaign_id}.jsonl").read_text(encoding="utf-8").splitlines()) == 2
    with pytest.raises(ValueError, match="already recorded"):
        append_calibration_record(tmp_path, campaign, first)
    with pytest.raises(FileExistsError):
        append_calibration_record(
            tmp_path, CalibrationCampaign(campaign.campaign_id, campaign.created_at_utc, {}), {"run_id": "u"}
        )

    # Interrupted partial JSONL row restores cleanly without resuming.
    partial_dir = tmp_path / "partial"
    partial_dir.mkdir()
    c2 = CalibrationCampaign.create({"simulated": True})
    append_calibration_record(partial_dir, c2, {"campaign_id": c2.campaign_id, "run_id": "done"})
    with (partial_dir / f"{c2.campaign_id}.jsonl").open("ab") as stream:
        stream.write(b'{"run_id":"partial"')
    restored = CalibrationCampaign(c2.campaign_id, c2.created_at_utc, c2.settings)
    assert restore_campaign_journal(partial_dir, restored) == 1
    assert [r["run_id"] for r in restored.records] == ["done"]
    assert (partial_dir / f"{c2.campaign_id}.jsonl").read_bytes().endswith(b"\n")

    # Non-finite values rejected before creating journal.
    c3 = CalibrationCampaign.create({})
    for bad in (math.nan, math.inf, -math.inf):
        with pytest.raises(ValueError):
            append_calibration_record(tmp_path, c3, {"run_id": "a", "stage_seconds": {"s": bad}})
    assert not (tmp_path / f"{c3.campaign_id}.jsonl").exists() and c3.records == []


@pytest.mark.parametrize("bad_token", ["NaN", "Infinity", "-Infinity", "1e500"])
def test_restore_and_load_reject_non_finite_json_constants_with_row_context(tmp_path, bad_token):
    campaign = CalibrationCampaign.create({})
    (tmp_path / f"{campaign.campaign_id}.jsonl").write_bytes(
        f'{{"run_id":"a","gui_start_to_completion_seconds":{bad_token}}}\n'.encode()
    )
    with pytest.raises(ValueError, match="Invalid calibration journal row 1"):
        restore_campaign_journal(tmp_path, campaign)
    manifest = tmp_path / f"{campaign.campaign_id}.json"
    manifest.write_bytes(
        f'{{"campaign_id":"{campaign.campaign_id}","created_at_utc":"2026-10-09T00:00:00+00:00","settings":{{}},"records":[{{"run_id":"a","x":{bad_token}}}]}}\n'.encode()
    )
    with pytest.raises(ValueError, match="Invalid calibration campaign manifest"):
        load_calibration_campaign(manifest)


def test_fsync_failure_unlinks_first_or_truncates_subsequent_journal_and_allows_retry(tmp_path, monkeypatch):
    # First record fsync failure unlinks journal and preserves collision guard after retry.
    c1 = CalibrationCampaign.create({})
    j1 = tmp_path / f"{c1.campaign_id}.jsonl"
    monkeypatch.setattr(calibration_module.os, "fsync", lambda _fd: (_ for _ in ()).throw(OSError("first fsync")))
    with pytest.raises(OSError, match="first fsync"):
        append_calibration_record(tmp_path, c1, {"run_id": "a"})
    monkeypatch.undo()
    assert c1.records == [] and not j1.exists()

    append_calibration_record(tmp_path, c1, {"run_id": "a"})
    assert [r["run_id"] for r in c1.records] == ["a"] and json.loads(j1.read_text(encoding="utf-8"))["run_id"] == "a"
    with pytest.raises(FileExistsError):
        append_calibration_record(tmp_path, CalibrationCampaign(c1.campaign_id, c1.created_at_utc, {}), {"run_id": "b"})

    # Subsequent record fsync failure truncates unflushed row and allows retry.
    monkeypatch.setattr(calibration_module.os, "fsync", lambda _fd: (_ for _ in ()).throw(OSError("second fsync")))
    with pytest.raises(OSError, match="second fsync"):
        append_calibration_record(tmp_path, c1, {"run_id": "b"})
    monkeypatch.undo()
    assert [r["run_id"] for r in c1.records] == ["a"]
    assert [json.loads(line)["run_id"] for line in j1.read_text(encoding="utf-8").splitlines()] == ["a"]
    append_calibration_record(tmp_path, c1, {"run_id": "b"})
    assert [json.loads(line)["run_id"] for line in j1.read_text(encoding="utf-8").splitlines()] == ["a", "b"]


def test_committed_calibration_example_matches_live_schema_and_restores_identically(tmp_path):
    example_dir = Path(__file__).resolve().parents[1] / "docs" / "calibration-example"
    cid = "e39c92da-893f-403e-b9dd-364968d60043"
    loaded = load_calibration_campaign(example_dir / f"{cid}.json")
    assert loaded.campaign_id == cid and len(loaded.records) == 2 and loaded.provenance.get("synthetic_example") is True
    expected_keys = {
        "campaign_id",
        "run_id",
        "case_id",
        "repetition",
        "speed_block_nm_s",
        "start_wavelength_nm",
        "end_wavelength_nm",
        "resolution_pm",
        "detectors",
        "predicted_sample_count",
        "nominal_sweep_seconds",
        "outcome",
        "simulated",
        "laser_input",
        "entered_power_mw",
        "configured_connect_speed_nm_s",
        "gui_start_to_completion_seconds",
        "gui_completion_dispatch_latency_seconds",
        "stage_seconds",
        "worker_duration_seconds",
        "returned_sample_count",
        "failed_stages",
        "cleanup_failed",
        "raw_result_code",
        "result_message",
        "terminal_result_kind",
        "failure_stage",
        "failure_type",
        "stop_failed",
        "reason",
        "recorded_at_utc",
    }
    for rec in loaded.records:
        assert set(rec) == expected_keys and rec["simulated"] is True
        assert (
            rec["returned_sample_count"]
            == rec["predicted_sample_count"]
            == predicted_sample_count(rec["start_wavelength_nm"], rec["end_wavelength_nm"], rec["resolution_pm"])
        )
        assert (
            rec["gui_start_to_completion_seconds"]
            >= rec["worker_duration_seconds"] + rec["gui_completion_dispatch_latency_seconds"]
        )
    assert loaded.analysis_summary == summarize_calibration(loaded.records)

    shutil.copy2(example_dir / f"{cid}.jsonl", tmp_path / f"{cid}.jsonl")
    restored = CalibrationCampaign(loaded.campaign_id, loaded.created_at_utc, loaded.settings, loaded.provenance)
    assert restore_campaign_journal(tmp_path, restored) == 2
    assert restored.records == loaded.records and restored.analysis_summary == loaded.analysis_summary


# =============================================================================
# 3. Offline Calibration Simulation Coordinator Lifecycle
# =============================================================================


def _running(tmp_path: Path) -> SimulatedCalibrationCoordinator:
    coord = SimulatedCalibrationCoordinator(tmp_path)
    coord.start()
    assert coord.state is SimulationState.SPEED_CHECKPOINT and coord.pending_speed_nm_s == 10
    coord.acknowledge_simulated_speed(10)
    return coord


def test_complete_18_run_simulation_observes_speed_boundary_and_durable_records(tmp_path):
    coord = _running(tmp_path)
    completed_ids = []
    for index in range(18):
        if index == 15:
            assert coord.state is SimulationState.SPEED_CHECKPOINT and coord.pending_speed_nm_s == 5
            with pytest.raises(ValueError, match="requires 5"):
                coord.acknowledge_simulated_speed(10)
            coord.acknowledge_simulated_speed(5)
        assert coord.state is SimulationState.RUNNING
        run = coord.begin_next_run()
        completed_ids.append(run.run_id)
        coord.complete_run(
            run.run_id,
            simulated_gui_duration_seconds=run.nominal_sweep_seconds + 0.5,
            stage_seconds={"scan_wait_end_seconds": run.nominal_sweep_seconds},
        )
    assert coord.state is SimulationState.COMPLETED and coord.completed_count == 18 and coord.next_index == 18
    assert coord.active_run is None and len(set(completed_ids)) == 18
    assert coord.campaign.analysis_summary["successful_measurements"] == 18
    assert all(r["simulation_only"] is True for r in coord.campaign.records)
    assert [r["speed_block_nm_s"] for r in coord.campaign.records] == [10] * 15 + [5] * 3
    cid = coord.campaign.campaign_id
    assert len((tmp_path / f"{cid}.jsonl").read_text(encoding="utf-8").splitlines()) == 18
    assert [
        r["run_id"] for r in json.loads((tmp_path / f"{cid}.json").read_text(encoding="utf-8"))["records"]
    ] == completed_ids
    assert (tmp_path / f"{cid}.csv").read_bytes().startswith(bytes((239, 187, 191)))
    with pytest.raises(RuntimeError, match="completed"):
        coord.begin_next_run()


def test_simulation_state_guards_pause_resume_stop_skip_and_invalid_timings(tmp_path):
    # Checkpoint cannot be skipped.
    c0 = SimulatedCalibrationCoordinator(tmp_path / "chk")
    c0.start()
    for method in (c0.begin_next_run, c0.pause, c0.resume, c0.start):
        with pytest.raises(RuntimeError, match="speed_checkpoint"):
            method()

    # No overlap, stale/duplicate completion rejected, invalid timings do not persist.
    c1 = _running(tmp_path / "overlap")
    run = c1.begin_next_run()
    assert c1.state is SimulationState.IN_RUN
    with pytest.raises(RuntimeError, match="in_run"):
        c1.begin_next_run()
    with pytest.raises(ValueError, match="Stale"):
        c1.complete_run("different-run")
    for kwargs, match in (
        ({"simulated_gui_duration_seconds": float("nan")}, "finite and nonnegative"),
        ({"stage_seconds": {"bad": -1}}, "stage timings"),
    ):
        with pytest.raises(ValueError, match=match):
            c1.complete_run(run.run_id, **kwargs)
    assert c1.state is SimulationState.IN_RUN and c1.completed_count == 0
    c1.pause()
    c1.complete_run(run.run_id)
    assert c1.state is SimulationState.PAUSED and c1.completed_count == 1
    with pytest.raises(RuntimeError, match="paused"):
        c1.begin_next_run()
    c1.resume()
    with pytest.raises(RuntimeError, match="running"):
        c1.resume()
    with pytest.raises(RuntimeError, match="running"):
        c1.complete_run(run.run_id)
    c1.skip_next_run("detector not connected")
    assert c1.next_index == 2 and c1.campaign.records[-1]["outcome"] == "skipped"
    with pytest.raises(ValueError, match="requires a reason"):
        c1.skip_next_run(" ")

    # Stop while run in flight vs stop between runs.
    r2 = c1.begin_next_run()
    c1.stop()
    c1.stop()
    assert c1.state is SimulationState.STOPPING
    with pytest.raises(RuntimeError, match="stopping"):
        c1.begin_next_run()
    c1.complete_run(r2.run_id, outcome="cancelled", reason="simulated user stop")
    assert c1.state is SimulationState.STOPPED and c1.campaign.records[-1]["outcome"] == "cancelled"
    with pytest.raises(RuntimeError, match="stopped"):
        c1.resume()


@pytest.mark.parametrize("stop_state", ["running", "paused", "checkpoint"])
def test_simulation_stop_between_runs_never_creates_a_record(tmp_path, stop_state):
    coord = _running(tmp_path) if stop_state != "checkpoint" else SimulatedCalibrationCoordinator(tmp_path)
    if stop_state == "paused":
        coord.pause()
    elif stop_state == "checkpoint":
        coord.start()
    coord.stop()
    assert coord.state is SimulationState.STOPPED and coord.completed_count == 0


def test_simulation_abort_failure_warning_persistence_collision_and_restore(tmp_path, monkeypatch):
    coord = _running(tmp_path / "abort")
    run = coord.begin_next_run()
    coord.abort("fake CT400 disconnect")
    assert coord.state is SimulationState.ABORTING
    coord.complete_run(run.run_id, outcome="failed")
    assert coord.state is SimulationState.ABORTED and coord.campaign.records[0]["reason"] == "fake CT400 disconnect"
    with pytest.raises(RuntimeError, match="aborted"):
        coord.begin_next_run()

    idle = _running(tmp_path / "idle")
    with pytest.raises(ValueError, match="requires a reason"):
        idle.abort(" ")
    idle.abort("preflight rejection")
    assert idle.state is SimulationState.ABORTED and idle.completed_count == 0

    failed = _running(tmp_path / "fail")
    f_run = failed.begin_next_run()
    failed.complete_run(f_run.run_id, outcome="failed", reason="synthetic timeout")
    assert failed.state is SimulationState.FAILED and failed.failure_reason == "synthetic timeout"
    with pytest.raises(RuntimeError, match="failed"):
        failed.resume()

    warned = _running(tmp_path / "warn")
    w_run = warned.begin_next_run()
    warned.complete_run(w_run.run_id, outcome="warning")
    assert warned.state is SimulationState.PAUSED and warned.campaign.records[0]["outcome"] == "warning"
    warned.resume()
    assert warned.state is SimulationState.RUNNING

    # Duplicate plan, existing files collision, persistence failure, and interrupted restore.
    dup_dir = tmp_path / "dup"
    c_dup = SimulatedCalibrationCoordinator(dup_dir)
    with pytest.raises(ValueError, match="unique"):
        SimulatedCalibrationCoordinator(dup_dir, (c_dup.runs[0], c_dup.runs[0]))
    c_dup.start()
    c_dup.acknowledge_simulated_speed(10)
    first = c_dup.begin_next_run()
    c_dup.complete_run(first.run_id)
    second = c_dup.begin_next_run()
    conflicting = SimulatedCalibrationCoordinator(dup_dir, c_dup.runs)
    with pytest.raises(FileExistsError, match="already exists"):
        conflicting.start()
    restored = CalibrationCampaign(c_dup.campaign.campaign_id, c_dup.campaign.created_at_utc, {"simulation_only": True})
    assert restore_campaign_journal(dup_dir, restored) == 1
    assert restored.records[0]["run_id"] == first.run_id and second.run_id not in {
        r["run_id"] for r in restored.records
    }

    c_io = _running(tmp_path / "ioerr")
    r_io = c_io.begin_next_run()
    monkeypatch.setattr(
        "logic.ct400_calibration_simulation.append_calibration_record",
        lambda *_a, **_k: (_ for _ in ()).throw(OSError("fake disk full")),
    )
    c_io.complete_run(r_io.run_id)
    assert c_io.state is SimulationState.FAILED and "fake disk full" in c_io.failure_reason and c_io.next_index == 0


def test_simulation_records_and_checks_returned_and_stale_predicted_sample_counts(tmp_path):
    case = CalibrationCase("X_decimal", 1550.1, 1550.7, 10.0, 1, ("DE_1",), 2)
    coord = SimulatedCalibrationCoordinator(tmp_path / "ok", build_calibration_matrix((case,)))
    coord.start()
    coord.acknowledge_simulated_speed(10.0)
    first = coord.begin_next_run()
    for bad in (-1, True):
        with pytest.raises(ValueError, match="returned sample count"):
            coord.complete_run(first.run_id, returned_sample_count=bad)  # type: ignore[arg-type]
    coord.complete_run(first.run_id)
    assert (
        coord.campaign.records[0]["returned_sample_count"] == 601
        and coord.campaign.analysis_summary["sample_count_mismatch_count"] == 0
    )

    second = coord.begin_next_run()
    coord.complete_run(second.run_id, returned_sample_count=600)
    assert coord.campaign.analysis_summary["sample_count_mismatch_count"] == 1
    assert coord.campaign.analysis_summary["sample_count_mismatches"][0]["run_id"] == second.run_id

    mispredicted = replace(
        build_calibration_matrix((CalibrationCase("X", 1550.1, 1550.7, 10.0, 1, ("DE_1",), 1),))[0],
        predicted_sample_count=602,
    )
    c_stale = SimulatedCalibrationCoordinator(tmp_path / "stale", (mispredicted,))
    c_stale.start()
    c_stale.acknowledge_simulated_speed(10.0)
    c_stale.complete_run(c_stale.begin_next_run().run_id)
    assert (
        c_stale.campaign.records[0]["predicted_sample_count"] == 602
        and c_stale.campaign.records[0]["returned_sample_count"] == 601
    )
    assert (
        c_stale.campaign.analysis_summary["timing_valid_measurements"] == 0
        and c_stale.campaign.analysis_summary["sample_count_mismatch_count"] == 1
    )


def test_d7_bounded_calibration_loads_and_d13_base_exception_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D7 bounded manifest/journal reads and D13 BaseException cleanup on journal and atomic writes."""
    from logic.io.schemas import MAX_CALIBRATION_JOURNAL_BYTES, MAX_CALIBRATION_MANIFEST_BYTES

    assert MAX_CALIBRATION_MANIFEST_BYTES == 10 * 1024 * 1024
    assert MAX_CALIBRATION_JOURNAL_BYTES == 50 * 1024 * 1024

    # 1. D7 bounded reads reject oversized manifest and journal before parsing.
    c_ok = CalibrationCampaign.create({"laser_input": 1})
    append_calibration_record(tmp_path, c_ok, _rec("bounded-1"))
    manifest_path = tmp_path / f"{c_ok.campaign_id}.json"
    with pytest.raises(ValueError, match="exceeds maximum allowed"):
        load_calibration_campaign(manifest_path, max_bytes=32)
    with pytest.raises(ValueError, match="exceeds maximum allowed"):
        restore_campaign_journal(tmp_path, CalibrationCampaign(c_ok.campaign_id, c_ok.created_at_utc, {}), max_bytes=16)

    # 2. D13 KeyboardInterrupt during first journal fsync unlinks partial journal cleanly.
    c_first = CalibrationCampaign.create({})
    j_first = tmp_path / f"{c_first.campaign_id}.jsonl"
    monkeypatch.setattr(
        calibration_module.os,
        "fsync",
        lambda _fd: (_ for _ in ()).throw(KeyboardInterrupt("ctrl-c first journal")),
    )
    with pytest.raises(KeyboardInterrupt, match="ctrl-c first journal"):
        append_calibration_record(tmp_path, c_first, {"run_id": "k1"})
    monkeypatch.undo()
    assert c_first.records == [] and not j_first.exists()

    # 3. D13 KeyboardInterrupt during manifest atomic write removes .tmp sibling and keeps prior manifest intact.
    c_sub = CalibrationCampaign.create({})
    append_calibration_record(tmp_path, c_sub, {"run_id": "m1"})
    manifest_sub = tmp_path / f"{c_sub.campaign_id}.json"
    before_manifest = manifest_sub.read_bytes()

    real_fsync = calibration_module.os.fsync
    fsync_calls = 0

    def _interrupt_on_second_fsync(fd: int) -> None:
        nonlocal fsync_calls
        fsync_calls += 1
        if fsync_calls == 2:
            raise KeyboardInterrupt("ctrl-c manifest atomic write")
        real_fsync(fd)

    monkeypatch.setattr(calibration_module.os, "fsync", _interrupt_on_second_fsync)
    with pytest.raises(KeyboardInterrupt, match="ctrl-c manifest atomic write"):
        append_calibration_record(tmp_path, c_sub, {"run_id": "m2"})
    monkeypatch.undo()
    assert manifest_sub.read_bytes() == before_manifest
    assert not list(tmp_path.glob("*.tmp"))
