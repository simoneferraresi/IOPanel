"""Read-only GenICam capability report for one explicitly selected camera.

Example: ``uv run python -m tools camera capabilities --camera-id DEV_123``
This tool never starts acquisition or writes camera/NIC settings.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

if __package__ in {None, ""}:
    _repo_root = str(Path(__file__).resolve().parents[2])
    if _repo_root not in sys.path:
        sys.path.insert(0, _repo_root)

from hardware.camera_capabilities import inspect_camera
from hardware.camera_discovery import DISCOVERY_TIMEOUT_SECONDS, CameraNotFoundError, wait_for_camera_by_id
from tools._common.vmbpy_runtime import import_vmbpy


def _identity(camera: Any, method: str) -> Any:
    try:
        fn = getattr(camera, method, None)
        return fn() if callable(fn) else None
    except Exception:  # noqa: BLE001 - SDK metadata getters are optional.
        return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--camera-id", required=True, help="Exact Vimba camera identifier; required, no all-camera mode"
    )
    args = parser.parse_args(argv)
    try:
        vmb_system_cls = import_vmbpy().VmbSystem
    except Exception as exc:  # noqa: BLE001 - binding/runtime import failures vary by SDK install.
        print(f"VmbPy unavailable: {exc}", file=sys.stderr)
        return 2

    with vmb_system_cls.get_instance() as system:
        try:
            camera = wait_for_camera_by_id(
                system,
                args.camera_id,
                on_wait=lambda: print(
                    f"Waiting for camera {args.camera_id} to become discoverable "
                    f"(timeout {DISCOVERY_TIMEOUT_SECONDS:g} s)...",
                    file=sys.stderr,
                ),
            )
        except CameraNotFoundError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        with camera:
            report = inspect_camera(camera)
            report["diagnostic_mode"] = "read-only"
            report["acquisition_started"] = False
            if report["identity"].get("id") is None:
                report["identity"]["id"] = _identity(camera, "get_id")
            print(json.dumps(report, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
