"""Consolidated read-only Vimba X camera streaming and post-run settings diagnostics.

Supports two read-only operational modes (neither writes camera features or saves images):
  1. Bounded streaming check (`--camera top|side --camera-id <ID>`): verifies passive
     free-running settings (AcquisitionMode=Continuous, TriggerMode=Off) and captures
     10 complete frames within 15s, verifying frame requeue and clean SDK shutdown.
  2. Post-run settings snapshot (`--postrun-check --camera-id <ID>[=LABEL] ...`):
     opens each specified camera sequentially without streaming and compares read-only
     features + Gamma against recorded laboratory baseline profiles.
"""

from __future__ import annotations

import argparse
import math
import os
import sys
import threading
import time
from collections.abc import Generator
from contextlib import contextmanager
from importlib.metadata import version
from itertools import pairwise
from pathlib import Path
from typing import Any

if __package__ in {None, ""}:
    _repo_root = str(Path(__file__).resolve().parents[2])
    if _repo_root not in sys.path:
        sys.path.insert(0, _repo_root)

from tools._common.vmbpy_runtime import (
    display_feature_text,
    display_feature_value,
    import_vmbpy,
    parse_camera_spec,
)

TARGET_COMPLETE_FRAMES = 10
MAX_ACQUISITION_SECONDS = 15.0
FRAME_BUFFER_COUNT = 5
DISCOVERY_WAIT_SECONDS = 10.0
FRAME_RATE_TOLERANCE = 0.01

APPROVED_CAMERA_IDS: dict[str, str | None] = {
    "top": None,
    "side": None,
}
APPROVED_CAMERA_ID_ENVS: dict[str, str] = {
    "top": "IOPANEL_TOP_CAMERA_ID",
    "side": "IOPANEL_SIDE_CAMERA_ID",
}
CAMERA_LABELS: dict[str, str] = {
    "top": "Top",
    "side": "Side",
}

BASELINE_PROFILES: dict[str, dict[str, object]] = {
    "Top": {
        "AcquisitionMode": "Continuous",
        "TriggerMode": "Off",
        "Exposure": 16955.0,
        "Gain": 30.0,
        "PixelFormat": "Mono8",
        "Width": 1292,
        "Height": 964,
        "FrameRate": 30.335204,
        "ExposureAuto": "Off",
        "GainAuto": "Off",
    },
    "Side": {
        "AcquisitionMode": "Continuous",
        "TriggerMode": "Off",
        "Exposure": 6180.0,
        "Gain": 30.0,
        "PixelFormat": "Mono8",
        "Width": 1292,
        "Height": 964,
        "FrameRate": 30.335,
    },
}

FEATURES: dict[str, tuple[str, ...]] = {
    "AcquisitionMode": ("AcquisitionMode",),
    "TriggerMode": ("TriggerMode",),
    "Exposure": ("ExposureTime", "ExposureTimeAbs"),
    "Gain": ("Gain", "GainRaw"),
    "PixelFormat": ("PixelFormat",),
    "Width": ("Width",),
    "Height": ("Height",),
    "FrameRate": ("AcquisitionFrameRate", "AcquisitionFrameRateAbs"),
    "ExposureAuto": ("ExposureAuto",),
    "GainAuto": ("GainAuto",),
}


def read_feature(camera: Any, candidates: tuple[str, ...]) -> tuple[str | None, Any, str | None]:
    """Return ``(feature_name, value, error)`` using SDK feature reads only."""
    errors: list[str] = []
    for name in candidates:
        try:
            feature = camera.get_feature_by_name(name)
        except Exception as exc:  # noqa: BLE001 - Diagnostic probe captures vendor API failures across SDK versions.
            errors.append(f"{name}: {type(exc).__name__}: {exc}")
            continue
        try:
            if not feature.is_readable():
                errors.append(f"{name}: not readable")
                continue
            return name, feature.get(), None
        except Exception as exc:  # noqa: BLE001 - Diagnostic probe captures vendor API failures across SDK versions.
            errors.append(f"{name}: {type(exc).__name__}: {exc}")
    return None, None, "; ".join(errors) or "feature unavailable"


def display_value(value: Any) -> str:
    return display_feature_text(value)


