"""VimbaCam Qt driver, view-mode safety, pixel format, frame callback decoupling, and context ownership tests."""

from __future__ import annotations

import logging
import threading
import time
import types
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any, Self

import numpy as np
import pytest
from PySide6.QtCore import Qt

from hardware import camera
from hardware.camera import FrameBuffer, VimbaCam
from hardware.camera_capabilities import ROI, FeatureCapability, resolve_feature_aliases
from hardware.simulated_camera import SimulatedCamera
from tests.pure_helpers import FakeDevice, FakeFeature

# =============================================================================
# Shared Streaming & Lifecycle Doubles
# =============================================================================


class _LoggedFeature(FakeFeature):
    def __init__(
        self,
        name: str,
        value: Any,
        events: list[tuple[object, ...]],
        bounds=None,
        increment=None,
        entries=(),
        *,
        on_set: Callable[[str, Any, _LoggedFeature], None] | None = None,
        dynamic_range: Callable[[], tuple[float, float]] | None = None,
    ) -> None:
        super().__init__(value, bounds, increment, entries=entries)
        self.name, self._events, self._on_set, self._dynamic_range = name, events, on_set, dynamic_range

    def get_range(self):
        return self._dynamic_range() if self._dynamic_range is not None else super().get_range()

    def set(self, value: Any) -> None:
        self._events.append(("write", self.name, value))
        if self._on_set is not None:
            self._on_set(self.name, value, self)
        super().set(value)


class _StreamingDevice(FakeDevice):
    def __init__(self, features: dict[str, FakeFeature], events: list[tuple[object, ...]]) -> None:
        super().__init__(features)
        self._events = events

    def stop_streaming(self) -> None:
        self._events.append(("stop",))

    def start_streaming(self, *_args: Any, **_kwargs: Any) -> None:
        self._events.append(("start",))


def _make_streaming_view_cam(
    cam_id: str,
    *,
    init_height: int,
    init_offset_y: int,
    init_rate: float,
    small_height_cutoff: int,
    small_max_fps: float,
    full_max_fps: float,
    enable_feature: tuple[Any, tuple[Any, ...]] | None = None,
    on_set: Callable[[str, Any, _LoggedFeature, dict[str, FakeFeature]], None] | None = None,
    extra_features: dict[str, FakeFeature] | None = None,
) -> tuple[VimbaCam, dict[str, FakeFeature], list[tuple[object, ...]]]:
    events: list[tuple[object, ...]] = []
    features: dict[str, FakeFeature] = {}
    hook = (lambda n, v, f: on_set(n, v, f, features)) if on_set is not None else None
    rate_range = lambda: (1.0, small_max_fps if int(features["Height"].value) <= small_height_cutoff else full_max_fps)
    features.update(
        {
            "Width": _LoggedFeature("Width", 1292, events, (1, 1292), 1, on_set=hook),
            "Height": _LoggedFeature("Height", init_height, events, (1, 964), 1, on_set=hook),
            "OffsetX": _LoggedFeature("OffsetX", 0, events, (0, 1292), 1, on_set=hook),
            "OffsetY": _LoggedFeature("OffsetY", init_offset_y, events, (0, 964), 1, on_set=hook),
            "WidthMax": FakeFeature(1292),
            "HeightMax": FakeFeature(964),
            "AcquisitionFrameRate": _LoggedFeature(
                "AcquisitionFrameRate",
                init_rate,
                events,
                (1.0, small_max_fps),
                0.1,
                on_set=hook,
                dynamic_range=rate_range,
            ),
        }
    )
    if enable_feature is not None:
        features["AcquisitionFrameRateEnable"] = _LoggedFeature(
            "AcquisitionFrameRateEnable", enable_feature[0], events, entries=enable_feature[1], on_set=hook
        )
    if extra_features:
        features.update(extra_features)
    cam = VimbaCam(cam_id)
    cam.device, cam.is_streaming = _StreamingDevice(features, events), True
    return cam, features, events


class _LifecycleFakeCamera:
    def __init__(self, *, enter_error=None, start_error=None, stop_event: threading.Event | None = None):
        self.enter_error, self.start_error, self.stop_event = enter_error, start_error, stop_event
        self.enter_calls = self.exit_calls = self.start_calls = 0

    def get_id(self):
        return "fake-camera"

    def __enter__(self):
        self.enter_calls += 1
        if self.enter_error:
            raise self.enter_error
        return self

    def __exit__(self, *_args):
        self.exit_calls += 1

    def start_streaming(self, *_args, **_kwargs):
        self.start_calls += 1
        if self.start_error:
            raise self.start_error

    def stop_streaming(self):
        if self.stop_event is not None:
            self.stop_event.set()


def _make_lifecycle_camera(monkeypatch, device):
    monkeypatch.setattr(camera, "VIMBA_AVAILABLE", True)
    inst = type("Inst", (), {"get_all_cameras": lambda _s: [device]})()
    monkeypatch.setattr(camera, "VmbSystem", type("Sys", (), {"get_instance": staticmethod(lambda: inst)}))
    return camera.VimbaCam("fake-camera")


# =============================================================================
# 1. Configuration, Frame Rate, View-Mode Safe Rate Step-Down & Pixel Formats
# =============================================================================


def test_missing_optional_genicam_features_do_not_abort_camera_configuration(monkeypatch, caplog):
    acq_mode, trigger_mode = FakeFeature("SingleFrame", writable=True), FakeFeature("On", writable=False)
    cam = VimbaCam("fake-config")
    cam.device = FakeDevice({"AcquisitionMode": acq_mode, "TriggerMode": trigger_mode})
    pixel_calls: list[bool] = []
    monkeypatch.setattr(cam, "_set_pixel_format", lambda: pixel_calls.append(True))
    with caplog.at_level("INFO", logger="LabApp.camera"):
        cam._configure_camera()
    assert pixel_calls == [True] and acq_mode.value == "Continuous" and trigger_mode.value == "On"
    assert cam.device is not None and any("ExposureAuto" in r.getMessage() for r in caplog.records)
    assert any("Gamma" in r.getMessage() for r in caplog.records)

    empty = VimbaCam("fake-empty-config")
    empty.device = FakeDevice({})
    empty_calls: list[bool] = []
    monkeypatch.setattr(empty, "_set_pixel_format", lambda: empty_calls.append(True))
    empty._configure_camera()
    assert empty_calls == [True] and empty.device is not None


@pytest.mark.parametrize(
    ("init_enable", "expected_enable", "entries"), [(False, True, ()), ("Off", "On", ("Off", "On"))]
)
def test_frame_rate_set_is_explicit_enables_control_and_refreshes_with_geometry(init_enable, expected_enable, entries):
    rate, enable = FakeFeature(30.0, (1.0, 60.0), 0.5), FakeFeature(init_enable, entries=entries)
    cam = VimbaCam("fake-rate")
    cam.device = FakeDevice({"AcquisitionFrameRate": rate, "AcquisitionFrameRateEnable": enable})
    assert cam.get_frame_rate_capability()["enable_required"] is True
    assert cam.set_frame_rate(45.0) and enable.value == expected_enable and rate.value == 45.0
    assert cam.set_frame_rate(60.1) is False and rate.value == 45.0

    height = FakeFeature(964, (8, 964), 4)
    dyn = FakeFeature(30.0, (1.0, 30.0), 0.1)
    dyn.get_range = lambda: (1.0, 30.0 if height.value == 964 else 60.0)  # type: ignore[method-assign]
    cam.device = FakeDevice({"Height": height, "AcquisitionFrameRate": dyn})
    assert cam.get_frame_rate_capability()["feature"].maximum == 30.0
    height.value = 480
    assert cam.get_frame_rate_capability()["feature"].maximum == 60.0


