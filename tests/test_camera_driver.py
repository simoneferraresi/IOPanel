"""Zero-Qt driver, capability, exact-ID discovery, VmbPy boundary, and context-ownership tests."""

from __future__ import annotations

import json
import subprocess
import sys
import textwrap
import threading
from itertools import count
from pathlib import Path
from types import ModuleType, SimpleNamespace

import numpy as np
import pytest

from hardware import camera
from hardware.camera import FrameBuffer, VimbaCam
from hardware.camera_analysis import analyze_frames, frame_timing_metrics
from hardware.camera_capabilities import (
    FEATURE_ALIASES,
    ROI,
    apply_roi,
    inspect_camera,
    inspect_feature,
    read_roi,
    validate_roi,
)
from hardware.camera_discovery import (
    CameraDiscoveryCancelled,
    CameraNotFoundError,
    poll_camera_list,
    wait_for_camera_by_id,
    wait_for_cameras_by_id,
)
from tests.pure_helpers import FakeDevice, FakeFeature, VirtualClock
from tools import _vimba_stream_diagnostic as stream_diagnostic
from tools import camera_characterize as characterize
from tools import camera_lab_validate
from tools import vimba_b2_top_stream as vimba_top
from tools import vimba_b3_side_stream as vimba_side
from tools import vimba_b4_postrun_settings as vimba_postrun
from tools.camera_lab_validate import build_summary, run_baseline

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]


# =============================================================================
# 1. Capabilities, ROI, Safe Rate Step-Down & Frame Analysis
# =============================================================================


def test_feature_inspection_handles_missing_readonly_ranges_and_aliases():
    device = FakeDevice(
        {
            "GainRaw": FakeFeature(12, (0, 255), 1, writable=False),
            "ExposureTime": FakeFeature(1000.0, (10.0, 100000.0), 2.0, unit="us"),
            "ExposureAuto": FakeFeature("Off", entries=("Off", "Once")),
            "Hidden": FakeFeature(3, (0, 5), readable=False),
        }
    )
    gain = inspect_feature(device, FEATURE_ALIASES["gain"])
    assert (gain.name, gain.value, gain.minimum, gain.maximum, gain.increment) == ("GainRaw", 12, 0, 255, 1)
    assert gain.readable and not gain.writable and gain.value_type == "integer"
    assert inspect_feature(device, FEATURE_ALIASES["exposure"]).name == "ExposureTime"
    assert inspect_feature(device, ("Missing",)).available is False
    auto = inspect_feature(device, ("ExposureAuto",))
    assert auto.values == ("Off", "Once") and auto.value_type == "enum"
    assert inspect_feature(device, ("Hidden",)).readable is False


def test_missing_optional_genicam_features_do_not_abort_camera_configuration(monkeypatch, caplog):
    acq_mode = FakeFeature("SingleFrame", writable=True)
    trigger_mode = FakeFeature("On", writable=False)
    cam = VimbaCam("fake-config")
    cam.device = FakeDevice({"AcquisitionMode": acq_mode, "TriggerMode": trigger_mode})
    pixel_format_calls: list[bool] = []
    monkeypatch.setattr(cam, "_set_pixel_format", lambda: pixel_format_calls.append(True))

    with caplog.at_level("INFO", logger="LabApp.camera"):
        cam._configure_camera()

    assert pixel_format_calls == [True]
    assert acq_mode.value == "Continuous"
    assert trigger_mode.value == "On"
    assert cam.device is not None
    assert any("ExposureAuto" in record.getMessage() for record in caplog.records)
    assert any("Gamma" in record.getMessage() for record in caplog.records)

    # Also verify a completely empty feature table still completes pixel-format setup cleanly.
    empty_camera = VimbaCam("fake-empty-config")
    empty_camera.device = FakeDevice({})
    empty_pixel_calls: list[bool] = []
    monkeypatch.setattr(empty_camera, "_set_pixel_format", lambda: empty_pixel_calls.append(True))
    empty_camera._configure_camera()
    assert empty_pixel_calls == [True]
    assert empty_camera.device is not None


def test_capability_reports_do_not_write_and_preserve_values_and_native_enums():
    feature = FakeFeature(24, (0, 30), 0.1)
    report = inspect_camera(FakeDevice({"Gain": feature}))
    assert report["features"]["gain"]["value"] == 24 and feature.value == 24
    assert report["features"]["width"]["available"] is False

    class NativeEnum:
        name = "Continuous"

        def __deepcopy__(self, _memo):
            raise ValueError("ctypes objects containing pointers cannot be pickled")

    enum_value = NativeEnum()
    enum_report = inspect_camera(FakeDevice({"AcquisitionMode": FakeFeature(enum_value, entries=(enum_value,))}))
    assert json.dumps(enum_report)
    assert enum_report["features"]["acquisition_mode"]["value"] == "Continuous"
    assert enum_report["features"]["acquisition_mode"]["values"] == ["Continuous"]

    num_feat = inspect_camera(FakeDevice({"Gain": FakeFeature(12.5, (0.0, 24.0), 0.1)}))["features"]["gain"]
    assert (num_feat["value"], num_feat["minimum"], num_feat["maximum"], num_feat["increment"]) == (
        12.5,
        0.0,
        24.0,
        0.1,
    )


@pytest.mark.parametrize(
    ("init_enable", "expected_enable", "entries"),
    [(False, True, ()), ("Off", "On", ("Off", "On"))],
)
def test_frame_rate_set_is_explicit_and_enables_control(init_enable, expected_enable, entries):
    rate = FakeFeature(30.0, (1.0, 60.0), 0.5)
    enable = FakeFeature(init_enable, entries=entries)
    cam = VimbaCam("fake-rate")
    cam.device = FakeDevice({"AcquisitionFrameRate": rate, "AcquisitionFrameRateEnable": enable})
    assert cam.get_frame_rate_capability()["enable_required"] is True
    assert cam.set_frame_rate(45.0)
    assert enable.value == expected_enable
    assert rate.value == 45.0
    assert cam.set_frame_rate(60.1) is False
    assert rate.value == 45.0


def test_frame_rate_capability_is_refreshed_after_geometry_changes():
    height = FakeFeature(964, (8, 964), 4)

    class DynamicRate(FakeFeature):
        def get_range(self):
            return 1.0, 30.0 if height.value == 964 else 60.0

    cam = VimbaCam("fake-dynamic-rate")
    cam.device = FakeDevice({"Height": height, "AcquisitionFrameRate": DynamicRate(30.0, (1.0, 30.0), 0.1)})
    assert cam.get_frame_rate_capability()["feature"].maximum == 30.0
    height.value = 480
    assert cam.get_frame_rate_capability()["feature"].maximum == 60.0


