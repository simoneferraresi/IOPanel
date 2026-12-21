"""Zero-Qt pure unit tests for CT400 panel presenter, validation, policy, ETA, and monitor session."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import cast

import numpy as np
import pytest

from hardware.ct400_types import CT400ScanResultKind, Detector, LaserInput, PowerData
from hardware.dummy_ct400 import DummyCT400
from logic.ct400_panel_presenter import (
    SCAN_STATUS_CANCELLED,
    SCAN_STATUS_COMPLETED,
    SCAN_STATUS_COMPLETED_WITH_WARNING,
    SCAN_STATUS_FAILED,
    CT400ActionPolicyState,
    MonitorInputDraft,
    ScanActivityPresenter,
    ScanInputDraft,
    ScanRequest,
    map_detector_powers_to_ui,
    motor_speed_tooltip,
    resolve_disabled_action_reason,
    validate_monitor_inputs,
    validate_scan_inputs,
)
from logic.laser_power import SafeDisableParameters
from logic.power_monitor_recording import (
    PowerMonitorAcquisitionSettings,
    PowerMonitorRecording,
    PowerMonitorRecordingStopReason,
)
from logic.power_monitor_session import PowerMonitorRecordingSession, format_recording_elapsed


def _valid_scan_draft(**overrides: object) -> ScanInputDraft:
    defaults: dict[str, object] = {
        "start_wl_text": "1540.0",
        "start_wl_acceptable": True,
        "end_wl_text": "1560.0",
        "end_wl_acceptable": True,
        "resolution_text": "10",
        "resolution_acceptable": True,
        "motor_speed_text": "10",
        "motor_speed_acceptable": True,
        "entered_laser_power": "1.0",
        "entered_laser_power_unit": "mW",
        "laser_power_mw": 1.0,
        "input_port": LaserInput.LI_1,
        "selected_detectors": (Detector.DE_1, Detector.DE_3),
        "min_wavelength_nm": 1440.0,
        "max_wavelength_nm": 1640.0,
        "disable_params": SafeDisableParameters(1550.0, 1.0),
        "is_simulated": False,
        "connected_speed_nm_s": 10,
    }
    defaults.update(overrides)
    return ScanInputDraft(**defaults)  # type: ignore[arg-type]


def _valid_monitor_draft(**overrides: object) -> MonitorInputDraft:
    defaults: dict[str, object] = {
        "wavelength_text": "1550.0",
        "wavelength_acceptable": True,
        "laser_power_mw": 2.5,
        "input_port": LaserInput.LI_2,
        "detector_flags": (True, False, True, False),
        "min_wavelength_nm": 1440.0,
        "max_wavelength_nm": 1640.0,
    }
    defaults.update(overrides)
    return MonitorInputDraft(**defaults)  # type: ignore[arg-type]


def _monitor_settings(detectors: tuple[Detector, ...] = (Detector.DE_1, Detector.DE_3)):
    return PowerMonitorAcquisitionSettings(
        wavelength_nm=1550.0,
        entered_laser_power="1.0",
        entered_laser_power_unit="mW",
        laser_power_mw=1.0,
        laser_input=LaserInput.LI_1,
        detectors=detectors,
        requested_poll_interval_ms=250,
    )


def test_scan_request_validates_types_finiteness_ordering_resolution_and_power() -> None:
    req = ScanRequest(1540, 1560, 10, 2.0, LaserInput.LI_2, disable_wl=1550, disable_power=1.0)
    assert (req.start_wl, req.end_wl, req.disable_wl) == (1540.0, 1560.0, 1550.0)
    assert req.resolution == 10 and req.laser_power == 2.0 and req.input_port is LaserInput.LI_2

    for bad_kw in (
        {"start_wl": True},
        {"end_wl": False},
        {"disable_wl": True},
        {"resolution": True},
    ):
        kwargs: dict[str, object] = {
            "start_wl": 1540.0,
            "end_wl": 1560.0,
            "resolution": 10,
            "laser_power": 1.0,
            "input_port": LaserInput.LI_1,
            **bad_kw,
        }
        with pytest.raises(TypeError):
            ScanRequest(**kwargs)  # type: ignore[arg-type]

    for bad_kw in (
        {"start_wl": float("nan")},
        {"end_wl": float("inf")},
        {"disable_wl": float("-inf")},
        {"start_wl": 0.0},
        {"start_wl": 1560.0, "end_wl": 1560.0},
        {"start_wl": 1565.0, "end_wl": 1560.0},
        {"disable_wl": -1.0},
        {"resolution": 0},
        {"resolution": -5},
        {"laser_power": -1.0},
        {"laser_power": 500.0},
        {"disable_power": -10.0},
    ):
        kwargs = {
            "start_wl": 1540.0,
            "end_wl": 1560.0,
            "resolution": 10,
            "laser_power": 1.0,
            "input_port": LaserInput.LI_1,
            **bad_kw,
        }
        with pytest.raises(ValueError):
            ScanRequest(**kwargs)  # type: ignore[arg-type]


def test_validate_scan_and_monitor_inputs_cover_valid_and_rejection_paths() -> None:
    scan_params = validate_scan_inputs(_valid_scan_draft())
    assert (scan_params.start_wl, scan_params.end_wl, scan_params.resolution) == (1540.0, 1560.0, 10)
    assert scan_params.input_port_enum is LaserInput.LI_1 and scan_params.selected_detectors == (
        Detector.DE_1,
        Detector.DE_3,
    )

    for overrides in (
        {"start_wl_acceptable": False},
        {"end_wl_acceptable": False},
        {"resolution_acceptable": False},
        {"motor_speed_acceptable": False},
        {"motor_speed_text": "abc"},
        {"motor_speed_text": "0"},
        {"connected_speed_nm_s": 0, "is_simulated": False},
        {"resolution_text": "0"},
        {"start_wl_text": "1560.0", "end_wl_text": "1550.0"},
        {"laser_power_mw": -2.0},
    ):
        with pytest.raises(ValueError):
            validate_scan_inputs(_valid_scan_draft(**overrides))

    with pytest.raises(TypeError, match="Invalid laser input port"):
        validate_scan_inputs(_valid_scan_draft(input_port="LI_1"))

    mon_params = validate_monitor_inputs(_valid_monitor_draft())
    assert mon_params.wavelength_nm == 1550.0 and mon_params.laser_power_mw == 2.5
    assert mon_params.input_port is LaserInput.LI_2 and mon_params.detector_flags == (True, False, True, False)

    for overrides in (
        {"wavelength_acceptable": False},
        {"wavelength_text": "1700.0"},
        {"laser_power_mw": 500.0},
        {"detector_flags": (True, False)},
    ):
        with pytest.raises(ValueError):
            validate_monitor_inputs(_valid_monitor_draft(**overrides))

    with pytest.raises(TypeError, match="Invalid laser input port"):
        validate_monitor_inputs(_valid_monitor_draft(input_port=None))


def test_resolve_disabled_action_reason_and_motor_speed_tooltip() -> None:
    base = CT400ActionPolicyState(
        action_kind="scan",
        is_connected=True,
        shutting_down=False,
        operation_state="IDLE",
        owns_operation=False,
        selected_input_authorized=True,
        connected_laser_input=LaserInput.LI_2,
    )
    assert resolve_disabled_action_reason(base) == ""
    assert "shutting down" in resolve_disabled_action_reason(
        CT400ActionPolicyState(**{**base.__dict__, "shutting_down": True})
    )
    assert "safe-state recovery" in resolve_disabled_action_reason(
        CT400ActionPolicyState(**{**base.__dict__, "safety_quarantined": True})
    )
    assert "CT400_ScanWaitEnd" in resolve_disabled_action_reason(
        CT400ActionPolicyState(**{**base.__dict__, "stop_pending": True})
    )
    assert "Power Monitor shutdown" in resolve_disabled_action_reason(
        CT400ActionPolicyState(**{**base.__dict__, "action_kind": "monitor", "stop_pending": True})
    )
    assert "calibration" in resolve_disabled_action_reason(
        CT400ActionPolicyState(**{**base.__dict__, "calibration_blocked": True})
    )
    assert "starting a scan" in resolve_disabled_action_reason(
        CT400ActionPolicyState(**{**base.__dict__, "is_connected": False})
    )
    assert "Power Monitor" in resolve_disabled_action_reason(
        CT400ActionPolicyState(**{**base.__dict__, "action_kind": "monitor", "is_connected": False})
    )
    assert "busy (ALIGNMENT)" in resolve_disabled_action_reason(
        CT400ActionPolicyState(**{**base.__dict__, "operation_state": "ALIGNMENT"})
    )
    assert "LI_2" in resolve_disabled_action_reason(
        CT400ActionPolicyState(**{**base.__dict__, "selected_input_authorized": False})
    )
    assert "(none)" in resolve_disabled_action_reason(
        CT400ActionPolicyState(**{**base.__dict__, "selected_input_authorized": False, "connected_laser_input": None})
    )

    assert "20 nm/s" in motor_speed_tooltip(is_connected=True, is_simulated=False, connected_speed_nm_s=20)
    assert "Read-only" in motor_speed_tooltip(is_connected=True, is_simulated=False, connected_speed_nm_s=None).replace(
        "read-only", "Read-only"
    )
    assert "Simulated" in motor_speed_tooltip(is_connected=True, is_simulated=True, connected_speed_nm_s=None)
    assert "[ScanDefaults] speed_nm_s" in motor_speed_tooltip(
        is_connected=False, is_simulated=False, connected_speed_nm_s=None
    )


def test_scan_activity_presenter_eta_timing_enrichment_and_status_mapping() -> None:
    assert "Lab-calibrated" in ScanActivityPresenter.tooltip_for_eta(calibrated=True)
    assert "Nominal wavelength sweep time" in ScanActivityPresenter.tooltip_for_eta(calibrated=False)

    assert (
        ScanActivityPresenter.format_elapsed_label(
            3.2, stopping=True, estimated_duration_seconds=50.0, eta_calibrated=True
        )
        == "Elapsed: 00:03    Stopping…"
    )
    assert (
        ScanActivityPresenter.format_elapsed_label(
            1.2, stopping=False, estimated_duration_seconds=None, eta_calibrated=False
        )
        == "Elapsed: 00:01    Estimated remaining: unavailable"
    )
    assert (
        ScanActivityPresenter.format_elapsed_label(
            1.01, stopping=False, estimated_duration_seconds=2.0, eta_calibrated=False
        )
        == "Elapsed: 00:01    Estimated remaining: 00:01"
    )
    assert (
        ScanActivityPresenter.format_elapsed_label(
            0.0, stopping=False, estimated_duration_seconds=9.66, eta_calibrated=True
        )
        == "Elapsed: 00:00    Calibrated ETA remaining: 00:10"
    )
    assert (
        ScanActivityPresenter.format_elapsed_label(
            2.0, stopping=False, estimated_duration_seconds=2.0, eta_calibrated=False
        )
        == "Elapsed: 00:02    Estimated duration exceeded"
    )

    enriched = ScanActivityPresenter.enrich_scan_timing_summary(
        {"worker_duration_seconds": 1.25},
        scan_started_at=100.0,
        finished_emitted_at=101.4,
        now_perf=101.5,
    )
    assert enriched.summary is not None
    assert enriched.summary["gui_start_to_completion_seconds"] == pytest.approx(1.5)
    assert enriched.summary["gui_completion_dispatch_latency_seconds"] == pytest.approx(0.1)
    assert enriched.gui_completion_latency_seconds == pytest.approx(0.1)
    assert enriched.duration_mismatch is None

    mismatch = ScanActivityPresenter.enrich_scan_timing_summary(
        {"worker_duration_seconds": 2.0},
        scan_started_at=100.0,
        finished_emitted_at=None,
        now_perf=101.0,
    )
    assert mismatch.duration_mismatch == (1.0, 2.0)

    assert (
        ScanActivityPresenter.status_text_for_scan_result(CT400ScanResultKind.USER_CANCELLED, warning_received=False)
        == SCAN_STATUS_CANCELLED
    )
    assert (
        ScanActivityPresenter.status_text_for_scan_result(CT400ScanResultKind.FATAL_ERROR, warning_received=False)
        == SCAN_STATUS_FAILED
    )
    assert (
        ScanActivityPresenter.status_text_for_scan_result(CT400ScanResultKind.UNEXPECTED, warning_received=False)
        == SCAN_STATUS_FAILED
    )
    assert (
        ScanActivityPresenter.status_text_for_scan_result(CT400ScanResultKind.WARNING, warning_received=False)
        == SCAN_STATUS_COMPLETED_WITH_WARNING
    )
    assert (
        ScanActivityPresenter.status_text_for_scan_result(CT400ScanResultKind.SUCCESS, warning_received=True)
        == SCAN_STATUS_COMPLETED_WITH_WARNING
    )
    assert (
        ScanActivityPresenter.status_text_for_scan_result(CT400ScanResultKind.SUCCESS, warning_received=False)
        == SCAN_STATUS_COMPLETED
    )
    assert ScanActivityPresenter.status_text_for_scan_result(None, warning_received=False) == SCAN_STATUS_FAILED


def test_map_detector_powers_to_ui_respects_checked_mask_and_missing_keys() -> None:
    payload = map_detector_powers_to_ui(
        PowerData(12.5, {Detector.DE_1: -10.0, Detector.DE_2: -20.0, Detector.DE_3: -30.0}),
        (True, False, True, True),
    )
    assert payload["pout"] == 12.5
    detectors = cast(dict[str, object], payload["detectors"])
    assert detectors["Det 1"] == -10.0
    assert np.isnan(cast(float, detectors["Det 2"]))
    assert detectors["Det 3"] == -30.0
    assert np.isnan(cast(float, detectors["Det 4"]))


def test_power_monitor_session_grows_contiguously_validates_atomically_and_finalizes() -> None:
    session = PowerMonitorRecordingSession()
    assert not session.active and session.sample_count == 0
    assert session.elapsed_list() == [] and session.pout_list() == [] and session.detector_values_list() == []
    assert session.capture_sample(PowerData(1.0, {}), monotonic_now=1.0) is None
    assert format_recording_elapsed(65.9) == "Recording: 01:05"

    t0_utc = datetime(2026, 12, 21, 16, 0, 0, tzinfo=UTC)
    settings = _monitor_settings((Detector.DE_1, Detector.DE_3))
    session.start(settings, monotonic_now=100.0, started_at_utc=t0_utc, initial_capacity=2)
    assert session.active and session.capacity == 2 and session.detector_values_list() == [[], []]

    # Malformed sample must fail BEFORE touching buffers or count.
    malformed = PowerData(3.0, cast(dict[Detector, float], {Detector.DE_1: "bad", Detector.DE_3: 9.0}))
    with pytest.raises(ValueError):
        session.capture_sample(malformed, monotonic_now=100.1)
    assert session.sample_count == 0 and session.elapsed_list() == [] and session.pout_list() == []
    assert session.detector_values_list() == [[], []]

    # Append 5 samples to exercise multiple 2x doubling resizes (2 -> 4 -> 8).
    for idx in range(5):
        sample = session.capture_sample(
            PowerData(10.0 + idx, {Detector.DE_1: -10.0 - idx, Detector.DE_3: -20.0 - idx}),
            monotonic_now=100.0 + 0.25 * (idx + 1),
        )
        assert sample is not None and sample.elapsed_s == pytest.approx(0.25 * (idx + 1))

    assert session.sample_count == 5 and session.capacity == 8
    assert session.elapsed_list() == pytest.approx([0.25, 0.5, 0.75, 1.0, 1.25])
    assert session.pout_list() == pytest.approx([10.0, 11.0, 12.0, 13.0, 14.0])
    assert session.detector_values_list() == [
        [-10.0, -11.0, -12.0, -13.0, -14.0],
        [-20.0, -21.0, -22.0, -23.0, -24.0],
    ]

    recording = session.finalize(
        PowerMonitorRecordingStopReason.USER_STOPPED,
        ct400=DummyCT400(scan_duration=0),
        monotonic_now=101.5,
        completed_at_utc=t0_utc + timedelta(seconds=1.5),
        recording_cls=PowerMonitorRecording,
    )
    assert recording is not None
    assert recording.elapsed_s.dtype == np.float64 and recording.elapsed_s.flags.c_contiguous
    assert recording.pout_data.dtype == np.float64 and recording.pout_data.flags.c_contiguous
    assert recording.detector_data.dtype == np.float64 and recording.detector_data.flags.c_contiguous
    assert recording.detector_data.shape == (2, 5)
    assert recording.duration_s == pytest.approx(1.5) and recording.simulated is True

    session.clear()
    assert not session.active and session.sample_count == 0 and session.detector_values_list() == []
