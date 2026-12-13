import csv
import decimal
import json
import logging
import math
import shutil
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


def test_issue_140_matrix_is_exactly_18_runs_and_grouped_by_connect_speed():
    runs = build_calibration_matrix()
    assert len(runs) == 18
    assert [run.case_id for run in runs] == [case for case in ("A", "B", "C", "E", "F") for _ in range(3)] + ["D"] * 3
    assert [run.speed_block_nm_s for run in runs] == [10] * 15 + [5] * 3
    assert [run.repetition for run in runs] == [1, 2, 3] * 6
    assert len({run.run_id for run in runs}) == len(runs)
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


def test_matrix_rejects_invalid_inputs():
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


def test_records_persist_incrementally_as_csv_and_manifest(tmp_path):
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
    assert [row["run_id"] for row in rows] == ["one", "two"] and json.loads(rows[0]["stage_seconds"]) == {"scan": 2.5}
    manifest = json.loads((tmp_path / f"{campaign.campaign_id}.json").read_text(encoding="utf-8"))
    assert manifest["records"] == campaign.records and manifest["analysis_summary"]["successful_measurements"] == 1
    assert len((tmp_path / f"{campaign.campaign_id}.jsonl").read_text(encoding="utf-8").splitlines()) == 2
    with pytest.raises(ValueError, match="already recorded"):
        append_calibration_record(tmp_path, campaign, first)
    with pytest.raises(FileExistsError):
        append_calibration_record(
            tmp_path, CalibrationCampaign(campaign.campaign_id, campaign.created_at_utc, {}), {"run_id": "unrelated"}
        )


def test_interrupted_campaign_restores_journal_without_resuming(tmp_path):
    campaign = CalibrationCampaign.create({"simulated": True})
    append_calibration_record(tmp_path, campaign, {"campaign_id": campaign.campaign_id, "run_id": "done"})
    with (tmp_path / f"{campaign.campaign_id}.jsonl").open("ab") as stream:
        stream.write(b'{"run_id":"partial"')
    restored = CalibrationCampaign(campaign.campaign_id, campaign.created_at_utc, campaign.settings)
    assert restore_campaign_journal(tmp_path, restored) == 1
    assert [record["run_id"] for record in restored.records] == ["done"]
    assert (tmp_path / f"{campaign.campaign_id}.jsonl").read_bytes().endswith(b"\n")
    assert json.loads((tmp_path / f"{campaign.campaign_id}.json").read_text(encoding="utf-8"))["records"] == [
        {"campaign_id": campaign.campaign_id, "run_id": "done"}
    ]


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


def test_summary_reports_median_error_and_run_variation():
    summary = summarize_calibration(
        [
            _rec("1", stage_seconds={"scan_wait_end_seconds": 3}),
            _rec("2", gui_start_to_completion_seconds=6, stage_seconds={"scan_wait_end_seconds": 5}),
            _rec("3", case_id=None, outcome="failed", gui_start_to_completion_seconds=8),
        ]
    )
    result = summary["by_speed_nm_s"]["10"]
    assert (
        summary["successful_measurements"] == 2
        and result["median_error_seconds"] == 3
        and result["run_to_run_sd_seconds"] == pytest.approx(math.sqrt(2))
    )
    assert summary["by_case"]["A"]["median_stage_seconds"]["scan_wait_end_seconds"] == 4


def test_summary_tolerates_missing_or_partial_stage_timings():
    summary = summarize_calibration(
        [_rec("partial", nominal_sweep_seconds=1, gui_start_to_completion_seconds=2, stage_seconds=None)]
    )
    assert summary["by_case"]["A"]["median_stage_seconds"] == {}


