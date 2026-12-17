"""VimbaCam Qt driver, view-mode safety, pixel format, frame callback decoupling, and context ownership tests."""

from __future__ import annotations

import threading
import time
import types
from collections.abc import Callable
from typing import Any

import numpy as np
import pytest
from PySide6.QtCore import Qt

from hardware import camera
from hardware.camera import FrameBuffer, VimbaCam
from hardware.camera_capabilities import ROI, FeatureCapability, resolve_feature_aliases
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
