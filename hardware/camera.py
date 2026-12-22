"""Qt camera base class and VmbPy physical camera lifecycle/streaming shell (L2B QtCore, zero cv2)."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from typing import Any, override

import numpy as np
from PySide6.QtCore import QObject, Signal

from hardware import camera_controls, camera_discovery, camera_frame_utils
from hardware.camera_capabilities import ROI, FeatureCapability
from hardware.camera_controls import CameraControlCache, FeatureRange, ViewModeSnapshot
from hardware.camera_discovery import CameraDiscoveryCancelled, wait_for_camera_by_id
from hardware.camera_frame_utils import CameraSettingAttr, CameraSettings, FrameRateMonitor, is_finite_number

try:
    from vmbpy import FrameStatus, VmbCameraError, VmbSystem, VmbSystemError  # pyright: ignore[reportMissingImports]

    VIMBA_AVAILABLE, VIMBA_IMPORT_ERROR = True, None
except Exception as exc:
    if not isinstance(exc, ImportError) and not (
        type(exc).__module__ == "vmbpy.error" and type(exc).__name__ == "VmbSystemError"
    ):
        raise
    FrameStatus: Any = object
    VmbSystem: Any = None
    VIMBA_AVAILABLE, VIMBA_IMPORT_ERROR = False, exc

    class VmbCameraError(Exception):
        """Fallback exception when optional VmbPy is absent."""

    class VmbSystemError(Exception):
        """Fallback exception when optional VmbPy is absent."""


logger = logging.getLogger("LabApp.camera")
_ORIGINAL_SLEEP = time.sleep
CameraNotFoundError = camera_discovery.CameraNotFoundError
type CameraInfoDict = dict[str, Any]


class BaseQtCamera(QObject):
    """Shared Qt camera lifecycle base class with ``threading.Lock`` and discovery cancellation."""

    _RECOVERY_DELAY_SECONDS: float = 0.5
    new_frame = Signal(np.ndarray)
    fps_updated = Signal(float)
    connected = Signal()
    disconnected = Signal()
    error = Signal(str)
    flip_handled_by_viewport: bool = True

    def __init__(
        self,
        identifier: str,
        camera_name: str | None = None,
        flip_horizontal: bool = False,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        if not identifier:
            raise ValueError("Camera identifier cannot be empty.")
        self.identifier = identifier
        self.camera_name = camera_name or identifier
        self.flip_horizontal = bool(flip_horizontal)
        self._pixel_format = ""
        self.is_mono: bool | None = None
        self.is_streaming = self._is_closing = self._stream_accepting_frames = False
        self._device_lock, self._stream_transition_lock = threading.Lock(), threading.Lock()
        self._frame_callback_condition = threading.Condition()
        self._discovery_cancel_event = threading.Event()
        self.frame_monitor = FrameRateMonitor()
        self.setObjectName(f"{type(self).__name__}_{self.identifier}")

    @property
    def pixel_format(self) -> str:
        return self._pixel_format

    @property
    def is_simulated(self) -> bool:
        return False

    def open(self) -> bool:
        raise NotImplementedError

    def close(self) -> None:
        raise NotImplementedError

    def cancel_discovery(self) -> None:
        self._discovery_cancel_event.set()

    def clear_discovery_cancel(self) -> None:
        self._discovery_cancel_event.clear()

    def set_discovery_cancel_event(self, event: threading.Event) -> None:
        self._discovery_cancel_event = event

    def recover_once(self) -> bool:
        logger.warning("Executing recovery attempt for %s...", self.camera_name)
        if self._discovery_cancel_event.is_set():
            return False
        self.close()
        delay_cancelled = self._discovery_cancel_event.is_set() or camera_discovery.wait_for_recovery_delay(
            self._discovery_cancel_event, self._RECOVERY_DELAY_SECONDS, time.sleep, _ORIGINAL_SLEEP
        )
        return False if delay_cancelled else self.open()


class VimbaCam(BaseQtCamera):
    """Manages a Vimba-compatible physical camera with lock-ordered streaming and zero cv2."""

    _DEFAULT_STREAM_BUFFER_COUNT = 5
    exposure_us: CameraSettingAttr[float] = CameraSettingAttr("exposure_us")
    gamma: CameraSettingAttr[float] = CameraSettingAttr("gamma")
    gain_db: CameraSettingAttr[float] = CameraSettingAttr("gain_db")
    is_auto_exposure_on: CameraSettingAttr[bool] = CameraSettingAttr("is_auto_exposure_on")
    is_auto_gain_on: CameraSettingAttr[bool] = CameraSettingAttr("is_auto_gain_on")

    def __init__(
        self,
        identifier: str,
        camera_name: str | None = None,
        flip_horizontal: bool = False,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(identifier, camera_name, flip_horizontal, parent)
        self.device: Any = None
        self._active_frame_callbacks = 0
        self._cc = CameraControlCache()
        self.settings: CameraSettings = self._cc.settings

    @property
    @override
    def pixel_format(self) -> str:
        return self._pixel_format or camera_frame_utils.format_pixel_format_name(self.settings.pixel_format)

    def invalidate_capability_caches(self, *, roi_only: bool = False) -> None:
        self._cc.invalidate(roi_only=roi_only)

    _invalidate_capability_caches = invalidate_capability_caches

    def _clear_device_state_locked(self) -> None:
        self.device, self.is_streaming, self.is_mono = None, False, None
        self._pixel_format, self.settings.pixel_format = "", None
        self._cc.invalidate()

    @staticmethod
    def list_cameras(
        *,
        on_update: Callable[[list[CameraInfoDict]], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> list[CameraInfoDict]:
        if not VIMBA_AVAILABLE or VmbSystem is None:
            return []
        return camera_discovery.list_vimba_cameras(VmbSystem, on_update=on_update, cancel_event=cancel_event)

    def _accepting_frames_locked(self) -> bool:
        with self._frame_callback_condition:
            return not self._is_closing and self._stream_accepting_frames

    def _requeue_frame(self, cam: Any, frame: Any) -> None:
        try:
            if self._accepting_frames_locked() and self.device is not None:
                cam.queue_frame(frame)
        except VmbCameraError as exc:
            if self._accepting_frames_locked():
                logger.error("Handler %s: CRITICAL - Failed to queue frame back: %s", self.camera_name, exc)
                self.error.emit(f"CRITICAL Frame queueing error: {exc}")

    def _frame_handler(self, cam: Any, _stream: Any, frame: Any) -> None:
        with self._frame_callback_condition:
            if self._is_closing or not self._stream_accepting_frames:
                return
            self._active_frame_callbacks += 1
        try:
            if frame.get_status() == FrameStatus.Complete:
                detached = camera_frame_utils.extract_detached_frame(frame.as_numpy_ndarray())
                if detached is None:
                    logger.warning("Handler %s: Frame from as_numpy_ndarray() is None or empty.", self.camera_name)
                else:
                    self.new_frame.emit(detached)
                    if (fps := self.frame_monitor.update()) is not None:
                        self.fps_updated.emit(fps)
        except Exception:
            logger.exception("Handler %s: Unhandled error in frame processing", self.camera_name)
        finally:
            try:
                self._requeue_frame(cam, frame)
            finally:
                with self._frame_callback_condition:
                    self._active_frame_callbacks -= 1
                    if self._active_frame_callbacks == 0:
                        self._frame_callback_condition.notify_all()

    def _is_closing_locked(self) -> bool:
        with self._frame_callback_condition:
            return self._is_closing

    def _drain_callbacks(self, *, stop_accepting: bool = False) -> bool:
        with self._frame_callback_condition:
            if stop_accepting:
                self._stream_accepting_frames = False
            self._frame_callback_condition.wait_for(lambda: self._active_frame_callbacks == 0)
            return self._is_closing

    def _stop_streaming_locked_transition(self, device: Any, was_streaming: bool) -> None:
        with self._frame_callback_condition:
            self._stream_accepting_frames = False
        try:
            device.stop_streaming()
        except BaseException:
            with self._device_lock, self._frame_callback_condition:
                self.is_streaming = was_streaming
                if not self._is_closing:
                    self._stream_accepting_frames = True
            raise
        self._drain_callbacks()

    def _start_streaming_locked_transition(self, device: Any) -> bool:
        with self._device_lock, self._frame_callback_condition:
            if self.device is not device or self._is_closing:
                return False
        if self._drain_callbacks(stop_accepting=True):
            return False
        self.frame_monitor.reset()
        with self._frame_callback_condition:
            if self._is_closing:
                return False
            self._stream_accepting_frames = True
        try:
            device.start_streaming(self._frame_handler, buffer_count=self._DEFAULT_STREAM_BUFFER_COUNT)
        except BaseException:
            self._drain_callbacks(stop_accepting=True)
            with self._device_lock:
                self.is_streaming = False
            raise
        with self._device_lock, self._frame_callback_condition:
            aborted = self._is_closing or self.device is not device
            if aborted:
                self._stream_accepting_frames = False
            self.is_streaming = not aborted
            if not aborted:
                return True
        try:
            camera_discovery.stop_camera_stream_safely(device, self.camera_name, context_label="stopping during unwind")
        finally:
            self._drain_callbacks()
        return False

    @override
    def open(self) -> bool:
        if not VIMBA_AVAILABLE or VmbSystem is None:
            logger.error(camera_discovery.VIMBA_UNAVAILABLE_MESSAGE)
            self.error.emit(camera_discovery.VIMBA_UNAVAILABLE_MESSAGE)
            return False
        with self._stream_transition_lock, self._device_lock, self._frame_callback_condition:
            if self.device is not None:
                return True
            self._is_closing = self._stream_accepting_frames = False
        try:
            if not self._open_device_internal():
                return False
            with self._stream_transition_lock:
                with self._device_lock:
                    device = self.device
                if device is None or not self._start_streaming_locked_transition(device):
                    return False
            if self._is_closing_locked():
                return False
            self.connected.emit()
            return True
        except Exception as exc:
            log_msg, ui_msg, with_tb = camera_discovery.format_camera_open_error(self.identifier, exc, VmbCameraError)
            logger.error(log_msg, exc_info=with_tb)
            self.error.emit(ui_msg)
            self.close()
            return False

    def _close_locked(self, exited: list[bool]) -> None:
        with self._frame_callback_condition:
            self._is_closing, self._stream_accepting_frames = True, False
        with self._device_lock:
            device, was_streaming, self.is_streaming = self.device, self.is_streaming, False
        if device and was_streaming:
            camera_discovery.stop_camera_stream_safely(device, self.camera_name, catch_types=(VmbCameraError,))
        self._drain_callbacks()
        with self._device_lock:
            device = self.device
            self._clear_device_state_locked()
        if device:
            exited[0] = True
            camera_discovery.exit_camera_device_safely(device, self.camera_name)

    @override
    def close(self) -> None:
        with self._frame_callback_condition:
            first = not self._is_closing
            self._is_closing, self._stream_accepting_frames = True, False
        msg = ("Initiating" if first else "Waiting for in-progress") + " close sequence for camera: %s"
        (logger.info if first else logger.debug)(msg, self.camera_name)
        exited = [False]
        try:
            with self._stream_transition_lock:
                self._close_locked(exited)
        finally:
            if exited[0]:
                self.disconnected.emit()

    def _release_failed_open_device(self, entered_camera: Any, *, published_device: bool) -> None:
        with self._stream_transition_lock:
            device_to_exit = None
            with self._device_lock:
                if not published_device or self.device is entered_camera:
                    device_to_exit = entered_camera
                    self._clear_device_state_locked()
            if device_to_exit is not None:
                camera_discovery.exit_camera_device_safely(device_to_exit, self.camera_name)

    def _open_device_internal(self) -> bool:
        entered_camera, published_device = None, False
        try:
            if VmbSystem is None:
                raise VmbCameraError("Vimba system is unavailable.")
            timeout = camera_discovery.DISCOVERY_TIMEOUT_SECONDS
            cam_opened = wait_for_camera_by_id(
                VmbSystem.get_instance(),
                self.identifier,
                cancel_event=self._discovery_cancel_event,
                on_wait=lambda: logger.info(
                    "Waiting up to %.1fs for camera %s to become discoverable.", timeout, self.identifier
                ),
            )
            cam_opened.__enter__()
            entered_camera = cam_opened
            with self._device_lock:
                if not self._is_closing_locked() and self.device is None:
                    self.device, published_device = cam_opened, True
                    self._cc.invalidate()
            if not published_device:
                camera_discovery.exit_camera_device_safely(cam_opened, self.camera_name)
                return False
            self._configure_camera()
            self._update_settings_cache()
            return True
        except CameraDiscoveryCancelled:
            with self._device_lock:
                self._clear_device_state_locked()
            return False
        except VmbCameraError as exc:
            msg = f"Failed to open camera {self.camera_name}: {exc}"
            logger.error(msg)
            self._release_failed_open_device(entered_camera, published_device=published_device)
            self.error.emit(msg)
            return False

    def _with_open_device(self, fn: Callable[[Any], Any]) -> None:
        if self.device:
            with self._device_lock:
                if self.device:
                    fn(self.device)

    def _configure_camera(self) -> None:
        self._with_open_device(lambda d: (camera_controls.configure_device_defaults(d), self._set_pixel_format()))

    def _set_pixel_format(self) -> None:
        if not self.device:
            raise VmbCameraError("Cannot set pixel format: device not open.")
        try:
            preferred, canonical, is_mono = camera_frame_utils.select_preferred_pixel_format(
                self.device.get_pixel_formats()
            )
        except ValueError as exc:
            raise VmbCameraError(str(exc)) from exc
        self.device.set_pixel_format(preferred)
        self.settings.pixel_format, self._pixel_format, self.is_mono = preferred, canonical, is_mono

    def refresh_settings_cache(self) -> None:
        self._with_open_device(self._cc.refresh_initial)

    _update_settings_cache = refresh_settings_cache

    def _q(self, func: Callable[[Any], Any], default: Any, label: str, *, debug: bool = False) -> Any:
        if not self.device:
            return default
        try:
            with self._device_lock:
                return func(self.device) if self.device is not None else default
        except Exception as exc:  # noqa: BLE001
            (logger.debug if debug else logger.warning)("Could not query %s: %s", label, exc)
            return default

    def get_feature_range(self, feature_name: str) -> FeatureRange:
        return self._q(lambda d: self._cc.feature_range(d, feature_name), None, feature_name)

    def get_feature_capability(self, feature_name: str) -> FeatureCapability | None:
        return self._q(lambda d: self._cc.feature_capability(d, feature_name), None, feature_name, debug=True)

    def is_feature_writable(self, feature_name: str) -> bool:
        return self._q(lambda d: self._cc.feature_writable(d, feature_name), False, feature_name, debug=True)

    def get_control_metadata(self, *, refresh: bool = False) -> dict[str, Any] | None:
        return self._q(lambda d: self._cc.get_control_metadata(d, refresh=refresh), None, "control metadata")

    def get_view_mode_geometry(self, *, refresh: bool = False) -> dict[str, dict[str, Any]] | None:
        return self._q(lambda d: self._cc.get_view_mode_geometry(d, refresh=refresh), None, "view-mode geometry")

    def get_cached_roi(self) -> ROI | None:
        return self._q(lambda d: self._cc.get_roi(d, use_cache=True), None, "camera ROI")

    def get_capabilities(self, *, refresh: bool = False) -> dict[str, Any] | None:
        return self._q(lambda d: self._cc.get_capabilities(d, refresh=refresh), None, "capabilities")

    def get_roi(self) -> ROI | None:
        return self._q(lambda d: self._cc.get_roi(d, use_cache=False), None, "camera ROI")

    def get_frame_rate_capability(self) -> dict[str, Any] | None:
        return self._q(camera_controls.read_frame_rate_capability, None, "frame-rate capability")

    def get_exposure(self) -> float:
        return self._q(self._cc.read_exposure, self.settings.exposure_us, "exposure")

    def get_gain(self) -> float:
        return self._q(self._cc.read_gain, self.settings.gain_db, "gain")

    def get_gamma(self) -> float:
        return self._q(self._cc.read_gamma, self.settings.gamma, "Gamma")

    def _stop_for_view_op_locked(self, *, capture_baseline: bool) -> tuple[Any, bool, ViewModeSnapshot | None]:
        with self._device_lock:
            if self._is_closing_locked() or not self.device or (capture_baseline and not self.is_streaming):
                if capture_baseline:
                    raise RuntimeError("View mode changes require an open, streaming physical camera")
                return None, False, None
            device, was_streaming = self.device, self.is_streaming
            baseline = camera_controls.capture_view_mode_baseline(device) if capture_baseline else None
            self.is_streaming = False
        if was_streaming:
            self._stop_streaming_locked_transition(device, was_streaming)
        return device, was_streaming, baseline

    def _rollback_view_mode_locked(
        self, device: Any, was_streaming: bool, baseline: ViewModeSnapshot
    ) -> tuple[bool, list[str]]:
        errors: list[str] = []
        try:
            with self._device_lock:
                if self._is_closing_locked():
                    return False, errors
                if self.device is not device:
                    raise RuntimeError("camera is no longer open")
                camera_controls.rollback_view_mode_stopped(device, baseline, cache=self._cc)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"rollback: {exc}")
        if not was_streaming or self._is_closing_locked():
            return False, errors
        try:
            return self._start_streaming_locked_transition(device), errors
        except Exception as exc:  # noqa: BLE001
            errors.append(f"restart: {exc}")
            return False, errors

    def apply_view_mode(self, width: int, height: int, maximize_rate: bool = True) -> dict[str, Any]:
        result: dict[str, Any] | None = None
        emit_zero_fps, failure = False, None
        with self._stream_transition_lock:
            device, was_streaming, baseline = self._stop_for_view_op_locked(capture_baseline=True)
            assert baseline is not None
            try:
                with self._device_lock:
                    if self._is_closing_locked() or self.device is not device:
                        raise RuntimeError("Camera closed during view mode change")
                    result = camera_controls.apply_centered_view_mode_stopped(
                        device, baseline, width, height, maximize_rate=maximize_rate, cache=self._cc
                    )
                if not self._start_streaming_locked_transition(device):
                    raise RuntimeError("Camera closed during view mode change")
                emit_zero_fps = True
            except Exception as original:  # noqa: BLE001
                emit_zero_fps, rollback_errors = self._rollback_view_mode_locked(device, was_streaming, baseline)
                failure = (original, rollback_errors)
        if emit_zero_fps:
            self.fps_updated.emit(0.0)
        if failure is not None:
            orig, errs = failure
            raise RuntimeError(f"View mode change failed: {orig}" + ("; " + "; ".join(errs) if errs else "")) from orig
        assert result is not None
        return result

    def restore_view_mode_baseline(self, baseline: dict[str, Any], *, restart_streaming: bool = False) -> None:
        with self._stream_transition_lock:
            device, was_streaming, _ = self._stop_for_view_op_locked(capture_baseline=False)
            if device is None:
                return
            restarted = False
            try:
                with self._device_lock:
                    if not self._is_closing_locked() and self.device is device:
                        camera_controls.restore_view_mode_baseline_stopped(device, baseline, cache=self._cc)
            finally:
                if restart_streaming and was_streaming:
                    restarted = self._start_streaming_locked_transition(device)
                if not restarted:
                    self._drain_callbacks()
                    self.frame_monitor.reset()

    def _set_feature(self, func: Callable[[Any], Any], label: str, *, stopped: bool = False) -> bool:
        if not self.device:
            return False
        try:
            with self._device_lock:
                if not self.device or (stopped and self.is_streaming):
                    return False
                func(self.device)
                return True
        except Exception as exc:
            expected = isinstance(exc, (VmbCameraError, ValueError))
            err_kind = "Error" if expected else "Unexpected error"
            msg = f"ROI error: {exc}" if label == "ROI" else f"{err_kind} setting {label}: {exc}"
            logger.error(msg, exc_info=not expected)
            self.error.emit(msg)
            return False

    def _set_num(self, val: float, func: Callable[[Any, float], Any], label: str, *, stopped: bool = False) -> bool:
        return is_finite_number(val) and self._set_feature(lambda d: func(d, float(val)), label, stopped=stopped)

    def set_roi(self, roi: ROI) -> bool:
        return self._set_feature(lambda d: self._cc.apply_roi(d, roi), "ROI", stopped=True)

    def set_frame_rate(self, value_fps: float) -> bool:
        return self._set_num(value_fps, self._cc.write_frame_rate, "AcquisitionFrameRate", stopped=True)

    def set_exposure(self, value_us: float) -> bool:
        return self._set_num(value_us, self._cc.write_exposure, "Exposure")

    def set_gain(self, value_db: float) -> bool:
        return self._set_num(value_db, self._cc.write_gain, "Gain")

    def set_gamma(self, value: float) -> bool:
        return self._set_num(value, self._cc.write_gamma, "Gamma")

    def set_auto_exposure_once(self) -> bool:
        return self._set_feature(self._cc.trigger_auto_exposure, "ExposureAuto Once")

    def set_auto_gain_once(self) -> bool:
        return self._set_feature(self._cc.trigger_auto_gain, "GainAuto Once")
