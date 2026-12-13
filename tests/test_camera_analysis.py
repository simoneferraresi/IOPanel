"""Regression tests for camera frame analysis, bit-depth scaling, and VimbaCam safety."""

from __future__ import annotations

import threading
import time
import types

import numpy as np
import pytest
from PySide6.QtCore import Qt

from hardware import camera as camera_mod
from hardware.camera import VimbaCam
from hardware.camera_analysis import analyze_frames
from hardware.camera_capabilities import (
    ROI,
    FeatureCapability,
    inspect_view_mode_geometry,
    read_roi,
    resolve_feature_aliases,
)


class _FakeFeature:
    def __init__(self, value, bounds=None, increment=None, writable=True, readable=True, entries=()):
        self.value = value
        self.bounds = bounds
        self.increment = increment
        self.writable = writable
        self.readable = readable
        self.entries = entries
        self.set_calls: list[object] = []

    def get(self):
        if not self.readable:
            raise RuntimeError("read denied")
        return self.value

    def set(self, value):
        if not self.writable:
            raise RuntimeError("write denied")
        self.set_calls.append(value)
        self.value = value

    def is_readable(self):
        return self.readable

    def is_writeable(self):
        return self.writable

    def get_range(self):
        if self.bounds is None:
            raise RuntimeError("no numeric range")
        return self.bounds

    def get_increment(self):
        return self.increment

    def get_unit(self):
        return ""

    def get_available_entries(self):
        return self.entries


class _FakeDevice:
    def __init__(self, features: dict[str, _FakeFeature]):
        self.features = features

    def get_feature_by_name(self, name: str):
        if name not in self.features:
            raise KeyError(name)
        return self.features[name]

    def get_id(self) -> str:
        return "DEV_FAKE"


def test_analyze_frames_vmbpy_mono8_3d_square_asymmetric_centroid():
    """IOP-090 / NEW-002: (H, W, 1) VmbPy Mono8 frames must normalize to 2D before centroid math."""
    frame_2d = np.zeros((16, 16), dtype=np.uint8)
    frame_2d[2, 12] = 200  # x=12, y=2 (asymmetric to catch silent 3D broadcasting bug)
    frame_3d = frame_2d[:, :, np.newaxis]

    result_2d = analyze_frames([frame_2d, frame_2d], centroid=True)
    result_3d = analyze_frames([frame_3d, frame_3d], centroid=True)

    assert result_3d["centroid_mean_x"] == pytest.approx(12.0)
    assert result_3d["centroid_mean_y"] == pytest.approx(2.0)
    assert result_3d["centroid_mean_x"] == pytest.approx(result_2d["centroid_mean_x"])
    assert result_3d["centroid_mean_y"] == pytest.approx(result_2d["centroid_mean_y"])
    assert result_3d["mean_intensity"] == pytest.approx(result_2d["mean_intensity"])
    assert result_3d["integrated_signal_mean"] == pytest.approx(result_2d["integrated_signal_mean"])


def test_analyze_frames_vmbpy_mono8_3d_nonsquare_sensor_and_roi():
    """IOP-090 / NEW-002: Non-square (H, W, 1) frames and ROIs must not fail broadcasting."""
    frame = np.zeros((24, 36, 1), dtype=np.uint8)
    frame[13, 19, 0] = 220  # Full-frame coordinates (x=19, y=13)

    full = analyze_frames([frame], centroid=True)
    assert full["centroid_mean_x"] == pytest.approx(19.0)
    assert full["centroid_mean_y"] == pytest.approx(13.0)

    roi_nonsquare = analyze_frames([frame], signal_roi=(10, 5, 14, 12), centroid=True)
    assert roi_nonsquare["centroid_mean_x"] == pytest.approx(19.0)
    assert roi_nonsquare["centroid_mean_y"] == pytest.approx(13.0)

    roi_square = analyze_frames([frame], signal_roi=(10, 5, 12, 12), centroid=True)
    assert roi_square["centroid_mean_x"] == pytest.approx(19.0)
    assert roi_square["centroid_mean_y"] == pytest.approx(13.0)


