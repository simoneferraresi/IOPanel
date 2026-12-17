"""Zero-Qt coordinated CT400+PM5020 scan, burst archive audit, and trigger-sync alignment tests."""

from __future__ import annotations

import csv
import hashlib
import json
import threading
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import logic.simulated_synchronized_archive as archive_module
from hardware.ct400_types import CT400ScanResultKind, Detector, Enable, LaserInput, LaserSource
from hardware.dummy_ct400 import DummyCT400
from hardware.dummy_pm5020 import DummyPM5020
from hardware.pm5020_types import BurstPowerData, PM5020State
from logic.pm5020_capture_audit import CaptureAuditError, audit_pm5020_burst_run
from logic.simulated_synchronized_acquisition import (
    SimulatedSynchronizedCoordinator,
    SimulatedSyncSettings,
    SynchronizedAcquisitionCancelled,
    SynchronizedAcquisitionError,
    synthetic_ct400_sync_text,
)
from logic.simulated_synchronized_archive import archive_simulated_synchronized_capture
from logic.trigger_sync_alignment import (
    SyncPulse,
    TriggerSyncError,
    align_ct400_burst,
    interpolate_within_sync_bounds,
    parse_ct400_sync_text,
)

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


def test_simulated_capture_ordering_warning_and_preflight():
    events: list[str] = []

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
    capture = _coordinator(ct, pm).run()
    assert events == ["pm.arm", "ct.start", "ct.wait", "pm.retrieve"]
    assert capture.simulated is True and capture.index_base == 0 and capture.timing_qualified is False
    assert capture.status.kind is CT400ScanResultKind.SUCCESS and capture.pm_burst.sample_count == 257
    assert len(capture.pulses) == 240 and capture.aligned.buffer_indices == tuple(range(14, 254))
    assert (capture.aligned.timestamps_ticks[0], capture.aligned.timestamps_ticks[-1]) == (14000, 253000)
    assert capture.aligned.power_ch1_w[0] == capture.pm_burst.power_ch1_w[14]
    assert (
        len(capture.ct400_wavelengths_nm) == 201
        and len(capture.ct400_detector_data) == 1
        and len(capture.ct400_detector_data[0]) == 201
    )
    assert ct.external_synchronization_calls == [Enable.ENABLE, Enable.DISABLE]
    assert pm.state is PM5020State.IDLE and ct.stop_scan_calls == 0 and capture.completed_at_utc.utcoffset() is not None

    # Documented CT400 warning preserved as WARNING.
    w_ct, w_pm = _connected_pair(ct=DummyCT400(scan_duration=0, scan_error="slow scan", scan_result_code=101))
    w_cap = _coordinator(w_ct, w_pm).run()
    assert w_cap.status.raw_code == 101 and w_cap.status.kind is CT400ScanResultKind.WARNING and w_pm.is_ready

    # Disconnected & physical-type preflight checks.
    disc_ct, disc_pm = DummyCT400(scan_duration=0), DummyPM5020()
    with pytest.raises(SynchronizedAcquisitionError, match="connected"):
        _coordinator(disc_ct, disc_pm).run()
    assert disc_pm.state is PM5020State.DISCONNECTED and disc_ct.external_synchronization_calls == []
    with pytest.raises(TypeError, match="physical hardware"):
        SimulatedSynchronizedCoordinator(object(), disc_pm, lambda: "")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="physical hardware"):
        SimulatedSynchronizedCoordinator(disc_ct, object(), lambda: "")  # type: ignore[arg-type]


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
    assert pm.state is pm_state and ct.external_synchronization_calls[-1] is Enable.DISABLE


