"""Zero-Qt pure unit tests for SimulatedSHGPanel orchestration and Gate Q2-E archival invariants."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import numpy as np

from hardware.ct400_types import LaserInput, LaserSource, ScanWaitResult
from hardware.pm5020_types import BurstAcquisitionConfig, BurstPowerData, ChannelConfig, PowerChannel
from logic.shg_sync_controller import (
    SHGArchiveRequest,
    SHGFinalizeInput,
    SHGStartPreconditionInput,
    build_default_sync_settings,
    build_shg_finalize_plan,
    evaluate_shg_start_preconditions,
    execute_shg_archive_request,
    format_lease_release_error,
)
from logic.simulated_synchronized_acquisition import SimulatedSynchronizedCapture, SimulatedSyncSettings
from logic.sync_types import synthetic_ct400_sync_text


def _base_start_input(**overrides: object) -> SHGStartPreconditionInput:
    defaults: dict[str, object] = {
        "active": False,
        "closing": False,
        "shutdown_requested": False,
        "has_lease_request": False,
        "ct400_is_dummy": True,
        "pm5020_backend_mode": "simulation",
        "ct400_available": True,
        "ct400_campaign_active": False,
        "edfa_disconnected": True,
        "destination_root": Path("/tmp/shg-out"),
        "output_path_text": "",
    }
    defaults.update(overrides)
    return SHGStartPreconditionInput(**defaults)  # type: ignore[arg-type]


def _base_finalize_input(**overrides: object) -> SHGFinalizeInput:
    defaults: dict[str, object] = {
        "has_request": True,
        "failure": "",
        "cancelled": False,
        "timed_out": False,
        "closing": False,
        "has_pm_data": True,
        "has_ct_result": True,
        "ct_ack": True,
        "pm_ack": True,
        "has_archive_inputs": True,
    }
    defaults.update(overrides)
    return SHGFinalizeInput(**defaults)  # type: ignore[arg-type]


def test_shg_start_preconditions_enforce_strict_refusal_order() -> None:
    silent = evaluate_shg_start_preconditions(_base_start_input(active=True))
    assert silent.can_start is False and silent.status_message is None

    cases: tuple[tuple[dict[str, object], str], ...] = (
        ({"has_lease_request": True}, "quarantined"),
        ({"ct400_is_dummy": False}, "both instrument backends must be simulated"),
        ({"pm5020_backend_mode": "physical"}, "both instrument backends must be simulated"),
        ({"ct400_available": False}, "CT400 is busy"),
        ({"ct400_campaign_active": True}, "supervised calibration"),
        ({"edfa_disconnected": False}, "disconnect EDFA"),
        ({"destination_root": None, "output_path_text": "   "}, "Choose an archive directory"),
    )
    for overrides, expected_fragment in cases:
        res = evaluate_shg_start_preconditions(_base_start_input(**overrides))
        assert res.can_start is False
        assert res.status_message is not None and expected_fragment.lower() in res.status_message.lower()

    ok = evaluate_shg_start_preconditions(_base_start_input(destination_root=None, output_path_text="/tmp/from-ui"))
    assert ok.can_start is True and ok.destination == Path("/tmp/from-ui")


def test_shg_build_default_sync_settings_clamps_invalid_config_values() -> None:
    scan_defaults = SimpleNamespace(
        input_port=999,
        speed_nm_s=500,
        min_wavelength_nm=1500.0,
        max_wavelength_nm=1600.0,
        safe_parking_wavelength=1550.0,
        safe_parking_power=2.0,
        laser_power=1.0,
        power_unit="mW",
        start_wavelength=1545.0,
        stop_wavelength=1555.0,
    )
    instruments = SimpleNamespace(tunics_laser_type="UNKNOWN_LASER", tunics_gpib_address=99)
    settings = build_default_sync_settings(scan_defaults, instruments)
    assert settings.laser_input is LaserInput.LI_1
    assert settings.laser_type is LaserSource.LS_TunicsPlus
    assert settings.gpib_address == 10 and settings.speed_nm_s == 10
    assert settings.laser_min_wavelength_nm == 1500.0 and settings.laser_max_wavelength_nm == 1600.0


def test_shg_finalize_plan_covers_release_quarantine_timeout_and_missing_inputs() -> None:
    ok_plan = build_shg_finalize_plan(_base_finalize_input())
    assert ok_plan.lease_action == "release"
    assert ok_plan.should_archive is True and ok_plan.final_success is True
    assert ok_plan.quarantine_timeout_first is False

    timeout_plan = build_shg_finalize_plan(_base_finalize_input(timed_out=True, failure="Owner timed out"))
    assert timeout_plan.lease_action == "quarantine"
    assert timeout_plan.quarantine_timeout_first is True
    assert timeout_plan.should_archive is False and timeout_plan.final_success is False
    assert timeout_plan.status_message == "Owner timed out"

    unacked_plan = build_shg_finalize_plan(_base_finalize_input(pm_ack=False))
    assert unacked_plan.lease_action == "quarantine"
    assert unacked_plan.should_archive is False and unacked_plan.final_success is False

    pre_lease_cancel = build_shg_finalize_plan(_base_finalize_input(has_request=False, cancelled=True))
    assert pre_lease_cancel.lease_action == "none"
    assert pre_lease_cancel.final_success is False and pre_lease_cancel.status_message == "Synchronized run cancelled"

    missing_inputs = build_shg_finalize_plan(_base_finalize_input(has_archive_inputs=False))
    assert missing_inputs.lease_action == "release"
    assert missing_inputs.should_archive is False and missing_inputs.final_success is False
    assert "Missing synchronized capture state" in missing_inputs.status_message

    assert format_lease_release_error("", RuntimeError("busy")) == "Recovery required: busy"
    assert format_lease_release_error("PM error", RuntimeError("busy")) == "PM error; Recovery required: busy"


def test_shg_archive_request_enforces_gate_q2e_timing_qualified_false_and_handles_errors(tmp_path: Path) -> None:
    pulses_n = 10
    sync_text = synthetic_ct400_sync_text(first_index=2, point_count=pulses_n, start_nm=1545.0, stop_nm=1555.0)
    total_samples = 2 + pulses_n + 2
    ticks = tuple(1000 * i for i in range(total_samples))
    burst = BurstPowerData(
        timestamps_ticks=ticks,
        power_ch1_w=tuple(1e-3 for _ in range(total_samples)),
        power_ch2_w=tuple(2e-9 for _ in range(total_samples)),
    )
    captured: list[SimulatedSynchronizedCapture] = []

    def _spy_archive(capture: SimulatedSynchronizedCapture, dest: Path, *, milestone: str) -> Path:
        captured.append(capture)
        assert milestone == "M4-E2B"
        return dest / "sim_archive"

    req = SHGArchiveRequest(
        settings=SimulatedSyncSettings(),
        status=ScanWaitResult(0, ""),
        pm_burst=burst,
        sync_text=sync_text,
        ct400_wavelengths_nm=np.linspace(1545.0, 1555.0, pulses_n),
        ct400_detector_data=np.zeros((1, pulses_n), dtype=np.float64),
        destination_root=tmp_path,
        milestone="M4-E2B",
        burst_config=BurstAcquisitionConfig(),
        pm5020_channel_configs=((PowerChannel.CH1, ChannelConfig(wavelength_nm=1550.0)),),
        completed_at_utc=datetime(2026, 12, 5, 12, 0, 5, tzinfo=UTC),
        archive_fn=_spy_archive,
    )
    outcome = execute_shg_archive_request(req)
    assert outcome.success is True and outcome.archive_path == tmp_path / "sim_archive"
    assert len(captured) == 1
    assert captured[0].timing_qualified is False
    assert captured[0].simulated is True

    # Archival exception fails closed without raising.
    failing_req = SHGArchiveRequest(
        settings=req.settings,
        status=req.status,
        pm_burst=req.pm_burst,
        sync_text=req.sync_text,
        ct400_wavelengths_nm=req.ct400_wavelengths_nm,
        ct400_detector_data=req.ct400_detector_data,
        destination_root=tmp_path,
        milestone="M4-E2B",
        burst_config=req.burst_config,
        pm5020_channel_configs=req.pm5020_channel_configs,
        completed_at_utc=req.completed_at_utc,
        archive_fn=lambda *_a, **_kw: (_ for _ in ()).throw(OSError("disk full")),
    )
    failed = execute_shg_archive_request(failing_req)
    assert failed.success is False and failed.archive_path is None and "disk full" in failed.message
