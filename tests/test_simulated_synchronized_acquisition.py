"""Zero-Qt deterministic coordinated CT400+PM5020 scan and burst archive audit regression tests."""

from __future__ import annotations

import csv
import hashlib
import json
import threading
from pathlib import Path

import pytest

from hardware.ct400_types import CT400ScanResultKind, Detector, Enable, LaserInput, LaserSource
from hardware.dummy_ct400 import DummyCT400
from hardware.dummy_pm5020 import DummyPM5020
from hardware.pm5020_types import PM5020State
from logic.pm5020_capture_audit import CaptureAuditError, audit_pm5020_burst_run
from logic.simulated_synchronized_acquisition import (
    SimulatedSynchronizedCoordinator,
    SimulatedSyncSettings,
    SynchronizedAcquisitionCancelled,
    SynchronizedAcquisitionError,
    synthetic_ct400_sync_text,
)
from logic.simulated_synchronized_archive import archive_simulated_synchronized_capture
from logic.trigger_sync_alignment import TriggerSyncError

# =============================================================================
# 1. Coordinated Simulated Acquisition
# =============================================================================


def _connected_pair(*, ct: DummyCT400 | None = None, pm: DummyPM5020 | None = None) -> tuple[DummyCT400, DummyPM5020]:
    ct = ct or DummyCT400(scan_duration=0)
    pm = pm or DummyPM5020(burst_sample_count=257)
    ct.set_laser(LaserInput.LI_1, Enable.DISABLE, 1, LaserSource.LS_TunicsPlus, 1545, 1555, 10)
    pm.connect()
    return ct, pm


def _coordinator(ct, pm, *, sync_text: str | None = None, settings: SimulatedSyncSettings | None = None):
    return SimulatedSynchronizedCoordinator(
        ct, pm, lambda: sync_text if sync_text is not None else synthetic_ct400_sync_text(), settings=settings
    )


def test_simulated_capture_preserves_native_data_and_ct400_processed_points():
    ct, pm = _connected_pair()
    capture = _coordinator(ct, pm).run()
    assert capture.simulated is True and capture.index_base == 0 and capture.timing_qualified is False
    assert capture.status.kind is CT400ScanResultKind.SUCCESS and capture.pm_burst.sample_count == 257
    assert len(capture.pulses) == 240 and capture.aligned.buffer_indices == tuple(range(14, 254))
    assert (capture.aligned.timestamps_ticks[0], capture.aligned.timestamps_ticks[-1]) == (14000, 253000)
    assert capture.aligned.power_ch1_w[0] == capture.pm_burst.power_ch1_w[14]
    assert len(capture.ct400_wavelengths_nm) == 201 and len(capture.ct400_detector_data) == 1
    assert len(capture.ct400_detector_data[0]) == 201
    assert ct.external_synchronization_calls == [Enable.ENABLE, Enable.DISABLE]
    assert pm.state is PM5020State.IDLE and ct.stop_scan_calls == 0 and capture.completed_at_utc.utcoffset() is not None


def test_pm_armed_before_ct_scan_and_retrieved_after_scan():
    events = []

    class RecordingCT(DummyCT400):
        def start_scan(self):
            events.append("ct.start")
            super().start_scan()

        def scan_wait_end(self):
            events.append("ct.wait")
            return super().scan_wait_end()

    class RecordingPM(DummyPM5020):
        def start_burst(self):
            events.append("pm.arm")
            super().start_burst()

        def retrieve_burst(self, **kw):
            events.append("pm.retrieve")
            return super().retrieve_burst(**kw)

    ct, pm = _connected_pair(ct=RecordingCT(scan_duration=0), pm=RecordingPM(burst_sample_count=257))
    _coordinator(ct, pm).run()
    assert events == ["pm.arm", "ct.start", "ct.wait", "pm.retrieve"]


def test_documented_ct400_warning_is_archived_as_warning_not_success():
    ct, pm = _connected_pair(ct=DummyCT400(scan_duration=0, scan_error="slow scan", scan_result_code=101))
    capture = _coordinator(ct, pm).run()
    assert capture.status.raw_code == 101
    assert capture.status.kind is CT400ScanResultKind.WARNING
    assert capture.status.error_message == "slow scan"
    assert pm.is_ready