def test_view_mode_enlargement_restore_and_rollback_lower_rate_safely():
    """IOP-028 / HW-009 / NEW-003: Safe rate step-down before ROI enlargement, shutdown skip-restart & enum rollback."""

    # 1. Enlarging from fast small ROI (120px @ 145 fps -> 964px @ 30 fps) lowers rate before writing Height.
    def _enlarge_guard(name, val, _feat, feats):
        if name == "AcquisitionFrameRate" and float(val) > (145.0 if feats["Height"].value <= 120 else 30.0):
            raise RuntimeError("illegal rate for geometry")

    cam, feats, events = _make_streaming_view_cam(
        "fast-small",
        init_height=120,
        init_offset_y=422,
        init_rate=145.0,
        small_height_cutoff=120,
        small_max_fps=145.0,
        full_max_fps=30.0,
        on_set=_enlarge_guard,
        extra_features={
            "Gain": FakeFeature(7.5, (0.0, 24.0), 0.1),
            "ExposureTime": FakeFeature(12000.0, (10.0, 100000.0), 2.0),
        },
    )
    res = cam.apply_view_mode(1292, 964)
    assert events[0] == ("stop",) and events[-1] == ("start",)
    assert next(i for i, e in enumerate(events) if e[:2] == ("write", "AcquisitionFrameRate")) < next(
        i for i, e in enumerate(events) if e[:2] == ("write", "Height")
    )
    assert len([e for e in events if e[0] == "write"]) >= 5
    assert feats["AcquisitionFrameRate"].value == pytest.approx(30.0) and res["roi"].height == 964
    assert res["roi_cap_fps"] == pytest.approx(30.0) and feats["Gain"].value == pytest.approx(7.5)
    assert feats["ExposureTime"].value == pytest.approx(12000.0)

    # 2. restore_view_mode_baseline lowers rate before ROI expand and skips restart by default (and restarts when asked).
    def _restore_guard(name, val, _feat, f):
        if name == "Height" and int(val) > 480 and float(f["AcquisitionFrameRate"].value) > 25.0:
            raise RuntimeError("Rate exceeds legal full-frame maximum")

    r_cam, r_feats, r_events = _make_streaming_view_cam(
        "restore-order",
        init_height=480,
        init_offset_y=242,
        init_rate=45.0,
        small_height_cutoff=480,
        small_max_fps=50.0,
        full_max_fps=25.0,
        enable_feature=(True, ()),
        on_set=_restore_guard,
    )
    baseline = {
        "roi": ROI(1292, 964, 0, 0),
        "rate": 20.0,
        "enable": FeatureCapability("AcquisitionFrameRateEnable", True, True, True, "bool", False),
    }
    r_cam.restore_view_mode_baseline(baseline)
    assert r_events[0] == ("stop",) and ("start",) not in r_events and r_cam.is_streaming is False
    assert next(i for i, e in enumerate(r_events) if e[:2] == ("write", "AcquisitionFrameRate")) < next(
        i for i, e in enumerate(r_events) if e[:2] == ("write", "Height")
    )
    assert r_feats["Height"].value == 964 and r_feats["AcquisitionFrameRate"].value == pytest.approx(20.0)
    assert r_feats["AcquisitionFrameRateEnable"].value is False

    r_events.clear()
    r_feats["Height"].value, r_feats["AcquisitionFrameRate"].value, r_cam.is_streaming = 480, 45.0, True
    r_cam.restore_view_mode_baseline(baseline, restart_streaming=True)
    assert r_events[-1] == ("start",) and r_cam.is_streaming is True

    # 3. Rollback after target rate failure lowers rate before ROI expand and never writes Off for unrecognized enum.
    armed = {"fail": True}

    def _rollback_guard(name, val, feat, f):
        if name == "AcquisitionFrameRate" and armed["fail"] and float(val) > 40.0:
            armed["fail"] = False
            feat.value = 40.0
            raise RuntimeError("injected target rate write failure")
        if name == "Height" and int(val) > 480 and float(f["AcquisitionFrameRate"].value) > 30.0:
            raise RuntimeError("Cannot expand ROI while rate > 30")

    rb_cam, rb_feats, _ = _make_streaming_view_cam(
        "rollback-enum",
        init_height=964,
        init_offset_y=0,
        init_rate=25.0,
        small_height_cutoff=480,
        small_max_fps=60.0,
        full_max_fps=30.0,
        enable_feature=("Basic", ("Off", "Basic", "On")),
        on_set=_rollback_guard,
    )
    with pytest.raises(RuntimeError, match="injected target rate write failure"):
        rb_cam.apply_view_mode(1292, 480, maximize_rate=True)
    assert rb_feats["Height"].value == 964 and rb_feats["AcquisitionFrameRate"].value == pytest.approx(25.0)
    assert (
        rb_feats["AcquisitionFrameRateEnable"].value == "Basic"
        and rb_feats["AcquisitionFrameRateEnable"].set_calls == 0
    )


def test_exposure_alias_non_finite_bool_rejections_and_frame_buffer():
    """IOP-028 / HW-009 / BLIND-002: SFNC alias resolution, strict numeric rejection, and detached FrameBuffer."""
    assert resolve_feature_aliases("ExposureTimeAbs") == ("ExposureTimeAbs", "ExposureTime")
    exp = FakeFeature(1500.0, (10.0, 100000.0), 1.0)
    gain = FakeFeature(4.0, (0.0, 24.0), 0.5)
    gamma = FakeFeature(1.0, (0.4, 2.4), 0.01)
    rate = FakeFeature(20.0, (1.0, 30.0), 0.1)
    cam = VimbaCam("sfnc-cam")
    cam.device = FakeDevice({"ExposureTime": exp, "Gain": gain, "Gamma": gamma, "AcquisitionFrameRate": rate})
    assert cam.get_feature_range("ExposureTimeAbs") == (10.0, 100000.0) and cam.is_feature_writable("ExposureTimeAbs")
    assert cam.set_exposure(2500.0) and exp.value == pytest.approx(2500.0)
    assert cam.set_gain(6.0) and gain.value == pytest.approx(6.0)

    exp_calls, gain_calls = exp.set_calls, gain.set_calls
    for bad in (float("nan"), float("inf"), float("-inf"), True, False):
        assert cam.set_exposure(bad) is False  # type: ignore[arg-type]
        assert cam.set_gain(bad) is False  # type: ignore[arg-type]
        assert cam.set_gamma(bad) is False  # type: ignore[arg-type]
        assert cam.set_frame_rate(bad) is False  # type: ignore[arg-type]
    assert (exp.set_calls, gain.set_calls, gamma.set_calls, rate.set_calls) == (exp_calls, gain_calls, 0, 0)

    buf = FrameBuffer()
    assert buf.get_latest_frame() is None and buf.buffer.maxlen == 1
    first, second = np.array([[1, 2], [3, 4]], dtype=np.uint8), np.array([[5, 6], [7, 8]], dtype=np.uint8)
    buf.add_frame(first)
    buf.add_frame(second)
    copied = buf.get_latest_frame()
    assert len(buf.buffer) == 1 and copied is not None and not np.shares_memory(copied, second)
    np.testing.assert_array_equal(copied, second)
    copied[0, 0] = 99
    assert second[0, 0] == 5
    buf.clear()
    assert buf.get_latest_frame() is None