def test_view_mode_from_fast_small_roi_uses_safe_rate_before_enlargement():
    events, features = [], {}

    class LoggedFeature(FakeFeature):
        def __init__(self, name, value, bounds=None, increment=None):
            super().__init__(value, bounds, increment)
            self.name = name

        def set(self, value):
            events.append(("write", self.name, value))
            if self.name == "AcquisitionFrameRate" and float(value) > (
                145.0 if features["Height"].value <= 120 else 30.0
            ):
                raise RuntimeError("illegal rate for geometry")
            super().set(value)

    class DynamicRate(LoggedFeature):
        def get_range(self):
            return 1.0, 145.0 if features["Height"].value <= 120 else 30.0

    features.update(
        {
            "Width": LoggedFeature("Width", 1292, (1, 1292), 1),
            "Height": LoggedFeature("Height", 120, (1, 964), 1),
            "OffsetX": LoggedFeature("OffsetX", 0, (0, 1292), 1),
            "OffsetY": LoggedFeature("OffsetY", 422, (0, 964), 1),
            "WidthMax": FakeFeature(1292),
            "HeightMax": FakeFeature(964),
            "AcquisitionFrameRate": DynamicRate("AcquisitionFrameRate", 145.0, (1.0, 145.0), 0.1),
            "Gain": FakeFeature(7.5, (0.0, 24.0), 0.1),
            "ExposureTime": FakeFeature(12000.0, (10.0, 100000.0), 2.0),
        }
    )

    class StreamingDevice(FakeDevice):
        def stop_streaming(self):
            events.append(("stop",))

        def start_streaming(self, *_a, **_kw):
            events.append(("start",))

    cam = VimbaCam("fast-small")
    cam.device, cam.is_streaming = StreamingDevice(features), True
    result = cam.apply_view_mode(1292, 964)
    first_rate = next(i for i, e in enumerate(events) if e[:2] == ("write", "AcquisitionFrameRate"))
    height_write = next(i for i, e in enumerate(events) if e[:2] == ("write", "Height"))
    assert events[0] == ("stop",) and events[-1] == ("start",) and first_rate < height_write
    assert len([e for e in events if e[0] == "write"]) >= 5
    assert features["AcquisitionFrameRate"].value == pytest.approx(30.0) and result["roi"].height == 964
    assert result["roi_cap_fps"] == pytest.approx(30.0) and features["Gain"].value == pytest.approx(7.5)
    assert features["ExposureTime"].value == pytest.approx(12000.0)


def test_roi_validation_and_apply_restore():
    specs = (
        ("width", "Width", 1280, (16, 1296), 8),
        ("height", "Height", 480, (8, 968), 8),
        ("offset_x", "OffsetX", 0, (0, 1280), 8),
        ("offset_y", "OffsetY", 0, (0, 960), 4),
        ("width_max", "WidthMax", 1296, None, None),
        ("height_max", "HeightMax", 968, None, None),
    )
    caps = {k: inspect_feature(FakeDevice({f: FakeFeature(v, b, i)}), (f,)) for k, f, v, b, i in specs}
    validate_roi(ROI(1280, 480, 8, 240), caps)
    with pytest.raises(ValueError, match="increment"):
        validate_roi(ROI(1279, 480, 8, 240), caps)

    device = FakeDevice({f: FakeFeature(v, b, i) for _k, f, v, b, i in specs})
    device.features["Height"].set(960)
    requested = ROI(1280, 480, 0, 240)
    original = apply_roi(device, requested)
    assert read_roi(device) == requested
    apply_roi(device, original)
    assert read_roi(device) == ROI(1280, 960, 0, 0)


def test_synthetic_image_metrics_centroid_and_frame_pacing():
    frames = [np.full((4, 4), value, dtype=np.uint8) for value in (10, 12, 14)]
    metrics = analyze_frames(frames, saturation_threshold=13, near_zero_threshold=1)
    assert metrics["mean_intensity"] == pytest.approx(12)
    assert metrics["temporal_sigma"] == pytest.approx(1.633, abs=0.01)
    assert metrics["temporal_snr"] == pytest.approx(12 / 1.633, abs=0.01)
    assert metrics["near_saturated_fraction"] == pytest.approx(1 / 3)
    assert analyze_frames([np.zeros((2, 2), dtype=np.uint8)])["temporal_snr"] is None

    c_frames = [np.zeros((7, 7), dtype=np.uint8) for _ in range(3)]
    for frame, cx in zip(c_frames, (2, 3, 4), strict=True):
        frame[3, cx] = 100
    centroid = analyze_frames(c_frames, centroid=True)
    assert (centroid["centroid_mean_x"], centroid["centroid_mean_y"]) == (pytest.approx(3), pytest.approx(3))
    assert centroid["centroid_sigma_x"] == pytest.approx(np.std((2, 3, 4)))
    pacing = frame_timing_metrics((0, 0.1, 0.2, 0.4), (10, 11, 13, 14))
    assert pacing.measured_fps == pytest.approx(7.5) and pacing.median_interval_ms == pytest.approx(100)
    assert pacing.max_interval_ms == pytest.approx(200) and pacing.frame_id_gaps == 1


def test_camera_frame_cache_retains_only_latest_and_returns_detached_copy():
    buffer = FrameBuffer()
    assert buffer.get_latest_frame() is None and buffer.buffer.maxlen == 1
    first, second = np.array([[1, 2], [3, 4]], dtype=np.uint8), np.array([[5, 6], [7, 8]], dtype=np.uint8)
    buffer.add_frame(first)
    buffer.add_frame(second)
    assert len(buffer.buffer) == 1
    copied = buffer.get_latest_frame()
    assert copied is not None and not np.shares_memory(copied, second)
    np.testing.assert_array_equal(copied, second)
    copied[0, 0] = 99
    assert second[0, 0] == 5
    buffer.clear()
    assert buffer.get_latest_frame() is None


# =============================================================================
# 2. Bounded Exact-ID Camera Discovery
# =============================================================================


class _DiscoveryFakeCamera:
    def __init__(self, camera_id: str):
        self.camera_id, self.enter_calls = camera_id, 0

    def get_id(self):
        return self.camera_id

    def __enter__(self):
        self.enter_calls += 1
        return self


class SequenceSystem:
    def __init__(self, snapshots):
        self.snapshots, self.polls = list(snapshots), 0

    def get_all_cameras(self):
        self.polls += 1
        return self.snapshots[min(self.polls - 1, len(self.snapshots) - 1)]


@pytest.mark.parametrize(
    ("snapshots_fn", "kwargs", "expected_polls", "expected_sleeps"),
    [
        (lambda e: [[e]], {}, 1, []),
        (lambda e: [[], [], [e]], {"timeout_s": 2, "poll_interval_s": 0.25}, 3, [0.25, 0.25]),
    ],
)
def test_discovery_returns_exact_camera_at_first_appearance(snapshots_fn, kwargs, expected_polls, expected_sleeps):
    expected = _DiscoveryFakeCamera("DEV_000F315B9CE1")
    system = SequenceSystem(snapshots_fn(expected))
    clock = VirtualClock()
    assert wait_for_camera_by_id(system, expected.camera_id, **kwargs, **clock.as_kwargs()) is expected
    assert system.polls == expected_polls
    assert clock.sleeps == expected_sleeps


def test_simulator_ids_never_substitute_for_requested_physical_id():
    simulators = [_DiscoveryFakeCamera(camera_id) for camera_id in ("DEV_Cam1", "DEV_Cam2", "DEV_Cam3")]
    expected = _DiscoveryFakeCamera("DEV_000F315B9CE1")
    system = SequenceSystem([simulators, simulators, [*simulators, expected]])
    assert wait_for_camera_by_id(system, expected.camera_id, timeout_s=2, **VirtualClock().as_kwargs()) is expected
    assert system.polls == 3 and all(cam.enter_calls == 0 for cam in simulators)


def test_timeout_reports_exact_missing_id_and_visible_ids_without_opening_camera():
    simulators = [_DiscoveryFakeCamera(camera_id) for camera_id in ("DEV_Cam1", "DEV_Cam2", "DEV_Cam3")]
    system = SequenceSystem([simulators])
    with pytest.raises(CameraNotFoundError) as caught:
        wait_for_camera_by_id(
            system, "DEV_000F315B9CE1", timeout_s=0.5, poll_interval_s=0.25, **VirtualClock().as_kwargs()
        )
    msg = str(caught.value)
    assert "DEV_000F315B9CE1" in msg and "0.5s" in msg and "DEV_Cam1" in msg
    assert system.polls == 3 and all(cam.enter_calls == 0 for cam in simulators)


