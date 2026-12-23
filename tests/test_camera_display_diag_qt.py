"""Camera display diagnostic Qt pipeline and bounded shutdown lifecycle tests (PR-15 / W3-02)."""

from __future__ import annotations

import argparse
import json
import sys
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QLabel, QWidget

from hardware.simulated_camera import SimulatedCamera
from logic.config_model import CameraConfig
from tests.pure_helpers import FakeDevice, FakeFeature, make_gate
from tools.camera import display as display_diagnostic
from tools.camera.display import DiagnosticCameraWindow, InstrumentedCameraPanel, validate_args


class _DisplayEnum:
    def __init__(self, name: str):
        self.name = name

    def get_name(self) -> str:
        return self.name


class _DisplayCam(FakeDevice):
    def __init__(self):
        self.operation_log: list[tuple[str, object]] = []
        raw = {
            "Width": (1292, (4, 1292)),
            "Height": (964, (4, 964)),
            "OffsetX": (0, (0, 1288)),
            "OffsetY": (0, (0, 960)),
            "WidthMax": (1292, None),
            "HeightMax": (964, None),
            "AcquisitionFrameRateAbs": (90.0, (1.0, 120.0)),
            "AcquisitionFrameRateEnable": (False, None),
            "AcquisitionMode": (_DisplayEnum("MultiFrame"), None),
            "TriggerMode": (_DisplayEnum("On"), None),
            "ExposureAuto": (_DisplayEnum("Continuous"), None),
            "GainAuto": (_DisplayEnum("Once"), None),
            "Gamma": (0.5, (0.0, 4.0)),
            "PixelFormat": (_DisplayEnum("Mono8"), None),
        }
        enum_names = {"AcquisitionMode", "TriggerMode", "ExposureAuto", "GainAuto", "PixelFormat"}
        feats: dict[str, FakeFeature] = {}
        for name, (val, bounds) in raw.items():
            f = FakeFeature(val, bounds, 1)
            if name == "AcquisitionFrameRateAbs":
                f.get_range = lambda: (1.0, self.rate_maximum())  # type: ignore[method-assign]

            def _set(v, _n=name, _f=f):
                self.operation_log.append((_n, v))
                if _n == "AcquisitionFrameRateAbs":
                    if float(v) > self.rate_maximum():
                        raise ValueError("frame rate is illegal in current configuration")
                    _f.value = float(v)
                elif _n in enum_names:
                    _f.value = _DisplayEnum(str(v))
                else:
                    _f.value = v

            f.set = _set  # type: ignore[method-assign]
            feats[name] = f
        super().__init__(feats, device_id="DEV_TEST")

    def get_model(self) -> str:
        return "Fake camera"

    def rate_maximum(self) -> float:
        return (
            60.0
            if self.features["PixelFormat"].get().get_name() == "RGB8" and self.features["Height"].get() < 964
            else 120.0
        )

    def __enter__(self):
        return self

    def __exit__(self, *_a):
        return None


def test_display_diagnostic_validates_nan_and_latches_changed_rate_before_write(qapp, monkeypatch, tmp_path):
    del qapp
    args = argparse.Namespace(
        camera_id=["DEV_1"],
        roi=None,
        camera_roi=[],
        maximize_frame_rate_for_roi=False,
        authorize_settings_changes=False,
        duration=float("nan"),
        window_size=(960, 720),
        output=None,
    )
    with pytest.raises(SystemExit):
        validate_args(argparse.ArgumentParser(), args)

    cam = _DisplayCam()
    rate_at_roi_restore: list[float] = []
    orig_h_set = cam.features["Height"].set
    cam.features["Height"].set = (  # type: ignore[method-assign]
        lambda v: (
            rate_at_roi_restore.append(float(cam.features["AcquisitionFrameRateAbs"].get())) if v > 480 else None,
            orig_h_set(v),
        )[1]
    )
    orig_r_set, calls = cam.features["AcquisitionFrameRateAbs"].set, {"n": 0}

    def _mismatch_first_rate(val):
        calls["n"] += 1
        orig_r_set(val)
        if calls["n"] == 1:
            cam.features["AcquisitionFrameRateAbs"].value = float(val) - 1.0

    cam.features["AcquisitionFrameRateAbs"].set = _mismatch_first_rate  # type: ignore[method-assign]

    class _Sig:
        def __init__(self):
            self.slots: list[object] = []

        def connect(self, slot, *_a):
            self.slots.append(slot)

        def disconnect(self, slot):
            self.slots.remove(slot)

    class _FakeDiagCam:
        def __init__(self, identifier, camera_name=None):
            self.identifier, self.device, self.is_streaming, self.is_mono = identifier, None, False, True
            self.frame_monitor = SimpleNamespace(get_fps=lambda: 1.0)
            self.new_frame, self.fps_updated = _Sig(), _Sig()

        def open(self):
            self.device, self.is_streaming = cam, True
            return True

        def get_roi(self):
            return display_diagnostic.read_roi(self.device)

        def get_frame_rate_capability(self):
            return {
                "feature": display_diagnostic.inspect_feature(
                    self.device, display_diagnostic.FEATURE_ALIASES["frame_rate"]
                )
            }

        def close(self):
            self.device, self.is_streaming = None, False

    class _FakeDiagPanel(QWidget):
        def __init__(self, *_a, **_kw):
            super().__init__()
            self.video_label = QLabel(self)
            self.conversion_worker = SimpleNamespace(
                submitted_frames=0, converted_frames=0, coalesced_frames=0, max_pending_frames=0
            )
            self.conversion_thread = None
            self.coalesced_images = self.max_pending_images = 0
            self.accepted_image_timestamps, self.presentation_timestamps = [], []

        def has_rendered_frame(self) -> bool:
            return True

        def set_camera(self, c):
            self.camera = c

    system = SimpleNamespace(entered=False, exited=False)
    system.__enter__ = lambda: setattr(system, "entered", True) or system
    system.__exit__ = lambda *_a: setattr(system, "exited", True)
    system.get_instance = lambda: system
    monkeypatch.setitem(sys.modules, "vmbpy", SimpleNamespace(VmbSystem=system))
    monkeypatch.setattr(display_diagnostic, "wait_for_cameras_by_id", lambda *_a, **_k: {"DEV_TEST": cam})
    monkeypatch.setattr(display_diagnostic, "VimbaCam", _FakeDiagCam)
    monkeypatch.setattr(display_diagnostic, "CameraPanel", _FakeDiagPanel)
    monkeypatch.setattr(display_diagnostic, "InstrumentedCameraPanel", _FakeDiagPanel)

    output = tmp_path / "main-path.json"
    status = display_diagnostic.main(
        [
            "--camera-id",
            "DEV_TEST",
            "--roi",
            "1292x480",
            "--maximize-frame-rate-for-roi",
            "--authorize-settings-changes",
            "--duration",
            "0.01",
            "--output",
            str(output),
        ]
    )
    result = json.loads(output.read_text(encoding="utf-8"))
    assert status != 0 and system.exited and result["measurement_error"] is not None
    assert rate_at_roi_restore and rate_at_roi_restore[0] <= 90.0
    assert result["restoration"]["roi_confirmed"] is True and result["restoration"]["frame_rate_confirmed"] is True


