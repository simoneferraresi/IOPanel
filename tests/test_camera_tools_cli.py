"""Zero-Qt PR-15 camera lab CLI guards, characterization, lab validation, and VmbPy import-boundary tests."""

from __future__ import annotations

import json
import subprocess
import sys
import textwrap
from itertools import count
from pathlib import Path
from types import ModuleType, SimpleNamespace

import numpy as np
import pytest

from hardware.camera_capabilities import ROI, apply_roi, read_roi
from hardware.camera_discovery import CameraNotFoundError
from tests.pure_helpers import FakeDevice, FakeFeature, StreamingFakeCamera
from tools.camera import capabilities as camera_capabilities
from tools.camera import characterize, lab_validate
from tools.camera import stream as camera_stream
from tools.camera.lab_validate import build_summary, run_baseline

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]

_SYNTHETIC_TOP_ID = "DEV_SYNTHETIC_TOP"
_SYNTHETIC_SIDE_ID = "DEV_SYNTHETIC_SIDE"


class _NativeEnum:
    def __init__(self, name: str) -> None:
        self.name = name


class _CharFeature(FakeFeature):
    def __init__(self, value, *, minimum=0, maximum=100, increment=1, entries=("Off", "Once", "Continuous")) -> None:
        super().__init__(value, (minimum, maximum), increment, unit="us", entries=entries)

    def get(self):
        return _NativeEnum(self.value) if isinstance(self.value, str) and self.value in {"Off", "Once"} else self.value

    def set(self, value) -> None:
        self.value = value.name if isinstance(value, _NativeEnum) else value


class _DynamicOffsetFeature(_CharFeature):
    def __init__(self, cam, dim_name: str, max_name: str, value: int = 0, *, minimum: int = 0, increment: int = 1):
        super().__init__(value, minimum=minimum, maximum=0, increment=increment)
        self.camera, self.dim_name, self.max_name = cam, dim_name, max_name

    def get_range(self):
        hi = max(
            self.bounds[0],
            int(self.camera.features[self.max_name].value) - int(self.camera.features[self.dim_name].value),
        )
        return self.bounds[0], hi

    def set(self, value) -> None:
        lo, hi = self.get_range()
        if not lo <= int(value) <= hi:
            raise ValueError(f"offset {value} outside dynamic range [{lo}, {hi}]")
        self.value = int(value)


class _CharCamera(FakeDevice):
    def __init__(
        self,
        *,
        with_roi: bool = False,
        width_max: int = 640,
        height_max: int = 480,
        width: int | None = None,
        height: int | None = None,
        offset_x: int = 0,
        offset_y: int = 0,
        increment: int = 1,
        offset_min: int = 0,
    ) -> None:
        feats: dict[str, FakeFeature] = {
            "AcquisitionMode": _CharFeature("Continuous"),
            "TriggerMode": _CharFeature("Off"),
            "Gain": _CharFeature(4.0, minimum=0, maximum=10, increment=1),
            "ExposureTime": _CharFeature(2000.0, minimum=100, maximum=10000, increment=100),
            "GainAuto": _CharFeature("Continuous"),
            "ExposureAuto": _CharFeature("Once"),
            "AcquisitionFrameRate": _CharFeature(30.0),
        }
        super().__init__(feats, device_id="FAKE-CAMERA")
        if with_roi:
            w = width_max if width is None else width
            h = height_max if height is None else height
            self.features.update(
                {
                    "Width": _CharFeature(w, minimum=increment, maximum=width_max, increment=increment),
                    "Height": _CharFeature(h, minimum=increment, maximum=height_max, increment=increment),
                    "WidthMax": _CharFeature(width_max),
                    "HeightMax": _CharFeature(height_max),
                    "BinningHorizontal": _CharFeature(1),
                    "BinningVertical": _CharFeature(1),
                    "AcquisitionFrameRateEnable": _CharFeature("Off", entries=("Off", "On")),
                }
            )
            self.features["OffsetX"] = _DynamicOffsetFeature(
                self, "Width", "WidthMax", offset_x, minimum=offset_min, increment=increment
            )
            self.features["OffsetY"] = _DynamicOffsetFeature(
                self, "Height", "HeightMax", offset_y, minimum=offset_min, increment=increment
            )
            rate = _CharFeature(30.0, minimum=1.0, maximum=120.0, increment=1.0)
            rate.get_range = lambda: (1.0, 60.0 if self.features["Height"].value > 240 else 120.0)  # type: ignore[method-assign]
            self.features["AcquisitionFrameRate"] = rate

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return None

    def get_model(self) -> str:
        return "Fake"