def test_timing_valid_warnings_are_included_but_not_relabelled_as_successes():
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
    records = [
        _rec(
            "ok",
            **base_d,
            failed_stages=[],
            cleanup_failed=False,
            simulated=False,
            stage_seconds={"scan_wait_end_seconds": 12.5},
        ),
        _rec(
            "power-low",
            outcome="warning",
            raw_result_code=117,
            nominal_sweep_seconds=0.5,
            gui_start_to_completion_seconds=6.4,
            predicted_sample_count=5001,
            returned_sample_count=5001,
            failed_stages=[],
            cleanup_failed=False,
        ),
        _rec("bad-sample-count", **base_d | {"returned_sample_count": 35000}),
        _rec("other-warning", **base_d | {"raw_result_code": 121}),
        _rec("failed-cleanup", **base_d, cleanup_failed=True),
    ]
    summary = summarize_calibration(records)
    assert (
        summary["successful_measurements"] == 0
        and summary["timing_valid_measurements"] == 2
        and summary["timing_valid_warnings"] == 2
    )
    assert summary["outcome_counts"]["warning"] == 5
    assert summary["by_speed_nm_s"]["5"]["count"] == 1 and summary["by_speed_nm_s"]["10"]["count"] == 1
    assert summary["by_case"]["D"]["median_stage_seconds"]["scan_wait_end_seconds"] == 12.5


def test_summary_preserves_offline_simulated_successes_without_device_samples():
    summary = summarize_calibration(
        [
            _rec(
                "synthetic",
                simulation_only=True,
                nominal_sweep_seconds=0.5,
                gui_start_to_completion_seconds=1.0,
                predicted_sample_count=5001,
                stage_seconds={"scan_wait_end_seconds": 0.5},
            )
        ]
    )
    assert (
        summary["successful_measurements"] == 1
        and summary["timing_valid_measurements"] == 1
        and summary["timing_valid_warnings"] == 0
    )
    assert summary["by_case"]["A"]["count"] == 1


def test_summary_does_not_count_real_success_missing_returned_samples():
    summary = summarize_calibration(
        [
            _rec(
                "physical-incomplete",
                simulated=False,
                nominal_sweep_seconds=0.5,
                gui_start_to_completion_seconds=6.4,
                predicted_sample_count=5001,
                returned_sample_count=None,
            )
        ]
    )
    assert (
        summary["successful_measurements"] == 0
        and summary["timing_valid_measurements"] == 0
        and summary["outcome_counts"]["success"] == 1
    )
    assert summary["sample_count_mismatch_count"] == 1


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
    wavelengths, _powers = device.get_data_points([Detector.DE_1])
    assert len(wavelengths) == expected
    assert wavelengths[-1] <= end_nm + 1e-12


def test_predicted_sample_count_has_zero_binary_float_overshoot_across_390_decimal_spans():
    device = DummyCT400(scan_duration=0)
    for start_tenths in range(15300, 15310):
        for width_tenths in range(1, 40):
            start = start_tenths / 10
            end = (start_tenths + width_tenths) / 10
            exact = width_tenths * 100 + 1
            run = build_calibration_matrix((CalibrationCase("X", start, end, 10.0, 1),))[0]
            device.set_scan(1.0, start, end)
            device.set_sampling_res(1)
            dummy_count = len(device.get_data_points([Detector.DE_1])[0])
            assert run.predicted_sample_count == exact
            assert dummy_count == exact


def test_predicted_sample_count_ignores_caller_decimal_precision_and_rejects_invalid_inputs():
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


def test_decimal_nm_physical_calibration_runs_are_retained_in_summary():
    runs = build_calibration_matrix((CalibrationCase("X_decimal", 1550.1, 1550.7, 10.0, 1, ("DE_1",), 3),))
    assert all(run.predicted_sample_count == 601 for run in runs)
    records = [
        {
            "run_id": run.run_id,
            "case_id": run.case_id,
            "outcome": "success",
            "simulated": False,
            "speed_block_nm_s": run.speed_block_nm_s,
            "nominal_sweep_seconds": run.nominal_sweep_seconds,
            "gui_start_to_completion_seconds": 5.5 + 0.1 * index,
            "predicted_sample_count": run.predicted_sample_count,
            "returned_sample_count": 601,
            "failed_stages": [],
            "cleanup_failed": False,
        }
        for index, run in enumerate(runs)
    ]
    summary = summarize_calibration(records)
    assert summary["total_measurements"] == 3
    assert summary["successful_measurements"] == 3
    assert summary["timing_valid_measurements"] == 3
    assert summary["sample_count_mismatch_count"] == 0
    assert summary["by_speed_nm_s"]["10.0"]["run_to_run_sd_seconds"] == pytest.approx(0.1)