@pytest.mark.parametrize(
    ("ct_kwargs", "pm_kwargs", "sync_text", "exc", "match", "pm_state"),
    [
        (
            {"scan_duration": 0, "scan_error": "DSP failure", "scan_result_code": 2},
            {},
            None,
            SynchronizedAcquisitionError,
            "raw code 2",
            PM5020State.DISCONNECTED,
        ),
        (
            {},
            {"burst_sample_count": 257, "fail_operations": {"retrieve_burst"}},
            None,
            Exception,
            "retrieve_burst",
            PM5020State.DISCONNECTED,
        ),
        ({}, {}, "14 1545\n15 1546\n99 1547\n", TriggerSyncError, "skips", PM5020State.IDLE),
    ],
)
def test_acquisition_error_paths_cleanup_and_never_claim_qualification(
    ct_kwargs, pm_kwargs, sync_text, exc, match, pm_state
):
    ct, pm = _connected_pair(
        ct=DummyCT400(**ct_kwargs) if ct_kwargs else None,
        pm=DummyPM5020(**pm_kwargs) if pm_kwargs else None,
    )
    with pytest.raises(exc, match=match):
        _coordinator(ct, pm, sync_text=sync_text).run()
    assert pm.state is pm_state
    assert ct.external_synchronization_calls[-1] is Enable.DISABLE


class _BlockingCT(DummyCT400):
    def __init__(self, started: threading.Event, gate: threading.Event) -> None:
        super().__init__(scan_duration=5, wait_gate=gate)
        self._started = started

    def start_scan(self) -> None:
        super().start_scan()
        self._started.set()


def _start_blocked_coordinator():
    gate, started = threading.Event(), threading.Event()
    ct, pm = _connected_pair(ct=_BlockingCT(started, gate))
    coordinator = _coordinator(ct, pm)
    outcomes = []

    def execute():
        try:
            coordinator.run()
        except Exception as exc:  # noqa: BLE001 - worker records any failure for assertions
            outcomes.append(exc)

    thread = threading.Thread(target=execute)
    thread.start()
    assert started.wait(timeout=2)
    return ct, pm, coordinator, thread, outcomes


def test_cancel_during_scan_wait_unblocks_simulated_scan_and_cleans_up():
    ct, pm, coordinator, thread, outcomes = _start_blocked_coordinator()
    coordinator.cancel()
    thread.join(timeout=2)
    assert not thread.is_alive() and len(outcomes) == 1 and isinstance(outcomes[0], SynchronizedAcquisitionCancelled)
    assert ct.stop_scan_calls >= 1 and ct.external_synchronization_calls[-1] is Enable.DISABLE
    assert pm.state is PM5020State.DISCONNECTED


def test_concurrent_run_is_rejected_without_starting_second_scan():
    ct, _pm, coordinator, thread, outcomes = _start_blocked_coordinator()
    with pytest.raises(SynchronizedAcquisitionError, match="already running"):
        coordinator.run()
    coordinator.cancel()
    thread.join(timeout=2)
    assert (
        len(outcomes) == 1 and isinstance(outcomes[0], SynchronizedAcquisitionCancelled) and ct.scan_wait_end_calls == 1
    )


def test_physical_backends_and_disconnected_preflight_checks():
    ct = DummyCT400(scan_duration=0)
    pm = DummyPM5020()
    with pytest.raises(SynchronizedAcquisitionError, match="connected"):
        _coordinator(ct, pm).run()
    assert pm.state is PM5020State.DISCONNECTED and ct.external_synchronization_calls == []
    with pytest.raises(TypeError, match="physical hardware"):
        SimulatedSynchronizedCoordinator(object(), pm, lambda: "")
    with pytest.raises(TypeError, match="physical hardware"):
        SimulatedSynchronizedCoordinator(ct, object(), lambda: "")


