"""Transactional archival of simulated M4-E1/M4-E2B coordinated acquisitions.

All data retain native units. Exports are explicitly simulated and timing-
unqualified; this writer never opens instrument drivers or changes lasers.
Writes stream SHA-256 digests on the fly without re-reading archived files and
keep NumPy float64 arrays unboxed end-to-end.
"""

from __future__ import annotations

import hashlib
import io
import os
import shutil
import tempfile
from pathlib import Path
from uuid import uuid4

import numpy as np

from hardware.pm5020_types import BurstAcquisitionConfig, ChannelConfig, PowerChannel
from logic.io.atomic_io import StreamingSha256Writer
from logic.io.encoding import dumps_strict_json, format_utc_iso
from logic.io.schemas import CSV_FLOAT_FORMAT, FILE_BUFFER_BYTES, require_aware_utc
from logic.sync_types import SimulatedSynchronizedCapture

_PM_HEADER = (
    "pm5020_buffer_index_0_based",
    "timestamp_raw_uint32_ticks",
    "ch1_power_W",
    "ch2_power_W",
)
_WRITE_CHUNK_ROWS = 8_192
_TEXT_CHUNK_CHARS = 262_144


def _write_pm5020_raw_burst_csv(path: Path, capture: SimulatedSynchronizedCapture) -> str:
    """Write PM5020 raw uint32-tick burst CSV in chunks while streaming SHA-256."""
    ticks = capture.pm_burst.timestamps_ticks
    ch1 = capture.pm_burst.power_ch1_w
    ch2 = capture.pm_burst.power_ch2_w
    total = len(ticks)
    row_fmt = f"%d,%d,{CSV_FLOAT_FORMAT},{CSV_FLOAT_FORMAT}"
    with path.open("wb", buffering=FILE_BUFFER_BYTES) as raw:
        stream = StreamingSha256Writer(raw)
        stream.write_text(",".join(_PM_HEADER) + "\n")
        for start in range(0, total, _WRITE_CHUNK_ROWS):
            end = min(start + _WRITE_CHUNK_ROWS, total)
            chunk = "\n".join(
                map(
                    row_fmt.__mod__,
                    zip(range(start, end), ticks[start:end], ch1[start:end], ch2[start:end], strict=True),
                )
            )
            stream.write_text(chunk + "\n")
        return stream.flush_and_fsync(os_module=os)


def _write_sync_text(path: Path, sync_text: str) -> str:
    """Write CT400 sync text in chunks while streaming SHA-256."""
    with path.open("wb", buffering=FILE_BUFFER_BYTES) as raw:
        stream = StreamingSha256Writer(raw)
        for start in range(0, len(sync_text), _TEXT_CHUNK_CHARS):
            stream.write_text(sync_text[start : start + _TEXT_CHUNK_CHARS])
        return stream.flush_and_fsync(os_module=os)


def _write_ct400_processed_csv(
    path: Path,
    wavelengths: np.ndarray,
    detector_data: np.ndarray,
    detector_ids: list[int],
) -> str:
    """Write CT400 processed float64 NumPy arrays in chunks while streaming SHA-256."""
    total = int(wavelengths.shape[0])
    n_det = int(detector_data.shape[0])
    row_fmt = ",".join([CSV_FLOAT_FORMAT] * (1 + n_det))
    header = "wavelength_nm," + ",".join(f"det{index}_vendor_native" for index in detector_ids) + "\n"
    with path.open("wb", buffering=FILE_BUFFER_BYTES) as raw:
        stream = StreamingSha256Writer(raw)
        stream.write_text(header)
        for start in range(0, total, _WRITE_CHUNK_ROWS):
            end = min(start + _WRITE_CHUNK_ROWS, total)
            wl_chunk = wavelengths[start:end].tolist()
            det_chunks = [detector_data[row, start:end].tolist() for row in range(n_det)]
            chunk = "\n".join(map(row_fmt.__mod__, zip(wl_chunk, *det_chunks, strict=True)))
            stream.write_text(chunk + "\n")
        return stream.flush_and_fsync(os_module=os)


def _write_optional_mat(
    path: Path,
    capture: SimulatedSynchronizedCapture,
    wavelengths: np.ndarray,
    detector_data: np.ndarray,
    detector_ids: list[int],
) -> str:
    """Stream optional MATLAB .mat bundle directly to staged file and digest without BytesIO."""
    from scipy.io import savemat

    aligned_wl = np.asarray(capture.aligned.wavelengths_nm, dtype=np.float64)
    mat_payload: dict[str, object] = {
        "ct400_wavelengths_nm": wavelengths,
        "ct400_detector_data": detector_data,
        "ct400_detector_ids": np.asarray(detector_ids, dtype=np.int32),
        "pm5020_timestamps_ticks": np.asarray(capture.pm_burst.timestamps_ticks, dtype=np.uint32),
        "pm5020_power_ch1_w": np.asarray(capture.pm_burst.power_ch1_w, dtype=np.float64),
        "pm5020_power_ch2_w": np.asarray(capture.pm_burst.power_ch2_w, dtype=np.float64),
        "aligned_buffer_indices": np.asarray(capture.aligned.buffer_indices, dtype=np.int64),
        "aligned_wavelengths_nm": aligned_wl,
        "aligned_ch2_shg_expected_wavelengths_nm": aligned_wl / 2.0,
        "aligned_power_ch1_w": np.asarray(capture.aligned.power_ch1_w, dtype=np.float64),
        "aligned_power_ch2_w": np.asarray(capture.aligned.power_ch2_w, dtype=np.float64),
        "simulated": np.bool_(True),
        "timing_qualified": np.bool_(False),
    }
    with path.open("w+b", buffering=FILE_BUFFER_BYTES) as raw:
        savemat(raw, mat_payload, do_compression=True)
        raw.flush()
        os.fsync(raw.fileno())
        raw.seek(0)
        assert isinstance(raw, io.BufferedRandom)
        return hashlib.file_digest(raw, "sha256").hexdigest()