def test_analyze_frames_color_bgr8_and_bgra8_excludes_alpha():
    """IOP-090: 3-channel color and 4-channel BGRA frames compute 2D centroid without alpha bias."""
    bgr = np.zeros((16, 20, 3), dtype=np.uint8)
    bgr[3, 14, :] = (180, 120, 60)

    bgra = np.zeros((16, 20, 4), dtype=np.uint8)
    bgra[:, :, 3] = 255  # Opaque alpha everywhere must NOT affect centroid or saturation
    bgra[3, 14, :3] = (180, 120, 60)

    res_bgr = analyze_frames([bgr], centroid=True)
    res_bgra = analyze_frames([bgra], centroid=True)

    assert res_bgr["centroid_mean_x"] == pytest.approx(14.0)
    assert res_bgr["centroid_mean_y"] == pytest.approx(3.0)
    assert res_bgra["centroid_mean_x"] == pytest.approx(14.0)
    assert res_bgra["centroid_mean_y"] == pytest.approx(3.0)
    assert res_bgra["near_saturated_fraction"] == pytest.approx(0.0)


def test_analyze_frames_rejects_invalid_channel_count_and_empty_frames():
    with pytest.raises(ValueError, match="at least one non-empty 2D frame"):
        analyze_frames([])
    with pytest.raises(ValueError, match="Unsupported frame channel count"):
        analyze_frames([np.zeros((8, 8, 2), dtype=np.uint8)], centroid=True)
    with pytest.raises(ValueError, match="Unsupported frame channel count"):
        analyze_frames([np.zeros((8, 8, 5), dtype=np.uint8)], centroid=True)


def test_analyze_frames_uint16_default_and_explicit_bit_depth_saturation():
    """IOP-029 / SCI-008: uint16 mid-scale frames must not report 100% saturation against 250."""
    mid_12bit = np.full((16, 16), 1000, dtype=np.uint16)
    full_12bit = np.full((16, 16), 4095, dtype=np.uint16)
    full_16bit = np.full((16, 16), 65535, dtype=np.uint16)

    assert analyze_frames([mid_12bit])["near_saturated_fraction"] == pytest.approx(0.0)
    assert analyze_frames([full_12bit])["near_saturated_fraction"] == pytest.approx(0.0)
    assert analyze_frames([full_16bit])["near_saturated_fraction"] == pytest.approx(1.0)

    assert analyze_frames([mid_12bit], bit_depth=12)["near_saturated_fraction"] == pytest.approx(0.0)
    assert analyze_frames([full_12bit], bit_depth=12)["near_saturated_fraction"] == pytest.approx(1.0)


def test_analyze_frames_rejects_non_finite_and_bool_thresholds():
    frame = np.full((8, 8), 100, dtype=np.uint8)
    for bad in (float("nan"), float("inf"), float("-inf"), True, False):
        with pytest.raises(ValueError):
            analyze_frames([frame], saturation_threshold=bad)  # type: ignore[arg-type]
    for bad_bits in (0, -1, True):
        with pytest.raises(ValueError):
            analyze_frames([frame], bit_depth=bad_bits)  # type: ignore[arg-type]