def test_two_camera_discovery_uses_one_shared_deadline_and_exact_ids():
    top, side = _DiscoveryFakeCamera("DEV_000F315B9CE1"), _DiscoveryFakeCamera("DEV_000F315BA8F9")
    sim = _DiscoveryFakeCamera("DEV_Cam1")
    system = SequenceSystem([[sim], [sim, top], [sim, top, side]])
    clock = VirtualClock()
    result = wait_for_cameras_by_id(
        system, [top.camera_id, side.camera_id], timeout_s=1, poll_interval_s=0.25, **clock.as_kwargs()
    )
    assert result == {top.camera_id: top, side.camera_id: side}
    assert system.polls == 3 and clock.now == 0.5
    assert sim.enter_calls == top.enter_calls == side.enter_calls == 0


def test_two_camera_timeout_names_only_missing_camera_at_shared_deadline():
    top, sim = _DiscoveryFakeCamera("DEV_000F315B9CE1"), _DiscoveryFakeCamera("DEV_Cam1")
    system = SequenceSystem([[sim], [sim, top]])
    clock = VirtualClock()
    with pytest.raises(CameraNotFoundError) as caught:
        wait_for_cameras_by_id(
            system, [top.camera_id, "DEV_000F315BA8F9"], timeout_s=0.5, poll_interval_s=0.25, **clock.as_kwargs()
        )
    assert caught.value.missing_ids == ("DEV_000F315BA8F9",)
    assert clock.now == 0.5 and system.polls == 3 and top.enter_calls == sim.enter_calls == 0


def test_cancelled_discovery_returns_promptly_without_polling():
    event = threading.Event()
    event.set()
    system = SequenceSystem([[]])

    with pytest.raises(CameraDiscoveryCancelled):
        wait_for_camera_by_id(system, "DEV_000F315B9CE1", cancel_event=event)

    assert system.polls == 0


def test_cancellation_during_poll_exits_before_next_discovery_query():
    event, waiting, system, caught = threading.Event(), threading.Event(), SequenceSystem([[], []]), []

    class NotifyingCancellation:
        def is_set(self):
            return event.is_set()

        def wait(self, timeout):
            waiting.set()
            return event.wait(timeout)

    def discover():
        try:
            wait_for_camera_by_id(
                system, "DEV_000F315B9CE1", timeout_s=10, poll_interval_s=1, cancel_event=NotifyingCancellation()
            )
        except CameraDiscoveryCancelled as exc:
            caught.append(exc)

    worker = threading.Thread(target=discover, daemon=True)
    worker.start()
    try:
        assert waiting.wait(timeout=5), "Discovery never reached the interruptible wait"
        event.set()
        worker.join(timeout=5)
        assert (
            not worker.is_alive()
            and len(caught) == 1
            and isinstance(caught[0], CameraDiscoveryCancelled)
            and system.polls == 1
        )
    finally:
        event.set()
        worker.join(timeout=5)


def test_manual_list_poll_publishes_devices_as_they_arrive():
    sim, phys = _DiscoveryFakeCamera("DEV_Cam1"), _DiscoveryFakeCamera("DEV_000F315B9CE1")
    updates = []
    result = poll_camera_list(
        SequenceSystem([[], [sim], [sim, phys]]),
        timeout_s=0.5,
        poll_interval_s=0.25,
        on_update=lambda cams: updates.append([c.get_id() for c in cams]),
        **VirtualClock().as_kwargs(),
    )
    assert updates == [[], ["DEV_Cam1"], ["DEV_Cam1", "DEV_000F315B9CE1"]]
    assert [cam.get_id() for cam in result] == ["DEV_Cam1", "DEV_000F315B9CE1"]


@pytest.mark.parametrize("bad_timeout", [float("nan"), float("inf"), float("-inf"), -0.1, True, False])
def test_discovery_rejects_non_finite_negative_or_bool_timeout(bad_timeout):
    """IOP-084 / GAP-001: Reject NaN/Inf/negative/bool timeout_s before entering poll loop."""
    system = SequenceSystem([[]])
    with pytest.raises(ValueError, match="timeout_s"):
        wait_for_cameras_by_id(system, ["DEV_1"], timeout_s=bad_timeout)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="timeout_s"):
        poll_camera_list(system, timeout_s=bad_timeout)  # type: ignore[arg-type]
    assert system.polls == 0


@pytest.mark.parametrize("bad_interval", [float("nan"), float("inf"), float("-inf"), 0.0, -0.5, True, False])
def test_discovery_rejects_non_finite_non_positive_or_bool_poll_interval(bad_interval):
    """IOP-084 / GAP-001: Reject NaN/Inf/<=0/bool poll_interval_s before entering poll loop."""
    system = SequenceSystem([[]])
    with pytest.raises(ValueError, match="poll_interval_s"):
        wait_for_camera_by_id(system, "DEV_1", poll_interval_s=bad_interval)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="poll_interval_s"):
        poll_camera_list(system, poll_interval_s=bad_interval)  # type: ignore[arg-type]
    assert system.polls == 0


# =============================================================================
# 3. VmbPy Context Ownership, Rollback & Optional Driver Boundary
# =============================================================================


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

    def fail(err):
        return lambda: (_ for _ in ()).throw(err)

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


def test_successful_internal_open_and_recovery_transfer_and_close_context(monkeypatch):
    device = _LifecycleFakeCamera()
    instance = _make_lifecycle_camera(monkeypatch, device)
    monkeypatch.setattr(instance, "_configure_camera", lambda: None)
    monkeypatch.setattr(instance, "_update_settings_cache", lambda: None)
    assert instance._open_device_internal() is True
    assert instance.device is device and device.enter_calls == 1 and device.exit_calls == 0
    instance.close()
    assert device.exit_calls == 1 and instance.device is None

    rec_dev = _LifecycleFakeCamera()
    snapshots = [[], [rec_dev]]
    sys_obj = type("S", (), {"get_all_cameras": lambda _s: snapshots.pop(0) if snapshots else [rec_dev]})()
    monkeypatch.setattr(camera, "VmbSystem", type("V", (), {"get_instance": staticmethod(lambda: sys_obj)}))
    monkeypatch.setattr(camera.time, "sleep", lambda _delay: None)
    assert instance.recover_once() is True
    assert (rec_dev.enter_calls, rec_dev.start_calls) == (1, 1) and instance.device is rec_dev
    instance.close()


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


def test_camera_open_reports_discovery_timeout_and_exit_failure_logging(monkeypatch, caplog):
    class ExitFailureCamera(_LifecycleFakeCamera):
        def __exit__(self, *_args):
            self.exit_calls += 1
            raise RuntimeError("cleanup failed")

    device = ExitFailureCamera()
    instance2 = _make_lifecycle_camera(monkeypatch, device)
    monkeypatch.setattr(
        instance2, "_configure_camera", lambda: (_ for _ in ()).throw(camera.VmbCameraError("configuration failed"))
    )
    assert instance2.open() is False and device.exit_calls == 1 and instance2.device is None
    assert "configuration failed" in caplog.text and "cleanup failed" in caplog.text

    monkeypatch.setattr(camera, "VIMBA_AVAILABLE", True)
    monkeypatch.setattr(camera, "VmbSystem", type("Sys", (), {"get_instance": staticmethod(object)}))
    monkeypatch.setattr(
        camera,
        "wait_for_camera_by_id",
        lambda *_a, **_k: (_ for _ in ()).throw(camera.CameraNotFoundError(("fake-camera",), 10, ("DEV_Cam1",))),
    )
    instance = camera.VimbaCam("fake-camera")
    errors = []
    instance.error.connect(errors.append)
    assert instance.open() is False and any("Camera discovery timeout" in m for m in errors) and instance.device is None