def test_set_pixel_format_prefers_mono8_and_pascal_case_bgr8_no_rgb8_swap(monkeypatch):
    """IOP-029 / TEST-004: PascalCase VmbPy PixelFormat.Bgr8 selected cleanly without RGB8 swap."""

    class _Fmt:
        def __init__(self, name: str):
            self.name = name

        def __repr__(self) -> str:
            return f"PixelFormat.{self.name}"

    mono8, rgb8, bgr8, bgra8 = _Fmt("Mono8"), _Fmt("Rgb8"), _Fmt("Bgr8"), _Fmt("Bgra8")
    monkeypatch.setattr(camera, "PixelFormat", types.SimpleNamespace(Mono8=mono8, Bgr8=bgr8, Bgra8=bgra8))
    monkeypatch.setattr(camera, "OPENCV_PIXEL_FORMATS", (mono8, bgr8, bgra8))
    monkeypatch.setattr(camera, "MONO_PIXEL_FORMATS", (mono8,))
    monkeypatch.setattr(camera, "COLOR_PIXEL_FORMATS", (rgb8, bgr8, bgra8))
    monkeypatch.setattr(camera, "intersect_pixel_formats", lambda a, b: tuple(x for x in a if x in b))

    class _PixelDev:
        def __init__(self, fmts):
            self._fmts, self.selected = fmts, None

        def get_pixel_formats(self):
            return list(self._fmts)

        def set_pixel_format(self, fmt):
            self.selected = fmt

    for cid, fmts, expected, expected_mono in (
        ("color-pascal", [rgb8, bgra8, bgr8], bgr8, False),
        ("color-bgra", [rgb8, bgra8], bgra8, False),
        ("mono-pascal", [mono8, bgr8], mono8, True),
    ):
        dev, cam = _PixelDev(fmts), VimbaCam(cid)
        cam.device = dev
        cam._set_pixel_format()
        assert dev.selected is expected and cam.is_mono is expected_mono


# =============================================================================
# 2. VmbPy Context Ownership, Callback Decoupling, Rollback & Concurrent Close
# =============================================================================


@pytest.mark.parametrize("failure_point", ["configure", "cache", "start", "enter", "unexpected"])
def test_open_failure_rollback_releases_only_entered_context_once(monkeypatch, failure_point):
    device = _LifecycleFakeCamera(
        enter_error=camera.VmbCameraError("entry failed") if failure_point == "enter" else None,
        start_error=camera.VmbCameraError("stream start failed") if failure_point == "start" else None,
    )
    instance = _make_lifecycle_camera(monkeypatch, device)
    errors, connected = [], []
    instance.error.connect(errors.append)
    instance.connected.connect(lambda: connected.append(True))
    fail = lambda err: lambda: (_ for _ in ()).throw(err)
    if failure_point == "configure":
        monkeypatch.setattr(instance, "_configure_camera", fail(camera.VmbCameraError("configure failed")))
    elif failure_point == "unexpected":
        monkeypatch.setattr(instance, "_configure_camera", fail(RuntimeError("unexpected configuration defect")))
    else:
        monkeypatch.setattr(instance, "_configure_camera", lambda: None)
        monkeypatch.setattr(
            instance,
            "_update_settings_cache",
            fail(camera.VmbCameraError("cache failed")) if failure_point == "cache" else (lambda: None),
        )
    assert instance.open() is False
    expected_exits = 0 if failure_point == "enter" else 1
    assert (device.enter_calls, device.exit_calls, device.start_calls) == (
        1,
        expected_exits,
        int(failure_point == "start"),
    )
    assert instance.device is None and instance.is_streaming is False and connected == [] and errors
    if failure_point == "unexpected":
        assert any("Unexpected open error: unexpected configuration defect" in m for m in errors)
    instance.close()
    assert device.exit_calls == expected_exits and instance.device is None


def test_successful_internal_open_recovery_and_failure_reporting(monkeypatch, caplog):
    device = _LifecycleFakeCamera()
    instance = _make_lifecycle_camera(monkeypatch, device)
    monkeypatch.setattr(instance, "_configure_camera", lambda: None)
    monkeypatch.setattr(instance, "_update_settings_cache", lambda: None)
    assert (
        instance._open_device_internal() is True
        and instance.device is device
        and (device.enter_calls, device.exit_calls) == (1, 0)
    )
    instance.close()
    assert device.exit_calls == 1 and instance.device is None

    rec_dev = _LifecycleFakeCamera()
    snaps = [[], [rec_dev]]
    sys_obj = type("S", (), {"get_all_cameras": lambda _s: snaps.pop(0) if snaps else [rec_dev]})()
    monkeypatch.setattr(camera, "VmbSystem", type("V", (), {"get_instance": staticmethod(lambda: sys_obj)}))
    monkeypatch.setattr(camera.time, "sleep", lambda _d: None)
    assert (
        instance.recover_once() is True
        and (rec_dev.enter_calls, rec_dev.start_calls) == (1, 1)
        and instance.device is rec_dev
    )
    instance.close()

    # Exit cleanup error logging, discovery timeout, and unavailable VmbPy binding.
    class _ExitFailCam(_LifecycleFakeCamera):
        def __exit__(self, *_args):
            self.exit_calls += 1
            raise RuntimeError("cleanup failed")

    bad_dev = _ExitFailCam()
    inst2 = _make_lifecycle_camera(monkeypatch, bad_dev)
    monkeypatch.setattr(
        inst2, "_configure_camera", lambda: (_ for _ in ()).throw(camera.VmbCameraError("configuration failed"))
    )
    assert inst2.open() is False and bad_dev.exit_calls == 1 and inst2.device is None
    assert "configuration failed" in caplog.text and "cleanup failed" in caplog.text

    monkeypatch.setattr(camera, "VIMBA_AVAILABLE", True)
    monkeypatch.setattr(camera, "VmbSystem", type("Sys", (), {"get_instance": staticmethod(object)}))
    monkeypatch.setattr(
        camera,
        "wait_for_camera_by_id",
        lambda *_a, **_k: (_ for _ in ()).throw(camera.CameraNotFoundError(("fake-camera",), 10, ("DEV_Cam1",))),
    )
    inst3, errs = VimbaCam("fake-camera"), []
    inst3.error.connect(errs.append)
    assert inst3.open() is False and any("Camera discovery timeout" in m for m in errs) and inst3.device is None

    monkeypatch.setattr(camera, "VIMBA_AVAILABLE", False)
    assert VimbaCam.list_cameras() == []
    inst4, msgs = VimbaCam(identifier="test-camera", camera_name="Test Camera"), []
    inst4.error.connect(msgs.append)
    assert inst4.open() is False and msgs and "Vimba camera support is unavailable" in msgs[0]


def test_camera_close_waits_for_inflight_frame_callback_before_device_exit(monkeypatch):
    stop_event = threading.Event()
    device = _LifecycleFakeCamera(stop_event=stop_event)
    instance = _make_lifecycle_camera(monkeypatch, device)
    instance.device, instance.is_streaming, instance._active_frame_callbacks = device, True, 1
    closer = threading.Thread(target=instance.close)
    closer.start()
    assert stop_event.wait(timeout=2.0)
    with instance._frame_callback_condition:
        assert instance._is_closing and device.exit_calls == 0
        instance._active_frame_callbacks -= 1
        instance._frame_callback_condition.notify_all()
    closer.join(timeout=2.0)
    assert not closer.is_alive() and device.exit_calls == 1


def test_frame_handler_decoupled_from_feature_lock_and_avoids_dead_buffer(monkeypatch):
    """IOP-021 / IOP-051: _frame_handler requeues without self.lock, skips frame_buffer, detaches on flip."""
    monkeypatch.setattr(camera, "FrameStatus", types.SimpleNamespace(Complete="Complete"))
    cam = VimbaCam("decoupled", flip_horizontal=True)
    cam.device = object()
    with cam._frame_callback_condition:
        cam._is_closing, cam._stream_accepting_frames = False, True
    source = np.arange(16, dtype=np.uint8).reshape(4, 4)
    emitted, requeued, worker_error, done = [], [], [], threading.Event()
    cam.new_frame.connect(emitted.append, Qt.ConnectionType.DirectConnection)
    fake_frame = types.SimpleNamespace(get_status=lambda: camera.FrameStatus.Complete, as_opencv_image=lambda: source)
    fake_arg = types.SimpleNamespace(queue_frame=requeued.append)

    def _run():
        try:
            cam._frame_handler(fake_arg, None, fake_frame)  # type: ignore[arg-type]
        except BaseException as exc:  # noqa: BLE001
            worker_error.append(exc)
        finally:
            done.set()

    cam.lock.lock()
    try:
        t = threading.Thread(target=_run, daemon=True)
        t.start()
        assert done.wait(timeout=2.0), "_frame_handler deadlocked waiting on cam.lock!"
        t.join(timeout=2.0)
    finally:
        cam.lock.unlock()
    assert worker_error == [] and len(requeued) == 1 and len(emitted) == 1
    assert np.array_equal(emitted[0], np.fliplr(source)) and not np.may_share_memory(emitted[0], source)
    assert cam.frame_buffer.get_latest_frame() is None