def test_restore_view_mode_baseline_lowers_rate_before_roi_expand_and_skips_restart_by_default():
    """IOP-028 / HW-009: Lower FPS before ROI enlargement, skip stream restart on shutdown by default."""
    events: list[tuple[object, ...]] = []
    features: dict[str, _FakeFeature] = {}

    class _LoggedFeature(_FakeFeature):
        def __init__(self, name: str, value, bounds=None, increment=None):
            super().__init__(value, bounds, increment)
            self.name = name

        def set(self, value):
            events.append(("write", self.name, value))
            if self.name == "Height" and int(value) > 480 and float(features["AcquisitionFrameRate"].value) > 25.0:
                raise RuntimeError("Rate exceeds legal full-frame maximum")
            super().set(value)

    class _DynamicRate(_LoggedFeature):
        def get_range(self):
            return 1.0, (50.0 if int(features["Height"].value) <= 480 else 25.0)

    features.update(
        {
            "Width": _LoggedFeature("Width", 1292, (1, 1292), 1),
            "Height": _LoggedFeature("Height", 480, (1, 964), 1),
            "OffsetX": _LoggedFeature("OffsetX", 0, (0, 1292), 1),
            "OffsetY": _LoggedFeature("OffsetY", 242, (0, 964), 1),
            "WidthMax": _FakeFeature(1292),
            "HeightMax": _FakeFeature(964),
            "AcquisitionFrameRate": _DynamicRate("AcquisitionFrameRate", 45.0, (1.0, 50.0), 0.1),
            "AcquisitionFrameRateEnable": _LoggedFeature("AcquisitionFrameRateEnable", True),
        }
    )

    class _StreamingDevice(_FakeDevice):
        def stop_streaming(self):
            events.append(("stop",))

        def start_streaming(self, *_args, **_kwargs):
            events.append(("start",))

    cam = VimbaCam("restore-order")
    cam.device = _StreamingDevice(features)
    cam.is_streaming = True
    baseline = {
        "roi": ROI(1292, 964, 0, 0),
        "rate": 20.0,
        "enable": FeatureCapability("AcquisitionFrameRateEnable", True, True, True, "bool", False),
    }

    cam.restore_view_mode_baseline(baseline)

    rate_idx = next(i for i, ev in enumerate(events) if ev[:2] == ("write", "AcquisitionFrameRate"))
    height_idx = next(i for i, ev in enumerate(events) if ev[:2] == ("write", "Height"))
    assert events[0] == ("stop",)
    assert rate_idx < height_idx
    assert ("start",) not in events
    assert cam.is_streaming is False
    assert features["Height"].value == 964
    assert features["AcquisitionFrameRate"].value == pytest.approx(20.0)
    assert features["AcquisitionFrameRateEnable"].value is False

    # Explicit restart_streaming=True restarts the stream when requested.
    events.clear()
    features["Height"].value = 480
    features["AcquisitionFrameRate"].value = 45.0
    cam.is_streaming = True
    cam.restore_view_mode_baseline(baseline, restart_streaming=True)
    assert events[-1] == ("start",)
    assert cam.is_streaming is True


def test_apply_view_mode_rollback_lowers_rate_and_preserves_unrecognized_enable():
    """IOP-028 / NEW-003: Rollback lowers rate before ROI expand and never writes Off for unrecognized enum."""
    events: list[tuple[object, ...]] = []
    features: dict[str, _FakeFeature] = {}
    fail_high_rate = {"armed": True}

    class _LoggedFeature(_FakeFeature):
        def __init__(self, name: str, value, bounds=None, increment=None, entries=()):
            super().__init__(value, bounds, increment, entries=entries)
            self.name = name

        def set(self, value):
            events.append(("write", self.name, value))
            if self.name == "AcquisitionFrameRate" and fail_high_rate["armed"] and float(value) > 40.0:
                fail_high_rate["armed"] = False
                # Simulate rate already raised to 40, then failing on target write
                self.value = 40.0
                raise RuntimeError("injected target rate write failure")
            if self.name == "Height" and int(value) > 480 and float(features["AcquisitionFrameRate"].value) > 30.0:
                raise RuntimeError("Cannot expand ROI while rate > 30")
            super().set(value)

    class _DynamicRate(_LoggedFeature):
        def get_range(self):
            return 1.0, (60.0 if int(features["Height"].value) <= 480 else 30.0)

    features.update(
        {
            "Width": _LoggedFeature("Width", 1292, (1, 1292), 1),
            "Height": _LoggedFeature("Height", 964, (1, 964), 1),
            "OffsetX": _LoggedFeature("OffsetX", 0, (0, 1292), 1),
            "OffsetY": _LoggedFeature("OffsetY", 0, (0, 964), 1),
            "WidthMax": _FakeFeature(1292),
            "HeightMax": _FakeFeature(964),
            "AcquisitionFrameRate": _DynamicRate("AcquisitionFrameRate", 25.0, (1.0, 30.0), 0.1),
            "AcquisitionFrameRateEnable": _LoggedFeature(
                "AcquisitionFrameRateEnable", "Basic", entries=("Off", "Basic", "On")
            ),
        }
    )

    class _StreamingDevice(_FakeDevice):
        def stop_streaming(self):
            events.append(("stop",))

        def start_streaming(self, *_args, **_kwargs):
            events.append(("start",))

    cam = VimbaCam("rollback-unrecognized-enable")
    cam.device = _StreamingDevice(features)
    cam.is_streaming = True

    with pytest.raises(RuntimeError, match="injected target rate write failure"):
        cam.apply_view_mode(1292, 480, maximize_rate=True)

    # ROI was rolled back to 964 without hitting the rate > 30 guard, and "Basic" was NOT overwritten with "Off".
    assert features["Height"].value == 964
    assert features["AcquisitionFrameRate"].value == pytest.approx(25.0)
    assert features["AcquisitionFrameRateEnable"].value == "Basic"
    assert features["AcquisitionFrameRateEnable"].set_calls == []