def _channel_calibration_record(
    *,
    role: str,
    config: ChannelConfig | None,
    expected_relation: str,
    expected_range_nm: list[float],
) -> dict[str, object]:
    return {
        "role": role,
        "calibration_wavelength_nm": config.wavelength_nm if config is not None else None,
        "auto_range": config.auto_range if config is not None else None,
        "power_range_w": config.power_range_w if config is not None else None,
        "input_filter_enabled": config.input_filter_enabled if config is not None else None,
        "expected_signal_wavelength_relation": expected_relation,
        "expected_signal_range_nm": expected_range_nm,
    }


def _validate_and_extract_ct400_processed(
    capture: SimulatedSynchronizedCapture,
    milestone: str,
) -> tuple[list[int], np.ndarray, np.ndarray]:
    if milestone not in {"M4-E1", "M4-E2B"}:
        raise ValueError("Unknown simulator-only M4 milestone")
    if not capture.simulated or capture.timing_qualified or capture.aligned.timing_qualified:
        raise ValueError("M4-E1 archive supports simulated, timing-unqualified captures only")
    require_aware_utc(capture.completed_at_utc, field_name="completed_at_utc")

    detector_ids = [detector.value for detector in capture.settings.detectors]
    wavelengths = np.asarray(capture.ct400_wavelengths_nm, dtype=np.float64)
    detector_data = np.asarray(capture.ct400_detector_data, dtype=np.float64)
    if wavelengths.ndim != 1 or wavelengths.size == 0:
        raise ValueError("Cannot archive an empty CT400 processed scan")
    if detector_data.ndim != 2 or detector_data.shape[0] != len(detector_ids):
        raise ValueError("CT400 processed detector count mismatch")
    if detector_data.shape[1] != wavelengths.size:
        raise ValueError("CT400 processed data lengths are inconsistent")
    if not bool(np.all(np.isfinite(wavelengths))) or not bool(np.all(np.isfinite(detector_data))):
        raise ValueError("CT400 processed data contains non-finite values")
    return detector_ids, wavelengths, detector_data