def test_camera_operations_fail_clearly_when_binding_is_unavailable(monkeypatch):
    monkeypatch.setattr(camera, "VIMBA_AVAILABLE", False)
    assert camera.VimbaCam.list_cameras() == []
    instance = camera.VimbaCam(identifier="test-camera", camera_name="Test Camera")
    messages = []
    instance.error.connect(messages.append)
    assert instance.open() is False and messages and "Vimba camera support is unavailable" in messages[0]


def test_vmbpy_adapter_import_boundaries_in_batched_subprocess() -> None:
    script = textwrap.dedent(
        """
        import importlib, importlib.abc, importlib.util, sys, types
        base_meta_path = list(sys.meta_path)

        def reset():
            sys.meta_path[:] = base_meta_path
            for mod in ("hardware.camera", "vmbpy", "vmbpy.error"):
                sys.modules.pop(mod, None)

        reset()
        vmbpy = types.ModuleType("vmbpy")
        names = "COLOR_PIXEL_FORMATS MONO_PIXEL_FORMATS OPENCV_PIXEL_FORMATS Camera Frame FrameStatus PixelFormat Stream VmbCameraError VmbSystem VmbSystemError intersect_pixel_formats".split()
        for name in names:
            setattr(vmbpy, name, () if name.endswith("FORMATS") else type(name, (), {}))
        sys.modules["vmbpy"] = vmbpy
        mod = importlib.import_module("hardware.camera")
        assert mod.VIMBA_AVAILABLE and mod.VmbSystem is vmbpy.VmbSystem

        def install_vmbpy_error(exc):
            reset()
            class Loader:
                def create_module(self, spec): return None
                def exec_module(self, module): raise exc
            class Finder(importlib.abc.MetaPathFinder):
                def find_spec(self, fullname, path=None, target=None):
                    return importlib.util.spec_from_loader(fullname, Loader()) if fullname == "vmbpy" else None
            sys.meta_path.insert(0, Finder())

        class VmbSystemError(Exception): pass
        VmbSystemError.__module__ = "vmbpy.error"
        err_mod = types.ModuleType("vmbpy.error")
        err_mod.VmbSystemError = VmbSystemError
        for exc in (VmbSystemError("matching VmbC runtime unavailable"), ImportError("VmbPy is not installed")):
            install_vmbpy_error(exc)
            sys.modules["vmbpy.error"] = err_mod
            mod = importlib.import_module("hardware.camera")
            assert not mod.VIMBA_AVAILABLE and isinstance(mod.VIMBA_IMPORT_ERROR, type(exc))

        install_vmbpy_error(RuntimeError("unexpected adapter import defect"))
        try:
            importlib.import_module("hardware.camera")
        except RuntimeError as error:
            assert str(error) == "unexpected adapter import defect"
        else:
            raise AssertionError("Unexpected VmbPy import error was suppressed")
        """
    )
    result = subprocess.run(
        [sys.executable, "-c", script], cwd=REPOSITORY_ROOT, capture_output=True, text=True, timeout=30, check=False
    )
    assert result.returncode == 0, f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"


# =============================================================================
# 4. CLI Camera Characterization Regression Tests (PR-15 / W3-03 / W3-04)
# =============================================================================


class _CharNativeEnum:
    def __init__(self, name: str):
        self.name = name


class _CharFakeFeature:
    def __init__(self, value, *, minimum=0, maximum=100, increment=1):
        self.value = value
        self.minimum = minimum
        self.maximum = maximum
        self.increment = increment

    def get(self):
        return (
            _CharNativeEnum(self.value) if isinstance(self.value, str) and self.value in {"Off", "Once"} else self.value
        )

    def set(self, value):
        self.value = value.name if isinstance(value, _CharNativeEnum) else value

    def is_readable(self):
        return True

    def is_writeable(self):
        return True

    def get_range(self):
        return self.minimum, self.maximum

    def get_increment(self):
        return self.increment

    def get_unit(self):
        return "us"

    def get_available_entries(self):
        return ("Off", "Once", "Continuous")


class _CharFakeCamera:
    def __init__(self):
        self.features = {
            "AcquisitionMode": _CharFakeFeature("Continuous"),
            "TriggerMode": _CharFakeFeature("Off"),
            "Gain": _CharFakeFeature(4.0, minimum=0, maximum=10, increment=1),
            "ExposureTime": _CharFakeFeature(2000.0, minimum=100, maximum=10000, increment=100),
            "GainAuto": _CharFakeFeature("Continuous"),
            "ExposureAuto": _CharFakeFeature("Once"),
            "AcquisitionFrameRate": _CharFakeFeature(30.0),
        }

    def get_feature_by_name(self, name):
        return self.features[name]

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return None

    def get_id(self):
        return "FAKE-CAMERA"

    def get_model(self):
        return "Fake"


class _CharFakeVmbSystem:
    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return None

    @classmethod
    def get_instance(cls):
        return cls()


class _DynamicFrameRateFeature(_CharFakeFeature):
    def __init__(self, cam):
        super().__init__(30.0, minimum=1.0, maximum=120.0, increment=1.0)
        self.camera = cam
        self.writes = []
        self.fail_value = None

    def get_range(self):
        return 1.0, 60.0 if self.camera.features["Height"].value > 240 else 120.0

    def set(self, value):
        self.writes.append(value)
        if value == self.fail_value:
            raise RuntimeError("simulated frame-rate restoration failure")
        self.value = value


class _DynamicOffsetFeature(_CharFakeFeature):
    """Models GenICam SFNC dynamic offset bounds: [minimum, DimMax - Dim]."""

    def __init__(self, cam, dim_name: str, max_name: str, value: int = 0, *, minimum: int = 0, increment: int = 1):
        super().__init__(value, minimum=minimum, maximum=0, increment=increment)
        self.camera = cam
        self.dim_name = dim_name
        self.max_name = max_name

    def get_range(self):
        maximum = max(
            self.minimum,
            int(self.camera.features[self.max_name].value) - int(self.camera.features[self.dim_name].value),
        )
        return self.minimum, maximum

    def set(self, value):
        low, high = self.get_range()
        if not low <= int(value) <= high:
            raise ValueError(f"offset {value} outside dynamic range [{low}, {high}]")
        self.value = int(value)


class _RoiCamera(_CharFakeCamera):
    def __init__(
        self,
        *,
        width_max: int = 640,
        height_max: int = 480,
        width: int | None = None,
        height: int | None = None,
        offset_x: int = 0,
        offset_y: int = 0,
        increment: int = 1,
        offset_min: int = 0,
    ):
        super().__init__()
        initial_width = width_max if width is None else width
        initial_height = height_max if height is None else height
        self.features.update(
            {
                "Width": _CharFakeFeature(initial_width, minimum=increment, maximum=width_max, increment=increment),
                "Height": _CharFakeFeature(initial_height, minimum=increment, maximum=height_max, increment=increment),
                "WidthMax": _CharFakeFeature(width_max),
                "HeightMax": _CharFakeFeature(height_max),
                "BinningHorizontal": _CharFakeFeature(1),
                "BinningVertical": _CharFakeFeature(1),
                "AcquisitionFrameRateEnable": _CharFakeFeature(False),
            }
        )
        self.features["OffsetX"] = _DynamicOffsetFeature(
            self, "Width", "WidthMax", offset_x, minimum=offset_min, increment=increment
        )
        self.features["OffsetY"] = _DynamicOffsetFeature(
            self, "Height", "HeightMax", offset_y, minimum=offset_min, increment=increment
        )
        self.features["AcquisitionFrameRate"] = _DynamicFrameRateFeature(self)