def test_exposure_time_abs_alias_and_optional_auto_features_on_sfnc_camera():
    """IOP-028 / HW-009: Concrete alias 'ExposureTimeAbs' resolves SFNC 'ExposureTime'; auto features are optional."""
    assert resolve_feature_aliases("ExposureTimeAbs") == ("ExposureTimeAbs", "ExposureTime")
    exposure = _FakeFeature(1500.0, (10.0, 100000.0), 1.0)
    gain = _FakeFeature(4.0, (0.0, 24.0), 0.5)
    cam = VimbaCam("sfnc-cam")
    cam.device = _FakeDevice({"ExposureTime": exposure, "Gain": gain})

    assert cam.get_feature_range("ExposureTimeAbs") == (10.0, 100000.0)
    assert cam.is_feature_writable("ExposureTimeAbs") is True
    assert cam.set_exposure(2500.0) is True
    assert exposure.value == pytest.approx(2500.0)
    assert cam.set_gain(6.0) is True
    assert gain.value == pytest.approx(6.0)


def test_vimba_cam_rejects_non_finite_and_bool_parameter_writes():
    """BLIND-002: Hardware setters reject NaN, +/-Inf, and bool before touching SDK features."""
    exposure = _FakeFeature(1000.0, (10.0, 50000.0), 1.0)
    gain = _FakeFeature(2.0, (0.0, 24.0), 0.1)
    gamma = _FakeFeature(1.0, (0.4, 2.4), 0.01)
    rate = _FakeFeature(20.0, (1.0, 30.0), 0.1)
    cam = VimbaCam("non-finite")
    cam.device = _FakeDevice(
        {
            "ExposureTime": exposure,
            "Gain": gain,
            "Gamma": gamma,
            "AcquisitionFrameRate": rate,
        }
    )

    for bad in (float("nan"), float("inf"), float("-inf"), True, False):
        assert cam.set_exposure(bad) is False  # type: ignore[arg-type]
        assert cam.set_gain(bad) is False  # type: ignore[arg-type]
        assert cam.set_gamma(bad) is False  # type: ignore[arg-type]
        assert cam.set_frame_rate(bad) is False  # type: ignore[arg-type]

    assert exposure.set_calls == []
    assert gain.set_calls == []
    assert gamma.set_calls == []
    assert rate.set_calls == []


