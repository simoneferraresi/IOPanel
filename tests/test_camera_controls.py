"""Pure zero-Qt unit tests for hardware.camera_frame_utils, hardware.camera_controls, analysis & discovery options."""

from __future__ import annotations

import logging
import threading
import types
from typing import Any

import numpy as np
import pytest

from hardware import camera_frame_utils
from hardware.camera_analysis import FrameAnalysisOptions, analyze_frames
from hardware.camera_capabilities import ROI, FeatureCapability
from hardware.camera_controls import (
    CameraControlCache,
    apply_centered_view_mode_stopped,
    apply_checked_frame_rate,
    capture_view_mode_baseline,
    configure_device_defaults,
    frame_rate_enable_is_enabled,
    is_feature_writable,
    read_feature_range,
    read_frame_rate_capability,
    restore_view_mode_baseline_stopped,
    rollback_view_mode_stopped,
    set_auto_feature_once,
    set_exposure_us,
    set_gain_db,
    set_gamma,
)
from hardware.camera_discovery import DiscoveryPollOptions, poll_camera_list, wait_for_cameras_by_id
from hardware.camera_frame_utils import (
    SUPPORTED_COLOR_PIXEL_FORMATS,
    SUPPORTED_MONO_PIXEL_FORMATS,
    SUPPORTED_PIXEL_FORMATS,
    SUPPORTED_SIMULATED_PIXEL_FORMATS,
    CameraSettingAttr,
    CameraSettings,
    FrameRateMonitor,
    extract_detached_frame,
    format_pixel_format_name,
    generate_simulated_frame,
    is_finite_number,
    select_preferred_pixel_format,
)
from tests.pure_helpers import CountingDevice, CountingFeature, FakeDevice, FakeFeature, RecordingFeature


class _FmtToken:
    def __init__(self, name: str) -> None:
        self.name = name

    def __repr__(self) -> str:
        return f"PixelFormat.{self.name}"


class _GetNameToken:
    def __init__(self, name: str) -> None:
        self._label = name

    def get_name(self) -> str:
        return self._label


