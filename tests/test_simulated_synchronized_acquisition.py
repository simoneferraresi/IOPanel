"""Zero-Qt coordinated CT400+PM5020 scan, burst archive audit, and trigger-sync alignment tests."""

from __future__ import annotations

import csv
import hashlib
import json
import threading
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pytest

import logic.simulated_synchronized_archive as archive_module
from hardware.ct400 import CT400
from hardware.ct400_types import (
    CT400ScanResultKind,
    Detector,
    Enable,
    LaserInput,
    LaserSource,
    PowerData,
    ScanWaitResult,
)
from hardware.dummy_ct400 import DummyCT400
from hardware.dummy_pm5020 import DummyPM5020
from hardware.interfaces import AbstractCT400, AbstractPM5020
from hardware.pm5020 import TLPMXPM5020, PM5020AcquisitionError
from hardware.pm5020_types import (
    BurstAcquisitionConfig,
    BurstPowerData,
    ChannelConfig,
    PM5020State,
    PowerChannel,
    PowerReading,
)
from logic.pm5020_capture_audit import CaptureAuditError, audit_pm5020_burst_run
from logic.simulated_synchronized_acquisition import (
    SimulatedSynchronizedCoordinator,
    SimulatedSyncSettings,
    SynchronizedAcquisitionCancelled,
    SynchronizedAcquisitionError,
    _AbstractSynchronizedCoordinator,
    synthetic_ct400_sync_text,
)
from logic.simulated_synchronized_archive import archive_simulated_synchronized_capture
from logic.trigger_sync_alignment import (
    DEFAULT_TICK_STEP_RELATIVE_TOLERANCE,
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
        def cmd_laser(self, laser_input, enable, wavelength, power):
            events.append(f"ct.cmd_laser({enable.name})")
            super().cmd_laser(laser_input, enable, wavelength, power)

        def set_laser(self, laser_input, enable, gpib_address, laser_type, min_wavelength, max_wavelength, speed):
            events.append(f"ct.set_laser({speed})")
            super().set_laser(laser_input, enable, gpib_address, laser_type, min_wavelength, max_wavelength, speed)

        def set_external_synchronization(self, enable):
            events.append(f"ct.ext_sync({enable.name})")
            super().set_external_synchronization(enable)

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
    events.clear()
    capture = _coordinator(ct, pm, settings=SimulatedSyncSettings(speed_nm_s=25)).run()
    assert events == [
        "ct.cmd_laser(DISABLE)",
        "ct.set_laser(25)",
        "pm.arm",
        "ct.ext_sync(ENABLE)",
        "ct.start",
        "ct.wait",
        "pm.retrieve",
        "ct.ext_sync(DISABLE)",
        "ct.cmd_laser(DISABLE)",
    ]
    assert ct.scan_speed_nm_s == 25
    assert capture.simulated is True and capture.index_base == 0 and capture.timing_qualified is False
    assert capture.status.kind is CT400ScanResultKind.SUCCESS and capture.pm_burst.sample_count == 257
    assert len(capture.pulses) == 240 and capture.aligned.buffer_indices == tuple(range(14, 254))
    assert (capture.aligned.timestamps_ticks[0], capture.aligned.timestamps_ticks[-1]) == (14000, 253000)
    assert capture.aligned.power_ch1_w[0] == capture.pm_burst.power_ch1_w[14]
    assert isinstance(capture.ct400_wavelengths_nm, np.ndarray) and capture.ct400_wavelengths_nm.dtype == np.float64
    assert isinstance(capture.ct400_detector_data, np.ndarray) and capture.ct400_detector_data.dtype == np.float64
    assert not capture.ct400_wavelengths_nm.flags.writeable and not capture.ct400_detector_data.flags.writeable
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


def test_trigger_sync_aligned_window_statistics_and_outlier_rejection(tmp_path):
    # Pre-sweep huge idle gap + duplicate pre-sweep ticks + post-sweep huge gap must NOT
    # pollute aligned sweep diagnostics for either index_base=0 or index_base=1.
    raw_ticks = (10, 10, 50_000, 50_100, 50_200, 50_300, 50_400, 999_000)
    burst = BurstPowerData(
        timestamps_ticks=raw_ticks,
        power_ch1_w=tuple(1e-3 * (i + 1) for i in range(len(raw_ticks))),
        power_ch2_w=tuple(1e-6 * (i + 1) for i in range(len(raw_ticks))),
    )
    pulses_b0 = parse_ct400_sync_text("2 1550.0\n3 1550.1\n4 1550.2\n5 1550.3\n6 1550.4\n")
    aligned_b0 = align_ct400_burst(pulses_b0, burst, index_base=0)
    assert aligned_b0.buffer_indices == (2, 3, 4, 5, 6)
    assert (aligned_b0.first_tick_step, aligned_b0.min_tick_step, aligned_b0.max_tick_step) == (100, 100, 100)
    assert aligned_b0.median_tick_step == 100.0 and aligned_b0.max_tick_step_relative_deviation == 0.0

    pulses_b1 = parse_ct400_sync_text("3 1550.0\n4 1550.1\n5 1550.2\n6 1550.3\n7 1550.4\n")
    aligned_b1 = align_ct400_burst(pulses_b1, burst, index_base=1)
    assert aligned_b1.buffer_indices == (2, 3, 4, 5, 6)
    assert (aligned_b1.first_tick_step, aligned_b1.min_tick_step, aligned_b1.max_tick_step) == (100, 100, 100)
    assert aligned_b1.median_tick_step == 100.0 and aligned_b1.max_tick_step_relative_deviation == 0.0

    # Paired missed trigger (2x gap) + extra post-sweep pulse keeping total length N unchanged
    # MUST be rejected so wavelengths cannot silently shift after the drop (IOP-042 / SCI-009).
    pulses_10 = parse_ct400_sync_text("".join(f"{i} {1550.0 + i * 0.01:.3f}\n" for i in range(10)))
    missed_plus_extra_ticks = tuple(p * 1000 for p in (0, 1, 2, 3, 5, 6, 7, 8, 9, 10))
    missed_burst = BurstPowerData(missed_plus_extra_ticks, (1e-3,) * 10, (1e-6,) * 10)
    with pytest.raises(TriggerSyncError, match="outlier"):
        align_ct400_burst(pulses_10, missed_burst, index_base=0)

    # Paired missed trigger + mid-sweep spurious glitch (0.3x + 0.7x) keeping total length unchanged.
    paired_glitch_ticks = (0, 1000, 2000, 4000, 5000, 5300, 6000, 7000, 8000, 9000)
    glitch_burst = BurstPowerData(paired_glitch_ticks, (1e-3,) * 10, (1e-6,) * 10)
    with pytest.raises(TriggerSyncError, match="outlier"):
        align_ct400_burst(pulses_10, glitch_burst, index_base=0)

    # Normal jitter within tolerance passes and reports exact median/deviation diagnostics.
    jitter_ticks = (0, 950, 2000, 3080, 4080, 5030, 6030, 7090, 8090, 9090)
    jitter_burst = BurstPowerData(jitter_ticks, (1e-3,) * 10, (1e-6,) * 10)
    ok_jitter = align_ct400_burst(pulses_10, jitter_burst, index_base=0)
    assert ok_jitter.median_tick_step == 1000.0
    assert ok_jitter.max_tick_step_relative_deviation is not None
    assert 0.07 < ok_jitter.max_tick_step_relative_deviation < DEFAULT_TICK_STEP_RELATIVE_TOLERANCE

    # Disabling outlier check via None still reports diagnostics; invalid tolerance fails cleanly.
    relaxed = align_ct400_burst(pulses_10, missed_burst, index_base=0, max_tick_step_relative_deviation=None)
    assert relaxed.median_tick_step == 1000.0 and relaxed.max_tick_step_relative_deviation == 1.0
    for bad_tol in (-0.1, float("nan"), float("inf"), True):
        with pytest.raises(TriggerSyncError, match="max_tick_step_relative_deviation"):
            align_ct400_burst(pulses_10, jitter_burst, index_base=0, max_tick_step_relative_deviation=bad_tol)  # type: ignore[arg-type]

    # Sparse alignment with uneven intentional index skips normalizes per-index steps.
    sparse_uneven = parse_ct400_sync_text("0 1550\n2 1551\n3 1552\n")
    sparse_ok = align_ct400_burst(sparse_uneven, _burst(5), index_base=0, allow_sparse=True)
    assert sparse_ok.max_tick_step_relative_deviation == 0.0
    sparse_missed = BurstPowerData((1000, 1100, 1400, 1500, 1600), (1.0,) * 5, (2.0,) * 5)
    with pytest.raises(TriggerSyncError, match="outlier"):
        align_ct400_burst(sparse_uneven, sparse_missed, index_base=0, allow_sparse=True)

    # Offline burst audit rejects a paired missed+extra archive and reports diagnostics cleanly.
    bad_dir = _audit_fixture(tmp_path / "paired_outlier", indices=tuple(range(10)), samples=10)
    raw = bad_dir / "pm5020_raw_burst.csv"
    with raw.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(("pm5020_buffer_index_0_based", "timestamp_raw_uint32_ticks", "ch1_power_W", "ch2_power_W"))
        for idx, tick in enumerate(missed_plus_extra_ticks):
            writer.writerow((idx, tick, 0.01, 1e-7))
    _mutate_metadata(
        bad_dir,
        lambda m: m["files"]["pm5020_raw_burst"].__setitem__("sha256", hashlib.sha256(raw.read_bytes()).hexdigest()),
    )
    bad_audit = audit_pm5020_burst_run(bad_dir)
    assert not bad_audit.candidates[0].structurally_valid and "outlier" in bad_audit.candidates[0].reason
    for bad_tol in (-0.1, float("nan"), True):
        with pytest.raises(CaptureAuditError, match="max_tick_step_relative_deviation"):
            audit_pm5020_burst_run(bad_dir, max_tick_step_relative_deviation=bad_tol)  # type: ignore[arg-type]


def test_coupled_simulator_parity_speed_and_abstract_contract(tmp_path):
    # 1. Dynamic coupling mode (sync_text_source=None): pulse and PM sample counts scale with span/resolution.
    ct, pm = _connected_pair(
        ct=DummyCT400(scan_duration=0, pre_sweep_pulses=14, post_sweep_pulses=3),
        pm=DummyPM5020(require_external_triggers=True),
    )
    pm.configure_channel(PowerChannel.CH1, ChannelConfig(wavelength_nm=1550.0))
    pm.configure_channel(PowerChannel.CH2, ChannelConfig(wavelength_nm=775.0))
    custom_settings = SimulatedSyncSettings(
        start_nm=1548.0,
        stop_nm=1550.0,
        speed_nm_s=45,
        laser_power_mw=2.5,
        resolution_pm=20,
        detectors=(Detector.DE_1, Detector.DE_2),
        laser_input=LaserInput.LI_3,
        safe_disable_wavelength_nm=1540.0,
        safe_disable_power_mw=1.5,
    )
    capture = SimulatedSynchronizedCoordinator(ct, pm, settings=custom_settings).run()
    # 2 nm / 20 pm + 1 = 101 sweep points; 14 pre + 101 sweep + 3 post = 118 PM samples.
    assert len(capture.pulses) == 101
    assert capture.pm_burst.sample_count == 118
    assert ct.scan_speed_nm_s == 45
    assert ct.cmd_laser_calls[0][1] == {
        "laser_input": LaserInput.LI_3,
        "enable": Enable.DISABLE,
        "wavelength": 1540.0,
        "power": 1.5,
    }
    assert ct.cmd_laser_calls[-1][1] == ct.cmd_laser_calls[0][1]

    # 2. Disabled external sync or unarmed PM drops triggers -> zero-sample failure.
    ct_no_sync = DummyCT400(scan_duration=0)
    pm_strict = DummyPM5020(require_external_triggers=True)
    ct_no_sync.set_laser(LaserInput.LI_1, Enable.ENABLE, 10, LaserSource.LS_TunicsPlus, 1545.0, 1555.0, 10)
    pm_strict.connect()
    pm_strict.configure_burst(BurstAcquisitionConfig())
    ct_no_sync.set_trigger_listener(pm_strict.receive_simulated_triggers)
    # Inverted order: scan BEFORE PM is armed -> triggers dropped even with sync enabled.
    ct_no_sync.set_external_synchronization(Enable.ENABLE)
    ct_no_sync.set_sampling_res(50)
    ct_no_sync.set_scan(1.0, 1545.0, 1555.0)
    ct_no_sync.start_scan()
    ct_no_sync.scan_wait_end()
    pm_strict.start_burst()
    with pytest.raises(PM5020AcquisitionError, match="zero burst samples"):
        pm_strict.retrieve_burst()
    pm_strict.close()

    # 3. Capacity overflow modeling: dynamic trigger count > burst max_samples fails cleanly.
    ct_cap, pm_cap = _connected_pair(
        ct=DummyCT400(scan_duration=0),
        pm=DummyPM5020(require_external_triggers=True),
    )
    with pytest.raises(PM5020AcquisitionError, match="exceeding capacity"):
        SimulatedSynchronizedCoordinator(
            ct_cap,
            pm_cap,
            settings=SimulatedSyncSettings(start_nm=1545.0, stop_nm=1555.0, resolution_pm=50),
            burst_config=BurstAcquisitionConfig(max_samples=50, chunk_size=25),
        ).run()

    # 4. Contract test against strict fake-physical AbstractCT400 + AbstractPM5020 (NO _is_scanning/is_scanning).
    contract_events: list[str] = []

    class _FakePhysicalCT400(AbstractCT400):
        def __init__(self, *, fail_final_disable: bool = False) -> None:
            self._connected = True
            self._disable_count = 0
            self._fail_final_disable = fail_final_disable

        def is_connected(self) -> bool:
            return self._connected

        def set_laser(self, laser_input, enable, gpib_address, laser_type, min_wavelength, max_wavelength, speed):
            contract_events.append(f"ct.set_laser(speed={speed})")

        def cmd_laser(self, laser_input, enable, wavelength, power):
            contract_events.append(f"ct.cmd_laser({enable.name})")
            if enable is Enable.DISABLE:
                self._disable_count += 1
                if self._fail_final_disable and self._disable_count >= 2:
                    raise RuntimeError("simulated final disable comms loss")

        def set_sampling_res(self, resolution_pm: int) -> None:
            contract_events.append(f"ct.set_sampling_res({resolution_pm})")

        def set_detector_array(self, det2, det3, det4, ext) -> None:
            contract_events.append("ct.set_detector_array")

        def set_external_synchronization(self, enable: Enable) -> None:
            contract_events.append(f"ct.ext_sync({enable.name})")

        def set_scan(self, laser_power: float, min_wavelength: float, max_wavelength: float) -> None:
            contract_events.append("ct.set_scan")

        def start_scan(self) -> None:
            contract_events.append("ct.start_scan")

        def stop_scan(self) -> None:
            contract_events.append("ct.stop_scan")

        def scan_wait_end(self) -> ScanWaitResult:
            contract_events.append("ct.scan_wait_end")
            return ScanWaitResult(0, "")

        def get_data_points(self, dets_used: list[Detector]) -> tuple[np.ndarray, np.ndarray]:
            contract_events.append("ct.get_data_points")
            wl = np.linspace(1545.0, 1555.0, 11, dtype=np.float64)
            return wl, np.full((len(dets_used), 11), -30.0, dtype=np.float64)

        def get_all_powers(self) -> PowerData:
            return PowerData(pout=-20.0, detectors={Detector.DE_1: -30.0})

        def close(self) -> None:
            self._connected = False

    class _FakePhysicalPM5020(AbstractPM5020):
        def __init__(self) -> None:
            self._state = PM5020State.IDLE

        def is_connected(self) -> bool:
            return self._state is not PM5020State.DISCONNECTED

        @property
        def state(self) -> PM5020State:
            return self._state

        def connect(self, resource_name=None) -> None:
            self._state = PM5020State.IDLE

        def configure_channel(self, channel, config) -> None:
            pass

        def read_power(self, channel) -> PowerReading:
            return PowerReading.now(channel, 1e-3)

        def configure_burst(self, config: BurstAcquisitionConfig) -> None:
            contract_events.append("pm.configure_burst")

        def start_burst(self) -> None:
            contract_events.append("pm.start_burst")
            self._state = PM5020State.ARMED

        def retrieve_burst(self, *, max_samples=None, cancel_event=None) -> BurstPowerData:
            contract_events.append("pm.retrieve_burst")
            self._state = PM5020State.IDLE
            return BurstPowerData(
                timestamps_ticks=tuple(i * 1000 for i in range(15)),
                power_ch1_w=(1e-3,) * 15,
                power_ch2_w=(1e-6,) * 15,
            )

        def close(self) -> None:
            self._state = PM5020State.DISCONNECTED

    fake_ct = _FakePhysicalCT400()
    fake_pm = _FakePhysicalPM5020()
    assert not hasattr(fake_ct, "_is_scanning") and not hasattr(fake_ct, "is_scanning")
    sync_10 = synthetic_ct400_sync_text(first_index=2, point_count=11, start_nm=1545.0, stop_nm=1555.0)
    contract_coord = _AbstractSynchronizedCoordinator(
        fake_ct,
        fake_pm,
        lambda: sync_10,
        settings=SimulatedSyncSettings(speed_nm_s=35),
    )
    contract_cap = contract_coord.run()
    assert contract_events == [
        "ct.cmd_laser(DISABLE)",
        "ct.set_laser(speed=35)",
        "ct.set_sampling_res(50)",
        "ct.set_detector_array",
        "ct.set_scan",
        "pm.configure_burst",
        "pm.start_burst",
        "ct.ext_sync(ENABLE)",
        "ct.start_scan",
        "ct.scan_wait_end",
        "ct.get_data_points",
        "pm.retrieve_burst",
        "ct.ext_sync(DISABLE)",
        "ct.cmd_laser(DISABLE)",
    ]
    assert contract_cap.timing_qualified is False and contract_cap.simulated is False
    assert not contract_coord.quarantine_required

    # Final laser-disable cleanup failure must fail run and flag quarantine_required,
    # even when run() is invoked inside an enclosing caller's except block (Defect #3).
    failing_disable_coord = _AbstractSynchronizedCoordinator(
        _FakePhysicalCT400(fail_final_disable=True),
        _FakePhysicalPM5020(),
        lambda: sync_10,
    )
    try:
        raise RuntimeError("outer unrelated context")
    except RuntimeError:
        with pytest.raises(SynchronizedAcquisitionError, match="DISABLE safe state"):
            failing_disable_coord.run()
    assert failing_disable_coord.quarantine_required

    # Repeated cancel() issues stop_scan() at most once, never raises from cancel(),
    # and quarantines if stop_scan() raises (Defect #2).
    stop_calls = 0
    scan_gate = threading.Event()
    scan_entered = threading.Event()

    class _FailingStopCT(_FakePhysicalCT400):
        def start_scan(self) -> None:
            scan_entered.set()

        def stop_scan(self) -> None:
            nonlocal stop_calls
            stop_calls += 1
            scan_gate.set()
            raise RuntimeError("simulated stop_scan failure")

        def scan_wait_end(self) -> ScanWaitResult:
            scan_gate.wait(timeout=2.0)
            return ScanWaitResult(0, "")

    stop_coord = _AbstractSynchronizedCoordinator(_FailingStopCT(), _FakePhysicalPM5020(), lambda: sync_10)
    stop_outcomes: list[BaseException] = []

    def _run_stop_coord() -> None:
        try:
            stop_coord.run()
        except BaseException as exc:  # noqa: BLE001
            stop_outcomes.append(exc)

    stop_thread = threading.Thread(target=_run_stop_coord)
    stop_thread.start()
    assert scan_entered.wait(timeout=2.0)
    stop_coord.cancel()
    stop_coord.cancel()
    stop_thread.join(timeout=2.0)
    assert not stop_thread.is_alive() and stop_calls == 1
    assert len(stop_outcomes) == 1 and isinstance(stop_outcomes[0], SynchronizedAcquisitionError)
    assert stop_coord.quarantine_required and "stop_scan failed" in stop_coord.quarantine_reason

    # Boolean values must be rejected in float settings fields.
    with pytest.raises(TypeError, match="not bool"):
        SimulatedSyncSettings(laser_power_mw=True)  # type: ignore[arg-type]

    # 5. Hard physical driver gate: real CT400 / TLPMXPM5020 classes are unconditionally refused.
    raw_ct400 = CT400.__new__(CT400)
    raw_pm5020 = TLPMXPM5020.__new__(TLPMXPM5020)
    with pytest.raises(TypeError, match="hard-gated off"):
        _AbstractSynchronizedCoordinator(raw_ct400, fake_pm, lambda: sync_10)
    with pytest.raises(TypeError, match="hard-gated off"):
        _AbstractSynchronizedCoordinator(fake_ct, raw_pm5020, lambda: sync_10)


def test_shg_archive_provenance_streaming_sha256_and_optional_mat(tmp_path, monkeypatch):
    ct, pm = _connected_pair(
        ct=DummyCT400(scan_duration=0),
        pm=DummyPM5020(require_external_triggers=True),
    )
    pm.configure_channel(PowerChannel.CH1, ChannelConfig(wavelength_nm=1550.0, auto_range=True))
    pm.configure_channel(
        PowerChannel.CH2,
        ChannelConfig(wavelength_nm=775.0, auto_range=False, power_range_w=1e-6, input_filter_enabled=True),
    )
    settings = SimulatedSyncSettings(
        start_nm=1545.0,
        stop_nm=1555.0,
        speed_nm_s=30,
        laser_power_mw=2.0,
        resolution_pm=50,
        detectors=(Detector.DE_1, Detector.DE_3),
        laser_input=LaserInput.LI_2,
        safe_disable_wavelength_nm=1535.0,
        safe_disable_power_mw=1.0,
    )
    capture = SimulatedSynchronizedCoordinator(ct, pm, settings=settings).run()

    # Streaming SHA-256 must never re-read written files via Path.read_bytes during archiving.
    orig_read_bytes = Path.read_bytes

    def _forbid_read_bytes(self: Path) -> bytes:
        raise AssertionError(f"archive_simulated_synchronized_capture must stream SHA-256, not read_bytes({self})")

    monkeypatch.setattr(Path, "read_bytes", _forbid_read_bytes)
    monkeypatch.setattr(archive_module, "_WRITE_CHUNK_ROWS", 64)
    monkeypatch.setattr(archive_module, "_TEXT_CHUNK_CHARS", 128)
    archive_dir = archive_simulated_synchronized_capture(capture, tmp_path / "provenance", include_mat=True)
    monkeypatch.setattr(Path, "read_bytes", orig_read_bytes)

    metadata = json.loads((archive_dir / "acquisition_metadata.json").read_text(encoding="utf-8"))
    assert metadata["timing_qualified"] is False
    assert set(metadata["files"]) == {"pm5020_raw_burst", "ct400_sync", "ct400_processed", "shg_synchronized_mat"}
    for record in metadata["files"].values():
        assert hashlib.sha256((archive_dir / record["file"]).read_bytes()).hexdigest() == record["sha256"]

    ch_cal = metadata["pm5020_channel_calibration"]
    assert ch_cal["ch1"]["calibration_wavelength_nm"] == 1550.0
    assert ch_cal["ch1"]["expected_signal_wavelength_relation"] == "lambda_fundamental"
    assert ch_cal["ch1"]["expected_signal_range_nm"] == [1545.0, 1555.0]
    assert ch_cal["ch2"]["role"] == "shg_second_harmonic"
    assert ch_cal["ch2"]["calibration_wavelength_nm"] == 775.0
    assert ch_cal["ch2"]["power_range_w"] == 1e-6 and ch_cal["ch2"]["input_filter_enabled"] is True
    assert ch_cal["ch2"]["expected_signal_wavelength_relation"] == "lambda_fundamental / 2"
    assert ch_cal["ch2"]["expected_signal_range_nm"] == [772.5, 777.5]

    trig = metadata["trigger_sync_provenance"]
    assert trig["ct400_external_synchronization_enabled"] is True
    assert trig["trigger_edge_polarity"] == "unqualified_pending_m4_bench_gate"
    assert trig["median_tick_step"] == 1000.0 and trig["max_tick_step_relative_deviation"] == 0.0
    assert trig["timing_qualified"] is False

    ct_meta = metadata["ct400_settings"]
    assert ct_meta["speed_nm_s"] == 30 and ct_meta["laser_input_name"] == "LI_2"
    assert ct_meta["safe_disable_wavelength_nm"] == 1535.0 and ct_meta["safe_disable_power_mw"] == 1.0

    # Lazy SciPy .mat verification (never imported at module top level).
    from scipy.io import loadmat

    mat = loadmat(archive_dir / "shg_synchronized.mat", squeeze_me=True)
    np.testing.assert_allclose(mat["aligned_ch2_shg_expected_wavelengths_nm"], mat["aligned_wavelengths_nm"] / 2.0)
    assert bool(mat["timing_qualified"]) is False and bool(mat["simulated"]) is True

    # Offline audit verifies streaming SHA-256 and surfaces provenance metadata.
    audit = audit_pm5020_burst_run(archive_dir)
    assert audit.shg_provenance is not None
    assert "pm5020_channel_calibration" in audit.shg_provenance
    assert audit.candidates[0].median_tick_step == 1000.0
    assert audit.candidates[0].max_tick_step_relative_deviation == 0.0

    # Non-finite CT400 data rejected cleanly without leaving partial staging artifacts.
    bad_wl = capture.ct400_wavelengths_nm.copy()
    bad_wl[0] = float("nan")
    bad_root = tmp_path / "nan_ct_data"
    with pytest.raises(ValueError, match="non-finite"):
        archive_simulated_synchronized_capture(replace(capture, ct400_wavelengths_nm=bad_wl), bad_root)
    assert not bad_root.exists()


def test_d5_freeze_float64_array_and_capture_isolation() -> None:
    """D5: caller mutations (including read-only views over writeable buffers) never alter frozen arrays."""
    from logic.io.schemas import freeze_float64_array

    # Direct freeze_float64_array contracts.
    owned_ro = np.array([1.0, 2.0, 3.0], dtype=np.float64)
    owned_ro.setflags(write=False)
    assert freeze_float64_array(owned_ro, expected_ndim=1) is owned_ro

    backing = np.array([10.0, 20.0, 30.0, 40.0], dtype=np.float64)
    ro_over_writeable = backing.view()
    ro_over_writeable.setflags(write=False)
    frozen_from_ro_view = freeze_float64_array(ro_over_writeable, copy_if_writeable=True, expected_ndim=1)
    assert frozen_from_ro_view is not ro_over_writeable and not frozen_from_ro_view.flags.writeable
    backing[0] = 999.0
    np.testing.assert_array_equal(frozen_from_ro_view, [10.0, 20.0, 30.0, 40.0])

    strided_src = np.array([1.0, 2.0, 3.0, 4.0], dtype=np.float64)
    frozen_strided = freeze_float64_array(strided_src[::2], copy_if_writeable=True, expected_ndim=1)
    strided_src[0] = -99.0
    assert frozen_strided.flags.c_contiguous and not frozen_strided.flags.writeable
    np.testing.assert_array_equal(frozen_strided, [1.0, 3.0])

    fortran_src = np.asfortranarray(np.array([[1.0, 2.0], [3.0, 4.0]], dtype=np.float64))
    frozen_fortran = freeze_float64_array(fortran_src, copy_if_writeable=True, expected_ndim=2)
    fortran_src[0, 0] = -1.0
    assert frozen_fortran.flags.c_contiguous and not frozen_fortran.flags.writeable
    np.testing.assert_array_equal(frozen_fortran, [[1.0, 2.0], [3.0, 4.0]])

    empty_src = np.empty(0, dtype=np.float64)
    frozen_empty = freeze_float64_array(empty_src, copy_if_writeable=True, expected_ndim=1)
    assert frozen_empty.shape == (0,) and not frozen_empty.flags.writeable

    # SimulatedSynchronizedCapture isolates read-only views over writeable caller arrays.
    ct, pm = _connected_pair()
    base_cap = _coordinator(ct, pm).run()
    wl_backing = base_cap.ct400_wavelengths_nm.copy()
    det_backing = base_cap.ct400_detector_data.copy()
    wl_ro_view = wl_backing.view()
    det_ro_view = det_backing.view()
    wl_ro_view.setflags(write=False)
    det_ro_view.setflags(write=False)
    isolated = replace(base_cap, ct400_wavelengths_nm=wl_ro_view, ct400_detector_data=det_ro_view)
    wl_backing[0] = -1234.0
    det_backing[0, 0] = -5678.0
    assert isolated.ct400_wavelengths_nm[0] == base_cap.ct400_wavelengths_nm[0]
    assert isolated.ct400_detector_data[0, 0] == base_cap.ct400_detector_data[0, 0]


def test_interpolate_within_sync_bounds_edge_cases_and_ulp_parity() -> None:
    """Vectorized np.interp parity, NaN-in-x bug closure, strict bounds, and Gate Q2-E flag."""
    from logic.trigger_sync_alignment import SynchronizedBurst

    # Random float parity against scalar linear interpolation within <= 2 ULP.
    rng = np.random.default_rng(20261221)
    n_knots = 64
    sx = np.sort(rng.uniform(1530.0, 1565.0, size=n_knots))
    y1 = rng.uniform(1e-6, 1e-2, size=n_knots)
    y2 = rng.uniform(1e-9, 1e-5, size=n_knots)
    synced = SynchronizedBurst(
        pulse_indices=tuple(range(n_knots)),
        buffer_indices=tuple(range(n_knots)),
        wavelengths_nm=tuple(sx.tolist()),
        timestamps_ticks=tuple(1000 + i * 100 for i in range(n_knots)),
        power_ch1_w=tuple(y1.tolist()),
        power_ch2_w=tuple(y2.tolist()),
        total_pm_samples=n_knots,
        skipped_buffer_samples=0,
        first_tick_step=100,
        min_tick_step=100,
        max_tick_step=100,
    )
    targets = (float(sx[0]), *rng.uniform(float(sx[0]), float(sx[-1]), size=100).tolist(), float(sx[-1]))
    projected = interpolate_within_sync_bounds(synced, targets)
    assert projected.timing_qualified is False
    assert projected.power_ch1_w[0] == float(y1[0]) and projected.power_ch1_w[-1] == float(y1[-1])
    for idx, x in enumerate(targets):
        pos = int(np.searchsorted(sx, x, side="left"))
        if pos == 0:
            ref = float(y1[0])
        elif sx[pos] == x:
            ref = float(y1[pos])
        else:
            frac = (x - float(sx[pos - 1])) / (float(sx[pos]) - float(sx[pos - 1]))
            ref = float(y1[pos - 1]) + frac * (float(y1[pos]) - float(y1[pos - 1]))
        assert abs(projected.power_ch1_w[idx] - ref) <= 2.0 * abs(np.spacing(ref))

    # Closing NaN-in-x bug, non-finite y, duplicate/non-monotonic x, and 0/1-length sync rejection.
    for bad_sync in (
        replace(
            synced,
            wavelengths_nm=(1550.0, float("nan"), 1552.0),
            power_ch1_w=(1.0, 2.0, 3.0),
            power_ch2_w=(1.0, 2.0, 3.0),
        ),
        replace(
            synced,
            wavelengths_nm=(1550.0, float("inf"), 1552.0),
            power_ch1_w=(1.0, 2.0, 3.0),
            power_ch2_w=(1.0, 2.0, 3.0),
        ),
        replace(
            synced,
            wavelengths_nm=(1550.0, 1551.0, 1552.0),
            power_ch1_w=(1.0, float("nan"), 3.0),
            power_ch2_w=(1.0, 2.0, 3.0),
        ),
        replace(
            synced,
            wavelengths_nm=(1550.0, 1551.0, 1552.0),
            power_ch1_w=(1.0, 2.0, 3.0),
            power_ch2_w=(1.0, float("inf"), 3.0),
        ),
        replace(
            synced, wavelengths_nm=(1550.0, 1550.0, 1552.0), power_ch1_w=(1.0, 2.0, 3.0), power_ch2_w=(1.0, 2.0, 3.0)
        ),
        replace(
            synced, wavelengths_nm=(1550.0, 1552.0, 1551.0), power_ch1_w=(1.0, 2.0, 3.0), power_ch2_w=(1.0, 2.0, 3.0)
        ),
        replace(synced, wavelengths_nm=(1550.0,), power_ch1_w=(1.0,), power_ch2_w=(1.0,)),
        replace(synced, wavelengths_nm=(), power_ch1_w=(), power_ch2_w=()),
    ):
        with pytest.raises(TriggerSyncError):
            interpolate_within_sync_bounds(bad_sync, (1550.0,))


def test_d7_columnar_audit_sha256_first_limits_and_fallback_parity(tmp_path: Path) -> None:
    """D7: SHA-256-first precedence, strict JSON, AuditLimits DoS caps, BOM, and regex fallback error parity."""
    from logic.io.schemas import AuditLimits
    from logic.trigger_sync_alignment import align_ct400_burst_columns, validate_tick_step_tolerance

    assert validate_tick_step_tolerance(None) is None
    assert validate_tick_step_tolerance(0.25) == 0.25
    summary = align_ct400_burst_columns(
        np.array([2, 3, 4], dtype=np.int64),
        np.array([1550.0, 1551.0, 1552.0], dtype=np.float64),
        np.array([1000, 1100, 1200, 1300, 1400, 1500], dtype=np.uint32),
        index_base=0,
    )
    assert summary.sample_count == 3 and summary.unmatched_prefix_samples == 2 and summary.unmatched_suffix_samples == 1
    assert summary.min_tick_step == summary.max_tick_step == 100 and summary.timing_qualified is False

    # 1. SHA-256-first precedence: tampered malformed CSV MUST fail with SHA-256 mismatch, not CSV parse error.
    tampered = _audit_fixture(tmp_path / "tampered_garbage")
    (tampered / "pm5020_raw_burst.csv").write_text("NOT EVEN A HEADER\ngarbage,row\n", encoding="utf-8")
    with pytest.raises(CaptureAuditError, match="SHA-256 mismatch"):
        audit_pm5020_burst_run(tampered)

    # 2. Strict JSON rejects NaN/Infinity/1e400 in acquisition_metadata.json.
    for token in ("NaN", "Infinity", "-Infinity", "1e400"):
        bad_json = _audit_fixture(tmp_path / f"bad_json_{token.replace('-', 'm')}")
        (bad_json / "acquisition_metadata.json").write_text(
            f'{{"schema_version":1,"run_id":"r","bad":{token}}}', encoding="utf-8"
        )
        with pytest.raises(CaptureAuditError, match=r"acquisition_metadata\.json"):
            audit_pm5020_burst_run(bad_json)

    # 3. AuditLimits DoS guards reject oversized metadata, raw CSV, sync, row counts, and line lengths.
    ok_dir = _audit_fixture(tmp_path / "dos_ok")
    for lim, match in (
        (AuditLimits(max_metadata_bytes=16), "exceeds maximum allowed"),
        (AuditLimits(max_raw_csv_bytes=32), "exceeds maximum allowed"),
        (AuditLimits(max_sync_bytes=8), "exceeds maximum allowed"),
        (AuditLimits(max_rows=5), "maximum allowed row count"),
        (AuditLimits(max_line_bytes=20), "exceeds maximum length"),
    ):
        with pytest.raises(CaptureAuditError, match=match):
            audit_pm5020_burst_run(ok_dir, limits=lim)

    # 4. Regex-rejected malformed rows fall back cleanly with exact legacy CaptureAuditError messages.
    header_line = "pm5020_buffer_index_0_based,timestamp_raw_uint32_ticks,ch1_power_W,ch2_power_W\n"
    malformed_cases = (
        ("float_idx", "0.0,1000,0.01,1e-7\n", "Nonconsecutive or invalid PM5020 buffer index at row 2"),
        ("plus_idx", "+0,1000,0.01,1e-7\n", "Nonconsecutive or invalid PM5020 buffer index at row 2"),
        ("bad_float", "0,1000,2.0abc,1e-7\n", "Malformed PM5020 raw CSV"),
        ("bad_expr", "0,1000,1+2,1e-7\n", "Malformed PM5020 raw CSV"),
        ("u32_over", "0,4294967296,0.01,1e-7\n", "unsigned 32-bit"),
        ("u32_11dig", "0,10000000000,0.01,1e-7\n", "unsigned 32-bit"),
        ("empty_rows", "", "at least one sample"),
    )
    for case_name, body, expected_msg in malformed_cases:
        cdir = _audit_fixture(tmp_path / f"mal_{case_name}")
        raw = cdir / "pm5020_raw_burst.csv"
        raw.write_text(header_line + body, encoding="utf-8")
        _mutate_metadata(
            cdir,
            lambda m, r=raw: m["files"]["pm5020_raw_burst"].__setitem__(
                "sha256", hashlib.sha256(r.read_bytes()).hexdigest()
            ),
        )
        with pytest.raises(CaptureAuditError, match=expected_msg):
            audit_pm5020_burst_run(cdir)

    # 5. Quoted CSV rows, BOM headers, and commented sync files succeed identically via strict fallback.
    fallback_ok = _audit_fixture(tmp_path / "fallback_ok", indices=(0, 1, 2), samples=4)
    raw_fb = fallback_ok / "pm5020_raw_burst.csv"
    raw_fb.write_bytes(
        b"\xef\xbb\xbf"
        + (
            header_line
            + '"0","1000","0.01","1e-7"\n'
            + '"1","1100","0.011","2e-7"\n'
            + '"2","1200","0.012","3e-7"\n'
            + '"3","1300","0.013","4e-7"\n'
        ).encode("utf-8")
    )
    sync_fb = fallback_ok / "sync_wavelength.txt"
    sync_fb.write_bytes(b"\xef\xbb\xbf# comment line\n\n0 1550.0\n1 1550.5\n2 1551.0\n")
    _mutate_metadata(
        fallback_ok,
        lambda m: (
            m["files"]["pm5020_raw_burst"].__setitem__("sha256", hashlib.sha256(raw_fb.read_bytes()).hexdigest()),
            m["files"]["ct400_sync"].__setitem__("sha256", hashlib.sha256(sync_fb.read_bytes()).hexdigest()),
        ),
    )
    audited = audit_pm5020_burst_run(fallback_ok)
    assert audited.pm5020_samples == 4 and audited.ct400_pulses == 3 and audited.candidates[0].structurally_valid