def test_summary_uses_sample_stdev_and_none_for_single_run_and_serializes_cleanly(tmp_path):
    single_campaign = CalibrationCampaign.create({"test": True})
    append_calibration_record(
        tmp_path,
        single_campaign,
        {
            "run_id": "solo",
            "case_id": "A",
            "outcome": "success",
            "speed_block_nm_s": 10.0,
            "nominal_sweep_seconds": 0.5,
            "gui_start_to_completion_seconds": 1.5,
        },
    )
    assert single_campaign.analysis_summary["by_speed_nm_s"]["10.0"]["run_to_run_sd_seconds"] is None
    loaded = load_calibration_campaign(tmp_path / f"{single_campaign.campaign_id}.json")
    assert loaded.analysis_summary["by_speed_nm_s"]["10.0"]["run_to_run_sd_seconds"] is None

    three_summary = summarize_calibration(
        [
            {
                "run_id": f"r{i}",
                "case_id": "D",
                "outcome": "success",
                "speed_block_nm_s": 5.0,
                "nominal_sweep_seconds": 1.0,
                "gui_start_to_completion_seconds": 1.0 + error,
            }
            for i, error in enumerate((1.0, 2.0, 3.0), start=1)
        ]
    )
    assert three_summary["by_speed_nm_s"]["5.0"]["run_to_run_sd_seconds"] == pytest.approx(1.0)


def test_summary_surfaces_sample_count_mismatch_diagnostics_and_warns(caplog):
    records = [
        {
            "run_id": "mismatch-1",
            "case_id": "X",
            "outcome": "success",
            "simulated": False,
            "speed_block_nm_s": 10.0,
            "nominal_sweep_seconds": 1.0,
            "gui_start_to_completion_seconds": 2.0,
            "predicted_sample_count": 601,
            "returned_sample_count": 600,
        },
        {
            "run_id": "bool-returned",
            "case_id": "X",
            "outcome": "success",
            "simulated": False,
            "speed_block_nm_s": 10.0,
            "nominal_sweep_seconds": 1.0,
            "gui_start_to_completion_seconds": 2.0,
            "predicted_sample_count": 1,
            "returned_sample_count": True,
        },
    ]
    with caplog.at_level(logging.WARNING, logger="LabApp.ct400_calibration"):
        summary = summarize_calibration(records)
    assert summary["timing_valid_measurements"] == 0
    assert summary["sample_count_mismatch_count"] == 2
    assert [item["run_id"] for item in summary["sample_count_mismatches"]] == ["mismatch-1", "bool-returned"]
    assert "sample-count mismatch" in caplog.text


def test_first_record_fsync_failure_unlinks_journal_and_allows_retry_while_preserving_collision_guard(
    tmp_path, monkeypatch
):
    campaign = CalibrationCampaign.create({})
    journal = tmp_path / f"{campaign.campaign_id}.jsonl"

    def failing_fsync(_fd):
        raise OSError("simulated disk error during first fsync")

    monkeypatch.setattr(calibration_module.os, "fsync", failing_fsync)
    with pytest.raises(OSError, match="first fsync"):
        append_calibration_record(tmp_path, campaign, {"run_id": "a"})
    monkeypatch.undo()

    assert campaign.records == []
    assert not journal.exists()

    # Retry succeeds without FileExistsError lockout.
    append_calibration_record(tmp_path, campaign, {"run_id": "a"})
    assert [row["run_id"] for row in campaign.records] == ["a"]
    assert json.loads(journal.read_text(encoding="utf-8"))["run_id"] == "a"

    # A separate brand-new campaign with the same ID must still fail closed on pre-existing journal.
    collision = CalibrationCampaign(campaign.campaign_id, campaign.created_at_utc, {})
    with pytest.raises(FileExistsError):
        append_calibration_record(tmp_path, collision, {"run_id": "b"})
    assert json.loads(journal.read_text(encoding="utf-8"))["run_id"] == "a"