class _FakeVmbCtx:
    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return None

    @classmethod
    def get_instance(cls):
        return cls()


def _bind_char_cam(monkeypatch, cam: _CharCamera) -> _CharCamera:
    monkeypatch.setitem(sys.modules, "vmbpy", SimpleNamespace(VmbSystem=_FakeVmbCtx))
    monkeypatch.setattr(characterize, "wait_for_cameras_by_id", lambda *_a, **_k: {"FAKE-CAMERA": cam})
    return cam


def test_no_private_lab_camera_ids_are_hardcoded_in_vimba_tools():
    assert camera_stream.APPROVED_CAMERA_IDS == {"top": None, "side": None}
    for module in (camera_stream, camera_capabilities, characterize, lab_validate):
        assert module.__file__ is not None
        assert "DEV_000F" not in Path(module.__file__).read_text(encoding="utf-8")


def test_centered_roi_sub_roi_dynamic_offsets_and_nonzero_minimum():
    # Sub-ROI with and without WidthMax/HeightMax never computes negative offsets.
    for with_max in (True, False):
        feats = {
            "BinningHorizontal": _CharFeature(1, minimum=1, maximum=4),
            "BinningVertical": _CharFeature(1, minimum=1, maximum=4),
            "OffsetX": _CharFeature(100, minimum=0, maximum=1276, increment=2),
            "OffsetY": _CharFeature(50, minimum=0, maximum=948, increment=2),
        }
        if with_max:
            feats["WidthMax"], feats["HeightMax"] = _CharFeature(1292), _CharFeature(964)
        cam = FakeDevice(feats)
        roi = characterize.centered_roi(cam, ROI(640, 480, 100, 50), 1292, 480)
        if with_max:
            assert roi == ROI(1292, 480, 0, 242)
            with pytest.raises(ValueError, match="exceeds sensor width"):
                characterize.centered_roi(cam, ROI(640, 480, 100, 50), 2000, 480)
        else:
            assert roi.offset_x >= 0 and roi.offset_y >= 0

    # Dynamic GenICam SFNC offset ranges [min, DimMax - Dim] from full, partial, and nonzero-min sensors.
    cam_full = _CharCamera(with_roi=True, width_max=1292, height_max=964, increment=2)
    assert cam_full.features["OffsetX"].get_range() == (0, 0) and cam_full.features["OffsetY"].get_range() == (0, 0)
    for target, expected in ((ROI(1292, 480, 0, 242), ROI(1292, 480, 0, 242)),):
        roi_strip = characterize.centered_roi(cam_full, read_roi(cam_full), target.width, target.height)
        assert roi_strip == expected
        apply_roi(cam_full, roi_strip)
        assert read_roi(cam_full) == expected
    apply_roi(cam_full, ROI(1292, 964, 0, 0))
    roi_center = characterize.centered_roi(cam_full, read_roi(cam_full), 640, 480)
    assert roi_center == ROI(640, 480, 326, 242)
    apply_roi(cam_full, roi_center)
    assert read_roi(cam_full) == roi_center

    cam_partial = _CharCamera(
        with_roi=True, width_max=1292, height_max=964, width=1292, height=720, offset_y=122, increment=2
    )
    assert cam_partial.features["OffsetY"].get_range() == (0, 244)
    roi_narrow = characterize.centered_roi(cam_partial, read_roi(cam_partial), 1292, 240)
    assert roi_narrow == ROI(1292, 240, 0, 362)
    apply_roi(cam_partial, roi_narrow)
    assert read_roi(cam_partial) == roi_narrow

    cam_min = _CharCamera(with_roi=True, width_max=100, height_max=100, increment=2, offset_min=4)
    assert characterize.centered_roi(cam_min, read_roi(cam_min), 48, 48) == ROI(48, 48, 26, 26)