def test_vimba_cam_concurrent_open_close_and_cancel_recover_once(monkeypatch):
    """NEW-006 / BLIND-011: Concurrent close exits entered device cleanly; cancel_event aborts recover_once promptly."""
    cam = VimbaCam("open-close-race")
    monkeypatch.setattr(camera, "VIMBA_AVAILABLE", True)
    entered, proceed, exits = threading.Event(), threading.Event(), [0]

    class _RacingCamera:
        def __enter__(self):
            entered.set()
            assert proceed.wait(timeout=3.0)
            return self

        def __exit__(self, *_a):
            exits[0] += 1

        def start_streaming(self, *_a, **_kw):
            raise AssertionError("start_streaming must not be called after concurrent close()")

        def stop_streaming(self):
            return None

    monkeypatch.setattr(camera, "VmbSystem", type("V", (), {"get_instance": staticmethod(object)}))
    monkeypatch.setattr(camera, "wait_for_camera_by_id", lambda *_a, **_kw: _RacingCamera())
    res: list[bool] = []
    opener = threading.Thread(target=lambda: res.append(cam.open()), daemon=True)
    opener.start()
    assert entered.wait(timeout=3.0)
    cam.close()
    proceed.set()
    opener.join(timeout=3.0)
    assert not opener.is_alive() and res == [False] and exits == [1] and cam.device is None and not cam.is_streaming

    rec_cam = VimbaCam("cancel-recover")
    rec_cam._RECOVERY_DELAY_SECONDS = 5.0
    cancel = threading.Event()
    rec_cam.set_discovery_cancel_event(cancel)
    timer = threading.Timer(0.005, cancel.set)
    timer.start()
    t0 = time.perf_counter()
    try:
        ok = rec_cam.recover_once()
    finally:
        timer.cancel()
    assert ok is False and (time.perf_counter() - t0) < 1.5 and cancel.is_set()


# =============================================================================
# 3. Lock-Ordered Stream Transition Serialization & SimulatedCamera Safety (R-04)
# =============================================================================


class _LogBarrierHandler(logging.Handler):
    """Deterministic barrier that fires when a matching log message is emitted."""

    def __init__(self, substring: str, event: threading.Event) -> None:
        super().__init__(logging.DEBUG)
        self.substring = substring
        self.event = event

    def emit(self, record: logging.LogRecord) -> None:
        if self.substring in record.getMessage():
            self.event.set()


@contextmanager
def _log_barrier(substring: str) -> Iterator[threading.Event]:
    """Attach a temporary DEBUG-enabled handler to hardware.camera.logger and yield its trigger Event."""
    event = threading.Event()
    handler = _LogBarrierHandler(substring, event)
    prev_level = camera.logger.level
    camera.logger.setLevel(logging.DEBUG)
    camera.logger.addHandler(handler)
    try:
        yield event
    finally:
        camera.logger.removeHandler(handler)
        camera.logger.setLevel(prev_level)


class _FakePixelFormat:
    def __init__(self, name: str) -> None:
        self.name = name


class _ConcurrencyDevice:
    """Fake Vimba device with barrier-controlled start/stop/exit hooks and event log."""

    def __init__(
        self,
        events: list[tuple[object, ...]],
        mono_fmt: _FakePixelFormat,
        *,
        stall_start: bool = False,
        stall_stop: bool = False,
        stall_exit: bool = False,
        start_error: Exception | None = None,
        stop_error: Exception | None = None,
        on_start: Callable[[Any], None] | None = None,
    ) -> None:
        self.events = events
        self.mono_fmt = mono_fmt
        self.start_entered = threading.Event()
        self.start_release = threading.Event()
        if not stall_start:
            self.start_release.set()
        self.stop_entered = threading.Event()
        self.stop_release = threading.Event()
        if not stall_stop:
            self.stop_release.set()
        self.exit_entered = threading.Event()
        self.exit_release = threading.Event()
        if not stall_exit:
            self.exit_release.set()
        self.start_error = start_error
        self.stop_error = stop_error
        self.on_start = on_start
        self.captured_handler: Callable[..., Any] | None = None
        self.enter_calls = 0
        self.exit_calls = 0
        self.start_calls = 0
        self.stop_calls = 0
        self.selected_format: Any = None

    def get_id(self) -> str:
        return "fake-camera"

    def __enter__(self) -> Self:
        self.enter_calls += 1
        return self

    def __exit__(self, *_args: object) -> None:
        self.exit_calls += 1
        self.events.append(("exit",))
        self.exit_entered.set()
        assert self.exit_release.wait(timeout=3.0), "exit_release barrier timed out"
        self.events.append(("exit_return",))

    def get_pixel_formats(self) -> list[_FakePixelFormat]:
        return [self.mono_fmt]

    def set_pixel_format(self, fmt: Any) -> None:
        self.selected_format = fmt

    def get_feature_by_name(self, name: str) -> FakeFeature:
        raise KeyError(name)

    def start_streaming(self, handler: Callable[..., Any], *_args: Any, **_kwargs: Any) -> None:
        self.start_calls += 1
        self.captured_handler = handler
        self.events.append(("start_enter",))
        self.start_entered.set()
        if self.on_start is not None:
            self.on_start(handler)
        assert self.start_release.wait(timeout=3.0), "start_release barrier timed out"
        self.events.append(("start_return",))
        if self.start_error is not None:
            raise self.start_error

    def stop_streaming(self) -> None:
        self.stop_calls += 1
        self.events.append(("stop",))
        self.stop_entered.set()
        assert self.stop_release.wait(timeout=3.0), "stop_release barrier timed out"
        self.events.append(("stop_return",))
        if self.stop_error is not None:
            raise self.stop_error