def test_bounded_shutdown_defers_diagnostic_window_and_orders_producers_before_consumers(qapp, qtbot, monkeypatch):
    events: list[str] = []
    cam_ids = ["sim-top", "sim-side"]
    cameras = {cid: SimulatedCamera(cid, width=16, height=12, frame_interval=0.01) for cid in cam_ids}
    panels = {cid: InstrumentedCameraPanel(None, cid, CameraConfig(identifier=cid, name=cid)) for cid in cam_ids}
    for cid in cam_ids:
        panels[cid].set_camera(cameras[cid])
    outer = DiagnosticCameraWindow(list(panels.values()))
    qtbot.addWidget(outer)
    outer.show()

    entered, release = make_gate()
    target = panels[cam_ids[0]]
    assert target.conversion_worker is not None
    orig_proc = target.conversion_worker.process_frame
    monkeypatch.setattr(
        target.conversion_worker, "process_frame", lambda f: (entered.set(), release.wait(2.0), orig_proc(f))[2]
    )

    for cid in cam_ids:
        orig_prep, orig_close = panels[cid].prepare_camera_shutdown, cameras[cid].close
        monkeypatch.setattr(
            panels[cid],
            "prepare_camera_shutdown",
            lambda _c=cid, _o=orig_prep: (events.append(f"prepare:{_c}"), _o())[1],
        )
        monkeypatch.setattr(
            cameras[cid], "close", lambda _c=cid, _o=orig_close: (events.append(f"camera_close:{_c}"), _o())[1]
        )

    outer_close_obs: list[tuple[bool, bool, bool]] = []
    orig_outer_close = outer.close

    def _wrapped_outer_close():
        events.append("outer_close")
        res = orig_outer_close()
        outer_close_obs.append(
            (res, outer.isVisible(), bool(target.conversion_thread and target.conversion_thread.isRunning()))
        )
        return res

    monkeypatch.setattr(outer, "close", _wrapped_outer_close)
    for cam in cameras.values():
        cam.open()
    try:
        assert entered.wait(2.0), "conversion worker never started processing a frame"
        QTimer.singleShot(0, release.set)
        cameras_closed, threads_stopped, cleanup_errors = display_diagnostic.shutdown_display_pipelines(
            qapp, panels=panels, cameras=cameras, outer=outer, timeout_seconds=5.0
        )
    finally:
        release.set()

    # DiagnosticCameraWindow refused close while child converter was busy, then drained cleanly.
    assert outer_close_obs and outer_close_obs[0] == (False, True, True)
    assert (
        cleanup_errors == []
        and cameras_closed == dict.fromkeys(cam_ids, True)
        and threads_stopped == dict.fromkeys(cam_ids, True)
    )
    for cid in cam_ids:
        assert cameras[cid].frame_thread is None and not cameras[cid].is_streaming
        assert panels[cid].is_conversion_shutdown_complete and panels[cid].conversion_thread is not None
        assert not panels[cid].conversion_thread.isRunning()
    assert not outer.isVisible() and outer.close_errors == []
    assert max(events.index(f"prepare:{c}") for c in cam_ids) < min(events.index(f"camera_close:{c}") for c in cam_ids)
    assert max(events.index(f"camera_close:{c}") for c in cam_ids) < events.index("outer_close")