@pytest.fixture
def char_camera(monkeypatch):
    instance = _CharFakeCamera()
    monkeypatch.setitem(sys.modules, "vmbpy", SimpleNamespace(VmbSystem=_CharFakeVmbSystem))
    monkeypatch.setattr(characterize, "wait_for_cameras_by_id", lambda *_a, **_k: {"FAKE-CAMERA": instance})
    return instance


@pytest.fixture
def char_roi_camera(monkeypatch):
    instance = _RoiCamera()
    monkeypatch.setitem(sys.modules, "vmbpy", SimpleNamespace(VmbSystem=_CharFakeVmbSystem))
    monkeypatch.setattr(characterize, "wait_for_cameras_by_id", lambda *_a, **_k: {"FAKE-CAMERA": instance})
    return instance


def _stub_capture(*_args, **_kwargs):
    return [np.zeros((2, 2), dtype=np.uint8)], [0.0, 0.1], [1, 2], 0


def _run_roi_test(monkeypatch, tmp_path, *, maximize: bool = False):
    argv = [
        "camera_characterize",
        "--camera-id",
        "FAKE-CAMERA",
        "--stream-test",
        "--roi",
        "320x240",
        "--authorize-settings-changes",
        "--output",
        str(tmp_path / "roi.json"),
    ]
    if maximize:
        argv.append("--maximize-frame-rate-for-roi")
    monkeypatch.setattr(sys, "argv", argv)


def test_centered_roi_from_sub_roi_never_computes_negative_offset():
    class SubRoiCam:
        def __init__(self, *, with_sensor_max: bool):
            self.features = {
                "BinningHorizontal": _CharFakeFeature(1, minimum=1, maximum=4, increment=1),
                "BinningVertical": _CharFakeFeature(1, minimum=1, maximum=4, increment=1),
                "OffsetX": _CharFakeFeature(100, minimum=0, maximum=1276, increment=2),
                "OffsetY": _CharFakeFeature(50, minimum=0, maximum=948, increment=2),
            }
            if with_sensor_max:
                self.features["WidthMax"] = _CharFakeFeature(1292)
                self.features["HeightMax"] = _CharFakeFeature(964)

        def get_feature_by_name(self, name):
            if name not in self.features:
                raise KeyError(name)
            return self.features[name]

    # With WidthMax/HeightMax: requesting full width 1292x480 from a sub-ROI centers cleanly at (0, 242).
    cam_with_max = SubRoiCam(with_sensor_max=True)
    roi_max = characterize._centered_roi(cam_with_max, characterize.ROI(640, 480, 100, 50), 1292, 480)
    assert roi_max == characterize.ROI(1292, 480, 0, 242)
    with pytest.raises(ValueError, match="exceeds sensor width"):
        characterize._centered_roi(cam_with_max, characterize.ROI(640, 480, 100, 50), 2000, 480)

    # Without WidthMax/HeightMax: fallback clamps cleanly at >= 0 (never negative -276).
    cam_no_max = SubRoiCam(with_sensor_max=False)
    roi_fallback = characterize._centered_roi(cam_no_max, characterize.ROI(640, 480, 100, 50), 1292, 480)
    assert roi_fallback.offset_x >= 0
    assert roi_fallback.offset_y >= 0


def test_auto_once_disables_auto_modes_before_restoring_manual_values(monkeypatch):
    """GenICam cameras lock ExposureTime/Gain while ExposureAuto/GainAuto != Off."""

    class StrictAutoLockCamera(_CharFakeCamera):
        def __init__(self):
            super().__init__()
            self.write_order: list[tuple[str, object]] = []
            self.features["ExposureAuto"] = _CharFakeFeature("Off")
            self.features["GainAuto"] = _CharFakeFeature("Off")
            for feat_name in ("ExposureAuto", "GainAuto", "ExposureTime", "Gain"):
                orig = self.features[feat_name]
                orig_set = orig.set

                def _tracked_set(val, _name=feat_name, _orig_set=orig_set):
                    if _name == "ExposureTime" and self.features["ExposureAuto"].value != "Off":
                        raise RuntimeError("ExposureTime is locked while ExposureAuto is active")
                    if _name == "Gain" and self.features["GainAuto"].value != "Off":
                        raise RuntimeError("Gain is locked while GainAuto is active")
                    self.write_order.append((_name, val))
                    _orig_set(val)

                orig.set = _tracked_set

    strict_cam = StrictAutoLockCamera()
    monkeypatch.setitem(sys.modules, "vmbpy", SimpleNamespace(VmbSystem=_CharFakeVmbSystem))
    monkeypatch.setattr(characterize, "wait_for_cameras_by_id", lambda *_a, **_k: {"FAKE-CAMERA": strict_cam})
    monkeypatch.setattr(characterize, "_capture", _stub_capture)
    monkeypatch.setattr(characterize, "analyze_frames", lambda *_a, **_k: {})
    monkeypatch.setattr(characterize, "frame_timing_metrics", lambda *_a: SimpleNamespace(__dict__={}))
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "camera_characterize",
            "--camera-id",
            "FAKE-CAMERA",
            "--auto-once",
            "exposure",
            "--authorize-settings-changes",
            "--frames",
            "1",
        ],
    )

    assert characterize.main() == 0
    assert strict_cam.features["ExposureAuto"].value == "Off"
    assert strict_cam.features["ExposureTime"].value == 2000.0
    # After ExposureAuto="Once", ExposureAuto="Off" MUST precede ExposureTime=2000.0.
    once_idx = strict_cam.write_order.index(("ExposureAuto", "Once"))
    after_once = strict_cam.write_order[once_idx + 1 :]
    assert after_once.index(("ExposureAuto", "Off")) < after_once.index(("ExposureTime", 2000.0))


def test_capture_simultaneous_stops_first_camera_even_if_second_stop_raises(monkeypatch):
    class DualCam:
        def __init__(self, cid: str, *, fail_stop: bool = False):
            self._id = cid
            self.fail_stop = fail_stop
            self.stopped = False

        def get_id(self) -> str:
            return self._id

        def start_streaming(self, _handler, buffer_count=5):
            pass

        def stop_streaming(self):
            self.stopped = True
            if self.fail_stop:
                raise RuntimeError("cam2 stop_streaming failed")

    cam1, cam2 = DualCam("CAM1", fail_stop=False), DualCam("CAM2", fail_stop=True)
    monkeypatch.setitem(sys.modules, "vmbpy", SimpleNamespace(FrameStatus=SimpleNamespace(Complete=0)))
    monkeypatch.setattr(characterize.threading.Event, "wait", lambda _self, _timeout=None: True)

    with pytest.raises(RuntimeError, match="cam2 stop_streaming failed"):
        characterize._capture_simultaneous([cam1, cam2], 0.01)

    assert cam2.stopped is True
    assert cam1.stopped is True


def test_roi_stream_test_supports_enum_frame_rate_enable_and_writes_output_on_error(
    char_roi_camera, monkeypatch, tmp_path
):
    char_roi_camera.features["AcquisitionFrameRateEnable"] = _CharFakeFeature("Off")
    char_roi_camera.features["AcquisitionFrameRateEnable"].get_available_entries = lambda: ("Off", "On")
    monkeypatch.setattr(
        characterize,
        "_capture",
        lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("stream boom")),
    )
    _run_roi_test(monkeypatch, tmp_path, maximize=True)

    with pytest.raises(RuntimeError, match="stream boom"):
        characterize.main()

    assert char_roi_camera.features["AcquisitionFrameRateEnable"].value == "Off"
    assert (tmp_path / "roi.json").is_file()
    saved = json.loads((tmp_path / "roi.json").read_text(encoding="utf-8"))
    assert "stream boom" in saved["error"]


