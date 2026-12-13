"""Zero-Qt driver, capability, exact-ID discovery, VmbPy boundary, and context-ownership tests."""

from __future__ import annotations

import json
import subprocess
import sys
import textwrap
import threading
from pathlib import Path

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


def test_missing_optional_genicam_features_do_not_abort_camera_configuration(monkeypatch):
    cam = VimbaCam("fake-config")
    cam.device = FakeDevice({})
    monkeypatch.setattr(cam, "_set_pixel_format", lambda: None)
    cam._configure_camera()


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
