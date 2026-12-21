"""Pure zero-Qt unit tests for logic.camera_presenter (classifies into `pure` shard, 0 private pokes)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from hardware.camera_capabilities import ROI, FeatureCapability
from logic.camera_presenter import (
    DEFAULT_EXPOSURE_RANGE_US,
    DEFAULT_EXPOSURE_US,
    DEFAULT_GAIN_RANGE_DB,
    DEFAULT_GAMMA,
    DEFAULT_GAMMA_RANGE,
    VIEW_MODE_WIDTH,
    VIEW_MODES,
    CameraControlSnapshot,
    CameraRecoveryStateMachine,
    CameraStatusSnapshot,
    ParameterControlSpec,
    SliderScaleModel,
    build_default_screenshot_filename,
    centered_roi_offset,
    extract_camera_control_snapshot,
    is_finite_number,
    match_view_mode_height,
    normalize_pixel_format,
    resolve_camera_pixel_format,
    should_viewport_flip_horizontal,
    to_finite_float,
)


def test_finite_number_helpers_reject_bools_none_and_non_finite() -> None:
    assert is_finite_number(0) is True
    assert is_finite_number(3.14) is True
    assert is_finite_number("42.5") is True
    for bad in (True, False, None, "nan", float("nan"), float("inf"), float("-inf"), "abc"):
        assert is_finite_number(bad) is False
        assert to_finite_float(bad, 7.5) == 7.5
    assert to_finite_float(12, 7.5) == 12.0
    assert to_finite_float("15.25", 7.5) == 15.25


def test_centered_roi_offset_and_view_mode_matching() -> None:
    assert centered_roi_offset(480, 964) == 242
    assert centered_roi_offset(480, 964, minimum=4, increment=4) == 244
    assert centered_roi_offset(964, 964, minimum=0, increment=2) == 0

    features = {
        "width_max": {"value": 1292},
        "height_max": {"value": 964},
        "offset_x": {"minimum": 0, "increment": 1},
        "offset_y": {"minimum": 0, "increment": 1},
    }
    for height, _label, _aspect in VIEW_MODES:
        roi = ROI(VIEW_MODE_WIDTH, height, 0, (964 - height) // 2)
        assert match_view_mode_height(roi, features) == height

    assert match_view_mode_height(ROI(1280, 900, 0, 0), features) is None
    assert match_view_mode_height(ROI(1292, 480, 0, 100), features) is None
    assert match_view_mode_height(None, features) is None


def test_slider_scale_model_linear_log_validation_and_c_locale_parsing() -> None:
    spec = ParameterControlSpec(name="Exposure", min_val=10.0, max_val=1000.0, initial_val=100.0, scale="log")
    with pytest.raises(AttributeError):
        spec.name = "Mutated"  # type: ignore[misc]

    lin = SliderScaleModel(0.0, 100.0, scale="linear", decimals=1)
    assert lin.value_to_slider(0.0) == 0
    assert lin.value_to_slider(50.0) == 500
    assert lin.value_to_slider(100.0) == 1000
    assert lin.slider_to_value(0) == 0.0
    assert lin.slider_to_value(500) == pytest.approx(50.0)
    assert lin.slider_to_value(1000) == 100.0
    assert lin.format_value(12.34) == "12.3"
    assert lin.parse_edit_text(" 75.5 ") == pytest.approx(75.5)
    assert lin.parse_edit_text("999.0") == 100.0
    assert lin.parse_edit_text("-5.0") == 0.0

    for bad_text in ("12,5", "1_000", "nan", "inf", "abc"):
        with pytest.raises(ValueError):
            lin.parse_edit_text(bad_text)

    log = SliderScaleModel(10.0, 1000.0, scale="log", decimals=0)
    assert log.value_to_slider(10.0) == 0
    assert log.value_to_slider(100.0) == 500
    assert log.value_to_slider(1000.0) == 1000
    assert log.slider_to_value(500) == pytest.approx(100.0)

    assert log.set_range(0.0, 100.0) is True
    assert log.min_val == pytest.approx(1e-9) and log.max_val == 100.0
    assert log.set_range(10.0, 5.0) is False
    assert log.set_range(float("nan"), 10.0) is False
    assert log.set_range(-10.0, 0.0) is False

    with pytest.raises(ValueError):
        SliderScaleModel(10.0, 5.0)
    with pytest.raises(ValueError):
        SliderScaleModel(-5.0, 0.0, scale="log")


def test_extract_camera_control_snapshot_defaults_metadata_and_fallback_paths() -> None:
    empty = extract_camera_control_snapshot(None)
    assert empty == CameraControlSnapshot(
        exposure_range=DEFAULT_EXPOSURE_RANGE_US,
        exposure_us=DEFAULT_EXPOSURE_US,
        gain_range=None,
        gain_display_range=DEFAULT_GAIN_RANGE_DB,
        gain_value=0.0,
        gain_enabled=False,
        gain_unit=None,
        gain_label="Gain",
        gamma_range=None,
        gamma_display_range=DEFAULT_GAMMA_RANGE,
        gamma_value=DEFAULT_GAMMA,
    )

    meta_cam = SimpleNamespace(
        get_control_metadata=lambda: {
            "exposure_range": (20.0, 50000.0),
            "exposure_us": 2500.0,
            "gamma_range": (0.2, 3.5),
            "gamma": 1.4,
            "gain_range": (0.0, 24.0),
            "gain_writable": True,
            "gain_db": 6.5,
            "gain_unit": None,
            "gain_name": "GainRaw",
        }
    )
    meta_snap = extract_camera_control_snapshot(meta_cam)
    assert meta_snap.exposure_range == (20.0, 50000.0)
    assert meta_snap.exposure_us == 2500.0
    assert meta_snap.gamma_range == (0.2, 3.5) and meta_snap.gamma_value == 1.4
    assert meta_snap.gain_enabled is True
    assert meta_snap.gain_unit == "raw" and meta_snap.gain_label == "Gain (raw)"
    assert meta_snap.gain_value == 6.5

    fallback_cam = SimpleNamespace(
        exposure_us=float("nan"),
        gamma=2.2,
        get_feature_range=lambda name: (
            (15.0, 20000.0)
            if name == "ExposureTimeAbs"
            else (0.5, 4.0)
            if name == "Gamma"
            else (1.0, 18.0)
            if name == "gain"
            else None
        ),
        is_feature_writable=lambda _name: False,
        get_gain=lambda: None,
        get_feature_capability=lambda _name: FeatureCapability("Gain", True, True, False, unit="dB"),
    )
    fb_snap = extract_camera_control_snapshot(fallback_cam)
    assert fb_snap.exposure_range == (15.0, 20000.0) and fb_snap.exposure_us == DEFAULT_EXPOSURE_US
    assert fb_snap.gamma_range == (0.5, 4.0) and fb_snap.gamma_value == 2.2
    assert fb_snap.gain_enabled is False and fb_snap.gain_label == "Gain (dB)" and fb_snap.gain_value == 1.0


def test_camera_recovery_state_machine_transitions_and_status_snapshot() -> None:
    sm = CameraRecoveryStateMachine()
    assert sm.controls_available is True
    assert sm.can_arm_watchdog(has_camera=True, is_visible=True) is True
    assert sm.can_arm_watchdog(has_camera=False, is_visible=True) is False
    assert sm.can_arm_watchdog(has_camera=True, is_visible=False) is False

    # First timeout requests recovery; second timeout latches permanent failure until a fresh frame arrives.
    assert sm.on_watchdog_timeout(has_camera=True, is_visible=True) == "request_recovery"
    sm.begin_recovery()
    assert sm.recovery_active is True and sm.camera_error_active is True and sm.controls_available is False
    assert sm.on_frame_activity() == (False, False)

    assert sm.complete_recovery_success() is True
    assert sm.recovery_active is False and sm.recovery_failed is False and sm.camera_error_active is True
    assert sm.on_watchdog_timeout(has_camera=True, is_visible=True) == "mark_unavailable"
    assert sm.recovery_failed is True and sm.controls_available is False

    # Fresh frame clears recovery failure & error state.
    assert sm.on_frame_activity() == (True, True)
    assert sm.recovery_failed is False and sm.camera_error_active is False and sm.automatic_recovery_used is False
    assert sm.on_frame_activity() == (True, False)

    # Panel closing suppresses recovery completion transitions.
    sm.panel_closing = True
    assert sm.can_arm_watchdog(has_camera=True, is_visible=True) is False
    assert sm.on_watchdog_timeout(has_camera=True, is_visible=True) == "ignore"
    assert sm.complete_recovery_success() is False
    assert sm.complete_recovery_failure() is False

    snap = sm.status_snapshot(has_camera=True, is_streaming=False, has_rendered_frame=True)
    assert snap == CameraStatusSnapshot(
        has_camera=True,
        is_streaming=False,
        recovery_active=False,
        recovery_failed=True,
        error_active=False,
        auto_op_active=False,
        mode_change_active=False,
        has_rendered_frame=True,
    )


def test_pixel_format_normalization_viewport_flip_bridge_and_screenshot_naming() -> None:
    assert normalize_pixel_format("Mono8") == "Mono8"
    assert normalize_pixel_format("Mono8_3D") == "Mono8"
    assert normalize_pixel_format("mono16") == "Mono16"
    assert normalize_pixel_format("PixelFormat.Bgr8") == "Bgr8"
    assert normalize_pixel_format(SimpleNamespace(name="Bgra8")) == "Bgra8"
    assert normalize_pixel_format("Rgba8") == "Rgba8"
    assert normalize_pixel_format("Rgb8") == "Rgb8"
    assert normalize_pixel_format("Bgr16") == "Bgr16"
    assert normalize_pixel_format("Bgra16") == "Bgra16"
    assert normalize_pixel_format("UnsupportedFmt") is None
    assert normalize_pixel_format(None) is None

    assert resolve_camera_pixel_format(None) is None
    assert resolve_camera_pixel_format(SimpleNamespace(pixel_format="Mono8_3D")) == "Mono8"
    assert (
        resolve_camera_pixel_format(
            SimpleNamespace(settings=SimpleNamespace(pixel_format=SimpleNamespace(name="Bgr8")))
        )
        == "Bgr8"
    )

    # Untouched drivers (no flip_handled_by_viewport) must NOT double-flip; CameraProtocol bridge enables it.
    assert should_viewport_flip_horizontal(None) is False
    assert should_viewport_flip_horizontal(SimpleNamespace(flip_horizontal=True)) is False
    assert (
        should_viewport_flip_horizontal(SimpleNamespace(flip_horizontal=True, flip_handled_by_viewport=False)) is False
    )
    assert should_viewport_flip_horizontal(SimpleNamespace(flip_horizontal=True, flip_handled_by_viewport=True)) is True
    assert (
        should_viewport_flip_horizontal(SimpleNamespace(flip_horizontal=False, flip_handled_by_viewport=True)) is False
    )

    class SimulatedCamera:
        pass

    assert (
        build_default_screenshot_filename("[SIMULATED] Alignment Cam", None, timestamp="20261221-120000")
        == "[SIMULATED]_Alignment_Cam_20261221-120000.png"
    )
    assert (
        build_default_screenshot_filename("Top Cam", SimulatedCamera(), timestamp="20261221-120000")
        == "[SIMULATED]_Top_Cam_20261221-120000.png"
    )
    assert (
        build_default_screenshot_filename("Top Cam", SimpleNamespace(is_simulated=True), timestamp="20261221-120000")
        == "[SIMULATED]_Top_Cam_20261221-120000.png"
    )
    assert (
        build_default_screenshot_filename(
            "Lab Cam / #1", SimpleNamespace(is_simulated=False), timestamp="20261221-120000"
        )
        == "Lab_Cam__1_20261221-120000.png"
    )
    assert build_default_screenshot_filename("!!!", None, timestamp="20261221-120000") == "Camera_20261221-120000.png"
