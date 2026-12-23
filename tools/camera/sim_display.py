"""Characterize IOPanel's normal display pipeline using simulated cameras only.

No VmbPy/VmbSystem or physical camera is opened. Output separates frame-copy,
conversion, image presentation, QWidget paint, event-loop, CPU and memory scopes.
"""

from __future__ import annotations

import argparse
import os
import sys
import time
import tracemalloc
from pathlib import Path
from typing import Any, override

from PySide6.QtCore import QTimer
from PySide6.QtGui import QImage

if __package__ in {None, ""}:
    _repo_root = str(Path(__file__).resolve().parents[2])
    if _repo_root not in sys.path:
        sys.path.insert(0, _repo_root)

from hardware.simulated_camera import SimulatedCamera
from logic.config_model import CameraConfig
from tools._common.env_meta import benchmark_environment, utc_now_iso
from tools._common.json_io import write_json
from tools._common.qt_cli import drain_deferred_deletes, ensure_qapplication
from tools._common.stats import duration_summary_ms
from tools._common.win32_mem import process_memory_mb
from tools.camera.display import (
    AcquisitionCounter,
    InstrumentedCameraPanel,
    PaintCounter,
    collect_metrics,
)
from ui.camera_widgets import PinnedFrame


def duration_summary(samples: list[float]) -> dict[str, Any]:
    return duration_summary_ms(samples)