def test_cancel_and_concurrent_run_rejection_during_scan_wait():
    class _BlockingCT(DummyCT400):
        def __init__(self, started: threading.Event, gate: threading.Event) -> None:
            super().__init__(scan_duration=5, wait_gate=gate)
            self._started = started

        def start_scan(self) -> None:
            super().start_scan()
            self._started.set()

    gate, started = threading.Event(), threading.Event()
    ct, pm = _connected_pair(ct=_BlockingCT(started, gate))
    coord = _coordinator(ct, pm)
    outcomes: list[Exception] = []

    def execute():
        try:
            coord.run()
        except Exception as exc:  # noqa: BLE001
            outcomes.append(exc)

    thread = threading.Thread(target=execute)
    thread.start()
    assert started.wait(timeout=2)
    with pytest.raises(SynchronizedAcquisitionError, match="already running"):
        coord.run()
    coord.cancel()
    thread.join(timeout=2)
    assert not thread.is_alive() and len(outcomes) == 1 and isinstance(outcomes[0], SynchronizedAcquisitionCancelled)
    assert (
        ct.stop_scan_calls >= 1
        and ct.scan_wait_end_calls == 1
        and ct.external_synchronization_calls[-1] is Enable.DISABLE
    )
    assert pm.state is PM5020State.DISCONNECTED


@pytest.mark.parametrize(
    "settings", [SimulatedSyncSettings(), SimulatedSyncSettings(detectors=(Detector.DE_1, Detector.DE_3))]
)
def test_simulated_archive_preserves_raw_files_and_audit_compatibility(tmp_path, settings):
    ct, pm = _connected_pair()
    capture = _coordinator(ct, pm, settings=settings).run()
    archive = archive_simulated_synchronized_capture(capture, tmp_path / "runs")
    metadata = json.loads((archive / "acquisition_metadata.json").read_text(encoding="utf-8"))
    assert metadata["simulated"] is True and metadata["timing_qualified"] is False and metadata["index_base"] == 0
    assert (
        metadata["ct400_scan_result_kind"] == "SUCCESS"
        and metadata["pm5020_reported_burst_samples"] == 257
        and metadata["ct400_processed_points"] == 201
    )
    assert len(metadata["files"]) == 3 and metadata["ct400_settings"]["detectors"] == [
        d.value for d in settings.detectors
    ]
    for record in metadata["files"].values():
        assert hashlib.sha256((archive / record["file"]).read_bytes()).hexdigest() == record["sha256"]
    audit = audit_pm5020_burst_run(archive)
    assert (
        audit.pm5020_samples == 257
        and audit.ct400_pulses == 240
        and audit.candidates[0].structurally_valid
        and not audit.timing_qualified
    )


def test_simulated_archive_fsyncs_utc_nan_json_and_fixture_validation(tmp_path, monkeypatch):
    for fn, kwargs in (
        (synthetic_ct400_sync_text, {"first_index": -1}),
        (synthetic_ct400_sync_text, {"point_count": 1}),
        (SimulatedSyncSettings, {"speed_nm_s": 3}),
        (SimulatedSyncSettings, {"detectors": (Detector.DE_1, Detector.DE_1)}),
    ):
        with pytest.raises(ValueError):
            fn(**kwargs)

    ct, pm = _connected_pair()
    capture = _coordinator(ct, pm).run()
    offset_ts = datetime(2026, 10, 5, 14, 30, 0, tzinfo=timezone(timedelta(hours=2)))
    fsync_calls: list[int] = []
    real_fsync = archive_module.os.fsync
    monkeypatch.setattr(archive_module.os, "fsync", lambda fd: (fsync_calls.append(fd), real_fsync(fd))[1])
    archive = archive_simulated_synchronized_capture(replace(capture, completed_at_utc=offset_ts), tmp_path / "runs")
    assert len(fsync_calls) == 4
    assert (
        json.loads((archive / "acquisition_metadata.json").read_text(encoding="utf-8"))["completed_at_utc"]
        == "2026-10-05T12:30:00Z"
    )

    with pytest.raises(ValueError, match="timezone-aware"):
        archive_simulated_synchronized_capture(
            replace(capture, completed_at_utc=datetime(2026, 10, 5, 12, 30, 0)), tmp_path / "naive"
        )

    bad_settings = replace(capture.settings)
    object.__setattr__(bad_settings, "start_nm", float("nan"))
    nan_root = tmp_path / "nan_runs"
    with pytest.raises(ValueError, match="Out of range float values"):
        archive_simulated_synchronized_capture(replace(capture, settings=bad_settings), nan_root)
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