def test_subsequent_record_fsync_failure_truncates_unflushed_row_and_allows_retry(tmp_path, monkeypatch):
    campaign = CalibrationCampaign.create({})
    append_calibration_record(tmp_path, campaign, {"run_id": "a"})
    journal = tmp_path / f"{campaign.campaign_id}.jsonl"

    def failing_fsync(_fd):
        raise OSError("simulated disk error during second fsync")

    monkeypatch.setattr(calibration_module.os, "fsync", failing_fsync)
    with pytest.raises(OSError, match="second fsync"):
        append_calibration_record(tmp_path, campaign, {"run_id": "b"})
    monkeypatch.undo()

    assert [row["run_id"] for row in campaign.records] == ["a"]
    assert [json.loads(line)["run_id"] for line in journal.read_text(encoding="utf-8").splitlines()] == ["a"]

    append_calibration_record(tmp_path, campaign, {"run_id": "b"})
    assert [row["run_id"] for row in campaign.records] == ["a", "b"]
    assert [json.loads(line)["run_id"] for line in journal.read_text(encoding="utf-8").splitlines()] == ["a", "b"]


@pytest.mark.parametrize("bad_token", ["NaN", "Infinity", "-Infinity", "1e500"])
def test_restore_and_load_reject_non_finite_json_constants_with_row_context(tmp_path, bad_token):
    campaign = CalibrationCampaign.create({})
    journal = tmp_path / f"{campaign.campaign_id}.jsonl"
    journal.write_bytes(f'{{"run_id":"a","gui_start_to_completion_seconds":{bad_token}}}\n'.encode())
    with pytest.raises(ValueError, match="Invalid calibration journal row 1"):
        restore_campaign_journal(tmp_path, campaign)

    manifest = tmp_path / f"{campaign.campaign_id}.json"
    manifest.write_bytes(
        (
            f'{{"campaign_id":"{campaign.campaign_id}","created_at_utc":"2026-10-09T00:00:00+00:00",'
            f'"settings":{{}},"records":[{{"run_id":"a","x":{bad_token}}}]}}\n'
        ).encode()
    )
    with pytest.raises(ValueError, match="Invalid calibration campaign manifest"):
        load_calibration_campaign(manifest)


def test_append_rejects_non_finite_values_before_creating_journal(tmp_path):
    campaign = CalibrationCampaign.create({})
    for bad_value in (math.nan, math.inf, -math.inf):
        with pytest.raises(ValueError):
            append_calibration_record(tmp_path, campaign, {"run_id": "a", "stage_seconds": {"s": bad_value}})
    assert not (tmp_path / f"{campaign.campaign_id}.jsonl").exists()
    assert campaign.records == []


def test_committed_calibration_example_matches_live_schema_and_restores_identically(tmp_path):
    repo_root = Path(__file__).resolve().parents[1]
    example_dir = repo_root / "docs" / "calibration-example"
    campaign_id = "e39c92da-893f-403e-b9dd-364968d60043"
    manifest_path = example_dir / f"{campaign_id}.json"
    journal_path = example_dir / f"{campaign_id}.jsonl"

    loaded = load_calibration_campaign(manifest_path)
    assert loaded.campaign_id == campaign_id
    assert len(loaded.records) == 2
    assert loaded.provenance.get("synthetic_example") is True

    expected_live_keys = {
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
    for record in loaded.records:
        assert set(record.keys()) == expected_live_keys
        assert record["simulated"] is True
        assert record["predicted_sample_count"] == predicted_sample_count(
            record["start_wavelength_nm"],
            record["end_wavelength_nm"],
            record["resolution_pm"],
        )
        assert record["returned_sample_count"] == record["predicted_sample_count"]
        assert record["gui_start_to_completion_seconds"] >= (
            record["worker_duration_seconds"] + record["gui_completion_dispatch_latency_seconds"]
        )

    assert loaded.analysis_summary == summarize_calibration(loaded.records)

    shutil.copy2(journal_path, tmp_path / journal_path.name)
    restored = CalibrationCampaign(loaded.campaign_id, loaded.created_at_utc, loaded.settings, loaded.provenance)
    assert restore_campaign_journal(tmp_path, restored) == 2
    assert restored.records == loaded.records
    assert restored.analysis_summary == loaded.analysis_summary