def _build_archive_metadata(
    capture: SimulatedSynchronizedCapture,
    *,
    milestone: str,
    run_id: str,
    detector_ids: list[int],
    processed_points: int,
    file_records: dict[str, dict[str, str]],
) -> dict[str, object]:
    settings = capture.settings
    burst_cfg = capture.burst_config or BurstAcquisitionConfig()
    channel_map = dict(capture.pm5020_channel_configs)
    completed_at_utc = format_utc_iso(capture.completed_at_utc, use_z_suffix=True)
    return {
        "schema_version": 1,
        "milestone": milestone,
        "run_id": run_id,
        "simulated": True,
        "timing_qualified": False,
        "pm5020_backend": "DummyPM5020",
        "ct400_backend": "DummyCT400",
        "pm5020_timestamp_unit": "native_uint32_ticks_unqualified",
        "pm5020_power_unit": "W",
        "ct400_processed_detector_unit": "vendor_native_unqualified",
        "index_base": capture.index_base,
        "index_base_status": "manufacturer_supported_provisional_cross_instrument",
        "completed_at_utc": completed_at_utc,
        "ct400_scan_result_code": capture.status.raw_code,
        "ct400_scan_result_kind": capture.status.kind.name,
        "ct400_scan_message": capture.status.error_message,
        "ct400_settings": {
            "start_nm": settings.start_nm,
            "stop_nm": settings.stop_nm,
            "speed_nm_s": settings.speed_nm_s,
            "laser_power_mw": settings.laser_power_mw,
            "resolution_pm": settings.resolution_pm,
            "detectors": detector_ids,
            "laser_input": int(settings.laser_input.value),
            "laser_input_name": settings.laser_input.name,
            "gpib_address": settings.gpib_address,
            "laser_type": settings.laser_type.name,
            "laser_min_wavelength_nm": settings.effective_laser_min_wavelength_nm,
            "laser_max_wavelength_nm": settings.effective_laser_max_wavelength_nm,
            "safe_disable_wavelength_nm": settings.effective_disable_wavelength_nm,
            "safe_disable_power_mw": settings.effective_disable_power_mw,
        },
        "pm5020_burst_config": {
            "channels": [channel.value for channel in burst_cfg.channels],
            "trigger_source": burst_cfg.trigger_source,
            "initial_delay_counts": burst_cfg.initial_delay_counts,
            "samples_per_trigger": burst_cfg.samples_per_trigger,
            "averaging_count": burst_cfg.averaging_count,
            "max_samples": burst_cfg.max_samples,
            "chunk_size": burst_cfg.chunk_size,
        },
        "pm5020_channel_calibration": {
            "ch1": _channel_calibration_record(
                role="fundamental",
                config=channel_map.get(PowerChannel.CH1),
                expected_relation="lambda_fundamental",
                expected_range_nm=[settings.start_nm, settings.stop_nm],
            ),
            "ch2": _channel_calibration_record(
                role="shg_second_harmonic",
                config=channel_map.get(PowerChannel.CH2),
                expected_relation="lambda_fundamental / 2",
                expected_range_nm=[settings.start_nm / 2.0, settings.stop_nm / 2.0],
            ),
        },
        "trigger_sync_provenance": {
            "ct400_external_synchronization_enabled": True,
            "trigger_edge_polarity": "unqualified_pending_m4_bench_gate",
            "pm5020_trigger_source": burst_cfg.trigger_source,
            "pm5020_samples_per_trigger": burst_cfg.samples_per_trigger,
            "pm5020_initial_delay_counts": burst_cfg.initial_delay_counts,
            "aligned_sample_count": capture.aligned.sample_count,
            "skipped_buffer_samples": capture.aligned.skipped_buffer_samples,
            "first_tick_step": capture.aligned.first_tick_step,
            "min_tick_step": capture.aligned.min_tick_step,
            "max_tick_step": capture.aligned.max_tick_step,
            "median_tick_step": capture.aligned.median_tick_step,
            "max_tick_step_relative_deviation": capture.aligned.max_tick_step_relative_deviation,
            "tick_step_relative_tolerance": capture.tick_step_relative_tolerance,
            "timing_qualified": False,
        },
        "pm5020_reported_burst_samples": capture.pm_burst.sample_count,
        "ct400_synchronization_pulses": len(capture.pulses),
        "ct400_processed_points": processed_points,
        "files": file_records,
    }


def archive_simulated_synchronized_capture(
    capture: SimulatedSynchronizedCapture,
    destination_root: str | Path,
    *,
    milestone: str = "M4-E1",
    include_mat: bool = False,
) -> Path:
    """Write an immutable, checksum-linked run directory; never overwrite.

    A temporary sibling is populated first, then renamed into the selected
    root. Interrupted/failed preparation is removed without leaving a
    plausible completed run. Save the processed CT400 data independently of
    the original PM5020 native-rate samples.
    """
    detector_ids, wavelengths, detector_data = _validate_and_extract_ct400_processed(capture, milestone)

    root = Path(destination_root)
    root.mkdir(parents=True, exist_ok=True)
    if not root.is_dir():
        raise NotADirectoryError(str(root))
    run_id = f"sim_{milestone.lower().replace('-', '')}_{uuid4().hex}"
    target = root / run_id
    stage = Path(tempfile.mkdtemp(prefix=".m4e1_staging_", dir=root))
    try:
        raw_path = stage / "pm5020_raw_burst.csv"
        raw_sha = _write_pm5020_raw_burst_csv(raw_path, capture)

        sync_path = stage / "sync_wavelength.txt"
        sync_sha = _write_sync_text(sync_path, capture.sync_text)

        processed_path = stage / "ct400_processed.csv"
        processed_sha = _write_ct400_processed_csv(processed_path, wavelengths, detector_data, detector_ids)

        file_records: dict[str, dict[str, str]] = {
            "pm5020_raw_burst": {"file": raw_path.name, "sha256": raw_sha},
            "ct400_sync": {"file": sync_path.name, "sha256": sync_sha},
            "ct400_processed": {"file": processed_path.name, "sha256": processed_sha},
        }
        if include_mat:
            mat_path = stage / "shg_synchronized.mat"
            mat_sha = _write_optional_mat(mat_path, capture, wavelengths, detector_data, detector_ids)
            file_records["shg_synchronized_mat"] = {"file": mat_path.name, "sha256": mat_sha}

        metadata = _build_archive_metadata(
            capture,
            milestone=milestone,
            run_id=run_id,
            detector_ids=detector_ids,
            processed_points=int(wavelengths.size),
            file_records=file_records,
        )
        metadata_path = stage / "acquisition_metadata.json"
        metadata_json = dumps_strict_json(metadata, indent=2, sort_keys=True, ensure_ascii=True) + "\n"
        with metadata_path.open("wb", buffering=FILE_BUFFER_BYTES) as handle:
            writer = StreamingSha256Writer(handle)
            writer.write_text(metadata_json)
            writer.flush_and_fsync(os_module=os)
        if target.exists():
            raise FileExistsError(str(target))
        os.rename(stage, target)
        return target
    finally:
        if stage.exists():
            shutil.rmtree(stage)