def test_set_pixel_format_prefers_mono8_and_pascal_case_bgr8_no_rgb8_swap(monkeypatch):
    """IOP-029 / TEST-004: PascalCase VmbPy PixelFormat.Bgr8 selected cleanly without RGB8 swap."""

    class _Fmt:
        def __init__(self, name: str):
            self.name = name

        def __repr__(self) -> str:
            return f"PixelFormat.{self.name}"

    mono8 = _Fmt("Mono8")
    rgb8 = _Fmt("Rgb8")
    bgr8 = _Fmt("Bgr8")
    bgra8 = _Fmt("Bgra8")

    fake_pf = types.SimpleNamespace(Mono8=mono8, Bgr8=bgr8, Bgra8=bgra8)
    monkeypatch.setattr(camera_mod, "PixelFormat", fake_pf)
    monkeypatch.setattr(camera_mod, "OPENCV_PIXEL_FORMATS", (mono8, bgr8, bgra8))
    monkeypatch.setattr(camera_mod, "MONO_PIXEL_FORMATS", (mono8,))
    monkeypatch.setattr(camera_mod, "COLOR_PIXEL_FORMATS", (rgb8, bgr8, bgra8))
    monkeypatch.setattr(
        camera_mod,
        "intersect_pixel_formats",
        lambda first, second: tuple(item for item in first if item in second),
    )

    class _PixelDevice:
        def __init__(self, formats):
            self._formats = formats
            self.selected = None

        def get_pixel_formats(self):
            return list(self._formats)

        def set_pixel_format(self, fmt):
            self.selected = fmt

    # Color camera exposing [Rgb8, Bgra8, Bgr8] selects Bgr8 (never Rgb8).
    color_dev = _PixelDevice([rgb8, bgra8, bgr8])
    cam = VimbaCam("color-pascal")
    cam.device = color_dev
    cam._set_pixel_format()
    assert color_dev.selected is bgr8
    assert cam.is_mono is False

    # Color camera without Bgr8 falls back to Bgra8 (still OpenCV-compatible).
    bgra_dev = _PixelDevice([rgb8, bgra8])
    cam2 = VimbaCam("color-bgra")
    cam2.device = bgra_dev
    cam2._set_pixel_format()
    assert bgra_dev.selected is bgra8
    assert cam2.is_mono is False

    # Monochrome camera prefers Mono8.
    mono_dev = _PixelDevice([mono8, bgr8])
    cam3 = VimbaCam("mono-pascal")
    cam3.device = mono_dev
    cam3._set_pixel_format()
    assert mono_dev.selected is mono8
    assert cam3.is_mono is True


def test_frame_handler_decoupled_from_feature_lock_and_avoids_dead_buffer(monkeypatch):
    """IOP-021 / IOP-051: _frame_handler requeues without self.lock, skips frame_buffer, detaches on flip."""
    monkeypatch.setattr(camera_mod, "FrameStatus", types.SimpleNamespace(Complete="Complete"))
    cam = VimbaCam("decoupled", flip_horizontal=True)
    cam.device = object()
    with cam._frame_callback_condition:
        cam._is_closing = False
        cam._stream_accepting_frames = True

    source = np.arange(16, dtype=np.uint8).reshape(4, 4)
    emitted: list[np.ndarray] = []
    requeued: list[object] = []
    cam.new_frame.connect(emitted.append, Qt.ConnectionType.DirectConnection)

    class _FakeFrame:
        def get_status(self):
            return camera_mod.FrameStatus.Complete

        def as_opencv_image(self):
            return source

    class _FakeCamArg:
        def queue_frame(self, frame):
            requeued.append(frame)

    # Hold cam.lock on this thread while running _frame_handler on a worker thread: must NOT deadlock!
    worker_done = threading.Event()
    worker_error: list[BaseException] = []

    def run_callback():
        try:
            cam._frame_handler(_FakeCamArg(), None, _FakeFrame())  # type: ignore[arg-type]
        except BaseException as exc:  # noqa: BLE001
            worker_error.append(exc)
        finally:
            worker_done.set()

    cam.lock.lock()
    try:
        t = threading.Thread(target=run_callback, daemon=True)
        t.start()
        assert worker_done.wait(timeout=2.0), "_frame_handler deadlocked waiting on cam.lock!"
        t.join(timeout=2.0)
    finally:
        cam.lock.unlock()

    assert worker_error == []
    assert len(requeued) == 1
    assert len(emitted) == 1
    assert np.array_equal(emitted[0], np.fliplr(source))
    assert not np.may_share_memory(emitted[0], source)
    assert cam.frame_buffer.get_latest_frame() is None