def _mutate_metadata(directory: Path, mutator) -> Path:
    meta_path = directory / "acquisition_metadata.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    mutator(meta)
    meta_path.write_text(json.dumps(meta), encoding="utf-8")
    return directory


def test_burst_archive_audit_hypotheses_and_integrity_checks(tmp_path):
    audit = audit_pm5020_burst_run(_audit_fixture(tmp_path / "ok"))
    assert (audit.pm5020_samples, audit.ct400_pulses, audit.ct400_first_pulse_index, audit.ct400_last_pulse_index) == (
        14,
        3,
        9,
        11,
    )
    assert all(c.structurally_valid for c in audit.candidates) and not audit.timing_qualified
    assert (audit.candidates[0].unmatched_prefix_samples, audit.candidates[1].unmatched_prefix_samples) == (9, 8)
    assert (audit.candidates[0].unmatched_suffix_samples, audit.candidates[1].unmatched_suffix_samples) == (2, 3)
    assert (audit.candidates[0].min_tick_step, audit.candidates[0].max_tick_step) == (90, 90)

    a2 = audit_pm5020_burst_run(_audit_fixture(tmp_path / "edge", indices=(13, 14), samples=14))
    assert not a2.candidates[0].structurally_valid and a2.candidates[1].structurally_valid

    p_hash = _audit_fixture(tmp_path / "hash")
    with (p_hash / "sync_wavelength.txt").open("a", encoding="utf-8") as handle:
        handle.write("12 1551\n")
    with pytest.raises(CaptureAuditError, match="SHA-256 mismatch"):
        audit_pm5020_burst_run(p_hash)

    p_cnt = _mutate_metadata(
        _audit_fixture(tmp_path / "cnt"), lambda m: m.__setitem__("pm5020_reported_burst_samples", 999)
    )
    with pytest.raises(CaptureAuditError, match="reported sample count"):
        audit_pm5020_burst_run(p_cnt)

    p_nonconsec = _audit_fixture(tmp_path / "nonconsec")
    raw = p_nonconsec / "pm5020_raw_burst.csv"
    with raw.open(newline="", encoding="utf-8") as handle:
        rows = list(csv.reader(handle))
    rows[2][0] = "19"
    with raw.open("w", newline="", encoding="utf-8") as handle:
        csv.writer(handle).writerows(rows)
    _mutate_metadata(
        p_nonconsec,
        lambda m: m["files"]["pm5020_raw_burst"].__setitem__("sha256", hashlib.sha256(raw.read_bytes()).hexdigest()),
    )
    with pytest.raises(CaptureAuditError, match="Nonconsecutive"):
        audit_pm5020_burst_run(p_nonconsec)

    with pytest.raises(CaptureAuditError, match="does not exist"):
        audit_pm5020_burst_run(tmp_path / "absent")


# =============================================================================
# 3. Trigger-Sync Parser, Burst Alignment & Non-Extrapolating Interpolation
# =============================================================================


def _burst(n: int = 5) -> BurstPowerData:
    return BurstPowerData(
        timestamps_ticks=tuple(1000 + 100 * i for i in range(n)),
        power_ch1_w=tuple(float(i) for i in range(n)),
        power_ch2_w=tuple(2.0 * i for i in range(n)),
    )