def compare_value(label: str, current: Any, baseline: Any) -> str:
    if baseline is None:
        return "NO BASELINE"
    if current is None:
        return "UNAVAILABLE"
    try:
        current_number = float(current)
        baseline_number = float(baseline)
    except (TypeError, ValueError):
        return "MATCH" if str(current).casefold() == str(baseline).casefold() else "DIFF"
    tolerance = FRAME_RATE_TOLERANCE if label == "FrameRate" else 1e-6
    return "MATCH" if abs(current_number - baseline_number) <= tolerance else "DIFF"


@contextmanager
def managed_context(resource: Any, result: dict[str, Any], closed_key: str, label: str) -> Generator[Any, None, None]:
    """Make SDK context cleanup explicit and report failures during exit."""
    resource.__enter__()
    try:
        yield resource
    finally:
        try:
            resource.__exit__(*sys.exc_info())
        except Exception as exc:
            result["cleanup_errors"].append(f"{label} context exit: {type(exc).__name__}: {exc}")
            raise
        else:
            result[closed_key] = True


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--camera",
        choices=("top", "side"),
        default=None,
        help="Camera role for bounded streaming diagnostic (enforces optional IOPANEL_{TOP,SIDE}_CAMERA_ID).",
    )
    parser.add_argument(
        "--postrun-check",
        action="store_true",
        help="Run read-only post-run settings snapshot without streaming (replaces legacy vimba_b4_postrun_settings).",
    )
    parser.add_argument(
        "--camera-id",
        required=True,
        action="extend",
        nargs="+",
        metavar="CAMERA_ID[=LABEL]",
        help=(
            "Exact camera ID (one ID for stream check; one or more CAMERA_ID or CAMERA_ID=LABEL "
            "specs with --postrun-check)."
        ),
    )
    parser.add_argument(
        "--discovery-wait",
        type=float,
        default=None,
        help="Seconds to wait for Vimba X discovery before opening cameras.",
    )
    return parser