def test_vimba_cam_concurrent_open_and_close_releases_device_without_leak(monkeypatch):
    """NEW-006: close() during _open_device_internal() must exit the entered device cleanly."""
    cam = VimbaCam("open-close-race")
    monkeypatch.setattr(camera_mod, "VIMBA_AVAILABLE", True)

    entered_event = threading.Event()
    proceed_event = threading.Event()
    exit_calls = 0

    class _RacingCamera:
        def __enter__(self):
            entered_event.set()
            assert proceed_event.wait(timeout=3.0)
            return self

        def __exit__(self, *_args):
            nonlocal exit_calls
            exit_calls += 1

        def start_streaming(self, *_args, **_kwargs):
            raise AssertionError("start_streaming must not be called after concurrent close()")

        def stop_streaming(self):
            return None

    class _FakeVmbSystem:
        @staticmethod
        def get_instance():
            return object()

    monkeypatch.setattr(camera_mod, "VmbSystem", _FakeVmbSystem)
    monkeypatch.setattr(camera_mod, "wait_for_camera_by_id", lambda *_a, **_kw: _RacingCamera())

    open_result: list[bool] = []
    opener = threading.Thread(target=lambda: open_result.append(cam.open()), daemon=True)
    opener.start()
    assert entered_event.wait(timeout=3.0)

    # Close while open() is still inside __enter__() (before self.device is assigned).
    cam.close()
    proceed_event.set()
    opener.join(timeout=3.0)
    assert not opener.is_alive()

    assert open_result == [False]
    assert exit_calls == 1
    assert cam.device is None
    assert cam.is_streaming is False


def test_vimba_cam_recover_once_aborts_immediately_on_discovery_cancel_event():
    """BLIND-011: Setting _discovery_cancel_event aborts recover_once() promptly without clearing the event."""
    cam = VimbaCam("cancel-recover")
    cam._RECOVERY_DELAY_SECONDS = 5.0
    cancel_event = threading.Event()
    cam.set_discovery_cancel_event(cancel_event)

    timer = threading.Timer(0.05, cancel_event.set)
    timer.start()
    started = time.perf_counter()
    try:
        ok = cam.recover_once()
    finally:
        timer.cancel()
    elapsed = time.perf_counter() - started

    assert ok is False
    assert elapsed < 1.5
    assert cancel_event.is_set() is True


def test_inspect_view_mode_geometry_and_read_roi_minimize_sdk_calls():
    """IOP-021: Targeted view-mode geometry & ROI helpers avoid full 218-call inspect_camera() storm."""
    sdk_calls = 0

    class _CountingFeature(_FakeFeature):
        def _bump(self):
            nonlocal sdk_calls
            sdk_calls += 1

        def get(self):
            self._bump()
            return super().get()

        def is_readable(self):
            self._bump()
            return super().is_readable()

        def is_writeable(self):
            self._bump()
            return super().is_writeable()

        def get_range(self):
            self._bump()
            return super().get_range()

        def get_increment(self):
            self._bump()
            return super().get_increment()

    class _CountingDevice(_FakeDevice):
        def get_feature_by_name(self, name: str):
            nonlocal sdk_calls
            sdk_calls += 1
            return super().get_feature_by_name(name)

    device = _CountingDevice(
        {
            "Width": _CountingFeature(1292, (1, 1292), 1),
            "Height": _CountingFeature(964, (1, 964), 1),
            "OffsetX": _CountingFeature(0, (0, 1292), 1),
            "OffsetY": _CountingFeature(0, (0, 964), 1),
            "WidthMax": _CountingFeature(1292),
            "HeightMax": _CountingFeature(964),
        }
    )

    roi = read_roi(device)
    geom = inspect_view_mode_geometry(device)

    assert roi == ROI(1292, 964, 0, 0)
    assert geom["width_max"]["value"] == 1292
    assert geom["height_max"]["value"] == 964
    assert geom["offset_x"]["minimum"] == 0
    assert geom["offset_y"]["increment"] == 1
    assert sdk_calls <= 30