def test_saturation_threshold_defaults_to_none_and_autoscales_uint16(char_camera, monkeypatch, tmp_path):
    observed_thresholds: list[float | None] = []
    real_analyze_frames = characterize.analyze_frames

    def spy_analyze_frames(*args, **kwargs):
        observed_thresholds.append(kwargs.get("saturation_threshold"))
        return real_analyze_frames(*args, **kwargs)

    uint16_frames = [np.full((4, 4), 300, dtype=np.uint16), np.full((4, 4), 300, dtype=np.uint16)]
    monkeypatch.setattr(characterize, "_capture", lambda *_a, **_k: (uint16_frames, [0.0, 0.1], [1, 2], 0))
    monkeypatch.setattr(characterize, "analyze_frames", spy_analyze_frames)
    output_path = tmp_path / "uint16-sweep.json"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "camera_characterize",
            "--camera-id",
            "FAKE-CAMERA",
            "--quality-sweep",
            "--authorize-settings-changes",
            "--gain-values",
            "5",
            "--exposure-values-us",
            "2100",
            "--frames",
            "2",
            "--output",
            str(output_path),
        ],
    )

    assert characterize.main() == 0
    assert observed_thresholds == [None]
    report = json.loads(output_path.read_text(encoding="utf-8"))
    assert report["measurements"][0]["image"]["near_saturated_fraction"] == 0.0


@pytest.mark.parametrize(
    ("flag", "raw_value"),
    [
        ("--saturation-threshold", "nan"),
        ("--saturation-threshold", "inf"),
        ("--saturation-threshold", "-inf"),
        ("--near-zero-threshold", "nan"),
        ("--near-zero-threshold", "inf"),
        ("--near-zero-threshold", "-inf"),
    ],
)
def test_non_finite_cli_thresholds_rejected_upfront_before_touching_camera(monkeypatch, flag, raw_value):
    class ForbiddenVmbSystem:
        @classmethod
        def get_instance(cls):
            raise AssertionError("VmbSystem must not be opened for non-finite CLI thresholds")

    monkeypatch.setitem(sys.modules, "vmbpy", SimpleNamespace(VmbSystem=ForbiddenVmbSystem))
    monkeypatch.setattr(
        characterize,
        "wait_for_cameras_by_id",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("camera discovery must not run")),
    )
    monkeypatch.setattr(
        sys,
        "argv",
        ["camera_characterize", "--camera-id", "FAKE-CAMERA", flag, raw_value],
    )

    with pytest.raises(SystemExit) as exc_info:
        characterize.main()
    assert exc_info.value.code == 2


def test_centered_roi_handles_dynamic_genicam_offset_ranges_and_nonzero_minimum():
    # Full sensor 1292x964 -> OffsetX/Y dynamic range starts at (0, 0) before shrink.
    cam_full = _RoiCamera(width_max=1292, height_max=964, increment=2)
    assert cam_full.features["OffsetX"].get_range() == (0, 0)
    assert cam_full.features["OffsetY"].get_range() == (0, 0)

    roi_strip = characterize._centered_roi(cam_full, characterize.read_roi(cam_full), 1292, 480)
    assert roi_strip == characterize.ROI(1292, 480, 0, 242)
    characterize.apply_roi(cam_full, roi_strip)
    assert characterize.read_roi(cam_full) == roi_strip

    # Reset back to full sensor and shrink both axes to 640x480 -> offset_x=326, offset_y=242.
    characterize.apply_roi(cam_full, characterize.ROI(1292, 964, 0, 0))
    roi_center = characterize._centered_roi(cam_full, characterize.read_roi(cam_full), 640, 480)
    assert roi_center == characterize.ROI(640, 480, 326, 242)
    characterize.apply_roi(cam_full, roi_center)
    assert characterize.read_roi(cam_full) == roi_center

    # Partial sensor 1292x720 (OffsetY dynamic max == 244) -> shrinking to 1292x240 must center at 362, not 244.
    cam_partial = _RoiCamera(
        width_max=1292, height_max=964, width=1292, height=720, offset_x=0, offset_y=122, increment=2
    )
    assert cam_partial.features["OffsetY"].get_range() == (0, 244)
    roi_narrow = characterize._centered_roi(cam_partial, characterize.read_roi(cam_partial), 1292, 240)
    assert roi_narrow == characterize.ROI(1292, 240, 0, 362)
    characterize.apply_roi(cam_partial, roi_narrow)
    assert characterize.read_roi(cam_partial) == roi_narrow

    # Non-zero offset minimum must not shift centered offset by +minimum (26, not 30).
    cam_nonzero_min = _RoiCamera(width_max=100, height_max=100, increment=2, offset_min=4)
    roi_nonzero_min = characterize._centered_roi(cam_nonzero_min, characterize.read_roi(cam_nonzero_min), 48, 48)
    assert roi_nonzero_min == characterize.ROI(48, 48, 26, 26)


def test_nested_output_path_created_on_success(char_camera, monkeypatch, tmp_path):
    nested_output = tmp_path / "nested" / "subdir" / "readonly-report.json"
    assert not nested_output.parent.exists()
    monkeypatch.setattr(
        sys,
        "argv",
        ["camera_characterize", "--camera-id", "FAKE-CAMERA", "--output", str(nested_output)],
    )

    assert characterize.main() == 0
    assert nested_output.is_file()
    saved = json.loads(nested_output.read_text(encoding="utf-8"))
    assert saved["mode"] == "read-only"
    assert saved["acquisition_started"] is False


# =============================================================================
# 5. Lab Validation Baseline Regression Tests (PR-15 / Low#3)
# =============================================================================


class _ValidationSystem:
    def __init__(self, cameras):
        self.cameras = cameras

    def get_all_cameras(self):
        return self.cameras


def test_build_summary_reports_settings_modified_truthfully():
    modified_report = {
        "timestamp": "2026-12-05T00:00:00Z",
        "repository_sha": "deadbeef",
        "requested_cameras": [{"id": "CAM_A", "label": "Top"}],
        "stages": {"characterization": {"status": "PASS", "exit_code": 0}},
        "resources": {"camera_closes": {}, "vmbsystem_exit": "PASS"},
        "settings_modified": True,
        "exit_code": 0,
    }
    md_modified = build_summary(modified_report)
    assert "No camera feature settings were modified" not in md_modified
    assert "Camera feature settings were modified" in md_modified

    readonly_report = {**modified_report, "settings_modified": False}
    md_readonly = build_summary(readonly_report)
    assert "No camera feature settings were modified by the baseline." in md_readonly


def test_run_baseline_writes_vmbsystem_exit_pass_only_after_context_exit(tmp_path: Path, monkeypatch):
    class FailingExitSystem:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            raise RuntimeError("simulated VmbSystem.__exit__ failure")

        def get_all_cameras(self):
            return []

    monkeypatch.setattr(
        camera_lab_validate,
        "wait_for_cameras_by_id",
        lambda *_a, **_k: (_ for _ in ()).throw(CameraNotFoundError(("MISSING_CAM",), 0.0, ())),
    )
    with pytest.raises(RuntimeError, match="VmbSystem.__exit__"):
        run_baseline(
            [("MISSING_CAM", "Top")],
            tmp_path,
            1.0,
            environment_reporter=lambda: {"python": "3.12.8", "vmbpy": "1.2.2"},
            vmb_system_factory=FailingExitSystem,
        )

    saved_summary = json.loads((tmp_path / "summary.json").read_text(encoding="utf-8"))
    assert saved_summary["resources"]["vmbsystem_exit"] != "PASS"
    assert saved_summary["resources"]["vmbsystem_exit"].startswith("FAIL:")
    assert saved_summary["exit_code"] == 1