class _ConcurrencyViewDevice(_StreamingDevice):
    """Fake streaming view-mode device with barrier hooks on stop, start, and exit."""

    def __init__(
        self,
        features: dict[str, FakeFeature],
        events: list[tuple[object, ...]],
        *,
        stall_start: bool = False,
        stall_stop: bool = False,
        on_start: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(features, events)
        self.events = events
        self.start_entered = threading.Event()
        self.start_release = threading.Event()
        if not stall_start:
            self.start_release.set()
        self.stop_entered = threading.Event()
        self.stop_release = threading.Event()
        if not stall_stop:
            self.stop_release.set()
        self.on_start = on_start
        self.exit_calls = 0

    def stop_streaming(self) -> None:
        self.events.append(("stop",))
        self.stop_entered.set()
        assert self.stop_release.wait(timeout=3.0), "stop_release barrier timed out"
        self.events.append(("stop_return",))

    def start_streaming(self, *_args: Any, **_kwargs: Any) -> None:
        self.events.append(("start_enter",))
        if self.on_start is not None:
            self.on_start()
        self.start_entered.set()
        assert self.start_release.wait(timeout=3.0), "start_release barrier timed out"
        self.events.append(("start_return",))

    def __exit__(self, *_args: object) -> None:
        self.exit_calls += 1
        self.events.append(("exit",))


def _patch_public_vimba_env(
    monkeypatch: pytest.MonkeyPatch,
    device_provider: Callable[[], list[Any]],
) -> _FakePixelFormat:
    mono8 = _FakePixelFormat("Mono8")
    monkeypatch.setattr(camera, "VIMBA_AVAILABLE", True)
    monkeypatch.setattr(camera, "FrameStatus", types.SimpleNamespace(Complete="Complete"))
    monkeypatch.setattr(camera, "OPENCV_PIXEL_FORMATS", (mono8,))
    monkeypatch.setattr(camera, "MONO_PIXEL_FORMATS", (mono8,))
    monkeypatch.setattr(camera, "COLOR_PIXEL_FORMATS", ())
    monkeypatch.setattr(camera, "intersect_pixel_formats", lambda a, b: tuple(x for x in a if x in b))
    inst = type("Inst", (), {"get_all_cameras": lambda _s: device_provider()})()
    monkeypatch.setattr(camera, "VmbSystem", type("Sys", (), {"get_instance": staticmethod(lambda: inst)}))
    return mono8


def _wrap_monitor_reset(cam: VimbaCam, events: list[tuple[object, ...]]) -> None:
    orig_reset = cam.frame_monitor.reset

    def tracked_reset() -> None:
        events.append(("monitor_reset",))
        orig_reset()

    cam.frame_monitor.reset = tracked_reset  # type: ignore[method-assign]


def _make_concurrency_view_cam(
    cam_id: str,
    *,
    init_height: int = 964,
    init_offset_y: int = 0,
    init_rate: float = 25.0,
    small_height_cutoff: int = 480,
    small_max_fps: float = 60.0,
    full_max_fps: float = 30.0,
    stall_start: bool = False,
    stall_stop: bool = False,
    on_set: Callable[[str, Any, _LoggedFeature, dict[str, FakeFeature]], None] | None = None,
    on_start: Callable[[], None] | None = None,
) -> tuple[VimbaCam, _ConcurrencyViewDevice, dict[str, FakeFeature], list[tuple[object, ...]]]:
    events: list[tuple[object, ...]] = []
    features: dict[str, FakeFeature] = {}
    hook = (lambda n, v, f: on_set(n, v, f, features)) if on_set is not None else None
    rate_range = lambda: (1.0, small_max_fps if int(features["Height"].value) <= small_height_cutoff else full_max_fps)
    features.update(
        {
            "Width": _LoggedFeature("Width", 1292, events, (1, 1292), 1, on_set=hook),
            "Height": _LoggedFeature("Height", init_height, events, (1, 964), 1, on_set=hook),
            "OffsetX": _LoggedFeature("OffsetX", 0, events, (0, 1292), 1, on_set=hook),
            "OffsetY": _LoggedFeature("OffsetY", init_offset_y, events, (0, 964), 1, on_set=hook),
            "WidthMax": FakeFeature(1292),
            "HeightMax": FakeFeature(964),
            "AcquisitionFrameRate": _LoggedFeature(
                "AcquisitionFrameRate",
                init_rate,
                events,
                (1.0, small_max_fps),
                0.1,
                on_set=hook,
                dynamic_range=rate_range,
            ),
            "AcquisitionFrameRateEnable": _LoggedFeature(
                "AcquisitionFrameRateEnable", True, events, entries=(), on_set=hook
            ),
        }
    )
    dev = _ConcurrencyViewDevice(features, events, stall_start=stall_start, stall_stop=stall_stop, on_start=on_start)
    cam = VimbaCam(cam_id)
    cam.device, cam.is_streaming = dev, True
    _wrap_monitor_reset(cam, events)
    return cam, dev, features, events


class _BarrierSimulatedCamera(SimulatedCamera):
    """SimulatedCamera subclass with deterministic _make_frame barrier and self-access probes."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.make_frame_entered = threading.Event()
        self.make_frame_release = threading.Event()
        self.make_frame_release.set()
        self.block_on_sequence: int | None = None
        self.first_frame_monitor_state: list[tuple[int, float]] = []

    def _make_frame(self, sequence: int) -> np.ndarray:
        if sequence == 0:
            self.first_frame_monitor_state.append((len(self.frame_monitor.timestamps), self.frame_monitor.get_fps()))
        if self.block_on_sequence == sequence:
            self.make_frame_entered.set()
            assert self.make_frame_release.wait(timeout=3.0), "make_frame_release barrier timed out"
        return super()._make_frame(sequence)

    def wait_until_stop_signaled(self, timeout: float = 2.0) -> bool:
        return self._stop_event.wait(timeout=timeout)

    def has_frame_thread(self) -> bool:
        return self._frame_thread is not None


def test_open_stalled_in_start_streaming_concurrent_close_stops_before_exit(monkeypatch):
    """R-04 #1: open() stalled in start_streaming() releases self.lock and unwinds stop before close() exits."""
    events: list[tuple[object, ...]] = []
    devices: list[_ConcurrencyDevice] = []
    mono8 = _patch_public_vimba_env(monkeypatch, lambda: list(devices))
    dev = _ConcurrencyDevice(events, mono8, stall_start=True)
    devices.append(dev)

    cam = VimbaCam("fake-camera")
    _wrap_monitor_reset(cam, events)
    connected_calls: list[bool] = []
    disconnected_calls: list[bool] = []
    cam.connected.connect(lambda: connected_calls.append(True), Qt.ConnectionType.DirectConnection)
    cam.disconnected.connect(lambda: disconnected_calls.append(True), Qt.ConnectionType.DirectConnection)

    open_results: list[bool] = []
    open_errors: list[BaseException] = []
    close_errors: list[BaseException] = []

    def _run_open() -> None:
        try:
            open_results.append(cam.open())
        except BaseException as exc:  # noqa: BLE001
            open_errors.append(exc)

    def _run_close() -> None:
        try:
            cam.close()
        except BaseException as exc:  # noqa: BLE001
            close_errors.append(exc)

    open_thread = threading.Thread(target=_run_open, daemon=True)
    close_thread = threading.Thread(target=_run_close, daemon=True)
    with _log_barrier("Initiating close sequence") as close_initiated:
        try:
            open_thread.start()
            assert dev.start_entered.wait(timeout=2.0)
            # D3 invariant: self.lock MUST be released across blocking start_streaming().
            assert cam.lock.tryLock() is True
            cam.lock.unlock()

            close_thread.start()
            assert close_initiated.wait(timeout=2.0)
            # Closing pre-flag immediately rejects new frame callbacks without touching frame.
            assert dev.captured_handler is not None
            reject_frame = types.SimpleNamespace(
                get_status=lambda: (_ for _ in ()).throw(AssertionError("frame handler must reject while closing"))
            )
            dev.captured_handler(types.SimpleNamespace(queue_frame=lambda _f: None), None, reject_frame)
            assert ("exit",) not in events

            dev.start_release.set()
            open_thread.join(timeout=3.0)
            close_thread.join(timeout=3.0)
        finally:
            dev.start_release.set()
            dev.stop_release.set()
            dev.exit_release.set()
            if open_thread.is_alive():
                open_thread.join(timeout=3.0)
            if close_thread.is_alive():
                close_thread.join(timeout=3.0)

    assert not open_thread.is_alive() and not close_thread.is_alive()
    assert open_errors == [] and close_errors == []
    assert open_results == [False]
    assert connected_calls == []
    assert disconnected_calls == [True]
    assert cam.is_streaming is False and cam.device is None
    assert events.count(("stop",)) == 1 and events.count(("exit",)) == 1
    assert (
        events.index(("monitor_reset",))
        < events.index(("start_enter",))
        < events.index(("start_return",))
        < events.index(("stop",))
        < events.index(("exit",))
    )


def test_open_stalled_in_start_streaming_with_concurrent_foreign_frame_callback_and_close(monkeypatch):
    """R-04 #2: Active foreign _frame_handler drains before exit (skipping requeue); sync callback inside start works."""
    events: list[tuple[object, ...]] = []
    devices: list[_ConcurrencyDevice] = []
    mono8 = _patch_public_vimba_env(monkeypatch, lambda: list(devices))
    dev = _ConcurrencyDevice(events, mono8, stall_start=True)
    devices.append(dev)

    cam = VimbaCam("fake-camera")

    cb_entered = threading.Event()
    cb_release = threading.Event()
    requeued: list[Any] = []
    source = np.zeros((4, 4), dtype=np.uint8)

    def _stalled_as_opencv() -> np.ndarray:
        cb_entered.set()
        assert cb_release.wait(timeout=3.0), "cb_release barrier timed out"
        events.append(("callback_done",))
        return source

    stalled_frame = types.SimpleNamespace(
        get_status=lambda: camera.FrameStatus.Complete,
        as_opencv_image=_stalled_as_opencv,
    )
    fake_cam_arg = types.SimpleNamespace(queue_frame=requeued.append)

    open_results: list[bool] = []
    worker_errors: list[BaseException] = []

    def _run_open() -> None:
        try:
            open_results.append(cam.open())
        except BaseException as exc:  # noqa: BLE001
            worker_errors.append(exc)

    def _run_foreign_cb() -> None:
        try:
            assert dev.captured_handler is not None
            dev.captured_handler(fake_cam_arg, None, stalled_frame)
        except BaseException as exc:  # noqa: BLE001
            worker_errors.append(exc)

    def _run_close() -> None:
        try:
            cam.close()
        except BaseException as exc:  # noqa: BLE001
            worker_errors.append(exc)

    open_thread = threading.Thread(target=_run_open, daemon=True)
    cb_thread = threading.Thread(target=_run_foreign_cb, daemon=True)
    close_thread = threading.Thread(target=_run_close, daemon=True)
    with _log_barrier("Initiating close sequence") as close_initiated:
        try:
            open_thread.start()
            assert dev.start_entered.wait(timeout=2.0)

            cb_thread.start()
            assert cb_entered.wait(timeout=2.0)

            close_thread.start()
            assert close_initiated.wait(timeout=2.0)

            dev.start_release.set()
            assert dev.stop_entered.wait(timeout=2.0)
            # Unwind stop has run, but device.__exit__ MUST wait until foreign callback finishes.
            assert ("exit",) not in events

            cb_release.set()
            open_thread.join(timeout=3.0)
            cb_thread.join(timeout=3.0)
            close_thread.join(timeout=3.0)
        finally:
            dev.start_release.set()
            cb_release.set()
            for thread in (open_thread, cb_thread, close_thread):
                if thread.is_alive():
                    thread.join(timeout=3.0)

    assert worker_errors == []
    assert open_results == [False]
    assert requeued == []
    assert cam.is_streaming is False and cam.device is None
    assert events.count(("stop",)) == 1 and events.count(("exit",)) == 1
    assert events.index(("stop",)) < events.index(("callback_done",)) < events.index(("exit",))

    # Same-thread synchronous _frame_handler inside start_streaming() must not deadlock and sees post-reset monitor.
    sync_events: list[tuple[object, ...]] = []
    sync_requeued: list[Any] = []
    sync_emitted: list[np.ndarray] = []
    sync_frame = types.SimpleNamespace(
        get_status=lambda: camera.FrameStatus.Complete,
        as_opencv_image=lambda: np.full((4, 4), 7, dtype=np.uint8),
    )
    sync_cam_arg = types.SimpleNamespace(queue_frame=sync_requeued.append)
    sync_dev = _ConcurrencyDevice(
        sync_events,
        mono8,
        on_start=lambda h: h(sync_cam_arg, None, sync_frame),
    )
    devices[:] = [sync_dev]

    cam2 = VimbaCam("fake-camera")
    cam2.frame_monitor.timestamps.append(1.0)
    cam2.frame_monitor.fps = 99.0
    cam2.new_frame.connect(sync_emitted.append, Qt.ConnectionType.DirectConnection)
    try:
        assert cam2.open() is True
        assert len(sync_emitted) == 1 and len(sync_requeued) == 1
        assert len(cam2.frame_monitor.timestamps) == 1 and cam2.frame_monitor.timestamps[0] > 1.0
    finally:
        cam2.close()


def test_apply_view_mode_stalled_in_start_and_stop_window_concurrent_close():
    """R-04 #3: apply_view_mode() ↔ close() across Site 2 start, stop window, and Site 3 rollback start."""
    # (i) Stalled in Site 2 start_streaming() ↔ close(): unwind stop < exit, rollback writes skipped, RuntimeError.
    cam1, dev1, _feats1, events1 = _make_concurrency_view_cam("vm-site2", stall_start=True)
    errs1: list[BaseException] = []
    t_vm1 = threading.Thread(
        target=lambda: _capture_error(lambda: cam1.apply_view_mode(1292, 480, maximize_rate=True), errs1),
        daemon=True,
    )
    t_cl1 = threading.Thread(target=cam1.close, daemon=True)
    writes_before_close = 0
    with _log_barrier("Initiating close sequence") as close_init1:
        try:
            t_vm1.start()
            assert dev1.start_entered.wait(timeout=2.0)
            assert cam1.lock.tryLock() is True
            cam1.lock.unlock()
            writes_before_close = sum(1 for e in events1 if e[0] == "write")

            t_cl1.start()
            assert close_init1.wait(timeout=2.0)
            assert ("exit",) not in events1
            dev1.start_release.set()
            t_vm1.join(timeout=3.0)
            t_cl1.join(timeout=3.0)
        finally:
            dev1.start_release.set()
            for thread in (t_vm1, t_cl1):
                if thread.is_alive():
                    thread.join(timeout=3.0)

    assert len(errs1) == 1 and isinstance(errs1[0], RuntimeError)
    assert sum(1 for e in events1 if e[0] == "write") == writes_before_close
    last_stop1 = len(events1) - 1 - events1[::-1].index(("stop",))
    assert events1.index(("start_return",)) < last_stop1 < events1.index(("exit",))
    assert cam1.is_streaming is False and cam1.device is None and dev1.exit_calls == 1

    # (ii) Stalled in stop_streaming() window ↔ close(): stop_return < exit, zero ROI writes, zero start_streaming.
    cam2, dev2, _feats2, events2 = _make_concurrency_view_cam("vm-stop-win", stall_stop=True)
    errs2: list[BaseException] = []
    t_vm2 = threading.Thread(
        target=lambda: _capture_error(lambda: cam2.apply_view_mode(1292, 480, maximize_rate=True), errs2),
        daemon=True,
    )
    t_cl2 = threading.Thread(target=cam2.close, daemon=True)
    with _log_barrier("Initiating close sequence") as close_init2:
        try:
            t_vm2.start()
            assert dev2.stop_entered.wait(timeout=2.0)
            t_cl2.start()
            assert close_init2.wait(timeout=2.0)
            assert ("exit",) not in events2
            dev2.stop_release.set()
            t_vm2.join(timeout=3.0)
            t_cl2.join(timeout=3.0)
        finally:
            dev2.stop_release.set()
            for thread in (t_vm2, t_cl2):
                if thread.is_alive():
                    thread.join(timeout=3.0)

    assert len(errs2) == 1 and isinstance(errs2[0], RuntimeError)
    assert events2.index(("stop_return",)) < events2.index(("exit",))
    assert [e for e in events2 if e[0] == "write"] == []
    assert ("start_enter",) not in events2
    assert cam2.is_streaming is False and cam2.device is None and dev2.exit_calls == 1

    # (iii) Stalled in Site 3 rollback start_streaming() ↔ close(): monitor_reset < start_enter < start_return < stop < exit.
    armed = {"fail": True}

    def _fail_target_rate(name: str, val: Any, feat: _LoggedFeature, _feats: dict[str, FakeFeature]) -> None:
        if name == "AcquisitionFrameRate" and armed["fail"] and float(val) > 40.0:
            armed["fail"] = False
            feat.value = 40.0
            raise RuntimeError("injected target rate failure for rollback test")

    cam3, dev3, _feats3, events3 = _make_concurrency_view_cam("vm-site3", stall_start=True, on_set=_fail_target_rate)
    errs3: list[BaseException] = []
    t_vm3 = threading.Thread(
        target=lambda: _capture_error(lambda: cam3.apply_view_mode(1292, 480, maximize_rate=True), errs3),
        daemon=True,
    )
    t_cl3 = threading.Thread(target=cam3.close, daemon=True)
    with _log_barrier("Initiating close sequence") as close_init3:
        try:
            t_vm3.start()
            assert dev3.start_entered.wait(timeout=2.0)
            t_cl3.start()
            assert close_init3.wait(timeout=2.0)
            assert ("exit",) not in events3
            dev3.start_release.set()
            t_vm3.join(timeout=3.0)
            t_cl3.join(timeout=3.0)
        finally:
            dev3.start_release.set()
            for thread in (t_vm3, t_cl3):
                if thread.is_alive():
                    thread.join(timeout=3.0)

    assert len(errs3) == 1 and isinstance(errs3[0], RuntimeError)
    last_stop3 = len(events3) - 1 - events3[::-1].index(("stop",))
    assert (
        events3.index(("monitor_reset",))
        < events3.index(("start_enter",))
        < events3.index(("start_return",))
        < last_stop3
        < events3.index(("exit",))
    )
    assert cam3.is_streaming is False and cam3.device is None and dev3.exit_calls == 1


def _capture_error(fn: Callable[[], Any], errors: list[BaseException]) -> None:
    try:
        fn()
    except BaseException as exc:  # noqa: BLE001
        errors.append(exc)


def test_frame_monitor_reset_strictly_precedes_start_streaming_at_all_four_sites(monkeypatch):
    """R-04 #4: frame_monitor.reset() strictly precedes start_streaming() at all 4 sites, and runs once on Site 4."""

    def _seed_stale(target: VimbaCam) -> None:
        target.frame_monitor.timestamps.clear()
        target.frame_monitor.timestamps.extend([1.0, 2.0])
        target.frame_monitor.fps = 77.5
        target.frame_monitor.last_fps_update_time = 2.0

    # Site 1: open()
    events1: list[tuple[object, ...]] = []
    seen1: list[tuple[int, float]] = []
    devices: list[_ConcurrencyDevice] = []
    mono8 = _patch_public_vimba_env(monkeypatch, lambda: list(devices))
    cam1 = VimbaCam("fake-camera")
    _wrap_monitor_reset(cam1, events1)
    dev1 = _ConcurrencyDevice(
        events1,
        mono8,
        on_start=lambda _h: seen1.append((len(cam1.frame_monitor.timestamps), cam1.frame_monitor.get_fps())),
    )
    devices.append(dev1)
    _seed_stale(cam1)
    try:
        assert cam1.open() is True
        assert seen1 == [(0, 0.0)]
        assert events1.count(("monitor_reset",)) == 1
        assert events1.index(("monitor_reset",)) < events1.index(("start_enter",))
    finally:
        cam1.close()

    # Site 2: apply_view_mode() normal restart
    seen2: list[tuple[int, float]] = []
    cam2, _dev2, _feats2, events2 = _make_concurrency_view_cam("reset-site2")
    cam2.device.on_start = lambda: seen2.append((len(cam2.frame_monitor.timestamps), cam2.frame_monitor.get_fps()))
    _seed_stale(cam2)
    cam2.apply_view_mode(1292, 480, maximize_rate=True)
    assert seen2 == [(0, 0.0)]
    assert events2.count(("monitor_reset",)) == 1
    assert events2.index(("monitor_reset",)) < events2.index(("start_enter",))

    # Site 3: apply_view_mode() rollback restart
    armed = {"fail": True}

    def _fail_once(name: str, val: Any, feat: _LoggedFeature, _feats: dict[str, FakeFeature]) -> None:
        if name == "AcquisitionFrameRate" and armed["fail"] and float(val) > 40.0:
            armed["fail"] = False
            feat.value = 40.0
            raise RuntimeError("injected rollback trigger")

    seen3: list[tuple[int, float]] = []
    cam3, _dev3, _feats3, events3 = _make_concurrency_view_cam("reset-site3", on_set=_fail_once)
    cam3.device.on_start = lambda: seen3.append((len(cam3.frame_monitor.timestamps), cam3.frame_monitor.get_fps()))
    _seed_stale(cam3)
    with pytest.raises(RuntimeError, match="injected rollback trigger"):
        cam3.apply_view_mode(1292, 480, maximize_rate=True)
    assert seen3 == [(0, 0.0)]
    assert events3.count(("monitor_reset",)) == 1
    assert events3.index(("monitor_reset",)) < events3.index(("start_enter",))

    # Site 4: restore_view_mode_baseline(restart_streaming=True) resets strictly once before start
    seen4: list[tuple[int, float]] = []
    cam4, _dev4, _feats4, events4 = _make_concurrency_view_cam(
        "reset-site4", init_height=480, init_offset_y=242, init_rate=45.0
    )
    cam4.device.on_start = lambda: seen4.append((len(cam4.frame_monitor.timestamps), cam4.frame_monitor.get_fps()))
    baseline = {
        "roi": ROI(1292, 964, 0, 0),
        "rate": 20.0,
        "enable": FeatureCapability("AcquisitionFrameRateEnable", True, True, True, "bool", False),
    }
    _seed_stale(cam4)
    cam4.restore_view_mode_baseline(baseline, restart_streaming=True)
    assert seen4 == [(0, 0.0)]
    assert events4.count(("monitor_reset",)) == 1
    assert events4.index(("monitor_reset",)) < events4.index(("start_enter",))
    assert cam4.is_streaming is True

    # Site 4 with restart_streaming=False still resets after stop without starting.
    events4.clear()
    _seed_stale(cam4)
    cam4.restore_view_mode_baseline(baseline, restart_streaming=False)
    assert ("start_enter",) not in events4
    assert events4.count(("monitor_reset",)) == 1
    assert events4.index(("stop",)) < events4.index(("monitor_reset",))
    assert len(cam4.frame_monitor.timestamps) == 0 and cam4.frame_monitor.get_fps() == 0.0
    assert cam4.is_streaming is False


def test_open_retry_after_failure_cancellation_and_concurrent_close_resets_closing_state(monkeypatch):
    """R-04 #5: open() retries cleanly after start error, unwind stop error, and cancel; concurrent close() serializes."""
    devices: list[_ConcurrencyDevice] = []
    mono8 = _patch_public_vimba_env(monkeypatch, lambda: list(devices))
    cam = VimbaCam("fake-camera")

    # (i) Retry after start_streaming() raises VmbCameraError
    ev_fail: list[tuple[object, ...]] = []
    bad_start_dev = _ConcurrencyDevice(ev_fail, mono8, start_error=camera.VmbCameraError("start boom"))
    devices[:] = [bad_start_dev]
    assert cam.open() is False
    assert bad_start_dev.exit_calls == 1 and cam.device is None and cam.is_streaming is False

    ev_ok1: list[tuple[object, ...]] = []
    good_dev1 = _ConcurrencyDevice(ev_ok1, mono8)
    devices[:] = [good_dev1]
    assert cam.open() is True and cam.device is good_dev1 and cam.is_streaming is True
    cam.close()
    assert good_dev1.exit_calls == 1 and cam.device is None

    # (ii) Concurrent open() ↔ close() unwind where unwind stop_streaming() raises: callbacks still drain, exit once, retry ok
    ev_unwind: list[tuple[object, ...]] = []
    unwind_dev = _ConcurrencyDevice(
        ev_unwind,
        mono8,
        stall_start=True,
        stop_error=camera.VmbCameraError("unwind stop failed"),
    )
    devices[:] = [unwind_dev]
    cb_entered, cb_release = threading.Event(), threading.Event()

    def _cb_image() -> np.ndarray:
        cb_entered.set()
        assert cb_release.wait(timeout=3.0)
        ev_unwind.append(("callback_done",))
        return np.zeros((4, 4), dtype=np.uint8)

    cb_frame = types.SimpleNamespace(get_status=lambda: camera.FrameStatus.Complete, as_opencv_image=_cb_image)
    open_res: list[bool] = []
    t_open = threading.Thread(target=lambda: open_res.append(cam.open()), daemon=True)
    t_cb = threading.Thread(
        target=lambda: (
            unwind_dev.captured_handler(types.SimpleNamespace(queue_frame=lambda _f: None), None, cb_frame)
            if unwind_dev.captured_handler is not None
            else None
        ),
        daemon=True,
    )
    t_close = threading.Thread(target=cam.close, daemon=True)
    with _log_barrier("Initiating close sequence") as close_initiated:
        try:
            t_open.start()
            assert unwind_dev.start_entered.wait(timeout=2.0)
            t_cb.start()
            assert cb_entered.wait(timeout=2.0)
            t_close.start()
            assert close_initiated.wait(timeout=2.0)
            unwind_dev.start_release.set()
            assert unwind_dev.stop_entered.wait(timeout=2.0)
            assert ("exit",) not in ev_unwind
            cb_release.set()
            for thread in (t_open, t_cb, t_close):
                thread.join(timeout=3.0)
        finally:
            unwind_dev.start_release.set()
            cb_release.set()
            for thread in (t_open, t_cb, t_close):
                if thread.is_alive():
                    thread.join(timeout=3.0)

    assert open_res == [False] and unwind_dev.exit_calls == 1 and cam.is_streaming is False and cam.device is None
    assert ev_unwind.index(("stop",)) < ev_unwind.index(("callback_done",)) < ev_unwind.index(("exit",))

    good_dev2 = _ConcurrencyDevice([], mono8)
    devices[:] = [good_dev2]
    assert cam.open() is True and cam.device is good_dev2 and cam.is_streaming is True
    cam.close()

    # (iii) Retry after CameraDiscoveryCancelled when cancel_event is cleared
    cancel_event = threading.Event()
    cancel_event.set()
    cam.set_discovery_cancel_event(cancel_event)
    devices[:] = []
    assert cam.open() is False and cam.device is None and cam.is_streaming is False
    cancel_event.clear()

    ev_close2: list[tuple[object, ...]] = []
    close_race_dev = _ConcurrencyDevice(ev_close2, mono8, stall_exit=True)
    devices[:] = [close_race_dev]
    assert cam.open() is True and cam.device is close_race_dev and cam.is_streaming is True

    # (iv) Concurrent close() ↔ close() serializes second caller until device.__exit__() finishes (exit_calls == 1)
    disconnected_calls: list[bool] = []
    cam.disconnected.connect(lambda: disconnected_calls.append(True), Qt.ConnectionType.DirectConnection)
    close2_done = threading.Event()

    def _run_close2() -> None:
        cam.close()
        ev_close2.append(("close2_returned",))
        close2_done.set()

    t_cl_a = threading.Thread(target=cam.close, daemon=True)
    t_cl_b = threading.Thread(target=_run_close2, daemon=True)
    with _log_barrier("Waiting for in-progress close sequence") as close2_waiting:
        try:
            t_cl_a.start()
            assert close_race_dev.exit_entered.wait(timeout=2.0)
            t_cl_b.start()
            assert close2_waiting.wait(timeout=2.0)
            assert not close2_done.is_set() and ("close2_returned",) not in ev_close2
            close_race_dev.exit_release.set()
            t_cl_a.join(timeout=3.0)
            t_cl_b.join(timeout=3.0)
        finally:
            close_race_dev.exit_release.set()
            for thread in (t_cl_a, t_cl_b):
                if thread.is_alive():
                    thread.join(timeout=3.0)

    assert not t_cl_a.is_alive() and not t_cl_b.is_alive()
    assert close_race_dev.exit_calls == 1 and disconnected_calls == [True]
    assert ev_close2.index(("exit_return",)) < ev_close2.index(("close2_returned",))
    assert cam.device is None and cam.is_streaming is False


def test_simulated_camera_resets_frame_monitor_on_open_and_suppresses_post_stop_emit():
    """R-04 #6 (D12): SimulatedCamera resets frame_monitor on open/reopen, suppresses post-stop emits, and reopens cleanly."""
    # 1. Pre-seeded stale monitor state is cleared strictly before frame 0 on both initial open and reopen.
    cam1 = _BarrierSimulatedCamera("sim-reset", width=8, height=6, frame_interval=0.001)
    got_frame = threading.Event()
    cam1.new_frame.connect(lambda _f: got_frame.set(), Qt.ConnectionType.DirectConnection)
    try:
        cam1.frame_monitor.timestamps.extend([1.0, 2.0])
        cam1.frame_monitor.fps = 88.0
        assert cam1.open() is True
        assert got_frame.wait(timeout=2.0)
        assert cam1.first_frame_monitor_state == [(0, 0.0)]
        cam1.close()

        got_frame.clear()
        cam1.first_frame_monitor_state.clear()
        cam1.frame_monitor.timestamps.extend([3.0, 4.0])
        cam1.frame_monitor.fps = 66.0
        assert cam1.open() is True
        assert got_frame.wait(timeout=2.0)
        assert cam1.first_frame_monitor_state == [(0, 0.0)]
    finally:
        cam1.close()

    # 2. Stalled _make_frame(0) with fail_after_frames=1 emits zero new_frame/fps_updated/error after close().
    cam2 = _BarrierSimulatedCamera("sim-suppress", width=8, height=6, frame_interval=0.001, fail_after_frames=1)
    cam2.block_on_sequence = 0
    cam2.make_frame_release.clear()
    cam2.frame_monitor.update = lambda: 42.0  # type: ignore[method-assign]
    emitted_frames: list[np.ndarray] = []
    emitted_fps: list[float] = []
    emitted_errors: list[str] = []
    disconnected_calls: list[bool] = []
    cam2.new_frame.connect(emitted_frames.append, Qt.ConnectionType.DirectConnection)
    cam2.fps_updated.connect(emitted_fps.append, Qt.ConnectionType.DirectConnection)
    cam2.error.connect(emitted_errors.append, Qt.ConnectionType.DirectConnection)
    cam2.disconnected.connect(lambda: disconnected_calls.append(True), Qt.ConnectionType.DirectConnection)

    close_thread = threading.Thread(target=cam2.close, daemon=True)
    try:
        assert cam2.open() is True
        assert cam2.make_frame_entered.wait(timeout=2.0)
        close_thread.start()
        assert cam2.wait_until_stop_signaled(timeout=2.0)
        cam2.make_frame_release.set()
        close_thread.join(timeout=3.0)
    finally:
        cam2.make_frame_release.set()
        if close_thread.is_alive():
            close_thread.join(timeout=3.0)
        cam2.close()

    assert not close_thread.is_alive()
    assert emitted_frames == [] and emitted_fps == [] and emitted_errors == []
    assert disconnected_calls == [True]
    assert cam2.is_streaming is False and cam2.has_frame_thread() is False

    # 3. Immediate reopen after fail_after_frames=1 without intervening close() joins prior thread & delivers fresh frames.
    cam3 = _BarrierSimulatedCamera("sim-reopen-fail", width=8, height=6, frame_interval=0.001, fail_after_frames=1)
    errs3: list[str] = []
    frames3: list[np.ndarray] = []
    error_seen = threading.Event()
    frame_seen = threading.Event()
    cam3.error.connect(lambda msg: (errs3.append(msg), error_seen.set()), Qt.ConnectionType.DirectConnection)
    cam3.new_frame.connect(lambda f: (frames3.append(f), frame_seen.set()), Qt.ConnectionType.DirectConnection)
    try:
        assert cam3.open() is True
        assert error_seen.wait(timeout=2.0)
        assert len(errs3) == 1 and cam3.is_streaming is False

        cam3.fail_after_frames = None
        frame_seen.clear()
        prev_count = len(frames3)
        assert cam3.open() is True
        assert frame_seen.wait(timeout=2.0)
        assert len(frames3) > prev_count and cam3.is_streaming is True
        assert cam3.first_frame_monitor_state[-1] == (0, 0.0)
    finally:
        cam3.close()
    assert cam3.is_streaming is False and cam3.has_frame_thread() is False