class MeasuredCameraPanel(InstrumentedCameraPanel):
    """Add diagnostic-only per-stage wall timing around existing production methods."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self.conversion_durations: list[float] = []
        self.presentation_durations: list[float] = []
        self.preview_scale_durations: list[float] = []
        super().__init__(*args, **kwargs)

    @override
    def _start_conversion_worker(self) -> None:
        super()._start_conversion_worker()
        worker = self.conversion_worker
        if worker is None:
            return
        process_frame = worker.process_frame

        def measure_conversion(frame: Any) -> None:
            started = time.perf_counter()
            try:
                process_frame(frame)
            finally:
                self.conversion_durations.append(time.perf_counter() - started)

        worker_any: Any = worker
        worker_any.process_frame = measure_conversion

    @override
    def _display_converted_image(self, payload: PinnedFrame | QImage) -> None:
        started = time.perf_counter()
        try:
            super()._display_converted_image(payload)
        finally:
            self.presentation_durations.append(time.perf_counter() - started)

    @override
    def _delayed_display_update(self) -> None:
        started = time.perf_counter()
        try:
            super()._delayed_display_update()
        finally:
            self.preview_scale_durations.append(time.perf_counter() - started)


def characterize(*, camera_count: int, duration: float, width: int, height: int, output: Path) -> dict[str, Any]:
    if camera_count not in (1, 2) or duration <= 0 or width < 2 or height < 2:
        raise ValueError("Require one or two cameras, positive duration, and dimensions >= 2")
    app = ensure_qapplication(sys.argv[:1], quit_on_last_window_closed=False)
    cameras: list[SimulatedCamera] = []
    panels: list[MeasuredCameraPanel] = []
    result: dict[str, Any] = {
        "schema_version": 1,
        "kind": "iopanel-simulated-camera-display-characterization",
        "recorded_utc": utc_now_iso(),
        "evidence_scope": "SimulatedCamera through normal CameraPanel conversion/presentation; no physical camera or SDK",
        "environment": {
            **benchmark_environment(
                Path(__file__).resolve().parents[2], os.environ.get("QT_QPA_PLATFORM", app.platformName())
            ),
            "qt_platform_in_use": app.platformName(),
        },
        "configuration": {"camera_count": camera_count, "duration_s": duration, "width": width, "height": height},
        "cameras": [],
        "process": {},
    }
    # Install allocator hooks before any foreign Qt thread can acquire the
    # GIL. CPython 3.12's tracemalloc can crash if hooks are removed while
    # PyGILState_Ensure allocates a thread state (cpython#128679). Keep them
    # until every producer and conversion thread has joined, even on errors.
    owns_tracing = not tracemalloc.is_tracing()
    if owns_tracing:
        tracemalloc.start()
    try:
        for index in range(camera_count):
            identifier = f"sim-display-{index + 1}"
            camera = SimulatedCamera(
                identifier, f"Simulated {index + 1}", width=width, height=height, frame_interval=1 / 60
            )
            cameras.append(camera)
            panel = MeasuredCameraPanel(
                None,
                f"Simulated {index + 1}",
                CameraConfig(identifier=identifier, name=f"Simulated {index + 1}", backend="simulation"),
            )
            panels.append(panel)
            camera.open()
            panel.set_camera(camera)
            panel.resize(960, 540)
            panel.show()
        app.processEvents()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and any(not panel.has_rendered_frame() for panel in panels):
            app.processEvents()
            time.sleep(0.002)
        if any(not panel.has_rendered_frame() or panel.conversion_worker is None for panel in panels):
            raise RuntimeError("Simulated display did not produce a converted frame during warmup")

        paints = [PaintCounter() for _ in panels]
        counters = [AcquisitionCounter() for _ in panels]
        heartbeats: list[list[float]] = [[] for _ in panels]
        timers: list[QTimer] = []
        before: list[dict[str, int]] = []
        for panel, paint, counter, heartbeat, camera in zip(panels, paints, counters, heartbeats, cameras, strict=True):
            panel.video_label.installEventFilter(paint)
            camera.new_frame.connect(counter.record)
            worker = panel.conversion_worker
            if worker is None:
                raise RuntimeError("Conversion worker unavailable after warmup")
            before.append(
                {
                    "submitted": worker.submitted_frames,
                    "converted": worker.converted_frames,
                    "coalesced": worker.coalesced_frames,
                    "coalesced_images": panel.coalesced_images,
                    "accepted_images": len(panel.accepted_image_timestamps),
                }
            )
            timer = QTimer(panel)
            timer.setInterval(16)
            timer.timeout.connect(lambda target=heartbeat: target.append(time.monotonic()))
            timer.start()
            timers.append(timer)
            counter.timestamps.clear()
            panel.presentation_timestamps.clear()
            paint.timestamps.clear()
            heartbeat.clear()

        traced_baseline, _ = tracemalloc.get_traced_memory()
        if owns_tracing:
            tracemalloc.reset_peak()
        wall_start, cpu_start = time.monotonic(), time.process_time()
        end = wall_start + duration
        while time.monotonic() < end:
            app.processEvents()
            time.sleep(0.001)
        wall, cpu = time.monotonic() - wall_start, time.process_time() - cpu_start
        traced_current, traced_peak = tracemalloc.get_traced_memory()
        for timer in timers:
            timer.stop()
        for panel, paint, heartbeat, camera, counter, snapshot in zip(
            panels, paints, heartbeats, cameras, counters, before, strict=True
        ):
            result["cameras"].append(
                {
                    "identifier": camera.identifier,
                    "metrics": collect_metrics(
                        panel,
                        paint,
                        heartbeat,
                        snapshot,
                        counter.timestamps,
                        [],
                        wall_start,
                        wall,
                        cpu,
                        {"acquired_image_dimensions": [width, height]},
                    ),
                    "stage_durations": {
                        "conversion_including_detached_qimage_copy": duration_summary(panel.conversion_durations),
                        "gui_pixmap_presentation": duration_summary(panel.presentation_durations),
                        "preview_scaling_and_fps_overlay": duration_summary(panel.preview_scale_durations),
                    },
                    "simulated_frame_payload_bytes": width * height,
                    "simulated_source_ownership": "newly allocated uint8 mono array delivered directly via new_frame; no SDK buffer reuse",
                    "converter_ownership": "ImageConversionWorker receives ndarray from signal and emits detached QImage copy",
                }
            )
        process_info: dict[str, Any] = {
            "wall_seconds": wall,
            "cpu_seconds": cpu,
            "cpu_wall_ratio": cpu / wall if wall else 0,
            "python_traced_current_bytes_after_measurement": traced_current,
            "python_traced_peak_bytes_during_measurement": traced_peak,
            "python_traced_baseline_bytes_before_measurement": traced_baseline,
            "python_traced_net_change_bytes_during_measurement": traced_current - traced_baseline,
            "python_tracing_owned_by_characterizer": owns_tracing,
            "python_traced_memory_scope": (
                "Python allocations; includes the reported warmup baseline, excludes native NumPy/Qt buffers. "
                + (
                    "Peak reset at measurement start."
                    if owns_tracing
                    else "Caller-owned tracing and its existing peak preserved."
                )
            ),
            **process_memory_mb(),
        }
        result["process"] = process_info
        probe = cameras[0]._make_frame(0)
        copy_durations: list[float] = []
        for _ in range(100):
            copy_started = time.perf_counter()
            copied = probe.copy()
            copy_durations.append(time.perf_counter() - copy_started)
            if copied.shape != probe.shape:
                raise AssertionError("NumPy frame copy changed image dimensions")
        process_info["owned_array_copy_probe"] = {
            "duration": duration_summary(copy_durations),
            "bytes_per_copy": int(probe.nbytes),
            "scope": "100 NumPy uint8 mono array copies; memory-copy proxy, not an SDK-owned-buffer timing",
        }
    except Exception as exc:  # noqa: BLE001 - retain partial evidence and always clean up.
        result["measurement_error"] = str(exc)
    finally:
        for panel in panels:
            panel.prepare_camera_shutdown()
        for camera in cameras:
            camera.close()
        for panel in panels:
            panel.close()
        for panel in panels:
            thread = panel.conversion_thread
            if thread is not None:
                thread.wait()
        app.processEvents()
        result["cleanup"] = {
            "cameras_closed": all(not camera.is_streaming for camera in cameras),
            "conversion_threads_stopped": all(
                panel.conversion_thread is None or not panel.conversion_thread.isRunning() for panel in panels
            ),
        }
        if owns_tracing and all(result["cleanup"].values()):
            tracemalloc.stop()
        for panel in panels:
            panel.deleteLater()
        for camera in cameras:
            camera.deleteLater()
        drain_deferred_deletes(app)
        write_json(output, result, indent=2, allow_nan=False)
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cameras", type=int, choices=(1, 2), default=1)
    parser.add_argument("--duration", type=float, default=10)
    parser.add_argument("--width", type=int, default=640)
    parser.add_argument("--height", type=int, default=480)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    result = characterize(
        camera_count=args.cameras, duration=args.duration, width=args.width, height=args.height, output=args.output
    )
    if result.get("measurement_error"):
        raise SystemExit(result["measurement_error"])
    if not all(result["cleanup"].values()):
        raise SystemExit(f"Cleanup failed: {result['cleanup']}")
    print(f"Measured {args.cameras} simulated camera(s), {args.width}x{args.height}, {args.duration:g}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