def test_run_baseline_does_not_mislabel_body_exception_as_vmbsystem_exit_failure(tmp_path: Path, monkeypatch):
    class HealthyExitSystem(_ValidationSystem):
        def __init__(self):
            super().__init__([])
            self.exited = False

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            self.exited = True
            return False

    system = HealthyExitSystem()
    real_write_json = camera_lab_validate._write_json

    def fail_discovery_json(path: Path, data):
        if path.name == "discovery.json":
            raise OSError("simulated discovery.json write failure")
        return real_write_json(path, data)

    monkeypatch.setattr(
        camera_lab_validate,
        "discover_exact",
        lambda _system, requested: {
            "status": "FAIL",
            "requested_ids": requested,
            "time_to_discovery_seconds": {},
            "visible_ids": [],
            "missing_ids": requested,
            "elapsed_seconds": 0.0,
            "cameras": {},
        },
    )
    monkeypatch.setattr(camera_lab_validate, "_write_json", fail_discovery_json)

    with pytest.raises(OSError, match="simulated discovery.json write failure"):
        run_baseline(
            [("MISSING_CAM", "Top")],
            tmp_path,
            1.0,
            environment_reporter=lambda: {"python": "3.12.8", "vmbpy": "1.2.2"},
            vmb_system_factory=lambda: system,
        )

    assert system.exited is True
    saved_summary = json.loads((tmp_path / "summary.json").read_text(encoding="utf-8"))
    assert saved_summary["resources"]["vmbsystem_exit"] == "PASS"
    assert saved_summary["exit_code"] == 1
    assert "simulated discovery.json write failure" in saved_summary["error"]


# =============================================================================
# 6. Vimba Stream & Postrun Diagnostic Guard Tests (PR-15)
# =============================================================================

_SYNTHETIC_TOP_ID = "DEV_SYNTHETIC_TOP"
_SYNTHETIC_SIDE_ID = "DEV_SYNTHETIC_SIDE"


class _DiagFakeFrame:
    def __init__(self, index: int, *, fail_metadata: bool = False) -> None:
        self.index = index
        self.fail_metadata = fail_metadata

    def get_status(self) -> str:
        return "Complete"

    def get_width(self) -> int:
        if self.fail_metadata:
            raise RuntimeError("frame metadata unavailable")
        return 8

    def get_height(self) -> int:
        return 8

    def get_pixel_format(self) -> str:
        return "Mono8"

    def get_id(self) -> int:
        return self.index

    def get_timestamp(self) -> int:
        return self.index * 1000

    def as_numpy_ndarray(self) -> np.ndarray:
        return np.arange(64, dtype=np.uint8).reshape(8, 8)


class _DiagFakeFeature:
    def __init__(self, value) -> None:
        self.value = value

    def is_readable(self) -> bool:
        return True

    def get(self):
        return self.value


class _DiagFakeCamera:
    def __init__(
        self,
        camera_id: str,
        *,
        mode: str = "Continuous",
        trigger: str = "Off",
        frame_count: int = 10,
        fail_start: bool = False,
        fail_metadata: bool = False,
        fail_requeue: bool = False,
        fail_exit: bool = False,
    ) -> None:
        self.camera_id = camera_id
        self.mode = mode
        self.trigger = trigger
        self.frame_count = frame_count
        self.fail_start = fail_start
        self.fail_metadata = fail_metadata
        self.fail_requeue = fail_requeue
        self.fail_exit = fail_exit
        self.entered = False
        self.exited = False
        self.start_calls = 0
        self.stop_calls = 0
        self.requeued: list[int] = []
        self.buffer_counts: list[int] = []

    def __enter__(self):
        self.entered = True
        return self

    def __exit__(self, *_args):
        self.exited = True
        if self.fail_exit:
            raise RuntimeError("camera close failed")
        return False

    def get_id(self) -> str:
        return self.camera_id

    def get_model(self) -> str:
        return "Fake Mako"

    def get_feature_by_name(self, name: str) -> _DiagFakeFeature:
        if name == "AcquisitionMode":
            return _DiagFakeFeature(self.mode)
        if name == "TriggerMode":
            return _DiagFakeFeature(self.trigger)
        return _DiagFakeFeature("10")

    def start_streaming(self, *, handler, buffer_count: int) -> None:
        self.start_calls += 1
        self.buffer_counts.append(buffer_count)
        if self.fail_start:
            raise RuntimeError("stream start failed")
        for index in range(self.frame_count):
            handler(self, None, _DiagFakeFrame(index, fail_metadata=self.fail_metadata))

    def stop_streaming(self) -> None:
        self.stop_calls += 1

    def queue_frame(self, frame: _DiagFakeFrame) -> None:
        self.requeued.append(frame.index)
        if self.fail_requeue:
            raise RuntimeError("frame requeue failed")


class _DiagFakeSystem:
    def __init__(self, cam: _DiagFakeCamera | None) -> None:
        self.camera = cam
        self.entered = False
        self.exited = False
        self.requested_ids: list[str] = []

    def __enter__(self):
        self.entered = True
        return self

    def __exit__(self, *_args):
        self.exited = True
        return False

    def get_version(self) -> str:
        return "fake-vmbc"

    def get_camera_by_id(self, camera_id: str) -> _DiagFakeCamera:
        self.requested_ids.append(camera_id)
        if self.camera is None:
            raise RuntimeError("approved camera unavailable")
        return self.camera


def _install_fake_diag_sdk(monkeypatch, cam: _DiagFakeCamera | None) -> _DiagFakeSystem:
    system = _DiagFakeSystem(cam)
    sdk = ModuleType("vmbpy")
    sdk.FrameStatus = SimpleNamespace(Complete="Complete")  # type: ignore[attr-defined]
    sdk.VmbSystem = SimpleNamespace(get_instance=lambda: system)  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "vmbpy", sdk)
    monkeypatch.setattr(stream_diagnostic, "version", lambda _name: "fake-vmbpy")
    ticks = count()
    monkeypatch.setattr(
        stream_diagnostic,
        "time",
        SimpleNamespace(monotonic=lambda: next(ticks) / 1000, sleep=lambda _seconds: None),
    )
    return system


def _run_diag_launcher(monkeypatch, launcher, camera_id: str) -> int:
    monkeypatch.setattr(sys, "argv", ["camera-diagnostic", "--camera-id", camera_id])
    return launcher.main()


def test_no_private_lab_camera_ids_are_hardcoded_in_vimba_tools():
    assert vimba_top.APPROVED_CAMERA_ID is None
    assert vimba_side.APPROVED_CAMERA_ID is None
    for module in (vimba_top, vimba_side, vimba_postrun):
        source = Path(module.__file__).read_text(encoding="utf-8")
        assert "DEV_000F" not in source