@pytest.mark.parametrize(
    "settings", [SimulatedSyncSettings(), SimulatedSyncSettings(detectors=(Detector.DE_1, Detector.DE_3))]
)
def test_simulated_archive_preserves_raw_files_and_audit_compatibility(tmp_path, settings):
    ct, pm = _connected_pair()
    capture = _coordinator(ct, pm, settings=settings).run()
    archive = archive_simulated_synchronized_capture(capture, tmp_path / "runs")
    assert archive.is_dir()
    metadata = json.loads((archive / "acquisition_metadata.json").read_text(encoding="utf-8"))
    assert metadata["simulated"] is True and metadata["timing_qualified"] is False and metadata["index_base"] == 0
    assert metadata["ct400_scan_result_kind"] == "SUCCESS"
    assert metadata["pm5020_reported_burst_samples"] == 257 and metadata["ct400_processed_points"] == 201
    assert len(metadata["files"]) == 3
    assert metadata["ct400_settings"]["detectors"] == [d.value for d in settings.detectors]
    for record in metadata["files"].values():
        assert hashlib.sha256((archive / record["file"]).read_bytes()).hexdigest() == record["sha256"]
    audit = audit_pm5020_burst_run(archive)
    assert audit.pm5020_samples == 257 and audit.ct400_pulses == 240
    assert audit.candidates[0].structurally_valid and not audit.timing_qualified


@pytest.mark.parametrize(
    ("fn", "kwargs"),
    [
        (synthetic_ct400_sync_text, {"first_index": -1}),
        (synthetic_ct400_sync_text, {"point_count": 1}),
        (SimulatedSyncSettings, {"speed_nm_s": 3}),
        (SimulatedSyncSettings, {"detectors": (Detector.DE_1, Detector.DE_1)}),
    ],
)
def test_synthetic_sync_fixture_validates_its_own_parameters(fn, kwargs):
    with pytest.raises(ValueError):
        fn(**kwargs)


def test_simulated_archive_fsyncs_all_files_enforces_utc_and_rejects_nan_json(tmp_path, monkeypatch):
    from dataclasses import replace
    from datetime import datetime, timedelta, timezone

    import logic.simulated_synchronized_archive as archive_module

    ct, pm = _connected_pair()
    capture = _coordinator(ct, pm).run()

    # 1. Explicit non-UTC offset normalizes to Z, and fsync runs on all 4 staged files.
    offset_ts = datetime(2026, 10, 5, 14, 30, 0, tzinfo=timezone(timedelta(hours=2)))
    capture_offset = replace(capture, completed_at_utc=offset_ts)
    fsync_calls: list[int] = []
    real_fsync = archive_module.os.fsync

    def tracked_fsync(fd: int) -> None:
        fsync_calls.append(fd)
        real_fsync(fd)

    monkeypatch.setattr(archive_module.os, "fsync", tracked_fsync)
    archive = archive_simulated_synchronized_capture(capture_offset, tmp_path / "runs")
    assert len(fsync_calls) == 4
    metadata = json.loads((archive / "acquisition_metadata.json").read_text(encoding="utf-8"))
    assert metadata["completed_at_utc"] == "2026-10-05T12:30:00Z"

    # 2. Naive timestamps are rejected without leaving staging directories.
    naive_capture = replace(capture, completed_at_utc=datetime(2026, 10, 5, 12, 30, 0))
    with pytest.raises(ValueError, match="timezone-aware"):
        archive_simulated_synchronized_capture(naive_capture, tmp_path / "naive_runs")

    # 3. Non-finite metadata values fail strict JSON serialization (allow_nan=False) and clean stage.
    bad_settings = replace(capture.settings)
    object.__setattr__(bad_settings, "start_nm", float("nan"))
    nan_capture = replace(capture, settings=bad_settings)
    nan_root = tmp_path / "nan_runs"
    with pytest.raises(ValueError, match="Out of range float values"):
        archive_simulated_synchronized_capture(nan_capture, nan_root)
    assert list(nan_root.iterdir()) == []


# =============================================================================
# 2. Offline PM5020 Burst Archive Integrity & Index-Base Hypotheses
# =============================================================================