def run_stream_diagnostic(
    camera_id: str,
    camera_label: str,
    *,
    approved_camera_id: str | None = None,
    approved_camera_id_env: str | None = None,
    discovery_wait: float | None = None,
    parser: argparse.ArgumentParser | None = None,
) -> int:
    """Execute bounded read-only-settings streaming check on one explicitly approved camera."""
    clean_id = camera_id.strip()
    if not clean_id:
        if parser is not None:
            parser.error("--camera-id must be non-empty")
        raise ValueError("--camera-id must be non-empty")
    expected_camera_id = approved_camera_id
    if not expected_camera_id and approved_camera_id_env:
        expected_camera_id = os.environ.get(approved_camera_id_env, "").strip() or None
    if expected_camera_id and clean_id != expected_camera_id:
        message = f"this script is restricted to {expected_camera_id}"
        if parser is not None:
            parser.error(message)
        raise ValueError(message)
    if not math.isfinite(MAX_ACQUISITION_SECONDS) or MAX_ACQUISITION_SECONDS < 0:
        raise ValueError(f"MAX_ACQUISITION_SECONDS must be finite and non-negative, got {MAX_ACQUISITION_SECONDS!r}")
    wait_seconds = DISCOVERY_WAIT_SECONDS if discovery_wait is None else discovery_wait
    if not math.isfinite(wait_seconds) or wait_seconds < 0:
        raise ValueError(f"DISCOVERY_WAIT_SECONDS must be finite and non-negative, got {wait_seconds!r}")

    # Import NumPy and the native SDK only after CLI validation succeeds.
    import numpy as np

    vmbpy = import_vmbpy()
    frame_status_enum = vmbpy.FrameStatus
    vmb_system_cls = vmbpy.VmbSystem

    print(f"Python executable: {sys.executable}")
    print(f"Python version: {sys.version.split()[0]}")
    print(f"VmbPy version: {version('vmbpy')}")
    print(f"Approved camera ID: {clean_id}")

    result: dict[str, Any] = {
        "complete_frames": [],
        "other_frames": [],
        "callback_errors": [],
        "cleanup_errors": [],
        "camera_context_closed": False,
        "system_context_closed": False,
        "stream_stop_attempted": False,
        "stream_stopped": False,
        "stream_start_attempted": False,
        "settings": {},
        "stop_reason": None,
        "fatal_error": None,
    }
    done = threading.Event()
    callback_lock = threading.Lock()
    acquisition_started_at: float | None = None

    def frame_handler(camera: Any, _stream: Any, frame: Any) -> None:
        """Record small metadata/statistics, then always requeue the SDK frame."""
        reached_target = False
        callback_failed = False
        try:
            status = frame.get_status()
            if status == frame_status_enum.Complete:
                width = frame.get_width()
                height = frame.get_height()
                pixel_format = frame.get_pixel_format()
                frame_id = frame.get_id()
                camera_timestamp = frame.get_timestamp()
                image_mean: float | None = None
                intensity_error: str | None = None
                try:
                    image = frame.as_numpy_ndarray()
                    flat = image.reshape(-1)
                    stride = max(1, flat.size // 64)
                    sample = flat[::stride][:64]
                    if sample.size:
                        image_mean = float(np.mean(sample, dtype=np.float64))
                except Exception as exc:  # noqa: BLE001 - Diagnostic probe captures vendor API failures.
                    intensity_error = f"{type(exc).__name__}: {exc}"

                started = acquisition_started_at
                arrival_seconds = (time.monotonic() - started) if started is not None else 0.0
                record = {
                    "status": display_value(status),
                    "width": width,
                    "height": height,
                    "pixel_format": display_value(pixel_format),
                    "frame_id": frame_id,
                    "camera_timestamp": camera_timestamp,
                    "arrival_seconds": arrival_seconds,
                    "sample_mean_intensity": image_mean,
                    "intensity_error": intensity_error,
                }
                with callback_lock:
                    if len(result["complete_frames"]) < TARGET_COMPLETE_FRAMES:
                        result["complete_frames"].append(record)
                    reached_target = len(result["complete_frames"]) >= TARGET_COMPLETE_FRAMES
            else:
                with callback_lock:
                    if len(result["other_frames"]) < 10:
                        result["other_frames"].append(display_value(status))
        except Exception as exc:  # noqa: BLE001 - Diagnostic probe captures vendor API failures.
            with callback_lock:
                result["callback_errors"].append(f"frame callback: {type(exc).__name__}: {exc}")
            callback_failed = True
        finally:
            try:
                camera.queue_frame(frame)
            except Exception as exc:  # noqa: BLE001 - Diagnostic probe captures vendor API failures.
                with callback_lock:
                    result["callback_errors"].append(f"frame requeue: {type(exc).__name__}: {exc}")
                callback_failed = True
            if reached_target or callback_failed:
                done.set()

    try:
        with managed_context(vmb_system_cls.get_instance(), result, "system_context_closed", "VmbSystem") as vmb:
            print(f"Vimba runtime: {vmb.get_version()}")
            print(f"Waiting {wait_seconds:g}s for camera discovery...")
            time.sleep(wait_seconds)
            try:
                camera = vmb.get_camera_by_id(clean_id)
                if camera.get_id() != clean_id:
                    raise RuntimeError("SDK returned a camera with a different ID")
                print(f"Selected target identity: {camera.get_id()} / {camera.get_model()}")

                with managed_context(camera, result, "camera_context_closed", "Camera"):
                    for label, candidates in FEATURES.items():
                        name, value, error = read_feature(camera, candidates)
                        result["settings"][label] = {
                            "feature": name,
                            "value": display_value(value) if error is None else None,
                            "read_error": error,
                        }
                        print(
                            f"Current {label}: "
                            f"{display_value(value) if error is None else 'UNAVAILABLE'}"
                            + (f" ({error})" if error else "")
                        )

                    mode = result["settings"]["AcquisitionMode"]["value"]
                    trigger = result["settings"]["TriggerMode"]["value"]
                    if mode is None or trigger is None:
                        result["stop_reason"] = (
                            "Could not verify AcquisitionMode and TriggerMode; streaming was not started."
                        )
                    elif mode.casefold() != "continuous" or trigger.casefold() != "off":
                        result["stop_reason"] = (
                            "Existing settings are not passive free-running "
                            "(requires AcquisitionMode=Continuous and TriggerMode=Off); "
                            "no features were changed."
                        )

                    if result["stop_reason"] is None:
                        acquisition_started_at = time.monotonic()
                        deadline = acquisition_started_at + MAX_ACQUISITION_SECONDS
                        result["stream_start_attempted"] = True
                        try:
                            camera.start_streaming(
                                handler=frame_handler,
                                buffer_count=FRAME_BUFFER_COUNT,
                            )
                            done.wait(max(0.0, deadline - time.monotonic()))
                        finally:
                            result["stream_stop_attempted"] = True
                            try:
                                camera.stop_streaming()
                                result["stream_stopped"] = True
                            except Exception as exc:  # noqa: BLE001 - Diagnostic probe captures vendor API failures.
                                result["cleanup_errors"].append(f"stop_streaming: {type(exc).__name__}: {exc}")
                    else:
                        print(result["stop_reason"])

            except Exception as exc:  # noqa: BLE001 - Diagnostic probe captures vendor API failures.
                result["fatal_error"] = f"{type(exc).__name__}: {exc}"
                print(f"Camera test error: {result['fatal_error']}", file=sys.stderr)
    except Exception as exc:  # noqa: BLE001 - Diagnostic probe captures vendor API failures.
        result["fatal_error"] = f"{type(exc).__name__}: {exc}"
        print(f"VmbSystem/cleanup error: {result['fatal_error']}", file=sys.stderr)

    frames = result["complete_frames"]
    print(f"Complete frames: {len(frames)} / {TARGET_COMPLETE_FRAMES}")
    for index, frame in enumerate(frames, start=1):
        print(f"Frame {index}: {frame}")
    arrival_times = [frame["arrival_seconds"] for frame in frames]
    distinct_arrivals = len(arrival_times) == len(set(arrival_times)) and all(
        earlier < later for earlier, later in pairwise(arrival_times)
    )
    frame_ids = [frame["frame_id"] for frame in frames if frame["frame_id"] is not None]
    distinct_frame_ids = len(frame_ids) == len(set(frame_ids))
    within_deadline = all(frame["arrival_seconds"] <= MAX_ACQUISITION_SECONDS for frame in frames)
    print(f"Distinct increasing arrival times: {distinct_arrivals}")
    print(f"Distinct SDK frame IDs when available: {distinct_frame_ids}")
    print(f"All recorded frames arrived within {MAX_ACQUISITION_SECONDS}s: {within_deadline}")
    print(f"Non-complete frame statuses: {result['other_frames']}")
    print(f"Callback/requeue errors: {result['callback_errors']}")
    print(f"Stream stop attempted: {result['stream_stop_attempted']}")
    print(f"Stream stopped normally: {result['stream_stopped']}")
    print(f"Camera context closed normally: {result['camera_context_closed']}")
    print(f"VmbSystem context closed normally: {result['system_context_closed']}")
    print(f"Cleanup errors: {result['cleanup_errors']}")
    if result["fatal_error"]:
        print(f"Fatal error: {result['fatal_error']}")

    if result["stop_reason"]:
        print("RESULT: NOT RUN — existing camera settings were unsuitable or unavailable")
        return 2
    if result["fatal_error"] or result["cleanup_errors"] or result["callback_errors"]:
        print("RESULT: FAIL")
        return 1
    if (
        result["stream_stopped"]
        and result["camera_context_closed"]
        and result["system_context_closed"]
        and len(frames) == TARGET_COMPLETE_FRAMES
        and distinct_arrivals
        and distinct_frame_ids
        and within_deadline
    ):
        print(f"RESULT: PASS — {camera_label} camera streaming path only")
        return 0
    print("RESULT: FAIL — frame target or normal cleanup not achieved")
    return 1


def run_postrun_check(camera_specs: list[tuple[str, str]], *, discovery_wait: float) -> int:
    """Read-only post-run camera feature snapshot compared against recorded baselines."""
    vmbpy = import_vmbpy()
    vmb_system_cls = vmbpy.VmbSystem

    print(f"Python executable: {sys.executable}")
    print(f"Python version: {sys.version.split()[0]}")
    print(f"VmbPy version: {version('vmbpy')}")
    errors: list[str] = []
    try:
        with vmb_system_cls.get_instance() as vmb:
            print(f"Vimba runtime: {vmb.get_version()}")
            print(f"Discovery wait: {discovery_wait:g}s")
            time.sleep(discovery_wait)

            for camera_id, camera_name in camera_specs:
                baseline_map = BASELINE_PROFILES.get(camera_name, {})
                try:
                    camera = vmb.get_camera_by_id(camera_id)
                    if camera.get_id() != camera_id:
                        raise RuntimeError(f"Expected {camera_id}, SDK returned {camera.get_id()}")
                    print(f"\n{camera_name} ({camera_id})")
                    with camera:
                        for label, candidates in FEATURES.items():
                            _name, raw_value, error = read_feature(camera, candidates)
                            current = display_feature_value(raw_value) if error is None else None
                            baseline = baseline_map.get(label)
                            status = compare_value(label, current, baseline)
                            print(
                                f"{label}: current={current!r}; "
                                f"baseline={baseline!r}; comparison={status}"
                                + (f"; read error={error}" if error else "")
                            )

                        try:
                            gamma: Any = camera.get_feature_by_name("Gamma")
                            if not gamma.is_readable():
                                raise RuntimeError("Gamma is not readable")
                            gamma_value = gamma.get()
                            gamma_range = gamma.get_range()
                            gamma_writable = gamma.is_writeable()
                            print(
                                f"Gamma: current={gamma_value!r}; "
                                "baseline=NOT RECORDED; supported range="
                                f"{gamma_range!r}; writable={gamma_writable}"
                            )
                        except Exception as exc:  # noqa: BLE001 - Diagnostic probe captures vendor API failures.
                            errors.append(f"{camera_name} Gamma: {type(exc).__name__}: {exc}")
                            print(f"ERROR: {errors[-1]}", file=sys.stderr)
                except Exception as exc:  # noqa: BLE001 - Diagnostic probe captures vendor API failures.
                    errors.append(f"{camera_name} ({camera_id}): {type(exc).__name__}: {exc}")
                    print(f"ERROR: {errors[-1]}", file=sys.stderr)
    except Exception as exc:  # noqa: BLE001 - Diagnostic probe captures vendor API failures.
        errors.append(f"VmbSystem/cleanup: {type(exc).__name__}: {exc}")
        print(f"ERROR: {errors[-1]}", file=sys.stderr)

    print(f"Errors: {errors}")
    return 1 if errors else 0


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.discovery_wait is not None and (not math.isfinite(args.discovery_wait) or args.discovery_wait < 0):
        parser.error("--discovery-wait must be finite and non-negative")

    if args.postrun_check:
        if args.camera is not None:
            parser.error("--camera cannot be combined with --postrun-check")
        specs: list[tuple[str, str]] = []
        seen_ids: set[str] = set()
        for raw_spec in args.camera_id:
            try:
                camera_id, label = parse_camera_spec(raw_spec)
            except argparse.ArgumentTypeError as exc:
                parser.error(str(exc))
            if camera_id in seen_ids:
                parser.error(f"duplicate --camera-id: {camera_id}")
            seen_ids.add(camera_id)
            specs.append((camera_id, label))
        wait = DISCOVERY_WAIT_SECONDS if args.discovery_wait is None else args.discovery_wait
        return run_postrun_check(specs, discovery_wait=wait)

    if len(args.camera_id) != 1:
        parser.error("stream diagnostic accepts exactly one --camera-id (use --postrun-check for multiple cameras)")
    role = args.camera
    camera_label = CAMERA_LABELS.get(role, "Camera") if role is not None else "Camera"
    approved_id = APPROVED_CAMERA_IDS.get(role) if role is not None else None
    approved_env = APPROVED_CAMERA_ID_ENVS.get(role) if role is not None else None
    return run_stream_diagnostic(
        args.camera_id[0],
        camera_label,
        approved_camera_id=approved_id,
        approved_camera_id_env=approved_env,
        discovery_wait=args.discovery_wait,
        parser=parser,
    )


if __name__ == "__main__":
    raise SystemExit(main())