def _make_view_mode_device(
    *,
    init_height: int,
    init_offset_y: int,
    init_rate: float,
    small_height_cutoff: int,
    small_max_fps: float,
    full_max_fps: float,
    enable_feature: tuple[Any, tuple[Any, ...]] | None = None,
    on_set: Any = None,
    extra_features: dict[str, FakeFeature] | None = None,
) -> tuple[FakeDevice, dict[str, FakeFeature], list[tuple[object, ...]]]:
    events: list[tuple[object, ...]] = []
    features: dict[str, FakeFeature] = {}
    hook = (lambda n, v, f: on_set(n, v, f, features)) if on_set is not None else None
    rate_range = lambda: (1.0, small_max_fps if int(features["Height"].value) <= small_height_cutoff else full_max_fps)
    features.update(
        {
            "Width": RecordingFeature("Width", 1292, events, (1, 1292), 1, on_set=hook),
            "Height": RecordingFeature("Height", init_height, events, (1, 964), 1, on_set=hook),
            "OffsetX": RecordingFeature("OffsetX", 0, events, (0, 1292), 1, on_set=hook),
            "OffsetY": RecordingFeature("OffsetY", init_offset_y, events, (0, 964), 1, on_set=hook),
            "WidthMax": FakeFeature(1292),
            "HeightMax": FakeFeature(964),
            "AcquisitionFrameRate": RecordingFeature(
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
        features["AcquisitionFrameRateEnable"] = RecordingFeature(
            "AcquisitionFrameRateEnable",
            enable_feature[0],
            events,
            entries=enable_feature[1],
            on_set=hook,
        )
    if extra_features:
        features.update(extra_features)
    return FakeDevice(features), features, events


def test_pixel_format_constants_and_name_normalization() -> None:
    assert SUPPORTED_MONO_PIXEL_FORMATS == ("Mono8", "Mono16")
    assert SUPPORTED_COLOR_PIXEL_FORMATS == ("Bgr8", "Bgra8", "Rgb8", "Rgba8", "Bgr16", "Bgra16")
    assert SUPPORTED_PIXEL_FORMATS == SUPPORTED_MONO_PIXEL_FORMATS + SUPPORTED_COLOR_PIXEL_FORMATS
    assert format_pixel_format_name(None) == ""
    assert format_pixel_format_name("") == ""
    assert format_pixel_format_name(_FmtToken("Mono8")) == "Mono8"
    assert format_pixel_format_name(_GetNameToken("bgra8")) == "Bgra8"
    assert format_pixel_format_name("PixelFormat.Rgb8") == "Rgb8"
    assert format_pixel_format_name("PixelFormat.Mono16") == "Mono16"
    assert format_pixel_format_name("CustomFmt") == "CustomFmt"


def test_select_preferred_pixel_format_all_eight_formats_and_priority_order() -> None:
    tokens = {name: _FmtToken(name) for name in SUPPORTED_PIXEL_FORMATS}
    unsupported = _FmtToken("BayerRG8")

    # Full priority ladder: Mono8 > Mono16 > Bgr8 > Bgra8 > Rgb8 > Rgba8 > Bgr16 > Bgra16.
    ladder = [
        ([tokens["Rgb8"], tokens["Bgra8"], tokens["Bgr8"]], "Bgr8", False),
        ([tokens["Rgb8"], tokens["Bgra8"]], "Bgra8", False),
        ([tokens["Mono8"], tokens["Bgr8"]], "Mono8", True),
        ([tokens["Mono16"], tokens["Bgr8"]], "Mono16", True),
        ([tokens["Mono16"], tokens["Mono8"]], "Mono8", True),
        ([tokens["Rgba8"], tokens["Rgb8"]], "Rgb8", False),
        ([tokens["Bgr16"], tokens["Rgba8"]], "Rgba8", False),
        ([tokens["Bgra16"], tokens["Bgr16"]], "Bgr16", False),
        ([unsupported, tokens["Bgra16"]], "Bgra16", False),
    ]
    for offered, expected_name, expected_mono in ladder:
        selected, canonical, is_mono = select_preferred_pixel_format(offered)
        assert selected is tokens[expected_name]
        assert canonical == expected_name
        assert is_mono is expected_mono

    # Every one of the 8 supported formats is selectable on its own.
    for name in SUPPORTED_PIXEL_FORMATS:
        selected, canonical, is_mono = select_preferred_pixel_format([tokens[name]])
        assert selected is tokens[name] and canonical == name
        assert is_mono is (name in SUPPORTED_MONO_PIXEL_FORMATS)

    with pytest.raises(ValueError, match="No supported mono or color pixel formats"):
        select_preferred_pixel_format([unsupported])


def test_extract_detached_frame_squeezes_3d_mono_detaches_memory_and_ensures_contiguous() -> None:
    assert extract_detached_frame(None) is None
    assert extract_detached_frame(np.empty((0, 4), dtype=np.uint8)) is None

    # (H, W, 1) VmbPy mono frame squeezes to (H, W) and detaches cleanly from DMA memory.
    mono_3d = np.arange(12, dtype=np.uint8).reshape(3, 4, 1)
    detached_mono = extract_detached_frame(mono_3d)
    assert detached_mono is not None
    assert detached_mono.shape == (3, 4) and detached_mono.dtype == np.uint8
    assert detached_mono.flags["C_CONTIGUOUS"]
    assert not np.may_share_memory(detached_mono, mono_3d)
    np.testing.assert_array_equal(detached_mono, mono_3d[:, :, 0])
    mono_3d[:] = 0
    assert int(detached_mono[2, 3]) == 11

    # 16-bit mono, 3-channel color, and 4-channel color retain shape/dtype and detach.
    for shape, dtype in (((4, 5), np.uint16), ((4, 5, 3), np.uint8), ((4, 5, 4), np.uint8)):
        raw = np.arange(int(np.prod(shape)), dtype=dtype).reshape(shape)
        expected = raw.copy()
        detached = extract_detached_frame(raw)
        assert detached is not None and detached.shape == shape and detached.dtype == dtype
        assert detached.flags["C_CONTIGUOUS"] and not np.may_share_memory(detached, raw)
        raw[...] = 0
        np.testing.assert_array_equal(detached, expected)

    # Non-contiguous strided slice becomes C-contiguous detached copy.
    strided = np.arange(32, dtype=np.uint8).reshape(4, 8)[:, ::2]
    assert not strided.flags["C_CONTIGUOUS"]
    detached_strided = extract_detached_frame(strided)
    assert detached_strided is not None and detached_strided.flags["C_CONTIGUOUS"]
    assert not np.may_share_memory(detached_strided, strided)
    np.testing.assert_array_equal(detached_strided, strided)


def test_generate_simulated_frame_all_formats_deterministic_and_unflipped() -> None:
    for fmt in sorted(SUPPORTED_SIMULATED_PIXEL_FORMATS):
        f0 = generate_simulated_frame(8, 6, 0, pixel_format=fmt)
        f1 = generate_simulated_frame(8, 6, 1, pixel_format=fmt)
        assert f0.shape[:2] == (6, 8) and f1.shape == f0.shape
        if fmt == "Mono8":
            assert f0.shape == (6, 8) and f0.dtype == np.uint8
            assert [int(f0[y, x]) for y, x in ((0, 0), (0, 7), (5, 0), (5, 7))] == [24, 88, 152, 216]
            assert [int(f1[y, x]) for y, x in ((0, 0), (0, 7), (5, 0), (5, 7))] == [28, 92, 156, 220]
        elif fmt == "Mono8_3D":
            assert f0.shape == (6, 8, 1) and f0.dtype == np.uint8
            assert int(f0[0, 0, 0]) == 24 and int(f0[0, 7, 0]) == 88
        elif fmt == "Mono16":
            assert f0.shape == (6, 8) and f0.dtype == np.uint16
            assert int(f0[0, 0]) == 24 * 257 and int(f0[0, 7]) == 88 * 257
        elif fmt == "Bgr8":
            assert f0.shape == (6, 8, 3) and f0.dtype == np.uint8
            assert int(f0[0, 0, 0]) == 24 and int(f0[0, 0, 2]) == 255 - 24
        elif fmt == "Bgr16":
            assert f0.shape == (6, 8, 3) and f0.dtype == np.uint16
            assert int(f0[0, 0, 0]) == 24 * 257
        elif fmt == "Bgra8":
            assert f0.shape == (6, 8, 4) and f0.dtype == np.uint8
            assert int(f0[0, 0, 3]) == 255

    with pytest.raises(ValueError, match="Unsupported simulated pixel format"):
        generate_simulated_frame(8, 6, 0, pixel_format="BayerRG8")


def test_frame_rate_monitor_window_throttling_and_reset(monkeypatch: pytest.MonkeyPatch) -> None:
    times = iter([10.0, 10.1, 10.5, 11.0])
    monkeypatch.setattr(camera_frame_utils.time, "monotonic", lambda: next(times))
    monitor = FrameRateMonitor(window_size=10)
    assert monitor.get_fps() == 0.0
    assert monitor.update() is None
    assert monitor.update() == pytest.approx(10.0)
    assert monitor.update() is None
    assert monitor.update() == pytest.approx(3.0)
    assert monitor.get_fps() == pytest.approx(3.0)
    monitor.reset()
    assert monitor.get_fps() == 0.0 and len(monitor.timestamps) == 0


def test_is_finite_number_and_frame_rate_enable_parsing() -> None:
    for valid in (0, 1, -3.5, np.float32(2.5), "42.0"):
        assert is_finite_number(valid) is True
    for invalid in (True, False, np.bool_(True), float("nan"), float("inf"), float("-inf"), None, "abc"):
        assert is_finite_number(invalid) is False

    assert frame_rate_enable_is_enabled(True) is True
    assert frame_rate_enable_is_enabled(False) is False
    for truthy in ("On", "enabled", "TRUE", "1"):
        assert frame_rate_enable_is_enabled(truthy) is True
    for falsy in ("Off", "disabled", "FALSE", "0"):
        assert frame_rate_enable_is_enabled(falsy) is False
    assert frame_rate_enable_is_enabled("Basic") is None


def test_camera_control_cache_refresh_zero_extra_calls_and_invalidation() -> None:
    device = CountingDevice(
        {
            "ExposureTime": CountingFeature(12000.0, (10.0, 100000.0), 1.0),
            "ExposureAuto": CountingFeature("Off", entries=("Off", "Once")),
            "Gain": CountingFeature(5.5, (0.0, 24.0), 0.1, unit="dB"),
            "GainAuto": CountingFeature("Once", entries=("Off", "Once")),
            "Gamma": CountingFeature(1.25, (0.4, 2.4), 0.01),
            "Width": CountingFeature(1292, (1, 1292), 1),
            "Height": CountingFeature(964, (1, 964), 1),
            "OffsetX": CountingFeature(0, (0, 1292), 1),
            "OffsetY": CountingFeature(0, (0, 964), 1),
            "WidthMax": CountingFeature(1292),
            "HeightMax": CountingFeature(964),
        },
        device_id="DEV_CACHE",
    )
    cache = CameraControlCache()
    cache.refresh_initial(device)
    assert cache.settings.exposure_us == pytest.approx(12000.0)
    assert cache.settings.gain_db == pytest.approx(5.5)
    assert cache.settings.gamma == pytest.approx(1.25)
    assert cache.settings.is_auto_exposure_on is False
    assert cache.settings.is_auto_gain_on is True
    device.reset_sdk_calls()

    # Warm hits cost 0 SDK calls and overlay live settings mutations cleanly.
    cache.settings.exposure_us = 18000.0
    meta = cache.get_control_metadata(device)
    assert meta["exposure_us"] == pytest.approx(18000.0)
    assert meta["gain_unit"] == "dB" and meta["gain_writable"] is True
    geom = cache.get_view_mode_geometry(device)
    assert geom["width_max"]["value"] == 1292
    assert cache.get_roi(device, use_cache=True) == ROI(1292, 964, 0, 0)
    assert device.sdk_calls == 0

    # roi_only invalidation preserves control metadata & static geometry while forcing ROI re-read.
    cache.invalidate(roi_only=True)
    assert cache.get_control_metadata(device)["exposure_range"] == (10.0, 100000.0)
    assert cache.get_view_mode_geometry(device)["height_max"]["value"] == 964
    assert device.sdk_calls == 0
    assert cache.get_roi(device, use_cache=True) == ROI(1292, 964, 0, 0)
    assert device.sdk_calls > 0

    # Full invalidation + get_capabilities warms view-mode geometry without re-querying.
    cache.invalidate()
    device.reset_sdk_calls()
    report = cache.get_capabilities(device)
    assert report["identity"]["id"] == "DEV_CACHE"
    device.reset_sdk_calls()
    assert cache.get_view_mode_geometry(device)["width_max"]["value"] == 1292
    assert device.sdk_calls == 0

    # record_roi stores ROI and invalidates capabilities.
    new_roi = ROI(1292, 480, 0, 242)
    cache.record_roi(device, new_roi)
    assert cache.get_roi(device, use_cache=True) == new_roi
    assert device.sdk_calls == 0
    cache.get_capabilities(device)
    assert device.sdk_calls > 0


def test_camera_control_cache_device_identity_miss_refreshes_automatically() -> None:
    dev_a = FakeDevice({"ExposureTime": FakeFeature(1000.0, (10.0, 5000.0)), "Gamma": FakeFeature(1.0, (0.5, 2.0))})
    dev_b = FakeDevice({"ExposureTime": FakeFeature(2000.0, (20.0, 9000.0)), "Gamma": FakeFeature(1.5, (0.2, 3.0))})
    cache = CameraControlCache()
    meta_a = cache.get_control_metadata(dev_a)
    meta_b = cache.get_control_metadata(dev_b)
    assert meta_a["exposure_range"] == (10.0, 5000.0)
    assert meta_b["exposure_range"] == (20.0, 9000.0) and meta_b["gamma"] == pytest.approx(1.5)


def test_configure_device_defaults_tolerates_missing_and_readonly_features(caplog: pytest.LogCaptureFixture) -> None:
    acq_mode = FakeFeature("SingleFrame", writable=True)
    trigger_mode = FakeFeature("On", writable=False)
    device = FakeDevice({"AcquisitionMode": acq_mode, "TriggerMode": trigger_mode})
    with caplog.at_level(logging.INFO, logger="LabApp.camera"):
        configure_device_defaults(device)
    assert acq_mode.value == "Continuous" and trigger_mode.value == "On"
    assert any("ExposureAuto" in r.getMessage() for r in caplog.records)
    assert any("Gamma" in r.getMessage() for r in caplog.records)

    # Empty device succeeds cleanly without raising.
    configure_device_defaults(FakeDevice({}))


def test_read_feature_range_writability_and_manual_control_writers() -> None:
    exp = FakeFeature(1500.0, (10.0, 100000.0), 1.0)
    exp_auto = FakeFeature("Once", entries=("Off", "Once"))
    gain = FakeFeature(4.0, (0.0, 24.0), 0.5)
    gain_auto = FakeFeature("Once", entries=("Off", "Once"))
    gamma = FakeFeature(1.0, (0.4, 2.4), 0.01)
    dev = FakeDevice(
        {
            "ExposureTime": exp,
            "ExposureAuto": exp_auto,
            "Gain": gain,
            "GainAuto": gain_auto,
            "Gamma": gamma,
        }
    )
    assert read_feature_range(dev, "ExposureTimeAbs") == (10.0, 100000.0)
    assert read_feature_range(dev, "MissingFeature") is None
    assert is_feature_writable(dev, "ExposureTimeAbs") is True
    assert is_feature_writable(dev, "MissingFeature") is False

    settings = CameraSettings(is_auto_exposure_on=True, is_auto_gain_on=True)
    assert set_exposure_us(dev, settings, 250000.0) == pytest.approx(100000.0)
    assert exp.value == pytest.approx(100000.0) and exp_auto.value == "Off" and settings.is_auto_exposure_on is False

    # Gain quantizes to 0.5 increment and disables GainAuto.
    assert set_gain_db(dev, settings, 6.2) == pytest.approx(6.0)
    assert gain.value == pytest.approx(6.0) and gain_auto.value == "Off" and settings.is_auto_gain_on is False

    assert set_gamma(dev, settings, 5.0) == pytest.approx(2.4)
    assert gamma.value == pytest.approx(2.4) and settings.gamma == pytest.approx(2.4)

    set_auto_feature_once(dev, settings, "ExposureAuto", "is_auto_exposure_on")
    assert exp_auto.value == "Once" and settings.is_auto_exposure_on is True
    set_auto_feature_once(dev, settings, "GainAuto", "is_auto_gain_on")
    assert gain_auto.value == "Once" and settings.is_auto_gain_on is True

    with pytest.raises(RuntimeError, match="Exposure feature is unavailable"):
        set_exposure_us(FakeDevice({}), settings, 100.0)
    with pytest.raises(RuntimeError, match="Gain feature is unavailable"):
        set_gain_db(FakeDevice({}), settings, 1.0)


@pytest.mark.parametrize(
    ("init_enable", "expected_enable", "entries"),
    [(False, True, ()), ("Off", "On", ("Off", "On"))],
)
def test_apply_checked_frame_rate_enables_control_checks_bounds_and_rolls_back(
    init_enable: Any,
    expected_enable: Any,
    entries: tuple[str, ...],
) -> None:
    rate = FakeFeature(30.0, (1.0, 60.0), 0.5)
    enable = FakeFeature(init_enable, entries=entries)
    dev = FakeDevice({"AcquisitionFrameRate": rate, "AcquisitionFrameRateEnable": enable})
    assert read_frame_rate_capability(dev)["enable_required"] is True
    assert apply_checked_frame_rate(dev, 45.0) == pytest.approx(45.0)
    assert enable.value == expected_enable and rate.value == pytest.approx(45.0)

    with pytest.raises(ValueError, match="outside"):
        apply_checked_frame_rate(dev, 60.1)
    with pytest.raises(ValueError, match="increment"):
        apply_checked_frame_rate(dev, 45.25)

    # Readback mismatch rolls back both rate and enable state.
    bad_rate = FakeFeature(20.0, (1.0, 60.0), 0.5)
    orig_set = bad_rate.set

    def _drift_set(val: Any) -> None:
        orig_set(val)
        bad_rate.value = float(val) - 2.0

    bad_rate.set = _drift_set  # type: ignore[method-assign]
    bad_enable = FakeFeature(init_enable, entries=entries)
    bad_dev = FakeDevice({"AcquisitionFrameRate": bad_rate, "AcquisitionFrameRateEnable": bad_enable})
    with pytest.raises(ValueError, match="Camera accepted frame rate"):
        apply_checked_frame_rate(bad_dev, 40.0)
    assert bad_enable.value == init_enable


def test_view_mode_enlargement_rollback_and_baseline_restore_pure() -> None:
    # 1. Enlarging from 120px @ 145 fps -> 964px @ 30 fps lowers rate before Height write.
    def _enlarge_guard(name: str, val: Any, _feat: RecordingFeature, feats: dict[str, FakeFeature]) -> None:
        if name == "AcquisitionFrameRate" and float(val) > (145.0 if feats["Height"].value <= 120 else 30.0):
            raise RuntimeError("illegal rate for geometry")

    dev, feats, events = _make_view_mode_device(
        init_height=120,
        init_offset_y=422,
        init_rate=145.0,
        small_height_cutoff=120,
        small_max_fps=145.0,
        full_max_fps=30.0,
        on_set=_enlarge_guard,
        extra_features={"Gain": FakeFeature(7.5, (0.0, 24.0), 0.1)},
    )
    cache = CameraControlCache()
    snap = capture_view_mode_baseline(dev)
    result = apply_centered_view_mode_stopped(dev, snap, 1292, 964, maximize_rate=True, cache=cache)
    assert next(i for i, e in enumerate(events) if e[:2] == ("write", "AcquisitionFrameRate")) < next(
        i for i, e in enumerate(events) if e[:2] == ("write", "Height")
    )
    assert result["roi"] == ROI(1292, 964, 0, 0) and result["frame_rate_fps"] == pytest.approx(30.0)
    assert cache.get_roi(dev, use_cache=True) == ROI(1292, 964, 0, 0)
    assert feats["Gain"].value == pytest.approx(7.5)

    # 2. Rollback lowers rate before expanding ROI and never overwrites unrecognized enum ("Basic").
    rb_dev, rb_feats, rb_events = _make_view_mode_device(
        init_height=964,
        init_offset_y=0,
        init_rate=25.0,
        small_height_cutoff=480,
        small_max_fps=60.0,
        full_max_fps=30.0,
        enable_feature=("Basic", ("Off", "Basic", "On")),
    )
    rb_snap = capture_view_mode_baseline(rb_dev)
    rb_feats["Height"].value = 480
    rb_feats["OffsetY"].value = 242
    rb_feats["AcquisitionFrameRate"].value = 55.0
    rb_events.clear()
    rollback_view_mode_stopped(rb_dev, rb_snap)
    assert next(i for i, e in enumerate(rb_events) if e[:2] == ("write", "AcquisitionFrameRate")) < next(
        i for i, e in enumerate(rb_events) if e[:2] == ("write", "Height")
    )
    assert rb_feats["Height"].value == 964 and rb_feats["AcquisitionFrameRate"].value == pytest.approx(25.0)
    assert rb_feats["AcquisitionFrameRateEnable"].value == "Basic"
    assert rb_feats["AcquisitionFrameRateEnable"].set_calls == 0

    # 3. restore_view_mode_baseline_stopped validates finite rate, lowers rate first, and restores enable.
    res_dev, res_feats, res_events = _make_view_mode_device(
        init_height=480,
        init_offset_y=242,
        init_rate=45.0,
        small_height_cutoff=480,
        small_max_fps=50.0,
        full_max_fps=25.0,
        enable_feature=(True, ()),
    )
    baseline = {
        "roi": ROI(1292, 964, 0, 0),
        "rate": 20.0,
        "enable": FeatureCapability("AcquisitionFrameRateEnable", True, True, True, "bool", False),
    }
    restore_view_mode_baseline_stopped(res_dev, baseline)
    assert next(i for i, e in enumerate(res_events) if e[:2] == ("write", "AcquisitionFrameRate")) < next(
        i for i, e in enumerate(res_events) if e[:2] == ("write", "Height")
    )
    assert res_feats["Height"].value == 964 and res_feats["AcquisitionFrameRate"].value == pytest.approx(20.0)
    assert res_feats["AcquisitionFrameRateEnable"].value is False

    for bad_rate in (float("nan"), float("inf"), True, False, np.bool_(True), None, "bad"):
        res_events.clear()
        with pytest.raises(ValueError, match="Non-finite baseline frame rate"):
            restore_view_mode_baseline_stopped(res_dev, {"roi": ROI(1292, 964, 0, 0), "rate": bad_rate})
        assert res_events == []


def test_frame_analysis_and_discovery_options_dataclasses_and_kwarg_guards() -> None:
    frame = np.full((8, 8), 100, dtype=np.uint8)
    opts = FrameAnalysisOptions(signal_roi=(1, 1, 4, 4), centroid=True, bit_depth=8)
    res_opts = analyze_frames([frame, frame], options=opts)
    res_kw = analyze_frames([frame, frame], signal_roi=(1, 1, 4, 4), centroid=True, bit_depth=8)
    assert res_opts == res_kw and res_opts["mean_intensity"] == pytest.approx(100.0)
    with pytest.raises(TypeError, match="unexpected keyword argument"):
        analyze_frames([frame], unknown_flag=True)  # type: ignore[call-arg]

    fake_cam = types.SimpleNamespace(get_id=lambda: "DEV_A")
    fake_sys = types.SimpleNamespace(get_all_cameras=lambda: [fake_cam])
    poll_opts = DiscoveryPollOptions(timeout_s=0.0, poll_interval_s=0.05, cancel_event=threading.Event())
    found = wait_for_cameras_by_id(fake_sys, ("DEV_A",), options=poll_opts)
    assert found == {"DEV_A": fake_cam}
    updates: list[list[Any]] = []
    listed = poll_camera_list(fake_sys, options=poll_opts, on_update=updates.append)
    assert listed == [fake_cam] and len(updates) == 1
    with pytest.raises(TypeError, match="unexpected keyword argument"):
        poll_camera_list(fake_sys, bad_arg=1)  # type: ignore[call-arg]


def test_camera_setting_attr_descriptor_proxies_settings_and_class_access() -> None:
    class _Holder:
        exposure_us: CameraSettingAttr[float] = CameraSettingAttr("exposure_us")
        gamma: CameraSettingAttr[float] = CameraSettingAttr("gamma")
        is_auto_exposure_on: CameraSettingAttr[bool] = CameraSettingAttr("is_auto_exposure_on")

        def __init__(self) -> None:
            self.settings = CameraSettings()

    assert isinstance(_Holder.exposure_us, CameraSettingAttr)
    holder = _Holder()
    holder.settings.exposure_us = 2500.0
    holder.settings.gamma = 1.4
    holder.settings.is_auto_exposure_on = True
    assert holder.exposure_us == pytest.approx(2500.0)
    assert holder.gamma == pytest.approx(1.4)
    assert holder.is_auto_exposure_on is True
    with pytest.raises(AttributeError, match="has no setter"):
        holder.exposure_us = 999.0


def test_camera_control_cache_read_write_wrappers_update_settings_and_invalidate_caches() -> None:
    dev = FakeDevice(
        {
            "ExposureTime": FakeFeature(1000.0, (10.0, 50000.0), 1.0),
            "ExposureAuto": FakeFeature("Off", entries=("Off", "Once")),
            "Gain": FakeFeature(2.0, (0.0, 24.0), 0.5),
            "GainAuto": FakeFeature("Off", entries=("Off", "Once")),
            "Gamma": FakeFeature(1.0, (0.4, 2.4), 0.01),
            "Width": FakeFeature(1292, (1, 1292), 1),
            "Height": FakeFeature(964, (1, 964), 1),
            "OffsetX": FakeFeature(0, (0, 1292), 1),
            "OffsetY": FakeFeature(0, (0, 964), 1),
            "WidthMax": FakeFeature(1292),
            "HeightMax": FakeFeature(964),
            "AcquisitionFrameRate": FakeFeature(30.0, (1.0, 60.0), 0.5),
        }
    )
    cache = CameraControlCache()
    assert cache.read_exposure(dev) == pytest.approx(1000.0)
    assert cache.read_gain(dev) == pytest.approx(2.0)
    assert cache.read_gamma(dev) == pytest.approx(1.0)

    cache.write_exposure(dev, 4500.0)
    cache.write_gain(dev, 7.2)
    cache.write_gamma(dev, 1.5)
    assert cache.settings.exposure_us == pytest.approx(4500.0)
    assert cache.settings.gain_db == pytest.approx(7.0)
    assert cache.settings.gamma == pytest.approx(1.5)

    cache.trigger_auto_exposure(dev)
    cache.trigger_auto_gain(dev)
    assert cache.settings.is_auto_exposure_on is True and cache.settings.is_auto_gain_on is True

    new_roi = ROI(1292, 480, 0, 242)
    cache.apply_roi(dev, new_roi)
    assert cache.get_roi(dev, use_cache=True) == new_roi
    cache.write_frame_rate(dev, 50.0)
    assert dev.get_feature_by_name("AcquisitionFrameRate").get() == pytest.approx(50.0)