def test_auto_once_disables_auto_before_manual_restore_and_simultaneous_stop_resilience(monkeypatch):
    # 1. ExposureAuto='Off' must precede restoring ExposureTime on locked GenICam cameras.
    cam = _CharCamera()
    cam.features["ExposureAuto"] = _CharFeature("Off")
    cam.features["GainAuto"] = _CharFeature("Off")
    write_order: list[tuple[str, object]] = []
    for name in ("ExposureAuto", "GainAuto", "ExposureTime", "Gain"):
        feat = cam.features[name]
        orig_set = feat.set

        def _guarded(val, _n=name, _orig=orig_set):
            if _n == "ExposureTime" and cam.features["ExposureAuto"].value != "Off":
                raise RuntimeError("ExposureTime locked while ExposureAuto active")
            if _n == "Gain" and cam.features["GainAuto"].value != "Off":
                raise RuntimeError("Gain locked while GainAuto active")
            write_order.append((_n, val))
            _orig(val)

        feat.set = _guarded  # type: ignore[method-assign]

    _bind_char_cam(monkeypatch, cam)
    monkeypatch.setattr(
        characterize, "_capture", lambda *_a, **_k: ([np.zeros((2, 2), dtype=np.uint8)], [0.0, 0.1], [1, 2], 0)
    )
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
    assert cam.features["ExposureAuto"].value == "Off" and cam.features["ExposureTime"].value == 2000.0
    after_once = write_order[write_order.index(("ExposureAuto", "Once")) + 1 :]
    assert after_once.index(("ExposureAuto", "Off")) < after_once.index(("ExposureTime", 2000.0))

    # 2. _capture_simultaneous stops cam1 even if stopping cam2 raises.
    c1 = StreamingFakeCamera(device_id="CAM1")
    c2 = StreamingFakeCamera(device_id="CAM2", stop_error=RuntimeError("cam2 stop_streaming failed"))
    monkeypatch.setitem(sys.modules, "vmbpy", SimpleNamespace(FrameStatus=SimpleNamespace(Complete=0)))
    monkeypatch.setattr(characterize.threading.Event, "wait", lambda _s, _t=None: True)
    with pytest.raises(RuntimeError, match="cam2 stop_streaming failed"):
        characterize._capture_simultaneous([c1, c2], 0.01)
    assert c1.stopped and c2.stopped


def test_characterize_roi_error_uint16_autoscaling_nested_output_and_nonfinite_rejection(monkeypatch, tmp_path):
    # 1. Enum FrameRateEnable restored and error JSON written when ROI stream capture raises.
    roi_cam = _bind_char_cam(monkeypatch, _CharCamera(with_roi=True))
    monkeypatch.setattr(characterize, "_capture", lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("stream boom")))
    roi_out = tmp_path / "roi.json"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "camera_characterize",
            "--camera-id",
            "FAKE-CAMERA",
            "--stream-test",
            "--roi",
            "320x240",
            "--authorize-settings-changes",
            "--maximize-frame-rate-for-roi",
            "--output",
            str(roi_out),
        ],
    )
    with pytest.raises(RuntimeError, match="stream boom"):
        characterize.main()
    assert roi_cam.features["AcquisitionFrameRateEnable"].value == "Off"
    assert "stream boom" in json.loads(roi_out.read_text(encoding="utf-8"))["error"]

    # 2. Saturation threshold defaults to None and autoscales uint16 + nested output path created on read-only success.
    _bind_char_cam(monkeypatch, _CharCamera())
    observed: list[float | None] = []
    real_analyze = characterize.analyze_frames
    monkeypatch.setattr(
        characterize,
        "analyze_frames",
        lambda *a, **kw: (observed.append(kw.get("saturation_threshold")), real_analyze(*a, **kw))[1],
    )
    u16 = [np.full((4, 4), 300, dtype=np.uint16), np.full((4, 4), 300, dtype=np.uint16)]
    monkeypatch.setattr(characterize, "_capture", lambda *_a, **_k: (u16, [0.0, 0.1], [1, 2], 0))
    u16_out = tmp_path / "uint16-sweep.json"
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
            str(u16_out),
        ],
    )
    assert characterize.main() == 0 and observed == [None]
    assert json.loads(u16_out.read_text(encoding="utf-8"))["measurements"][0]["image"]["near_saturated_fraction"] == 0.0

    nested = tmp_path / "nested" / "subdir" / "readonly-report.json"
    monkeypatch.setattr(sys, "argv", ["camera_characterize", "--camera-id", "FAKE-CAMERA", "--output", str(nested)])
    assert characterize.main() == 0 and nested.is_file()
    saved = json.loads(nested.read_text(encoding="utf-8"))
    assert saved["mode"] == "read-only" and saved["acquisition_started"] is False

    # 3. Non-finite CLI thresholds rejected upfront before touching VmbSystem or discovery.
    monkeypatch.setitem(
        sys.modules,
        "vmbpy",
        SimpleNamespace(
            VmbSystem=SimpleNamespace(get_instance=lambda: (_ for _ in ()).throw(AssertionError("opened VmbSystem")))
        ),
    )
    monkeypatch.setattr(
        characterize, "wait_for_cameras_by_id", lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("ran discovery"))
    )
    for flag in ("--saturation-threshold", "--near-zero-threshold"):
        for raw_val in ("nan", "inf", "-inf"):
            monkeypatch.setattr(sys, "argv", ["camera_characterize", "--camera-id", "FAKE-CAMERA", flag, raw_val])
            with pytest.raises(SystemExit) as exc:
                characterize.main()
            assert exc.value.code == 2


def test_lab_validate_summary_and_vmbsystem_exit_truthfulness(tmp_path: Path, monkeypatch):
    base_rep = {
        "timestamp": "2026-12-05T00:00:00Z",
        "repository_sha": "deadbeef",
        "requested_cameras": [{"id": "CAM_A", "label": "Top"}],
        "stages": {"characterization": {"status": "PASS", "exit_code": 0}},
        "resources": {"camera_closes": {}, "vmbsystem_exit": "PASS"},
        "settings_modified": True,
        "exit_code": 0,
    }
    md_mod = build_summary(base_rep)
    assert (
        "No camera feature settings were modified" not in md_mod and "Camera feature settings were modified" in md_mod
    )
    assert "No camera feature settings were modified by the baseline." in build_summary(
        {**base_rep, "settings_modified": False}
    )

    # 1. Failing VmbSystem.__exit__ marks vmbsystem_exit as FAIL:.
    class _FailExitSys:
        def __enter__(self):
            return self

        def __exit__(self, *_a):
            raise RuntimeError("simulated VmbSystem.__exit__ failure")

        def get_all_cameras(self):
            return []

    out1 = tmp_path / "fail_exit"
    out1.mkdir()
    monkeypatch.setattr(
        lab_validate,
        "wait_for_cameras_by_id",
        lambda *_a, **_k: (_ for _ in ()).throw(CameraNotFoundError(("MISSING_CAM",), 0.0, ())),
    )
    with pytest.raises(RuntimeError, match="VmbSystem.__exit__"):
        run_baseline(
            [("MISSING_CAM", "Top")],
            out1,
            1.0,
            environment_reporter=lambda: {"python": "3.12.8", "vmbpy": "1.2.2"},
            vmb_system_factory=_FailExitSys,
        )
    s1 = json.loads((out1 / "summary.json").read_text(encoding="utf-8"))
    assert s1["resources"]["vmbsystem_exit"].startswith("FAIL:") and s1["exit_code"] == 1

    # 2. Body exception with healthy VmbSystem.__exit__ preserves vmbsystem_exit == PASS.
    class _HealthyExitSys:
        exited = False

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            self.exited = True
            return False

        def get_all_cameras(self):
            return []

    out2, healthy = tmp_path / "body_err", _HealthyExitSys()
    out2.mkdir()
    real_write = lab_validate.write_json
    monkeypatch.setattr(
        lab_validate,
        "discover_exact",
        lambda _s, req: {
            "status": "FAIL",
            "requested_ids": req,
            "time_to_discovery_seconds": {},
            "visible_ids": [],
            "missing_ids": req,
            "elapsed_seconds": 0.0,
            "cameras": {},
        },
    )
    monkeypatch.setattr(
        lab_validate,
        "write_json",
        lambda p, d: (
            (_ for _ in ()).throw(OSError("simulated discovery.json write failure"))
            if p.name == "discovery.json"
            else real_write(p, d)
        ),
    )
    with pytest.raises(OSError, match="simulated discovery.json write failure"):
        run_baseline(
            [("MISSING_CAM", "Top")],
            out2,
            1.0,
            environment_reporter=lambda: {"python": "3.12.8", "vmbpy": "1.2.2"},
            vmb_system_factory=lambda: healthy,
        )
    s2 = json.loads((out2 / "summary.json").read_text(encoding="utf-8"))
    assert healthy.exited and s2["resources"]["vmbsystem_exit"] == "PASS" and s2["exit_code"] == 1
    assert "simulated discovery.json write failure" in s2["error"]


class _DiagCamera:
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
        postrun_features: dict[str, object] | None = None,
    ) -> None:
        self.camera_id, self.mode, self.trigger, self.frame_count = camera_id, mode, trigger, frame_count
        self.fail_start, self.fail_metadata, self.fail_requeue, self.fail_exit = (
            fail_start,
            fail_metadata,
            fail_requeue,
            fail_exit,
        )
        self._postrun = postrun_features
        self.entered = self.exited = False
        self.start_calls = self.stop_calls = 0
        self.requeued: list[int] = []
        self.buffer_counts: list[int] = []

    def __enter__(self):
        self.entered = True
        return self

    def __exit__(self, *_a):
        self.exited = True
        if self.fail_exit:
            raise RuntimeError("camera close failed")
        return False

    def get_id(self) -> str:
        return self.camera_id

    def get_model(self) -> str:
        return "Fake Mako"

    def get_feature_by_name(self, name: str) -> FakeFeature:
        if self._postrun is not None:
            if name not in self._postrun:
                raise KeyError(name)
            return FakeFeature(self._postrun[name], bounds=(0.4, 2.4), writable=True)
        return FakeFeature(self.mode if name == "AcquisitionMode" else self.trigger if name == "TriggerMode" else "10")

    def start_streaming(self, *, handler, buffer_count: int) -> None:
        self.start_calls += 1
        self.buffer_counts.append(buffer_count)
        if self.fail_start:
            raise RuntimeError("stream start failed")
        for idx in range(self.frame_count):
            frame = SimpleNamespace(
                index=idx,
                get_status=lambda: "Complete",
                get_width=(
                    (lambda: (_ for _ in ()).throw(RuntimeError("frame metadata unavailable")))
                    if self.fail_metadata
                    else (lambda: 8)
                ),
                get_height=lambda: 8,
                get_pixel_format=lambda: "Mono8",
                get_id=lambda _i=idx: _i,
                get_timestamp=lambda _i=idx: _i * 1000,
                as_numpy_ndarray=lambda: np.arange(64, dtype=np.uint8).reshape(8, 8),
            )
            handler(self, None, frame)

    def stop_streaming(self) -> None:
        self.stop_calls += 1

    def queue_frame(self, frame) -> None:
        self.requeued.append(frame.index)
        if self.fail_requeue:
            raise RuntimeError("frame requeue failed")


class _DiagSystem:
    def __init__(self, cam: _DiagCamera | None) -> None:
        self.camera, self.entered, self.exited, self.requested_ids = cam, False, False, []

    def __enter__(self):
        self.entered = True
        return self

    def __exit__(self, *_a):
        self.exited = True
        return False

    def get_version(self) -> str:
        return "fake-vmbc"

    def get_camera_by_id(self, camera_id: str) -> _DiagCamera:
        self.requested_ids.append(camera_id)
        if self.camera is None:
            raise RuntimeError("approved camera unavailable")
        return self.camera


def _install_diag_sdk(monkeypatch, cam: _DiagCamera | None) -> _DiagSystem:
    system = _DiagSystem(cam)
    sdk = ModuleType("vmbpy")
    sdk.FrameStatus = SimpleNamespace(Complete="Complete")  # type: ignore[attr-defined]
    sdk.VmbSystem = SimpleNamespace(get_instance=lambda: system)  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "vmbpy", sdk)
    monkeypatch.setattr(camera_stream, "version", lambda _n: "fake-vmbpy")
    ticks = count()
    monkeypatch.setattr(
        camera_stream, "time", SimpleNamespace(monotonic=lambda: next(ticks) / 1000, sleep=lambda _s: None)
    )
    return system


def test_vimba_stream_diagnostics_approved_id_nonpassive_failures_deadline_and_postrun(monkeypatch, capsys):
    def _run_stream(role: str, cid: str) -> int:
        return camera_stream.main(["--camera", role, "--camera-id", cid])

    # 1. Approved camera streams cleanly; wrong ID fails with exit 2 before importing vmbpy; SDK mismatch/missing fail cleanly.
    for role, cid, label, wrong in (
        ("top", _SYNTHETIC_TOP_ID, "Top", _SYNTHETIC_SIDE_ID),
        ("side", _SYNTHETIC_SIDE_ID, "Side", _SYNTHETIC_TOP_ID),
    ):
        monkeypatch.setitem(camera_stream.APPROVED_CAMERA_IDS, role, cid)
        cam = _DiagCamera(cid)
        sys_ok = _install_diag_sdk(monkeypatch, cam)
        assert _run_stream(role, cid) == 0 and sys_ok.requested_ids == [cid]
        assert sys_ok.entered and sys_ok.exited and cam.entered and cam.exited
        assert cam.start_calls == 1 and cam.stop_calls == 1
        assert cam.buffer_counts == [camera_stream.FRAME_BUFFER_COUNT]
        assert cam.requeued == list(range(camera_stream.TARGET_COMPLETE_FRAMES))
        assert f"RESULT: PASS — {label} camera streaming path only" in capsys.readouterr().out

        monkeypatch.delitem(sys.modules, "vmbpy", raising=False)
        with pytest.raises(SystemExit) as err:
            _run_stream(role, wrong)
        assert err.value.code == 2 and "vmbpy" not in sys.modules

        bad_cam = _DiagCamera("different-sdk-camera-id")
        sys_mis = _install_diag_sdk(monkeypatch, bad_cam)
        assert _run_stream(role, cid) == 1 and sys_mis.exited and not bad_cam.entered and bad_cam.start_calls == 0
        sys_none = _install_diag_sdk(monkeypatch, None)
        assert _run_stream(role, cid) == 1 and sys_none.requested_ids == [cid] and sys_none.exited

    # 2. Non-passive settings refuse streaming (exit 2); start/callback/requeue/close errors & deadline stop cleanly.
    for mode, trigger in (("SingleFrame", "Off"), ("Continuous", "On")):
        cam = _DiagCamera(_SYNTHETIC_TOP_ID, mode=mode, trigger=trigger)
        sys_np = _install_diag_sdk(monkeypatch, cam)
        assert _run_stream("top", _SYNTHETIC_TOP_ID) == 2 and sys_np.exited and cam.exited and cam.start_calls == 0
        assert "RESULT: NOT RUN" in capsys.readouterr().out

    for failure in ("start", "callback", "requeue", "close"):
        cam = _DiagCamera(
            _SYNTHETIC_TOP_ID,
            fail_start=failure == "start",
            fail_metadata=failure == "callback",
            fail_requeue=failure == "requeue",
            fail_exit=failure == "close",
        )
        sys_f = _install_diag_sdk(monkeypatch, cam)
        assert _run_stream("top", _SYNTHETIC_TOP_ID) == 1 and sys_f.exited and cam.exited and cam.stop_calls == 1
        assert "RESULT: FAIL" in capsys.readouterr().out

    cam_empty = _DiagCamera(_SYNTHETIC_SIDE_ID, frame_count=0)
    sys_dl = _install_diag_sdk(monkeypatch, cam_empty)
    with monkeypatch.context() as mp:
        mp.setattr(camera_stream, "MAX_ACQUISITION_SECONDS", 0.0)
        assert (
            _run_stream("side", _SYNTHETIC_SIDE_ID) == 1
            and cam_empty.stop_calls == 1
            and cam_empty.exited
            and sys_dl.exited
        )

    with monkeypatch.context() as mp:
        mp.delitem(sys.modules, "vmbpy", raising=False)
        mp.setattr(camera_stream, "MAX_ACQUISITION_SECONDS", float("nan"))
        with pytest.raises(ValueError, match="MAX_ACQUISITION_SECONDS"):
            _run_stream("top", _SYNTHETIC_TOP_ID)
        assert "vmbpy" not in sys.modules

    # 3. Consolidated --postrun-check runs read-only with fake SDK and prints MATCH comparison.
    post_cam = _DiagCamera(
        _SYNTHETIC_TOP_ID,
        postrun_features={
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
        },
    )
    post_sys = _install_diag_sdk(monkeypatch, post_cam)
    assert (
        camera_stream.main(["--postrun-check", "--camera-id", f"{_SYNTHETIC_TOP_ID}=Top", "--discovery-wait", "0"]) == 0
    )
    out = capsys.readouterr().out
    assert f"Top ({_SYNTHETIC_TOP_ID})" in out and "comparison=MATCH" in out
    assert post_sys.entered and post_sys.exited and post_cam.entered and post_cam.exited

    # 4. Mutually incompatible flags and duplicate postrun IDs fail with exit 2 before importing vmbpy.
    monkeypatch.delitem(sys.modules, "vmbpy", raising=False)
    for bad_argv in (
        ["--camera", "top", "--postrun-check", "--camera-id", _SYNTHETIC_TOP_ID],
        ["--postrun-check", "--camera-id", f"{_SYNTHETIC_TOP_ID}=Top", f"{_SYNTHETIC_TOP_ID}=Side"],
        ["--camera", "top", "--camera-id", _SYNTHETIC_TOP_ID, _SYNTHETIC_SIDE_ID],
    ):
        with pytest.raises(SystemExit) as err:
            camera_stream.main(bad_argv)
        assert err.value.code == 2 and "vmbpy" not in sys.modules


def test_cli_launchers_and_vmbpy_adapter_import_boundaries_in_single_batched_subprocess() -> None:
    """Single pure subprocess checking unified CLI / camera import & --help guards AND hardware.camera VmbPy boundaries."""
    script = textwrap.dedent(
        """
        import contextlib, importlib, importlib.abc, importlib.util, io, runpy, sys, types
        from pathlib import Path

        # Phase 1: unified CLI & pure camera launchers must not import vmbpy, numpy, or PySide6 on import / --help.
        import tools.__main__ as tools_cli
        import tools.camera.stream
        assert "vmbpy" not in sys.modules and "numpy" not in sys.modules and "PySide6" not in sys.modules

        def run_cli(fn, argv):
            out, err, old = io.StringIO(), io.StringIO(), sys.argv[:]
            sys.argv = argv
            try:
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    try:
                        rc = fn()
                        return rc, out.getvalue(), err.getvalue()
                    except SystemExit as exc:
                        return exc.code, out.getvalue(), err.getvalue()
            finally:
                sys.argv = old

        # Unified python -m tools router --help checks must stay zero-Qt and zero-vmbpy.
        for cli_args, expected_token in (
            (["--help"], "camera"),
            (["ci", "--help"], "partition"),
            (["perf", "--help"], "baseline"),
            (["frozen", "--help"], "inventory"),
            (["camera", "--help"], "stream"),
            (["discover", "--help"], "cameras"),
            (["env", "--help"], "--json"),
            (["edfa", "--help"], "--connect-readonly"),
            (["sync", "--help"], "run_directory"),
            (["matlab", "--help"], "--matlab-root"),
            (["camera", "stream", "--help"], "--postrun-check"),
            (["camera", "capabilities", "--help"], "--camera-id"),
            (["camera", "characterize", "--help"], "--camera-id"),
            (["camera", "lab-validate", "--help"], "--camera"),
            (["frozen", "inventory", "--help"], "--check-budget"),
        ):
            code, out, err = run_cli(lambda a=cli_args: tools_cli.main(a), ["tools", *cli_args])
            assert code == 0 and expected_token in out, (cli_args, code, out, err)
        assert "PySide6" not in sys.modules and "vmbpy" not in sys.modules

        # Missing --camera-id on tools/camera/stream.py fails with exit 2 before importing vmbpy.
        stream_script = str((Path("tools") / "camera" / "stream.py").resolve())
        code, _o, err = run_cli(lambda: runpy.run_path(stream_script, run_name="__main__"), [stream_script])
        assert code == 2 and "--camera-id" in err, (code, err)

        for mod_name, rel_path, flag in (
            ("tools.camera.stream", "tools/camera/stream.py", "--postrun-check"),
            ("tools.camera.capabilities", "tools/camera/capabilities.py", "--camera-id"),
            ("tools.camera.characterize", "tools/camera/characterize.py", "--camera-id"),
            ("tools.camera.lab_validate", "tools/camera/lab_validate.py", "--camera"),
        ):
            sp = str(Path(rel_path).resolve())
            for mode_fn, arg0 in (
                (lambda p=sp: runpy.run_path(p, run_name="__main__"), sp),
                (lambda m=mod_name: runpy.run_module(m, run_name="__main__"), mod_name),
            ):
                code, out, _e = run_cli(mode_fn, [arg0, "--help"])
                assert code == 0 and flag in out, (mod_name, code, out)
        assert "PySide6" not in sys.modules and "vmbpy" not in sys.modules

        # Phase 2: hardware.camera VmbPy adapter import boundaries (present / VmbSystemError / ImportError / unexpected).
        base_meta = list(sys.meta_path)

        def reset():
            sys.meta_path[:] = base_meta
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


def test_tools_cli_dispatch_inspects_signature_and_never_swallows_internal_type_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import tools.__main__ as tools_cli

    orig_argv = sys.argv[:]
    argv_calls: list[list[str] | None] = []
    failing_mod = ModuleType("synthetic_tools_failing_target")

    def failing_main(argv: list[str] | None = None) -> int:
        argv_calls.append(argv)
        raise TypeError("internal tool TypeError")

    monkeypatch.setattr(failing_mod, "main", failing_main, raising=False)
    monkeypatch.setitem(sys.modules, "synthetic_tools_failing_target", failing_mod)
    monkeypatch.setitem(
        tools_cli.LEAF_TARGETS,
        "synthetic-fail",
        tools_cli.CommandTarget("synthetic_tools_failing_target", "Synthetic failing target"),
    )

    with pytest.raises(TypeError, match="internal tool TypeError"):
        tools_cli.main(["synthetic-fail", "--flag", "value"])
    assert argv_calls == [["--flag", "value"]]
    assert sys.argv == orig_argv

    zero_arg_seen: list[list[str]] = []
    zero_arg_mod = ModuleType("synthetic_tools_zero_arg_target")

    def zero_arg_main() -> int:
        zero_arg_seen.append(sys.argv[:])
        return 7

    monkeypatch.setattr(zero_arg_mod, "main", zero_arg_main, raising=False)
    monkeypatch.setitem(sys.modules, "synthetic_tools_zero_arg_target", zero_arg_mod)
    monkeypatch.setitem(
        tools_cli.LEAF_TARGETS,
        "synthetic-zero",
        tools_cli.CommandTarget("synthetic_tools_zero_arg_target", "Synthetic zero-arg target"),
    )

    assert tools_cli.main(["synthetic-zero", "--dry-run"]) == 7
    assert zero_arg_seen == [["python -m tools synthetic-zero", "--dry-run"]]
    assert sys.argv == orig_argv
