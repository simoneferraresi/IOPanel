"""Read-only post-run settings snapshot for explicitly specified IOPanel cameras.

Run only after separate authorization, in an ordinary Windows session with
the lab's system Python and installed Vimba X SDK. Opens only the explicitly
supplied camera IDs, one at a time. It does not stream, acquire frames, or
write any camera feature.
"""

from __future__ import annotations

import argparse
import math
import sys
import time
from importlib.metadata import version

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
FEATURES = {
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
DISCOVERY_WAIT_SECONDS = 10.0
FRAME_RATE_TOLERANCE = 0.01


def parse_camera_spec(value: str) -> tuple[str, str]:
    """Parse CAMERA_ID or CAMERA_ID=LABEL into (camera_id, label)."""
    camera_id, sep, label = value.partition("=")
    camera_id = camera_id.strip()
    label = label.strip()
    if not camera_id or (sep and not label):
        raise argparse.ArgumentTypeError("camera must be CAMERA_ID or CAMERA_ID=LABEL")
    return camera_id, label if sep else camera_id


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--camera-id",
        required=True,
        action="extend",
        nargs="+",
        type=parse_camera_spec,
        metavar="CAMERA_ID[=LABEL]",
        help="One or more exact camera IDs (optionally CAMERA_ID=Top or CAMERA_ID=Side to compare baselines).",
    )
    parser.add_argument(
        "--discovery-wait",
        type=float,
        default=DISCOVERY_WAIT_SECONDS,
        help="Seconds to wait for Vimba X discovery before opening cameras.",
    )
    return parser


def display_value(value):
    return getattr(value, "name", value)


def read_feature(camera, candidates):
    failures = []
    for name in candidates:
        try:
            feature = camera.get_feature_by_name(name)
            if not feature.is_readable():
                failures.append(f"{name}: not readable")
                continue
            return display_value(feature.get()), None
        except Exception as exc:  # noqa: BLE001  # Diagnostic probe captures vendor API failures across SDK versions.
            failures.append(f"{name}: {type(exc).__name__}: {exc}")
    return None, "; ".join(failures) or "feature unavailable"


def compare_value(label, current, baseline):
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


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not math.isfinite(args.discovery_wait) or args.discovery_wait < 0:
        parser.error("--discovery-wait must be finite and non-negative")
    seen_ids: set[str] = set()
    for camera_id, _label in args.camera_id:
        if camera_id in seen_ids:
            parser.error(f"duplicate --camera-id: {camera_id}")
        seen_ids.add(camera_id)

    # Import VmbPy only after explicit CLI camera selection succeeds.
    from vmbpy import VmbSystem

    print(f"Python executable: {sys.executable}")
    print(f"Python version: {sys.version.split()[0]}")
    print(f"VmbPy version: {version('vmbpy')}")
    errors = []
    try:
        with VmbSystem.get_instance() as vmb:
            print(f"Vimba runtime: {vmb.get_version()}")
            print(f"Discovery wait: {args.discovery_wait:g}s")
            time.sleep(args.discovery_wait)

            for camera_id, camera_name in args.camera_id:
                baseline_map = BASELINE_PROFILES.get(camera_name, {})
                try:
                    camera = vmb.get_camera_by_id(camera_id)
                    if camera.get_id() != camera_id:
                        raise RuntimeError(f"Expected {camera_id}, SDK returned {camera.get_id()}")
                    print(f"\n{camera_name} ({camera_id})")
                    with camera:
                        for label, candidates in FEATURES.items():
                            current, error = read_feature(camera, candidates)
                            baseline = baseline_map.get(label)
                            status = compare_value(label, current, baseline)
                            print(
                                f"{label}: current={current!r}; "
                                f"baseline={baseline!r}; comparison={status}"
                                + (f"; read error={error}" if error else "")
                            )

                        try:
                            gamma = camera.get_feature_by_name("Gamma")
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
                        except Exception as exc:  # noqa: BLE001  # Diagnostic probe captures vendor API failures across SDK versions.
                            errors.append(f"{camera_name} Gamma: {type(exc).__name__}: {exc}")
                            print(f"ERROR: {errors[-1]}", file=sys.stderr)
                except Exception as exc:  # noqa: BLE001  # Diagnostic probe captures vendor API failures across SDK versions.
                    errors.append(f"{camera_name} ({camera_id}): {type(exc).__name__}: {exc}")
                    print(f"ERROR: {errors[-1]}", file=sys.stderr)
    except Exception as exc:  # noqa: BLE001  # Diagnostic probe captures vendor API failures across SDK versions.
        errors.append(f"VmbSystem/cleanup: {type(exc).__name__}: {exc}")
        print(f"ERROR: {errors[-1]}", file=sys.stderr)

    print(f"Errors: {errors}")
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