@pytest.mark.parametrize(
    ("launcher", "camera_id", "camera_name"),
    [
        (vimba_top, _SYNTHETIC_TOP_ID, "Top"),
        (vimba_side, _SYNTHETIC_SIDE_ID, "Side"),
    ],
)
def test_each_launcher_streams_only_its_approved_camera(monkeypatch, capsys, launcher, camera_id, camera_name):
    monkeypatch.setattr(launcher, "APPROVED_CAMERA_ID", camera_id)
    cam = _DiagFakeCamera(camera_id)
    system = _install_fake_diag_sdk(monkeypatch, cam)

    assert _run_diag_launcher(monkeypatch, launcher, camera_id) == 0
    assert system.requested_ids == [camera_id]
    assert system.entered and system.exited
    assert cam.entered and cam.exited
    assert cam.start_calls == 1
    assert cam.buffer_counts == [stream_diagnostic.FRAME_BUFFER_COUNT]
    assert cam.stop_calls == 1
    assert cam.requeued == list(range(stream_diagnostic.TARGET_COMPLETE_FRAMES))
    assert f"RESULT: PASS — {camera_name} camera streaming path only" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("launcher", "approved_id", "wrong_id"),
    [
        (vimba_top, _SYNTHETIC_TOP_ID, _SYNTHETIC_SIDE_ID),
        (vimba_side, _SYNTHETIC_SIDE_ID, _SYNTHETIC_TOP_ID),
    ],
)
def test_launcher_rejects_other_camera_before_loading_sdk(monkeypatch, launcher, approved_id, wrong_id):
    monkeypatch.setattr(launcher, "APPROVED_CAMERA_ID", approved_id)
    monkeypatch.delitem(sys.modules, "vmbpy", raising=False)
    with pytest.raises(SystemExit) as error:
        _run_diag_launcher(monkeypatch, launcher, wrong_id)
    assert error.value.code == 2
    assert "vmbpy" not in sys.modules


@pytest.mark.parametrize(("launcher", "camera_id"), [(vimba_top, _SYNTHETIC_TOP_ID), (vimba_side, _SYNTHETIC_SIDE_ID)])
def test_sdk_identity_mismatch_never_opens_unexpected_camera(monkeypatch, launcher, camera_id):
    cam = _DiagFakeCamera("different-sdk-camera-id")
    system = _install_fake_diag_sdk(monkeypatch, cam)
    assert _run_diag_launcher(monkeypatch, launcher, camera_id) == 1
    assert system.requested_ids == [camera_id]
    assert system.exited
    assert not cam.entered
    assert cam.start_calls == 0


@pytest.mark.parametrize(("launcher", "camera_id"), [(vimba_top, _SYNTHETIC_TOP_ID), (vimba_side, _SYNTHETIC_SIDE_ID)])
def test_missing_approved_camera_fails_without_fallback(monkeypatch, launcher, camera_id):
    system = _install_fake_diag_sdk(monkeypatch, None)
    assert _run_diag_launcher(monkeypatch, launcher, camera_id) == 1
    assert system.requested_ids == [camera_id]
    assert system.exited


@pytest.mark.parametrize(("mode", "trigger"), [("SingleFrame", "Off"), ("Continuous", "On")])
def test_nonpassive_settings_do_not_start_streaming(monkeypatch, mode, trigger, capsys):
    cam = _DiagFakeCamera(_SYNTHETIC_TOP_ID, mode=mode, trigger=trigger)
    system = _install_fake_diag_sdk(monkeypatch, cam)
    assert _run_diag_launcher(monkeypatch, vimba_top, _SYNTHETIC_TOP_ID) == 2
    assert system.exited and cam.exited
    assert cam.start_calls == 0
    assert cam.stop_calls == 0
    assert "RESULT: NOT RUN" in capsys.readouterr().out


@pytest.mark.parametrize("failure", ["start", "callback", "requeue", "close"])
def test_stream_failures_still_release_resources(monkeypatch, failure, capsys):
    cam = _DiagFakeCamera(
        _SYNTHETIC_TOP_ID,
        fail_start=failure == "start",
        fail_metadata=failure == "callback",
        fail_requeue=failure == "requeue",
        fail_exit=failure == "close",
    )
    system = _install_fake_diag_sdk(monkeypatch, cam)
    assert _run_diag_launcher(monkeypatch, vimba_top, _SYNTHETIC_TOP_ID) == 1
    assert system.exited and cam.exited
    assert cam.stop_calls == 1
    assert "RESULT: FAIL" in capsys.readouterr().out


def test_frame_collection_deadline_stops_even_without_target(monkeypatch):
    cam = _DiagFakeCamera(_SYNTHETIC_SIDE_ID, frame_count=0)
    system = _install_fake_diag_sdk(monkeypatch, cam)
    monkeypatch.setattr(stream_diagnostic, "MAX_ACQUISITION_SECONDS", 0.0)
    assert _run_diag_launcher(monkeypatch, vimba_side, _SYNTHETIC_SIDE_ID) == 1
    assert cam.stop_calls == 1
    assert cam.exited and system.exited


def test_stream_diagnostic_rejects_nonfinite_duration_before_loading_sdk(monkeypatch):
    monkeypatch.delitem(sys.modules, "vmbpy", raising=False)
    monkeypatch.setattr(stream_diagnostic, "MAX_ACQUISITION_SECONDS", float("nan"))
    with pytest.raises(ValueError, match="MAX_ACQUISITION_SECONDS"):
        _run_diag_launcher(monkeypatch, vimba_top, _SYNTHETIC_TOP_ID)
    assert "vmbpy" not in sys.modules


@pytest.mark.parametrize("launcher", [vimba_top, vimba_side, vimba_postrun])
def test_direct_script_and_module_help_do_not_require_sdk(launcher):
    script = Path(launcher.__file__).resolve()
    for command in ([sys.executable, str(script), "--help"], [sys.executable, "-m", launcher.__name__, "--help"]):
        result = subprocess.run(command, cwd=REPOSITORY_ROOT, capture_output=True, text=True, check=False)
        assert result.returncode == 0, result.stderr
        assert "--camera-id" in result.stdout


def test_b4_postrun_requires_camera_id_and_runs_read_only_with_fake_sdk(monkeypatch, capsys):
    script = Path(vimba_postrun.__file__).resolve()
    no_args = subprocess.run(
        [sys.executable, str(script)], cwd=REPOSITORY_ROOT, capture_output=True, text=True, check=False
    )
    assert no_args.returncode == 2
    assert "--camera-id" in no_args.stderr

    class PostrunFeature(_DiagFakeFeature):
        def get_range(self):
            return (0.4, 2.4)

        def is_writeable(self):
            return True

    class PostrunCamera(_DiagFakeCamera):
        def get_feature_by_name(self, name: str):
            values = {
                "AcquisitionMode": "Continuous",
                "TriggerMode": "Off",
                "ExposureTime": 16955.0,
                "Gain": 30.0,
                "PixelFormat": "Mono8",
                "Width": 1292,
                "Height": 964,
                "AcquisitionFrameRate": 30.335204,
                "ExposureAuto": "Off",
                "GainAuto": "Off",
                "Gamma": 1.0,
            }
            if name not in values:
                raise KeyError(name)
            return PostrunFeature(values[name])

    cam = PostrunCamera(_SYNTHETIC_TOP_ID)
    system = _DiagFakeSystem(cam)
    sdk = ModuleType("vmbpy")
    sdk.VmbSystem = SimpleNamespace(get_instance=lambda: system)  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "vmbpy", sdk)
    monkeypatch.setattr(vimba_postrun, "version", lambda _name: "fake-vmbpy")
    monkeypatch.setattr(vimba_postrun.time, "sleep", lambda _s: None)

    assert vimba_postrun.main(["--camera-id", f"{_SYNTHETIC_TOP_ID}=Top", "--discovery-wait", "0"]) == 0
    out = capsys.readouterr().out
    assert f"Top ({_SYNTHETIC_TOP_ID})" in out
    assert "comparison=MATCH" in out
    assert system.entered and system.exited
    assert cam.entered and cam.exited


def test_importing_launchers_does_not_load_vmbpy_or_initialize_cameras():
    code = (
        "import sys; "
        "import tools.vimba_b2_top_stream; "
        "import tools.vimba_b3_side_stream; "
        "import tools.vimba_b4_postrun_settings; "
        "import tools._vimba_stream_diagnostic; "
        "assert 'vmbpy' not in sys.modules; "
        "assert 'numpy' not in sys.modules"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], cwd=REPOSITORY_ROOT, capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr
