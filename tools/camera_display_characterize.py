"""Measure the real IOPanel camera conversion and Qt presentation pipeline.

This operator-supervised diagnostic requires one explicit physical camera ID.
It uses the normal VimbaCam startup path, snapshots features that path may
change, and restores them after the measurement. It never initializes lab
motion/control hardware.
"""

from __future__ import annotations

import argparse
import json
import math
import statistics
import sys
import threading
import time
from datetime import UTC, datetime
from itertools import pairwise
from pathlib import Path
from typing import Any

import numpy as np
import shiboken6
from PySide6.QtCore import QCoreApplication, QEvent, QObject, Qt, QTimer, Slot
from PySide6.QtWidgets import QApplication, QHBoxLayout, QWidget

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from config_model import CameraConfig
from hardware.camera import VimbaCam
from hardware.camera_capabilities import (
    FEATURE_ALIASES,
    ROI,
    apply_roi,
    centered_offset,
    find_feature,
    inspect_feature,
    read_roi,
    report_value,
)
from hardware.camera_discovery import DISCOVERY_TIMEOUT_SECONDS, wait_for_cameras_by_id
from ui.camera_widgets import CameraPanel


def timing_stats(samples: list[float]) -> dict[str, float | int | None]:
    """Summarize intervals between monotonic event timestamps in seconds."""
    intervals = [b - a for a, b in pairwise(samples) if b >= a]
    if not intervals:
        return {
            "count": len(samples),
            "mean_seconds": None,
            "median_seconds": None,
            "p95_seconds": None,
            "p99_seconds": None,
            "max_seconds": None,
        }
    return {
        "count": len(samples),
        "mean_seconds": statistics.fmean(intervals),
        "median_seconds": statistics.median(intervals),
        "p95_seconds": float(np.percentile(intervals, 95)),
        "p99_seconds": float(np.percentile(intervals, 99)),
        "max_seconds": max(intervals),
    }


def rate_fps(samples: list[float]) -> float:
    return (len(samples) - 1) / (samples[-1] - samples[0]) if len(samples) > 1 and samples[-1] > samples[0] else 0.0


def paint_metrics(timestamps: list[float], wall_seconds: float) -> dict[str, Any]:
    """Describe paint-event count, active cadence, and timestamp coverage."""
    count = len(timestamps)
    span = timestamps[-1] - timestamps[0] if count >= 2 else None
    coverage = span / wall_seconds if span is not None and wall_seconds > 0 else 0.0
    observations = ["paint_timestamps_do_not_span_measurement"] if coverage < 0.9 else []
    return {
        "count": count,
        "paint_events_per_wall_second": count / wall_seconds if wall_seconds > 0 else 0.0,
        "active_span_paint_event_fps": rate_fps(timestamps),
        "paint_timestamp_span_seconds": span,
        "paint_timestamp_coverage_fraction": coverage,
        "timing": timing_stats(timestamps),
        "observations": observations,
    }


def counter_delta(before: int, after: int) -> int:
    return max(0, after - before)


def coalescing_fraction(coalesced: int, submitted: int) -> float:
    return coalesced / submitted if submitted else 0.0


class InstrumentedCameraPanel(CameraPanel):
    """Count accepted images and production presentation calls."""

    def __init__(self, *args: Any, **kwargs: Any):
        self.presentation_timestamps: list[float] = []
        self.accepted_image_timestamps: list[float] = []
        super().__init__(*args, **kwargs)

    def _accept_converted_image(self, q_img):
        self.accepted_image_timestamps.append(time.monotonic())
        super()._accept_converted_image(q_img)

    def _display_converted_image(self, q_img):
        self.presentation_timestamps.append(time.monotonic())
        super()._display_converted_image(q_img)


class DiagnosticCameraWindow(QWidget):
    """Own both diagnostic panels so closing the window shuts down converters."""

    def __init__(self, panels: list[InstrumentedCameraPanel]):
        super().__init__()
        self.close_errors: list[str] = []
        self._close_pending = False
        self._connected_panels: set[int] = set()
        layout = QHBoxLayout(self)
        for panel in panels:
            layout.addWidget(panel)

    @staticmethod
    def _panel_shutdown_pending(panel: QWidget) -> bool:
        if not shiboken6.isValid(panel):
            return False
        if hasattr(panel, "_conversion_shutdown_complete") and not panel._conversion_shutdown_complete:
            return True
        thread = getattr(panel, "conversion_thread", None)
        return thread is not None and shiboken6.isValid(thread) and thread.isRunning()

    def _connect_panel_shutdown_signal(self, panel: QWidget) -> None:
        panel_id = id(panel)
        if panel_id in self._connected_panels:
            return
        signal = getattr(panel, "conversion_shutdown_complete", None)
        if signal is not None:
            signal.connect(self._resume_close_if_ready)
            self._connected_panels.add(panel_id)

    @Slot()
    def _resume_close_if_ready(self) -> None:
        if not self._close_pending or not shiboken6.isValid(self):
            return
        panels = [panel for panel in self.findChildren(InstrumentedCameraPanel) if shiboken6.isValid(panel)]
        if any(self._panel_shutdown_pending(panel) for panel in panels):
            return
        QTimer.singleShot(0, self, self.close)

    def closeEvent(self, event) -> None:
        any_pending = False
        for panel in self.findChildren(InstrumentedCameraPanel):
            if not shiboken6.isValid(panel):
                continue
            try:
                closed = panel.close()
            except Exception as exc:  # noqa: BLE001 - continue closing the other panel
                self.close_errors.append(f"{panel.windowTitle()}: {exc}")
                continue
            if not closed or self._panel_shutdown_pending(panel):
                any_pending = True
                self._connect_panel_shutdown_signal(panel)
        if any_pending:
            self._close_pending = True
            event.ignore()
            return
        self._close_pending = False
        super().closeEvent(event)


def _panel_conversion_stopped(panel: Any) -> bool:
    if not shiboken6.isValid(panel):
        return True
    if hasattr(panel, "_conversion_shutdown_complete") and not panel._conversion_shutdown_complete:
        return False
    thread = getattr(panel, "conversion_thread", None)
    return thread is None or not shiboken6.isValid(thread) or not thread.isRunning()


def _shutdown_display_pipelines(
    app: QCoreApplication,
    *,
    panels: dict[str, Any],
    cameras: dict[str, Any],
    outer: DiagnosticCameraWindow | None = None,
    timeout_seconds: float = 5.0,
) -> tuple[dict[str, bool], dict[str, bool], list[str]]:
    """Shut down panels and cameras in producer-before-consumer order with bounded draining."""
    cleanup_errors: list[str] = []
    cameras_closed: dict[str, bool] = {}
    threads_stopped: dict[str, bool] = {}

    # (a) Prepare every panel before stopping camera producers.
    for camera_id, panel in panels.items():
        if panel is None or not shiboken6.isValid(panel):
            continue
        prepare = getattr(panel, "prepare_camera_shutdown", None)
        if callable(prepare):
            try:
                prepare()
            except Exception as exc:  # noqa: BLE001 - continue tearing down remaining resources
                cleanup_errors.append(f"{camera_id} panel prepare_camera_shutdown: {exc}")

    # (b) Stop every camera producer BEFORE tearing down panel conversion consumers.
    for camera_id, camera in cameras.items():
        if camera is None:
            continue
        try:
            camera.close()
            closed = getattr(camera, "device", None) is None and not bool(getattr(camera, "is_streaming", False))
            cameras_closed[camera_id] = closed
            if not closed:
                cleanup_errors.append(f"{camera_id}: VimbaCam remained open after close")
        except Exception as exc:  # noqa: BLE001 - continue closing remaining cameras/panels
            cameras_closed[camera_id] = False
            cleanup_errors.append(f"{camera_id} VimbaCam cleanup: {exc}")

    # (c) Close outer window (dual) or each standalone panel (single / partial dual),
    # then pump the Qt event loop up to timeout_seconds until every converter retires.
    failed_panel_close: set[str] = set()
    outer_close_failed = False
    if outer is not None and shiboken6.isValid(outer):
        try:
            outer.close()
        except Exception as exc:  # noqa: BLE001
            outer_close_failed = True
            cleanup_errors.append(f"DiagnosticCameraWindow cleanup: {exc}")
        for camera_id, panel in panels.items():
            if panel is None or not shiboken6.isValid(panel) or panel.window() is outer:
                continue
            try:
                panel.close()
            except Exception as exc:  # noqa: BLE001
                failed_panel_close.add(camera_id)
                cleanup_errors.append(f"{camera_id} panel cleanup: {exc}")
    else:
        for camera_id, panel in panels.items():
            if panel is None or not shiboken6.isValid(panel):
                continue
            try:
                panel.close()
            except Exception as exc:  # noqa: BLE001
                failed_panel_close.add(camera_id)
                cleanup_errors.append(f"{camera_id} panel cleanup: {exc}")

    def _shutdown_drained() -> bool:
        if not all(_panel_conversion_stopped(panel) for panel in panels.values() if panel is not None):
            return False
        if outer is not None and shiboken6.isValid(outer):
            return outer_close_failed or not outer.isVisible()
        for camera_id, panel in panels.items():
            if camera_id in failed_panel_close or panel is None or not shiboken6.isValid(panel):
                continue
            if panel.isVisible():
                return False
        return True

    app.processEvents()
    deadline = time.monotonic() + max(0.0, timeout_seconds)
    while not _shutdown_drained() and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.005)
    app.processEvents()

    if outer is not None and shiboken6.isValid(outer):
        for err in getattr(outer, "close_errors", ()):
            cleanup_errors.append(f"DiagnosticCameraWindow: {err}")
        if not outer_close_failed and outer.isVisible():
            cleanup_errors.append("DiagnosticCameraWindow remained visible after shutdown")

    for camera_id, panel in panels.items():
        if panel is None:
            continue
        stopped = _panel_conversion_stopped(panel)
        threads_stopped[camera_id] = stopped
        if not stopped:
            cleanup_errors.append(f"{camera_id}: conversion thread did not stop")

    return cameras_closed, threads_stopped, cleanup_errors


class PaintCounter(QObject):
    def __init__(self):
        super().__init__()
        self.timestamps: list[float] = []

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if event.type() == QEvent.Type.Paint:
            self.timestamps.append(time.monotonic())
        return False


class AcquisitionCounter(QObject):
    """Timestamp normal VimbaCam.new_frame signal delivery."""

    def __init__(self):
        super().__init__()
        self._lock = threading.Lock()
        self.timestamps: list[float] = []

    @Slot(np.ndarray)
    def record(self, _frame: np.ndarray) -> None:
        now = time.monotonic()
        with self._lock:
            self.timestamps.append(now)

    def clear(self) -> None:
        with self._lock:
            self.timestamps.clear()

    def snapshot(self) -> list[float]:
        with self._lock:
            return list(self.timestamps)


def parse_size(value: str) -> tuple[int, int]:
    try:
        width_text, height_text = value.lower().split("x", 1)
        width, height = int(width_text), int(height_text)
    except (ValueError, AttributeError) as exc:
        raise argparse.ArgumentTypeError("size must be WIDTHxHEIGHT") from exc
    if width <= 0 or height <= 0:
        raise argparse.ArgumentTypeError("size dimensions must be positive")
    return width, height


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--camera-id", required=True, nargs="+", help="One or two exact physical Vimba camera IDs")
    parser.add_argument("--roi", type=parse_size, help="Centered ROI WIDTHxHEIGHT (writes camera settings)")
    parser.add_argument("--camera-roi", action="append", default=[], metavar="ID=WIDTHxHEIGHT")
    parser.add_argument("--maximize-frame-rate-for-roi", action="store_true")
    parser.add_argument("--authorize-settings-changes", action="store_true")
    parser.add_argument("--window-size", type=parse_size, default=(960, 720))
    parser.add_argument("--duration", type=float, default=30.0)
    parser.add_argument("--output", type=Path)
    return parser


def validate_args(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    camera_ids = args.camera_id if isinstance(args.camera_id, list) else [args.camera_id]
    if not 1 <= len(camera_ids) <= 2 or any(not item for item in camera_ids):
        parser.error("--camera-id requires one or two non-empty IDs")
    if len(set(camera_ids)) != len(camera_ids):
        parser.error("--camera-id values must be distinct")
    mappings: dict[str, tuple[int, int]] = {}
    for mapping in getattr(args, "camera_roi", []):
        camera_id, separator, size = mapping.partition("=")
        if not separator or not camera_id or camera_id not in camera_ids or camera_id in mappings:
            parser.error("--camera-roi must uniquely map a requested camera ID to WIDTHxHEIGHT")
        try:
            mappings[camera_id] = parse_size(size)
        except argparse.ArgumentTypeError as exc:
            parser.error(f"invalid --camera-roi {mapping!r}: {exc}")
    args.camera_roi_map = mappings
    if len(camera_ids) == 2 and args.roi and mappings:
        parser.error("use --camera-roi for both cameras; --roi cannot be mixed with per-camera mappings")
    if len(camera_ids) == 2 and mappings and set(mappings) != set(camera_ids):
        parser.error("dual-camera --camera-roi must map both requested cameras")
    if len(camera_ids) == 2 and not mappings and args.roi:
        mappings.update((camera_id, args.roi) for camera_id in camera_ids)
    if len(camera_ids) == 1 and mappings and args.roi:
        parser.error("choose either --roi or --camera-roi")
    if len(camera_ids) == 1 and mappings and set(mappings) != set(camera_ids):
        parser.error("--camera-roi must map the requested camera")
    if len(camera_ids) == 1 and mappings:
        args.roi = mappings[camera_ids[0]]
    if args.maximize_frame_rate_for_roi and not (args.roi or mappings):
        parser.error("--maximize-frame-rate-for-roi requires an ROI")
    if (args.authorize_settings_changes or args.maximize_frame_rate_for_roi) and not (args.roi or mappings):
        parser.error("settings-change options require an ROI")
    if not math.isfinite(args.duration) or args.duration <= 0:
        parser.error("--duration must be positive")
    if (args.roi or mappings) and not args.authorize_settings_changes:
        parser.error("--roi requires --authorize-settings-changes")


def _set_feature(camera: Any, logical: str, value: Any) -> Any:
    name, feature = find_feature(camera, _aliases(logical))
    if feature is None or not feature.is_writeable():
        raise RuntimeError(f"Feature {logical} is not writable")
    feature.set(value)
    actual = feature.get()
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if not np.isclose(float(actual), float(value), rtol=1e-6, atol=1e-6):
            raise RuntimeError(f"{name} readback {actual} differs from requested {value}")
    elif report_value(actual) != report_value(value):
        raise RuntimeError(f"{name} readback {report_value(actual)!r} differs from {report_value(value)!r}")
    return actual


def _feature_is_enabled(value: Any) -> bool:
    """Interpret GenICam bools and semantic enum readbacks without identity assumptions."""
    value = report_value(value)
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value == 1
    return str(value).casefold() in {"on", "enabled", "true", "1"}


def _enabled_feature_value(capability: Any) -> Any:
    """Choose an enabled value matching the feature's exposed representation."""
    current = capability.value
    if isinstance(report_value(current), bool):
        return True
    for value in capability.values:
        if _feature_is_enabled(value):
            return value
    return "On" if isinstance(report_value(current), str) else True


def _centered_roi(camera: Any, size: tuple[int, int], original: ROI) -> ROI:
    width, height = size
    x_cap = inspect_feature(camera, FEATURE_ALIASES["offset_x"])
    y_cap = inspect_feature(camera, FEATURE_ALIASES["offset_y"])
    width_sensor = int(inspect_feature(camera, FEATURE_ALIASES["width_max"]).value)
    height_sensor = int(inspect_feature(camera, FEATURE_ALIASES["height_max"]).value)
    return ROI(
        width, height, centered_offset(x_cap, width_sensor, width), centered_offset(y_cap, height_sensor, height)
    )


PRODUCTION_OPEN_FEATURES = (
    "acquisition_mode",
    "trigger_mode",
    "exposure_auto",
    "gain_auto",
    "gamma",
    "pixel_format",
)

DIAGNOSTIC_FEATURE_ALIASES = {**FEATURE_ALIASES, "gamma": ("Gamma",)}


def _aliases(logical: str) -> tuple[str, ...]:
    return DIAGNOSTIC_FEATURE_ALIASES.get(logical, (logical,))


def _feature_snapshot(camera: Any, logical: str) -> dict[str, Any]:
    capability = inspect_feature(camera, _aliases(logical))
    entry: dict[str, Any] = {
        "available": capability.available,
        "readable": capability.available and capability.readable,
        "value": None,
    }
    if not entry["readable"]:
        return entry
    value = capability.value
    if logical in ("frame_rate", "gamma"):
        try:
            value = float(value)
        except (TypeError, ValueError):
            entry["readable"] = False
            return entry
    else:
        # Store semantic GenICam values (for example, "Off" or "Mono8"), not
        # native enum wrapper instances tied to the configuration handle.
        value = report_value(value)
    entry["value"] = value
    return entry


def _snapshot_settings(camera: Any) -> dict[str, Any]:
    result: dict[str, Any] = {"roi": read_roi(camera)}
    for logical in ("frame_rate", "frame_rate_enable", *PRODUCTION_OPEN_FEATURES):
        result[logical] = _feature_snapshot(camera, logical)
    return result


def _restore_settings(camera: Any, snapshot: dict[str, Any], changed_rate: bool) -> dict[str, Any]:
    """Restore all captured settings independently and verify each by readback.

    Restore pixel format before ROI because the format can affect legal geometry
    and rate ranges. If the requested run changed frame rate, first lower it to
    a value legal in the current configuration; after restoring format and ROI,
    apply the exact saved rate. Independent startup selectors and gamma follow.
    The original frame-rate enable state is restored last.
    """
    errors: list[str] = []
    unavailable: list[str] = []
    fields: dict[str, bool | None] = {"roi_confirmed": False}

    def attempt(label: str, operation) -> None:
        try:
            operation()
        except Exception as exc:  # noqa: BLE001 - keep attempting later restores
            errors.append(f"{label}: {exc}")

    def captured(logical: str) -> Any | None:
        value = snapshot.get(logical)
        if not isinstance(value, dict) or not value.get("available") or not value.get("readable"):
            unavailable.append(logical)
            return None
        return value["value"]

    saved_rate = captured("frame_rate")
    saved_enable = captured("frame_rate_enable")
    saved_pixel_format = captured("pixel_format")

    if changed_rate and saved_enable is not None:

        def enable_rate_control() -> None:
            cap = inspect_feature(camera, FEATURE_ALIASES["frame_rate_enable"])
            if not cap.available or not cap.readable:
                raise RuntimeError("frame-rate enable readback unavailable")
            if not _feature_is_enabled(cap.value):
                _set_feature(camera, "frame_rate_enable", _enabled_feature_value(cap))
            verified = inspect_feature(camera, FEATURE_ALIASES["frame_rate_enable"])
            if not verified.readable or not _feature_is_enabled(verified.value):
                raise RuntimeError("frame-rate control did not enable")

        attempt("enable frame-rate control for restoration", enable_rate_control)

    if changed_rate and saved_rate is not None:

        def set_safe_rate() -> None:
            cap = inspect_feature(camera, FEATURE_ALIASES["frame_rate"])
            if not cap.available or not cap.writable or cap.minimum is None or cap.maximum is None:
                raise RuntimeError("current frame-rate range is unavailable")
            minimum = float(cap.minimum)
            safe_rate = min(max(float(saved_rate), minimum), float(cap.maximum))
            increment = float(cap.increment or 0)
            if increment > 0:
                safe_rate = minimum + np.floor((safe_rate - minimum) / increment) * increment
            current = cap.value
            if current is None or not np.isclose(float(current), safe_rate, rtol=1e-6, atol=1e-6):
                _set_feature(camera, "frame_rate", safe_rate)
            verified = inspect_feature(camera, FEATURE_ALIASES["frame_rate"])
            if not verified.readable or not np.isclose(float(verified.value), safe_rate, rtol=1e-6, atol=1e-6):
                raise RuntimeError("safe intermediate frame-rate readback mismatch")

        attempt("safe frame-rate before restoring format/ROI", set_safe_rate)

    def restore_feature(logical: str, saved: Any) -> None:
        cap = inspect_feature(camera, _aliases(logical))
        if not cap.available or not cap.readable:
            raise RuntimeError("feature is unavailable or unreadable during restoration")
        current = report_value(cap.value)
        if logical in ("gamma", "frame_rate"):
            equal = bool(np.isclose(float(cap.value), float(saved), rtol=1e-6, atol=1e-6))
        else:
            equal = current == report_value(saved)
        if not equal:
            _set_feature(camera, logical, saved)
        verified = inspect_feature(camera, _aliases(logical))
        if not verified.readable:
            raise RuntimeError("readback unavailable after restoration")
        if logical in ("gamma", "frame_rate"):
            confirmed = bool(np.isclose(float(verified.value), float(saved), rtol=1e-6, atol=1e-6))
        else:
            confirmed = report_value(verified.value) == report_value(saved)
        if not confirmed:
            raise RuntimeError(
                f"readback {report_value(verified.value)!r} does not match saved {report_value(saved)!r}"
            )

    def restore_roi() -> None:
        if read_roi(camera) != snapshot["roi"]:
            apply_roi(camera, snapshot["roi"])
        if read_roi(camera) != snapshot["roi"]:
            raise RuntimeError("ROI readback did not match saved ROI")

    if saved_pixel_format is not None:
        attempt("pixel format restoration", lambda: restore_feature("pixel_format", saved_pixel_format))
    attempt("ROI restoration", restore_roi)

    if saved_rate is not None:
        if changed_rate:
            attempt("exact frame-rate restoration", lambda: restore_feature("frame_rate", saved_rate))
        else:
            # VimbaCam startup does not touch frame rate; confirm its unchanged value.
            attempt("frame-rate verification", lambda: restore_feature("frame_rate", saved_rate))
    for logical in PRODUCTION_OPEN_FEATURES:
        if logical == "pixel_format":
            continue
        saved = captured(logical)
        flag = f"{logical}_confirmed"
        if saved is None:
            fields[flag] = None
            continue
        before_errors = len(errors)
        attempt(f"{logical} restoration", lambda logical=logical, saved=saved: restore_feature(logical, saved))
        fields[flag] = len(errors) == before_errors

    if saved_enable is not None:
        # A saved disabled state must not block the exact rate write; restore it last.
        attempt("frame-rate enable restoration", lambda: restore_feature("frame_rate_enable", saved_enable))

    # Independent final readbacks make confirmations describe the final state,
    # including when an earlier operation reported a write or readback error.
    fields["roi_confirmed"] = False
    attempt("final ROI verification", lambda: fields.__setitem__("roi_confirmed", read_roi(camera) == snapshot["roi"]))
    for logical, field in (
        ("frame_rate", "frame_rate_confirmed"),
        ("frame_rate_enable", "frame_rate_enable_confirmed"),
        ("pixel_format", "pixel_format_confirmed"),
        ("acquisition_mode", "acquisition_mode_confirmed"),
        ("trigger_mode", "trigger_mode_confirmed"),
        ("exposure_auto", "exposure_auto_confirmed"),
        ("gain_auto", "gain_auto_confirmed"),
        ("gamma", "gamma_confirmed"),
    ):
        saved = snapshot.get(logical)
        if not isinstance(saved, dict) or not saved.get("available") or not saved.get("readable"):
            fields[field] = None
            continue
        before_errors = len(errors)
        attempt(
            f"final {logical} verification",
            lambda logical=logical, value=saved["value"]: verify_feature(camera, logical, value),
        )
        fields[field] = len(errors) == before_errors
    return {**fields, "unavailable_features": sorted(set(unavailable)), "errors": errors}


def verify_feature(camera: Any, logical: str, saved: Any) -> None:
    cap = inspect_feature(camera, _aliases(logical))
    if not cap.available or not cap.readable:
        raise RuntimeError("readback unavailable")
    if logical in ("gamma", "frame_rate"):
        matches = bool(np.isclose(float(cap.value), float(saved), rtol=1e-6, atol=1e-6))
    else:
        matches = report_value(cap.value) == report_value(saved)
    if not matches:
        raise RuntimeError(f"readback {report_value(cap.value)!r} does not match saved {report_value(saved)!r}")


def _collect_metrics(
    panel: CameraPanel,
    paint: PaintCounter,
    heartbeat: list[float],
    before: dict[str, int],
    acquisition: list[float],
    fps_samples: list[float],
    started: float,
    wall: float,
    cpu: float,
    dims: dict[str, Any],
) -> dict[str, Any]:
    worker = panel.conversion_worker
    submitted = counter_delta(before["submitted"], worker.submitted_frames if worker else before["submitted"])
    converted = counter_delta(before["converted"], worker.converted_frames if worker else before["converted"])
    conversion_fps = converted / wall if wall else 0.0
    presentation = panel.presentation_timestamps if isinstance(panel, InstrumentedCameraPanel) else []
    return {
        **dims,
        "acquisition": {
            "fps_samples": fps_samples,
            "mean_fps": statistics.fmean(fps_samples) if fps_samples else 0.0,
            "median_fps": statistics.median(fps_samples) if fps_samples else 0.0,
            "camera_frame_signals": len(acquisition),
            "camera_acquisition_fps": rate_fps(acquisition),
        },
        "conversion": {
            "submitted": submitted,
            "converted": converted,
            "coalesced": counter_delta(before["coalesced"], worker.coalesced_frames if worker else before["coalesced"]),
            "conversion_fps": conversion_fps,
            "coalescing_fraction": coalescing_fraction(
                counter_delta(before["coalesced"], worker.coalesced_frames if worker else before["coalesced"]),
                submitted,
            ),
            "max_pending_frames": worker.max_pending_frames if worker else 0,
            "max_pending_frames_at_most_one": (worker.max_pending_frames <= 1) if worker else True,
        },
        "presentation": {
            "accepted_images": counter_delta(
                before["accepted_images"],
                len(panel.accepted_image_timestamps)
                if isinstance(panel, InstrumentedCameraPanel)
                else before["accepted_images"],
            ),
            "coalesced_images": counter_delta(before["coalesced_images"], panel.coalesced_images),
            "presentation_coalescing_fraction": coalescing_fraction(
                counter_delta(before["coalesced_images"], panel.coalesced_images),
                counter_delta(
                    before["accepted_images"],
                    len(panel.accepted_image_timestamps)
                    if isinstance(panel, InstrumentedCameraPanel)
                    else before["accepted_images"],
                ),
            ),
            "presentation_calls": len(presentation),
            "presentation_call_fps": rate_fps(presentation),
            "max_pending_images": panel.max_pending_images,
            "max_pending_images_at_most_one": panel.max_pending_images <= 1,
        },
        "paint": paint_metrics(paint.timestamps, wall),
        "event_loop": {"heartbeat": timing_stats(heartbeat)},
        "process": {
            "wall_seconds": wall,
            "cpu_seconds": cpu,
            "cpu_wall_ratio": cpu / wall if wall else 0.0,
            "interpretation": "Process CPU time divided by wall time; not a machine-wide profiler.",
        },
    }


def _main_single(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    args.camera_id = args.camera_id[0] if isinstance(args.camera_id, list) else args.camera_id
    validate_args(parser, args)
    try:
        from vmbpy import VmbSystem
    except Exception as exc:  # noqa: BLE001
        print(f"VmbPy unavailable: {exc}", file=sys.stderr)
        return 2
    app = QApplication.instance() or QApplication(sys.argv[:1])
    camera: VimbaCam | None = None
    panel: InstrumentedCameraPanel | None = None
    system = VmbSystem.get_instance()
    system_entered = False
    camera_closed = False
    thread_stopped = False
    system_exited = False
    snapshot = None
    restoration = {
        "roi_confirmed": None,
        "frame_rate_confirmed": None,
        "frame_rate_enable_confirmed": None,
        "acquisition_mode_confirmed": None,
        "trigger_mode_confirmed": None,
        "exposure_auto_confirmed": None,
        "gain_auto_confirmed": None,
        "gamma_confirmed": None,
        "pixel_format_confirmed": None,
        "unavailable_features": [],
        "errors": [],
    }
    changed_rate = False
    result: dict[str, Any] = {
        "repository_sha": _git_sha(),
        "timestamp": datetime.now(UTC).isoformat(),
        "camera_id": args.camera_id,
        "measurement_error": None,
        "restoration": restoration,
    }
    config_camera = None
    timer: QTimer | None = None
    try:
        system.__enter__()
        system_entered = True
        selected = wait_for_cameras_by_id(
            system,
            [args.camera_id],
            on_wait=lambda: print(
                f"Waiting up to {DISCOVERY_TIMEOUT_SECONDS:g}s for exact camera ID {args.camera_id}", file=sys.stderr
            ),
        )
        config_camera = selected[args.camera_id]
        config_camera.__enter__()
        result["camera_model"] = config_camera.get_model()
        snapshot = _snapshot_settings(config_camera)
        if args.roi:
            target = _centered_roi(config_camera, args.roi, snapshot["roi"])
            print(f"Planned ROI write: {target}; original ROI: {snapshot['roi']}")
            apply_roi(config_camera, target)
            if read_roi(config_camera) != target:
                raise RuntimeError("ROI readback does not match requested ROI")
            if args.maximize_frame_rate_for_roi:
                cap = inspect_feature(config_camera, FEATURE_ALIASES["frame_rate"])
                frame_rate_enable_snapshot = snapshot["frame_rate_enable"]
                if frame_rate_enable_snapshot["available"]:
                    enable = inspect_feature(config_camera, FEATURE_ALIASES["frame_rate_enable"])
                    if not frame_rate_enable_snapshot["readable"] or not enable.readable:
                        raise RuntimeError("Frame-rate enable state is not readable")
                    if not _feature_is_enabled(enable.value):
                        _set_feature(config_camera, "frame_rate_enable", _enabled_feature_value(enable))
                        enable = inspect_feature(config_camera, FEATURE_ALIASES["frame_rate_enable"])
                        if not enable.readable or not _feature_is_enabled(enable.value):
                            raise RuntimeError("Acquisition frame-rate control did not enable")
                cap = inspect_feature(config_camera, FEATURE_ALIASES["frame_rate"])
                if not cap.available or not cap.writable or cap.maximum is None:
                    raise RuntimeError("ROI-dependent maximum frame rate is unavailable")
                changed_rate = True
                _set_feature(config_camera, "frame_rate", float(cap.maximum))
        configured_roi = read_roi(config_camera)
        configured_rate = inspect_feature(config_camera, FEATURE_ALIASES["frame_rate"])
        result["configuration_readback"] = {
            "roi": configured_roi.__dict__,
            "reported_acquisition_frame_rate": report_value(configured_rate.value),
        }
        config_camera.__exit__(None, None, None)
        config_camera = None

        camera = VimbaCam(args.camera_id, camera_name=str(result["camera_model"]))
        if not camera.open():
            raise RuntimeError("VimbaCam could not open the exact requested camera")
        actual_roi = camera.get_roi()
        actual_rate = camera.get_frame_rate_capability()
        actual_rate_value = report_value(actual_rate["feature"].value) if actual_rate else None
        if actual_roi != configured_roi or report_value(actual_rate_value) != report_value(configured_rate.value):
            raise RuntimeError("VimbaCam readback did not match the configured ROI/frame rate")
        panel = InstrumentedCameraPanel(
            None, str(result["camera_model"]), CameraConfig(identifier=args.camera_id, name=str(result["camera_model"]))
        )
        panel.set_camera(camera)
        width, height = args.window_size
        panel.resize(width, height)
        panel.show()
        paint = PaintCounter()
        panel.video_label.installEventFilter(paint)
        heartbeat: list[float] = []
        timer = QTimer(panel)
        timer.setInterval(16)
        timer.timeout.connect(lambda: heartbeat.append(time.monotonic()))
        timer.start()
        fps_samples: list[float] = []
        camera.fps_updated.connect(lambda fps: fps_samples.append(float(fps)))
        deadline = time.monotonic() + 30.0
        while time.monotonic() < deadline and (
            camera.frame_monitor.get_fps() <= 0 or panel._latest_pixmap is None or panel.conversion_worker is None
        ):
            app.processEvents()
            time.sleep(0.005)
        if camera.frame_monitor.get_fps() <= 0 or panel._latest_pixmap is None or panel.conversion_worker is None:
            raise RuntimeError("Warmup did not observe acquisition, conversion worker, and a displayed pixmap")
        worker = panel.conversion_worker
        before = {
            "submitted": worker.submitted_frames,
            "converted": worker.converted_frames,
            "coalesced": worker.coalesced_frames,
            "coalesced_images": panel.coalesced_images,
            "accepted_images": len(panel.accepted_image_timestamps),
        }
        acquisition_counter = AcquisitionCounter()
        camera.new_frame.connect(acquisition_counter.record, Qt.ConnectionType.DirectConnection)
        panel.presentation_timestamps.clear()
        paint.timestamps.clear()
        heartbeat.clear()
        fps_samples.clear()
        wall_start, cpu_start = time.monotonic(), time.process_time()
        end = wall_start + args.duration
        while time.monotonic() < end:
            app.processEvents()
            time.sleep(0.001)
        wall, cpu = time.monotonic() - wall_start, time.process_time() - cpu_start
        dimensions = {
            "requested_outer_window_size": list(args.window_size),
            "actual_camera_panel_size": [panel.width(), panel.height()],
            "actual_video_label_size": [panel.video_label.width(), panel.video_label.height()],
            "acquired_image_dimensions": [configured_roi.width, configured_roi.height],
        }
        result["metrics"] = _collect_metrics(
            panel,
            paint,
            heartbeat,
            before,
            acquisition_counter.snapshot(),
            fps_samples,
            wall_start,
            wall,
            cpu,
            dimensions,
        )
        timer.stop()
        try:
            camera.new_frame.disconnect(acquisition_counter.record)
        except (TypeError, RuntimeError):
            pass
    except Exception as exc:  # noqa: BLE001 - partial evidence is still serialized below
        result["measurement_error"] = str(exc)
    finally:
        if timer is not None:
            timer.stop()
        cameras_closed, threads_stopped, shutdown_errors = _shutdown_display_pipelines(
            app,
            panels={args.camera_id: panel} if panel is not None else {},
            cameras={args.camera_id: camera} if camera is not None else {},
            outer=None,
        )
        camera_closed = cameras_closed.get(args.camera_id, False)
        thread_stopped = threads_stopped.get(args.camera_id, False)
        if shutdown_errors:
            result.setdefault("cleanup_errors", []).extend(shutdown_errors)
        if config_camera is not None:
            try:
                config_camera.__exit__(None, None, None)
                config_camera = None
            except Exception as exc:  # noqa: BLE001 - finish restoration/cleanup steps
                result.setdefault("cleanup_errors", []).append(f"configuration camera close: {exc}")
        if snapshot is not None and system_entered:
            try:
                restored = wait_for_cameras_by_id(system, [args.camera_id])[args.camera_id]
                restored.__enter__()
                try:
                    restoration = _restore_settings(restored, snapshot, changed_rate)
                finally:
                    restored.__exit__(None, None, None)
            except Exception as exc:  # noqa: BLE001 - report restoration failure distinctly
                restoration = restoration_failure(f"restoration handle: {exc}")
            result["restoration"] = restoration
        if system_entered:
            try:
                system.__exit__(None, None, None)
                system_exited = True
            except Exception as exc:  # noqa: BLE001 - report system shutdown failure
                result.setdefault("cleanup_errors", []).append(f"VmbSystem exit: {exc}")
        result["cleanup"] = {
            "camera_closed": camera_closed,
            "conversion_thread_stopped": thread_stopped,
            "VmbSystem_exited": system_exited,
        }
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(json.dumps(result, indent=2, default=report_value), encoding="utf-8")
    return diagnostic_exit_status(result)


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    validate_args(parser, args)
    ids = args.camera_id if isinstance(args.camera_id, list) else [args.camera_id]
    if len(ids) == 1:
        return _main_single(argv)
    return _main_dual(args)


def _main_dual(args: argparse.Namespace) -> int:
    """Run both real camera pipelines against one window and measurement clock."""
    try:
        from vmbpy import VmbSystem
    except Exception as exc:  # noqa: BLE001
        print(f"VmbPy unavailable: {exc}", file=sys.stderr)
        return 2
    app = QApplication.instance() or QApplication(sys.argv[:1])
    ids = list(args.camera_id)
    system = VmbSystem.get_instance()
    result: dict[str, Any] = {
        "repository_sha": _git_sha(),
        "timestamp": datetime.now(UTC).isoformat(),
        "camera_ids": ids,
        "measurement_error": None,
        "cameras": {},
        "aggregate": {},
        "event_loop": {},
        "cleanup": {"VmbSystem_exited": False},
    }
    handles: dict[str, Any] = {}
    snapshots: dict[str, dict[str, Any]] = {}
    changed_rates = {camera_id: False for camera_id in ids}
    cameras: dict[str, VimbaCam] = {}
    panels: dict[str, InstrumentedCameraPanel] = {}
    paints: dict[str, PaintCounter] = {}
    counters: dict[str, AcquisitionCounter] = {}
    fps_samples: dict[str, list[float]] = {camera_id: [] for camera_id in ids}
    system_entered = False
    outer: DiagnosticCameraWindow | None = None
    timer: QTimer | None = None
    try:
        system.__enter__()
        system_entered = True
        handles = wait_for_cameras_by_id(
            system,
            ids,
            on_wait=lambda: print(
                f"Waiting up to {DISCOVERY_TIMEOUT_SECONDS:g}s for exact camera IDs {', '.join(ids)}", file=sys.stderr
            ),
        )
        # Snapshot both devices before the first requested setting is changed.
        for camera_id in ids:
            handle = handles[camera_id]
            handle.__enter__()
            try:
                snapshots[camera_id] = _snapshot_settings(handle)
                result["cameras"][camera_id] = {
                    "model": handle.get_model(),
                    "original_configuration": snapshots[camera_id],
                    "restoration": None,
                    "cleanup": {"camera_closed": False, "conversion_thread_stopped": False},
                }
            finally:
                handle.__exit__(None, None, None)
        configured: dict[str, ROI] = {}
        for camera_id in ids:
            roi_size = args.camera_roi_map.get(camera_id)
            handle = handles[camera_id]
            handle.__enter__()
            try:
                if roi_size:
                    target = _centered_roi(handle, roi_size, snapshots[camera_id]["roi"])
                    apply_roi(handle, target)
                    if read_roi(handle) != target:
                        raise RuntimeError(f"{camera_id}: ROI readback mismatch")
                    if args.maximize_frame_rate_for_roi:
                        enable_snapshot = snapshots[camera_id]["frame_rate_enable"]
                        if enable_snapshot["available"]:
                            enable = inspect_feature(handle, FEATURE_ALIASES["frame_rate_enable"])
                            if not enable_snapshot["readable"] or not enable.readable:
                                raise RuntimeError(f"{camera_id}: frame-rate enable state is not readable")
                            if not _feature_is_enabled(enable.value):
                                _set_feature(handle, "frame_rate_enable", _enabled_feature_value(enable))
                        # Re-query independently after this camera's ROI write.
                        cap = inspect_feature(handle, FEATURE_ALIASES["frame_rate"])
                        if not cap.available or not cap.writable or cap.maximum is None:
                            raise RuntimeError(f"{camera_id}: ROI-dependent maximum frame rate unavailable")
                        changed_rates[camera_id] = True
                        _set_feature(handle, "frame_rate", float(cap.maximum))
                configured[camera_id] = read_roi(handle)
                rate_cap = inspect_feature(handle, FEATURE_ALIASES["frame_rate"])
                result["cameras"][camera_id]["configuration_readback"] = {
                    "roi": configured[camera_id].__dict__,
                    "reported_acquisition_frame_rate": report_value(rate_cap.value),
                    "frame_rate_enable": _feature_snapshot(handle, "frame_rate_enable"),
                }
            finally:
                handle.__exit__(None, None, None)
        for camera_id in ids:
            model = result["cameras"][camera_id]["model"]
            camera = VimbaCam(camera_id, camera_name=str(model))
            cameras[camera_id] = camera
            if not camera.open():
                raise RuntimeError(f"{camera_id}: VimbaCam could not open")
            rate = camera.get_frame_rate_capability()
            expected_rate = result["cameras"][camera_id]["configuration_readback"]["reported_acquisition_frame_rate"]
            if camera.get_roi() != configured[camera_id] or (
                rate and not np.isclose(float(rate["feature"].value), float(expected_rate), rtol=1e-6, atol=1e-6)
            ):
                raise RuntimeError(f"{camera_id}: VimbaCam readback differs from configuration")
            panel = InstrumentedCameraPanel(None, str(model), CameraConfig(identifier=camera_id, name=str(model)))
            panels[camera_id] = panel
            panel.set_camera(camera)
            paint = PaintCounter()
            paints[camera_id] = paint
            panel.video_label.installEventFilter(paint)
            counter = AcquisitionCounter()
            counters[camera_id] = counter
            camera.new_frame.connect(counter.record, Qt.ConnectionType.DirectConnection)
            camera.fps_updated.connect(lambda fps, dest=fps_samples[camera_id]: dest.append(float(fps)))
        outer = DiagnosticCameraWindow(list(panels.values()))
        outer.resize(*args.window_size)
        outer.show()
        heartbeat: list[float] = []
        timer = QTimer(outer)
        timer.setInterval(16)
        timer.timeout.connect(lambda: heartbeat.append(time.monotonic()))
        timer.start()

        def panel_has_valid_pixmap(panel: CameraPanel) -> bool:
            pixmap = panel._latest_pixmap
            return panel.isVisible() and pixmap is not None and (not hasattr(pixmap, "isNull") or not pixmap.isNull())

        deadline = time.monotonic() + 30.0
        while time.monotonic() < deadline and any(
            cameras[camera_id].frame_monitor.get_fps() <= 0
            or not panel_has_valid_pixmap(panels[camera_id])
            or panels[camera_id].conversion_worker is None
            for camera_id in ids
        ):
            app.processEvents()
            time.sleep(0.005)
        for camera_id in ids:
            if (
                cameras[camera_id].frame_monitor.get_fps() <= 0
                or not panel_has_valid_pixmap(panels[camera_id])
                or panels[camera_id].conversion_worker is None
            ):
                raise RuntimeError(f"{camera_id}: warmup did not observe acquisition, converter, and pixmap")
        before: dict[str, dict[str, int]] = {}
        for camera_id in ids:
            worker, panel = panels[camera_id].conversion_worker, panels[camera_id]
            before[camera_id] = {
                "submitted": worker.submitted_frames,
                "converted": worker.converted_frames,
                "coalesced": worker.coalesced_frames,
                "coalesced_images": panel.coalesced_images,
                "accepted_images": len(panel.accepted_image_timestamps),
            }
            panel.presentation_timestamps.clear()
            paints[camera_id].timestamps.clear()
            counters[camera_id].clear()
            fps_samples[camera_id].clear()
        heartbeat.clear()
        wall_start, cpu_start = time.monotonic(), time.process_time()
        end = wall_start + args.duration
        while time.monotonic() < end:
            app.processEvents()
            time.sleep(0.001)
        wall, cpu = time.monotonic() - wall_start, time.process_time() - cpu_start
        for camera_id in ids:
            panel = panels[camera_id]
            roi = configured[camera_id]
            dims = {
                "requested_outer_window_size": list(args.window_size),
                "actual_outer_window_size": [outer.width(), outer.height()],
                "actual_camera_panel_size": [panel.width(), panel.height()],
                "actual_video_label_size": [panel.video_label.width(), panel.video_label.height()],
                "acquired_image_dimensions": [roi.width, roi.height],
            }
            metrics = _collect_metrics(
                panel,
                paints[camera_id],
                heartbeat,
                before[camera_id],
                counters[camera_id].snapshot(),
                fps_samples[camera_id],
                wall_start,
                wall,
                cpu,
                dims,
            )
            metrics.pop("event_loop", None)
            acquisition_rate = metrics["acquisition"]["camera_acquisition_fps"]
            conversion_rate = metrics["conversion"]["conversion_fps"]
            presentation_rate = metrics["presentation"]["presentation_call_fps"]
            metrics["efficiency"] = {
                "conversion_fps_per_acquisition_fps": conversion_rate / acquisition_rate if acquisition_rate else 0.0,
                "presentation_fps_per_acquisition_fps": presentation_rate / acquisition_rate
                if acquisition_rate
                else 0.0,
            }
            result["cameras"][camera_id]["metrics"] = metrics
        values = [result["cameras"][camera_id].get("metrics", {}) for camera_id in ids]
        result["aggregate"] = {
            "wall_seconds": wall,
            "acquisition_signals": sum(m.get("acquisition", {}).get("camera_frame_signals", 0) for m in values),
            "conversion_submitted": sum(m.get("conversion", {}).get("submitted", 0) for m in values),
            "conversion_converted": sum(m.get("conversion", {}).get("converted", 0) for m in values),
            "conversion_coalesced": sum(m.get("conversion", {}).get("coalesced", 0) for m in values),
            "presentation_accepted_images": sum(m.get("presentation", {}).get("accepted_images", 0) for m in values),
            "presentation_coalesced_images": sum(m.get("presentation", {}).get("coalesced_images", 0) for m in values),
            "presentation_calls": sum(m.get("presentation", {}).get("presentation_calls", 0) for m in values),
            "paint_events": sum(m.get("paint", {}).get("count", 0) for m in values),
            "combined_conversion_fps": sum(m.get("conversion", {}).get("converted", 0) for m in values) / wall
            if wall
            else 0,
            "combined_presentation_call_fps": sum(
                m.get("presentation", {}).get("presentation_calls", 0) for m in values
            )
            / wall
            if wall
            else 0,
            "combined_cpu_seconds": cpu,
            "combined_cpu_wall_ratio": cpu / wall if wall else 0.0,
            "cpu_interpretation": "Process CPU time divided by wall time; not a machine-wide profiler.",
        }
        result["event_loop"] = {"heartbeat": timing_stats(heartbeat)}
        timer.stop()
    except Exception as exc:  # noqa: BLE001 - retain evidence and attempt every restore/cleanup
        result["measurement_error"] = str(exc)
    finally:
        if timer is not None:
            timer.stop()
        cameras_closed, threads_stopped, shutdown_errors = _shutdown_display_pipelines(
            app,
            panels=panels,
            cameras=cameras,
            outer=outer,
        )
        for camera_id in ids:
            if camera_id in result["cameras"]:
                if camera_id in cameras_closed:
                    result["cameras"][camera_id]["cleanup"]["camera_closed"] = cameras_closed[camera_id]
                if camera_id in threads_stopped:
                    result["cameras"][camera_id]["cleanup"]["conversion_thread_stopped"] = threads_stopped[camera_id]
        if shutdown_errors:
            result.setdefault("cleanup_errors", []).extend(shutdown_errors)
        for camera_id in ids:
            if camera_id not in snapshots:
                continue
            try:
                restored = wait_for_cameras_by_id(system, [camera_id])[camera_id]
                restored.__enter__()
                try:
                    result["cameras"][camera_id]["restoration"] = _restore_settings(
                        restored, snapshots[camera_id], changed_rates[camera_id]
                    )
                finally:
                    restored.__exit__(None, None, None)
            except Exception as exc:  # noqa: BLE001
                result["cameras"][camera_id]["restoration"] = restoration_failure(f"restoration handle: {exc}")
        if system_entered:
            try:
                system.__exit__(None, None, None)
                result["cleanup"]["VmbSystem_exited"] = True
            except Exception as exc:  # noqa: BLE001
                result.setdefault("cleanup_errors", []).append(f"VmbSystem exit: {exc}")
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(json.dumps(result, indent=2, default=report_value), encoding="utf-8")
    return diagnostic_exit_status(result)


def diagnostic_exit_status(result: dict[str, Any]) -> int:
    """Return success only when measurement, restoration, and cleanup all passed."""
    cleanup = result.get("cleanup", {})
    camera_results = result.get("cameras")
    if isinstance(camera_results, dict):
        per_camera_ok = all(
            item.get("restoration") is not None
            and not item["restoration"].get("errors")
            and item.get("cleanup", {}).get("camera_closed") is True
            and item.get("cleanup", {}).get("conversion_thread_stopped") is True
            for item in camera_results.values()
        )
        return (
            0
            if result.get("measurement_error") is None
            and not result.get("cleanup_errors")
            and per_camera_ok
            and cleanup.get("VmbSystem_exited") is True
            else 1
        )
    return (
        0
        if (
            result.get("measurement_error") is None
            and not result.get("restoration", {}).get("errors")
            and not result.get("cleanup_errors")
            and cleanup.get("camera_closed") is True
            and cleanup.get("conversion_thread_stopped") is True
            and cleanup.get("VmbSystem_exited") is True
        )
        else 1
    )


def restoration_failure(message: str) -> dict[str, Any]:
    """Build a complete report when the restoration camera cannot be opened."""
    return {
        "roi_confirmed": False,
        "frame_rate_confirmed": False,
        "frame_rate_enable_confirmed": False,
        "acquisition_mode_confirmed": False,
        "trigger_mode_confirmed": False,
        "exposure_auto_confirmed": False,
        "gain_auto_confirmed": False,
        "gamma_confirmed": False,
        "pixel_format_confirmed": False,
        "unavailable_features": [],
        "errors": [message],
    }


def _git_sha() -> str | None:
    import subprocess

    try:
        return subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return None


if __name__ == "__main__":
    raise SystemExit(main())