def _audit_fixture(directory: Path, *, indices=(9, 10, 11), samples=14) -> Path:
    directory.mkdir(exist_ok=True)
    raw = directory / "pm5020_raw_burst.csv"
    with raw.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(("pm5020_buffer_index_0_based", "timestamp_raw_uint32_ticks", "ch1_power_W", "ch2_power_W"))
        for i in range(samples):
            writer.writerow((i, 1000 + i * 90, 0.01 + 0.0001 * i, 1e-7 * (i + 1)))
    sync = directory / "sync_wavelength.txt"
    sync.write_text("".join(f"{i} {1550 + (i - 9) * 0.03:.5f}\n" for i in indices), encoding="utf-8")
    metadata = {
        "schema_version": 1,
        "run_id": "synthetic_123",
        "pm5020_reported_burst_samples": samples,
        "files": {
            "pm5020_raw_burst": {"file": raw.name, "sha256": hashlib.sha256(raw.read_bytes()).hexdigest()},
            "ct400_sync": {"file": sync.name, "sha256": hashlib.sha256(sync.read_bytes()).hexdigest()},
        },
    }
    (directory / "acquisition_metadata.json").write_text(json.dumps(metadata), encoding="utf-8")
    return directory


def test_both_index_base_hypotheses_can_be_structurally_valid(tmp_path):
    audit = audit_pm5020_burst_run(_audit_fixture(tmp_path / "run"))
    assert (audit.pm5020_samples, audit.ct400_pulses) == (14, 3)
    assert (audit.ct400_first_pulse_index, audit.ct400_last_pulse_index) == (9, 11)
    assert all(candidate.structurally_valid for candidate in audit.candidates)
    assert (audit.candidates[0].unmatched_prefix_samples, audit.candidates[1].unmatched_prefix_samples) == (9, 8)
    assert (audit.candidates[0].unmatched_suffix_samples, audit.candidates[1].unmatched_suffix_samples) == (2, 3)
    assert (audit.candidates[0].min_tick_step, audit.candidates[0].max_tick_step) == (90, 90)
    assert not audit.timing_qualified and not audit.candidates[0].timing_qualified


def test_index_base_one_exceeds_buffer_zero_still_valid(tmp_path):
    audit = audit_pm5020_burst_run(_audit_fixture(tmp_path / "run", indices=(13, 14), samples=14))
    assert not audit.candidates[0].structurally_valid
    assert audit.candidates[1].structurally_valid


def test_hash_mismatch_is_reported_before_alignment(tmp_path):
    path = _audit_fixture(tmp_path / "run")
    with (path / "sync_wavelength.txt").open("a", encoding="utf-8") as handle:
        handle.write("12 1551\n")
    with pytest.raises(CaptureAuditError, match="SHA-256 mismatch"):
        audit_pm5020_burst_run(path)


def _mutate_metadata(directory: Path, mutator) -> Path:
    meta_path = directory / "acquisition_metadata.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    mutator(meta)
    meta_path.write_text(json.dumps(meta), encoding="utf-8")
    return directory


def test_missing_or_inconsistent_raw_buffer_is_rejected(tmp_path):
    path = _mutate_metadata(
        _audit_fixture(tmp_path / "run"), lambda m: m.__setitem__("pm5020_reported_burst_samples", 999)
    )
    with pytest.raises(CaptureAuditError, match="reported sample count"):
        audit_pm5020_burst_run(path)


def test_nonconsecutive_indices_rejected_even_with_matching_checksum(tmp_path):
    path = _audit_fixture(tmp_path / "run")
    raw = path / "pm5020_raw_burst.csv"
    with raw.open(newline="", encoding="utf-8") as handle:
        rows = list(csv.reader(handle))
    rows[2][0] = "19"
    with raw.open("w", newline="", encoding="utf-8") as handle:
        csv.writer(handle).writerows(rows)
    _mutate_metadata(
        path,
        lambda m: m["files"]["pm5020_raw_burst"].__setitem__("sha256", hashlib.sha256(raw.read_bytes()).hexdigest()),
    )
    with pytest.raises(CaptureAuditError, match="Nonconsecutive"):
        audit_pm5020_burst_run(path)


def test_missing_run_directory_fails_readably(tmp_path):
    with pytest.raises(CaptureAuditError, match="does not exist"):
        audit_pm5020_burst_run(tmp_path / "absent")