def test_trigger_sync_parser_alignment_and_interpolation():
    assert parse_ct400_sync_text("# pulse wavelength\n\n2 1550.0\n3 1550.5\n4 1551.0\n") == (
        SyncPulse(2, 1550),
        SyncPulse(3, 1550.5),
        SyncPulse(4, 1551),
    )
    assert parse_ct400_sync_text("1 1551\n2 1550\n") == (SyncPulse(1, 1551), SyncPulse(2, 1550))
    for bad in (
        "",
        "0 1550",
        "0 1550\n0 1551",
        "1 1550\n0 1551",
        "0 1550\n1 1550",
        "0 1550\n1 1551\n2 1550.5",
        "0 1550\nbroken",
        "0 1550 4\n1 1551",
        "0 nan\n1 1551",
        "0 inf\n1 1551",
        "-1 1550\n0 1551",
        "0 0\n1 1551",
        "head idx\n0 1550\n1 1551",
    ):
        with pytest.raises(TriggerSyncError):
            parse_ct400_sync_text(bad)

    pulses = parse_ct400_sync_text("1 1550\n2 1551\n3 1552")
    s0 = align_ct400_burst(pulses, _burst(), index_base=0)
    assert (
        s0.buffer_indices == (1, 2, 3)
        and s0.wavelengths_nm == (1550, 1551, 1552)
        and s0.timestamps_ticks == (1100, 1200, 1300)
    )
    assert (
        s0.power_ch1_w == (1, 2, 3)
        and s0.power_ch2_w == (2, 4, 6)
        and s0.min_tick_step == s0.max_tick_step == 100
        and not s0.timing_qualified
    )

    assert align_ct400_burst(pulses, _burst(), index_base=1).buffer_indices == (0, 1, 2)
    with pytest.raises(TypeError):
        align_ct400_burst(pulses, _burst())  # type: ignore[call-arg]
    for bad_base in (True, 2):
        with pytest.raises(TriggerSyncError, match="index_base"):
            align_ct400_burst(pulses, _burst(), index_base=bad_base)  # type: ignore[arg-type]

    for text, base in (("0 1550\n1 1551\n5 1552", 0), ("0 1550\n1 1551", 1), ("7 1550\n8 1551", 0)):
        with pytest.raises(TriggerSyncError, match="beyond"):
            align_ct400_burst(parse_ct400_sync_text(text), _burst(), index_base=base)

    sparse = parse_ct400_sync_text("0 1550\n2 1551\n4 1552")
    with pytest.raises(TriggerSyncError, match="skips"):
        align_ct400_burst(sparse, _burst(), index_base=0)
    prov = align_ct400_burst(sparse, _burst(), index_base=0, allow_sparse=True)
    assert prov.buffer_indices == (0, 2, 4) and prov.skipped_buffer_samples == 2 and prov.power_ch2_w == (0, 4, 8)

    for bad_ts in ((1, 1, 4), (100, 99, 101), (0xFFFFFFFE, 0, 1)):
        with pytest.raises(TriggerSyncError, match="timestamp"):
            align_ct400_burst(
                parse_ct400_sync_text("0 1550\n1 1551\n2 1552"),
                BurstPowerData(bad_ts, (1.0, 2.0, 3.0), (2.0, 4.0, 6.0)),
                index_base=0,
            )

    asc = align_ct400_burst(parse_ct400_sync_text("0 1550\n1 1551\n2 1552"), _burst(3), index_base=0)
    res_asc = interpolate_within_sync_bounds(asc, (1550, 1550.25, 1551.5, 1552))
    assert (
        res_asc.power_ch1_w == (0, 0.25, 1.5, 2)
        and res_asc.power_ch2_w == (0, 0.5, 3, 4)
        and not res_asc.timing_qualified
    )
    for bad_pts in ((1550, 1552.00001), (1549.99, 1551)):
        with pytest.raises(TriggerSyncError, match="extrapolation"):
            interpolate_within_sync_bounds(asc, bad_pts)

    desc = align_ct400_burst(parse_ct400_sync_text("0 1552\n1 1551\n2 1550"), _burst(3), index_base=0)
    res_desc = interpolate_within_sync_bounds(desc, (1552, 1551.5, 1550))
    assert res_desc.power_ch1_w == (0, 0.5, 2) and res_desc.power_ch2_w == (0, 1, 4)
    for bad_pts in ((), (float("nan"),), (-1,), (1551, float("inf"))):
        with pytest.raises(TriggerSyncError):
            interpolate_within_sync_bounds(asc, bad_pts)
