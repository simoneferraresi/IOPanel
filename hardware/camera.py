from __future__ import annotations

import logging
import math
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import numpy as np
from PySide6.QtCore import QMutex, QMutexLocker, QObject, Signal

from hardware.camera_capabilities import (
    FEATURE_ALIASES,
    ROI,
    _safe_call,
    apply_roi,
    centered_offset,
    find_feature,
    inspect_camera,
    inspect_feature,
    inspect_view_mode_geometry,
    read_roi,
    report_value,
    resolve_feature_aliases,
)
from hardware.camera_discovery import (
    DISCOVERY_TIMEOUT_SECONDS,
    CameraDiscoveryCancelled,
    CameraNotFoundError,
    poll_camera_list,
    wait_for_camera_by_id,
)

try:
    from vmbpy import (  # pyright: ignore[reportMissingImports]  # Optional lab dependency.
        COLOR_PIXEL_FORMATS,
        MONO_PIXEL_FORMATS,
        OPENCV_PIXEL_FORMATS,
        Camera,
        Frame,
        FrameStatus,
        PixelFormat,
        Stream,
        VmbCameraError,
        VmbSystem,
        VmbSystemError,
        intersect_pixel_formats,
    )

    VIMBA_AVAILABLE = True
    VIMBA_IMPORT_ERROR: Exception | None = None
except Exception as exc:
    # VmbPy can fail during import when its VmbC runtime is missing/incompatible.
    # Treat only the optional dependency errors as unavailable; surface other bugs.
    error_type = type(exc)
    is_vmbpy_system_error = error_type.__module__ == "vmbpy.error" and error_type.__name__ == "VmbSystemError"
    if not isinstance(exc, ImportError) and not is_vmbpy_system_error:
        raise

    COLOR_PIXEL_FORMATS = MONO_PIXEL_FORMATS = OPENCV_PIXEL_FORMATS = ()
    Camera: Any = object
    Frame: Any = object
    FrameStatus: Any = object
    PixelFormat: Any = object
    Stream: Any = object
    VmbSystem: Any = None
    intersect_pixel_formats: Any = None
    VIMBA_AVAILABLE = False
    VIMBA_IMPORT_ERROR: Exception | None = exc

    class VmbCameraError(Exception):
        """Fallback exception name used when the optional Vimba binding is absent."""

    class VmbSystemError(Exception):
        """Fallback exception name used when the optional Vimba binding is absent."""


logger = logging.getLogger("LabApp.camera")

_CV2_MODULE: Any = None
_ORIGINAL_SLEEP = time.sleep


def _get_cv2() -> Any:
    """Lazily import and cache OpenCV once to avoid per-frame import overhead."""
    global _CV2_MODULE
    if _CV2_MODULE is None:
        import cv2

        _CV2_MODULE = cv2
    return _CV2_MODULE


def _is_finite_number(value: Any) -> bool:
    if isinstance(value, bool):
        return False
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError):
        return False


def _lower_rate_before_roi_change(device: Any, target_rate: float) -> None:
    """Lower frame rate before ROI expansion/restoration when current rate exceeds target."""
    if not _is_finite_number(target_rate):
        return
    current = inspect_feature(device, FEATURE_ALIASES["frame_rate"])
    if not current.available or not current.writable:
        return
    safe_rate = float(target_rate)
    if current.minimum is not None:
        safe_rate = max(float(current.minimum), safe_rate)
    if current.maximum is not None:
        safe_rate = min(float(current.maximum), safe_rate)
    if current.increment and current.minimum is not None:
        safe_rate = float(current.minimum) + float(
            np.floor((safe_rate - float(current.minimum)) / float(current.increment) + 1e-9)
        ) * float(current.increment)
    if current.value is None or float(current.value) > safe_rate:
        _, rate_feature = find_feature(device, FEATURE_ALIASES["frame_rate"])
        if rate_feature is not None:
            rate_feature.set(safe_rate)


def _format_name(fmt: Any) -> str:
    return str(getattr(fmt, "name", fmt)).lower()


def _write_view_mode_rate(device: Any, value: float) -> float:
    cap = inspect_feature(device, FEATURE_ALIASES["frame_rate"])
    if not cap.available or not cap.writable or cap.minimum is None or cap.maximum is None:
        raise RuntimeError("Acquisition frame-rate feature is unavailable or read-only")
    value = min(float(cap.maximum), max(float(cap.minimum), value))
    if cap.increment:
        value = float(cap.minimum) + float(
            np.floor((value - float(cap.minimum)) / float(cap.increment) + 1e-9)
        ) * float(cap.increment)
    _, feature = find_feature(device, FEATURE_ALIASES["frame_rate"])
    if feature is None:
        raise RuntimeError("Acquisition frame-rate feature disappeared")
    feature.set(value)
    actual = float(feature.get())
    if not np.isclose(actual, value, rtol=1e-5, atol=1e-5):
        raise RuntimeError(f"Frame-rate readback {actual:g} does not match requested {value:g}")
    return actual


def _set_view_mode_rate_enable(device: Any, enabled: bool) -> None:
    if not isinstance(enabled, bool):
        raise TypeError(f"Frame-rate enable value must be bool, got {enabled!r}")
    cap = inspect_feature(device, FEATURE_ALIASES["frame_rate_enable"])
    if not cap.available or not cap.readable or _frame_rate_enable_is_enabled(cap.value) is enabled:
        return
    _, feature = find_feature(device, FEATURE_ALIASES["frame_rate_enable"])
    if feature is None or not cap.writable:
        raise RuntimeError("Frame-rate control is disabled and cannot be enabled")
    values = {str(v).lower(): v for v in cap.values}
    candidate = values.get("on", True) if enabled else values.get("off", False)
    feature.set(candidate)


# --- NEW: Type Alias for Clarity ---
type CameraInfoDict = dict[str, Any]
type FeatureRange = tuple[Any, Any] | None


def _frame_rate_enable_is_enabled(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    normalized = str(value).strip().lower()
    if normalized in {"on", "enabled", "true", "1"}:
        return True
    if normalized in {"off", "disabled", "false", "0"}:
        return False
    return None


@dataclass
class CameraSettings:
    """Holds a cache of the last known camera settings."""

    exposure_us: float = 10000.0
    gamma: float = 1.0
    gain_db: float = 0.0
    pixel_format: Any = None
    is_auto_exposure_on: bool = False
    is_auto_gain_on: bool = False


class FrameRateMonitor:
    """Calculates frames per second over a sliding window."""

    def __init__(self, window_size: int = 30):
        self.timestamps: deque[float] = deque(maxlen=window_size)
        self.fps: float = 0.0
        self.last_fps_update_time: float = 0.0
        self.update_interval: float = 0.5  # Update FPS value every 0.5 seconds

    def update(self) -> float | None:
        """Add a timestamp and return an FPS value only when recalculated."""
        now = time.monotonic()
        self.timestamps.append(now)
        if (now - self.last_fps_update_time >= self.update_interval) and len(self.timestamps) >= 2:
            time_diff = self.timestamps[-1] - self.timestamps[0]
            if time_diff > 1e-9:  # Avoid division by zero
                self.fps = (len(self.timestamps) - 1) / time_diff
            else:
                self.fps = 0.0
            self.last_fps_update_time = now
            return self.fps
        return None

    def get_fps(self) -> float:
        """Returns the last calculated FPS value."""
        return self.fps

    def reset(self) -> None:
        self.timestamps.clear()
        self.fps = 0.0
        self.last_fps_update_time = 0.0


class FrameBuffer:
    """Thread-safe storage for the newest camera frame only."""

    def __init__(self, max_size: int = 1):
        self.buffer: deque[np.ndarray] = deque(maxlen=max_size)
        self.lock = QMutex()

    def add_frame(self, frame: np.ndarray):
        """Adds a new frame to the buffer, evicting the oldest if full."""
        with QMutexLocker(self.lock):
            self.buffer.append(frame)

    def get_latest_frame(self) -> np.ndarray | None:
        """Returns a copy of the most recent frame in the buffer."""
        with QMutexLocker(self.lock):
            if not self.buffer:
                return None
            return self.buffer[-1].copy()

    def clear(self):
        """Empties the buffer."""
        with QMutexLocker(self.lock):
            self.buffer.clear()


class VimbaCam(QObject):
    """
    Manages a Vimba-compatible camera, abstracting Vimba API details.

    This class handles the connection, streaming, and settings for a single camera.
    It operates on its own by registering a callback (`_frame_handler`) with the
    Vimba transport layer, which runs in a separate, high-priority Vimba thread.
    All public methods of this class are designed to be thread-safe and are
    intended to be called from the main Qt GUI thread.

    It emits signals for new frames, FPS updates, connection status, and errors,
    making it suitable for integration into a Qt application.

    Attributes:
        new_frame (Signal): Emits a new frame as a numpy.ndarray.
        fps_updated (Signal): Emits the current calculated FPS as a float.
        connected (Signal): Emitted when the camera successfully starts streaming.
        disconnected (Signal): Emitted when the camera connection is closed.
        error (Signal): Emits an error message string for display in the UI.
    """

    _DEFAULT_STREAM_BUFFER_COUNT = 5
    _RECOVERY_DELAY_SECONDS = 0.5

    new_frame = Signal(np.ndarray)
    fps_updated = Signal(float)
    connected = Signal()
    disconnected = Signal()
    error = Signal(str)  # For simple UI messages, string is acceptable here.
    # Could be upgraded to a structured error if needed.

    def __init__(
        self,
        identifier: str,
        camera_name: str | None = None,
        flip_horizontal: bool = False,
        parent: QObject | None = None,
    ):
        """
        Initializes the VimbaCam instance.

        Args:
            identifier: The unique ID of the camera (e.g., 'DEV_...').
            camera_name: An optional user-friendly name for the camera.
                         If None, the identifier is used.
            flip_horizontal: If True, incoming frames will be flipped horizontally.
            parent: The parent QObject for Qt's memory management.

        Raises:
            ValueError: If the camera identifier is empty.
        """
        super().__init__(parent)
        if not identifier:
            raise ValueError("Camera identifier cannot be empty.")
        self.identifier = identifier
        self.camera_name = camera_name or identifier
        self.flip_horizontal = flip_horizontal

        self.device: Any = None
        self.lock = QMutex()
        self._stream_transition_lock = threading.Lock()
        self._frame_callback_condition = threading.Condition()
        self._active_frame_callbacks = 0
        self._stream_accepting_frames: bool = False
        self.is_mono: bool | None = None
        self.is_streaming: bool = False
        self._is_closing: bool = False
        self._discovery_cancel_event = threading.Event()
        self._cached_capabilities: dict[str, Any] | None = None
        self._cached_capabilities_device: Any = None
        self._cached_view_mode_geometry: dict[str, dict[str, Any]] | None = None
        self._cached_view_mode_geometry_device: Any = None
        self._cached_roi: ROI | None = None
        self._cached_roi_device: Any = None
        self._cached_control_metadata: dict[str, Any] | None = None
        self._cached_control_metadata_device: Any = None

        self.frame_monitor = FrameRateMonitor()
        self.frame_buffer = FrameBuffer(max_size=1)
        self.settings = CameraSettings()
        self.setObjectName(f"VimbaCam_{self.identifier}")
        logger.info(f"VimbaCam instance created for identifier: {self.identifier} (Name: {self.camera_name})")

    def _invalidate_capability_caches(self, *, roi_only: bool = False) -> None:
        self._cached_roi = None
        self._cached_roi_device = None
        self._cached_capabilities = None
        self._cached_capabilities_device = None
        if not roi_only:
            self._cached_view_mode_geometry = None
            self._cached_view_mode_geometry_device = None
            self._cached_control_metadata = None
            self._cached_control_metadata_device = None

    @staticmethod
    def list_cameras(
        *,
        on_update: Callable[[list[CameraInfoDict]], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> list[CameraInfoDict]:
        """
        Discovers all connected Vimba-compatible cameras.

        This static method scans the system using the Vimba API and returns
        a list of dictionaries, each containing essential information about
        a detected camera.

        Returns:
            A list of dictionaries, where each dictionary represents a camera
            and contains keys like 'id', 'serial', 'model', and 'name'.
        """
        if not VIMBA_AVAILABLE or VmbSystem is None:
            logger.warning("Camera discovery is unavailable: the optional Vimba binding is not installed.")
            return []

        cameras_info: list[CameraInfoDict] = []
        logger.info("Listing available Vimba cameras...")
        try:
            with VmbSystem.get_instance() as vmb:

                def describe(cameras: list[Any]) -> list[CameraInfoDict]:
                    result: list[CameraInfoDict] = []
                    for i, cam in enumerate(cameras):
                        info = {"numeric_index": i}
                        try:
                            info["id"] = cam.get_id()
                            info["serial"] = cam.get_serial()
                            info["model"] = cam.get_model()
                            info["name"] = cam.get_name()
                            result.append(info)
                            logger.debug(f"  Found Cam {i}: ID={info['id']}, Serial={info.get('serial')}")
                        except Exception as e:  # noqa: BLE001 - metadata getters are optional.
                            try:
                                cam_id_for_log = cam.get_id()
                            except Exception:  # noqa: BLE001 - retain index if ID lookup also fails.
                                cam_id_for_log = f"at index {i}"
                            logger.warning(f"Could not fully query camera '{cam_id_for_log}': {e}")
                    return result

                def publish(cameras: list[Any]) -> None:
                    nonlocal cameras_info
                    cameras_info = describe(cameras)
                    logger.info("Total cameras currently detected: %d", len(cameras_info))
                    if on_update is not None:
                        on_update(cameras_info)

                if on_update is None:
                    publish(list(vmb.get_all_cameras()))
                else:
                    poll_camera_list(vmb, cancel_event=cancel_event, on_update=publish)

        except VmbSystemError as e:
            logger.error(f"Vimba system error while listing cameras: {e}")
            if on_update is not None:
                raise
        except Exception as e:  # Preserve VmbPy metadata and enumeration fallbacks.
            logger.error(f"An unexpected error occurred while listing cameras: {e}")
            if on_update is not None:
                raise
        return cameras_info

    # --- Vimba Frame Callback Handler ---
    def _frame_handler(self, cam: Any, stream: Any, frame: Any):
        """Callback executed by Vimba for each incoming frame."""
        with self._frame_callback_condition:
            if self._is_closing or not self._stream_accepting_frames:
                return
            self._active_frame_callbacks += 1

        try:
            try:
                if frame.get_status() == FrameStatus.Complete:
                    # Convert frame to OpenCV image
                    current_image = frame.as_opencv_image()
                    if current_image is None or current_image.size == 0:
                        logger.warning(f"Handler {self.camera_name}: Frame from as_opencv_image() is None or empty.")
                        return

                    # Detach from Vimba's reusable frame buffer without double-copying on flip.
                    if self.flip_horizontal:
                        processed_image = _get_cv2().flip(current_image, 1)
                        if np.may_share_memory(processed_image, current_image):
                            processed_image = processed_image.copy()
                    else:
                        processed_image = current_image.copy()

                    # Emit signals for the GUI
                    self.new_frame.emit(processed_image)
                    fps = self.frame_monitor.update()
                    if fps is not None:
                        self.fps_updated.emit(fps)
            except Exception:
                logger.exception(f"Handler {self.camera_name}: Unhandled error in frame processing")
        finally:
            try:
                # CRITICAL: Always re-queue the frame without blocking on slow feature queries.
                try:
                    with self._frame_callback_condition:
                        should_queue = not self._is_closing and self._stream_accepting_frames
                    if should_queue and self.device is not None:
                        cam.queue_frame(frame)
                except VmbCameraError as e:
                    with self._frame_callback_condition:
                        closing = self._is_closing or not self._stream_accepting_frames
                    if not closing:
                        logger.error(f"Handler {self.camera_name}: CRITICAL - Failed to queue frame back: {e}")
                        self.error.emit(f"CRITICAL Frame queueing error: {e}")
            finally:
                with self._frame_callback_condition:
                    self._active_frame_callbacks -= 1
                    if self._active_frame_callbacks == 0:
                        self._frame_callback_condition.notify_all()

    # --- Open/Close and Configuration ---
    def _is_closing_locked(self) -> bool:
        with self._frame_callback_condition:
            return self._is_closing

    def _stop_streaming_locked_transition(self, device: Any, was_streaming: bool) -> None:
        """Stop streaming and drain active callbacks while holding only L1."""
        with self._frame_callback_condition:
            self._stream_accepting_frames = False
        try:
            device.stop_streaming()
        except BaseException:
            with QMutexLocker(self.lock):
                self.is_streaming = was_streaming
            with self._frame_callback_condition:
                if not self._is_closing:
                    self._stream_accepting_frames = True
            raise
        with self._frame_callback_condition:
            self._frame_callback_condition.wait_for(lambda: self._active_frame_callbacks == 0)

    def _start_streaming_locked_transition(self, device: Any) -> bool:
        """Start streaming with strict lock ordering (L1 held only) and pre-start monitor reset."""
        with QMutexLocker(self.lock), self._frame_callback_condition:
            if self.device is not device or self._is_closing:
                return False

        with self._frame_callback_condition:
            self._stream_accepting_frames = False
            self._frame_callback_condition.wait_for(lambda: self._active_frame_callbacks == 0)
            if self._is_closing:
                return False

        self.frame_monitor.reset()
        self.frame_buffer.clear()

        with self._frame_callback_condition:
            if self._is_closing:
                return False
            self._stream_accepting_frames = True

        try:
            device.start_streaming(self._frame_handler, buffer_count=self._DEFAULT_STREAM_BUFFER_COUNT)
        except BaseException:
            with self._frame_callback_condition:
                self._stream_accepting_frames = False
                self._frame_callback_condition.wait_for(lambda: self._active_frame_callbacks == 0)
            with QMutexLocker(self.lock):
                self.is_streaming = False
            raise

        with QMutexLocker(self.lock):
            with self._frame_callback_condition:
                aborted = self._is_closing or self.device is not device
                if aborted:
                    self._stream_accepting_frames = False
            if not aborted:
                self.is_streaming = True
                return True
            self.is_streaming = False

        try:
            device.stop_streaming()
        except Exception as exc:  # noqa: BLE001 - unwind must still drain callbacks before device.__exit__.
            logger.error("Error stopping Vimba streaming during close unwind for %s: %s", self.camera_name, exc)
        finally:
            with self._frame_callback_condition:
                self._frame_callback_condition.wait_for(lambda: self._active_frame_callbacks == 0)
        return False

    def open(self) -> bool:
        """Opens the camera and starts streaming."""
        logger.info(f"Attempting to open camera: {self.camera_name} (ID: {self.identifier})")
        if not VIMBA_AVAILABLE or VmbSystem is None:
            message = "Vimba camera support is unavailable. Use a VmbPy binding compatible with the installed Vimba X/VmbC runtime."
            logger.error(message)
            self.error.emit(message)
            return False

        with self._stream_transition_lock:
            with QMutexLocker(self.lock):
                already_open = self.device is not None
            if already_open:
                logger.warning(f"Camera {self.camera_name} already open.")
                return True
            with self._frame_callback_condition:
                self._is_closing = False
                self._stream_accepting_frames = False

        try:
            if not self._open_device_internal():
                return False

            with self._stream_transition_lock:
                with QMutexLocker(self.lock):
                    device = self.device
                if device is None:
                    return False
                if not self._start_streaming_locked_transition(device):
                    return False

            if self._is_closing_locked():
                return False
            logger.info(f"Camera {self.camera_name} opened and streaming started.")
            self.connected.emit()
            return True
        except CameraNotFoundError as e:
            logger.error("Camera discovery timed out for %s: %s", self.identifier, e)
            self.error.emit(f"Camera discovery timeout: {e}")
            self.close()
            return False
        except VmbCameraError as e:
            logger.error(f"Vimba error during camera open sequence: {e}")
            self.error.emit(f"Open error: {e}")
            self.close()
            return False
        except Exception as e:
            logger.exception("Unexpected error during camera open sequence")
            self.error.emit(f"Unexpected open error: {e}")
            self.close()
            return False

    def _close_locked(self, exited: list[bool]) -> None:
        """Stop streaming, drain callbacks, clear device state, and exit device while holding L1."""
        with self._frame_callback_condition:
            self._is_closing = True
            self._stream_accepting_frames = False

        with QMutexLocker(self.lock):
            device = self.device
            was_streaming = self.is_streaming
            self.is_streaming = False

        if device and was_streaming:
            try:
                device.stop_streaming()
                logger.info(f"Vimba streaming stopped for {self.camera_name}.")
            except VmbCameraError as e:
                logger.error(f"Error stopping Vimba streaming: {e}")

        # stop_streaming prevents new callbacks; wait for callbacks already in
        # flight before closing the device context or its conversion consumer.
        with self._frame_callback_condition:
            self._frame_callback_condition.wait_for(lambda: self._active_frame_callbacks == 0)

        with QMutexLocker(self.lock):
            device = self.device
            self.device = None
            self.is_mono = None
            self._invalidate_capability_caches()

        if device:
            exited[0] = True
            try:
                device.__exit__(None, None, None)
                logger.info(f"Camera device {self.camera_name} closed successfully.")
            except VmbCameraError as e:
                logger.error(f"Vimba error closing device: {e}")

    def close(self):
        """Stops streaming and closes the camera device connection cleanly."""
        with self._frame_callback_condition:
            first_close = not self._is_closing
            self._is_closing = True
            self._stream_accepting_frames = False

        if first_close:
            logger.info(f"Initiating close sequence for camera: {self.camera_name}")
        else:
            logger.debug("Waiting for in-progress close sequence for camera: %s", self.camera_name)

        exited = [False]
        try:
            with self._stream_transition_lock:
                self._close_locked(exited)
        finally:
            self.frame_buffer.clear()
            if exited[0]:
                self.disconnected.emit()
        if first_close:
            logger.info(f"Close sequence finished for camera: {self.camera_name}")

    def recover_once(self) -> bool:
        """Blocking close/reopen primitive for a dedicated recovery worker."""
        logger.warning(f"Executing recovery attempt for {self.camera_name}...")
        if self._discovery_cancel_event.is_set():
            logger.info("Recovery cancelled before close for %s.", self.camera_name)
            return False
        self.close()
        if self._discovery_cancel_event.is_set():
            logger.info("Recovery cancelled before reopen delay for %s.", self.camera_name)
            return False
        if time.sleep is _ORIGINAL_SLEEP:
            if self._discovery_cancel_event.wait(self._RECOVERY_DELAY_SECONDS):
                logger.info("Recovery cancelled during reopen delay for %s.", self.camera_name)
                return False
        else:
            time.sleep(self._RECOVERY_DELAY_SECONDS)
            if self._discovery_cancel_event.is_set():
                logger.info("Recovery cancelled after reopen delay for %s.", self.camera_name)
                return False

        success = self.open()
        if success:
            logger.info(f"Recovery successful for {self.camera_name}.")
        else:
            logger.error(f"Recovery failed for {self.camera_name}.")
        return success

    def set_discovery_cancel_event(self, event: threading.Event) -> None:
        """Allow an owning initialization worker to cancel a pending open."""
        self._discovery_cancel_event = event

    def _release_failed_open_device(self, entered_camera: Any, *, published_device: bool) -> None:
        """Atomically claim and exit a partially opened camera under L1 -> L2 to prevent double __exit__."""
        with self._stream_transition_lock:
            device_to_exit = None
            with QMutexLocker(self.lock):
                owns_device = not published_device or self.device is entered_camera
                if owns_device:
                    device_to_exit = entered_camera
                    self.device = None
                    self.is_streaming = False
                    self.is_mono = None
                    self._invalidate_capability_caches()
            if device_to_exit is None:
                return
            try:
                device_to_exit.__exit__(None, None, None)
            except Exception:
                logger.exception(f"Failed to release partially opened camera {self.camera_name}")

    def _open_device_internal(self) -> bool:
        """Internal: Opens device. Assumes VimbaSystem is ACTIVE."""
        entered_camera = None
        published_device = False
        try:
            if VmbSystem is None:
                raise VmbCameraError("Vimba system is unavailable.")
            vmb = VmbSystem.get_instance()
            cam_opened = wait_for_camera_by_id(
                vmb,
                self.identifier,
                cancel_event=self._discovery_cancel_event,
                on_wait=lambda: logger.info(
                    "Waiting up to %.1fs for camera %s to become discoverable.",
                    DISCOVERY_TIMEOUT_SECONDS,
                    self.identifier,
                ),
            )
            cam_opened.__enter__()
            entered_camera = cam_opened
            with QMutexLocker(self.lock):
                closing = self._is_closing_locked()
                if not closing and self.device is None:
                    self.device = cam_opened
                    published_device = True
                    self._invalidate_capability_caches()
            if not published_device:
                try:
                    cam_opened.__exit__(None, None, None)
                except Exception:
                    logger.exception(f"Failed to release camera {self.camera_name} closed during open")
                return False
            logger.info(f"Successfully opened camera device: {self.camera_name}")
            self._configure_camera()
            self._update_settings_cache()
            return True
        except CameraDiscoveryCancelled:
            logger.info("Discovery wait cancelled for camera %s.", self.identifier)
            with QMutexLocker(self.lock):
                self.device = None
                self.is_streaming = False
                self.is_mono = None
                self._invalidate_capability_caches()
            return False
        except VmbCameraError as e:
            error_msg = f"Failed to open camera {self.camera_name}: {e}"
            logger.error(error_msg)
            self._release_failed_open_device(entered_camera, published_device=published_device)
            self.error.emit(error_msg)
            return False

    def _configure_camera(self):
        """Sets default acquisition and trigger modes, and determines pixel format."""
        if not self.device:
            return
        with QMutexLocker(self.lock):
            if not self.device:
                return

            # Use a helper to safely set features
            def _safe_set(name, value):
                try:
                    feat = self.device.get_feature_by_name(name)
                    if feat.is_writeable():
                        feat.set(value)
                        logger.debug(f"Set {name} to {value}.")
                except Exception as e:  # noqa: BLE001 - SDK-specific feature errors are optional here.
                    logger.warning(f"Could not set feature '{name}': {e}")

            _safe_set("AcquisitionMode", "Continuous")
            _safe_set("TriggerMode", "Off")
            _safe_set("ExposureAuto", "Off")
            _safe_set("GainAuto", "Off")

            try:
                feat = self.device.get_feature_by_name("Gamma")
                if feat.is_writeable():
                    min_g, max_g = feat.get_range()
                    target_gamma = max(min_g, min(max_g, 1.0))
                    feat.set(target_gamma)
            except Exception as exc:  # noqa: BLE001 - Gamma is optional and must not prevent startup.
                logger.info("Gamma feature not available/writable: %s", exc)

            self._set_pixel_format()

    def _set_pixel_format(self):
        """Determines and sets the best OpenCV-compatible pixel format."""
        if not self.device:
            raise VmbCameraError("Cannot set pixel format: device not open.")
        if intersect_pixel_formats is None:
            raise VmbCameraError("Vimba pixel format helpers are unavailable.")

        dev_formats = self.device.get_pixel_formats()
        cv_formats = intersect_pixel_formats(dev_formats, OPENCV_PIXEL_FORMATS)
        if not cv_formats:
            raise VmbCameraError("No OpenCV-compatible pixel formats found on this camera.")

        preferred_format = None
        is_mono = None

        # Prioritize 8-bit mono formats
        mono_cv = intersect_pixel_formats(cv_formats, MONO_PIXEL_FORMATS)
        if mono_cv:
            preferred_format = next((f for f in mono_cv if _format_name(f) == "mono8"), mono_cv[0])
            is_mono = True
        else:
            # Fallback to OpenCV-compatible color formats (VmbPy uses PascalCase Bgr8/Bgra8/Bgr16/Bgra16).
            color_cv = intersect_pixel_formats(cv_formats, COLOR_PIXEL_FORMATS)
            if color_cv:
                preferred_format = next(
                    (f for f in color_cv if _format_name(f) == "bgr8"),
                    next((f for f in color_cv if _format_name(f) == "bgra8"), color_cv[0]),
                )
                is_mono = False

        if preferred_format is None or is_mono is None:
            raise VmbCameraError("Could not find a supported mono or color format.")

        self.device.set_pixel_format(preferred_format)
        self.settings.pixel_format = preferred_format
        self.is_mono = is_mono
        logger.info(
            f"Pixel format set to: {getattr(preferred_format, 'name', preferred_format)}. Is Mono: {self.is_mono}"
        )

    def _inspect_control_metadata_locked(self, device: Any) -> dict[str, Any]:
        """Read exposure, gamma, and gain ranges/writability/unit in minimal SDK calls."""
        exposure_range = None
        _, exp_feat = find_feature(device, FEATURE_ALIASES["exposure"])
        if exp_feat is not None:
            bounds = _safe_call(exp_feat, "get_range")
            if isinstance(bounds, (tuple, list)) and len(bounds) == 2:
                exposure_range = (bounds[0], bounds[1])
            exp_val = _safe_call(exp_feat, "get")
            if _is_finite_number(exp_val):
                self.settings.exposure_us = float(exp_val)

        gamma_range = None
        _, gamma_feat = find_feature(device, ("Gamma",))
        if gamma_feat is not None:
            bounds = _safe_call(gamma_feat, "get_range")
            if isinstance(bounds, (tuple, list)) and len(bounds) == 2:
                gamma_range = (bounds[0], bounds[1])
            gamma_val = _safe_call(gamma_feat, "get")
            if _is_finite_number(gamma_val):
                self.settings.gamma = float(gamma_val)

        gain_range = None
        gain_writable = False
        gain_unit: str | None = None
        gain_name, gain_feat = find_feature(device, FEATURE_ALIASES["gain"])
        if gain_feat is not None:
            gain_writable = bool(_safe_call(gain_feat, "is_writeable", False))
            bounds = _safe_call(gain_feat, "get_range")
            if isinstance(bounds, (tuple, list)) and len(bounds) == 2:
                gain_range = (bounds[0], bounds[1])
            raw_unit = _safe_call(gain_feat, "get_unit")
            if raw_unit is not None:
                gain_unit = str(report_value(raw_unit))
            gain_val = _safe_call(gain_feat, "get")
            if _is_finite_number(gain_val):
                self.settings.gain_db = float(gain_val)

        metadata: dict[str, Any] = {
            "exposure_range": exposure_range,
            "gamma_range": gamma_range,
            "gain_range": gain_range,
            "gain_writable": gain_writable,
            "gain_unit": gain_unit,
            "gain_name": gain_name,
        }
        self._cached_control_metadata = metadata
        self._cached_control_metadata_device = device
        return metadata

    def _update_settings_cache(self):
        """Reads initial values and static capability caches on the opening thread."""
        if not self.device:
            return
        with QMutexLocker(self.lock):
            device = self.device
            if not device:
                return
            self._inspect_control_metadata_locked(device)
            try:
                self.settings.is_auto_exposure_on = device.get_feature_by_name("ExposureAuto").get() != "Off"
                self.settings.is_auto_gain_on = device.get_feature_by_name("GainAuto").get() != "Off"
            except Exception as exc:  # noqa: BLE001 - Auto selectors are optional across devices.
                logger.debug("Could not read auto selector state: %s", exc)
            try:
                self._cached_view_mode_geometry = inspect_view_mode_geometry(device)
                self._cached_view_mode_geometry_device = device
            except Exception as exc:  # noqa: BLE001 - View-mode geometry is optional across devices.
                logger.debug("Could not pre-cache view-mode geometry: %s", exc)
            try:
                self._cached_roi = read_roi(device)
                self._cached_roi_device = device
            except Exception as exc:  # noqa: BLE001 - ROI inspection is optional across devices.
                logger.debug("Could not pre-cache camera ROI: %s", exc)

    # --- Feature Access Methods ---

    def get_latest_frame(self) -> np.ndarray | None:
        return self.frame_buffer.get_latest_frame()

    # Properties for direct, safe access to cached settings
    @property
    def exposure_us(self) -> float:
        return self.settings.exposure_us

    @property
    def gamma(self) -> float:
        return self.settings.gamma

    @property
    def gain_db(self) -> float:
        return self.settings.gain_db

    @property
    def is_auto_exposure_on(self) -> bool:
        return self.settings.is_auto_exposure_on

    @property
    def is_auto_gain_on(self) -> bool:
        return self.settings.is_auto_gain_on

    def get_feature_range(self, feature_name: str) -> FeatureRange:
        """
        Gets the (min, max) range of a feature.

        Args:
            feature_name: The name of the feature to query (e.g., "ExposureTimeAbs").

        Returns:
            A tuple of (min_value, max_value) if the feature is readable and
            has a range. Returns None on failure or if the feature doesn't exist.
        """
        if not self.device:
            return None
        try:
            with QMutexLocker(self.lock):
                if not self.device:
                    return None
                aliases = resolve_feature_aliases(feature_name)
                cap = inspect_feature(self.device, aliases)
                if cap.available and cap.readable and cap.minimum is not None and cap.maximum is not None:
                    return cap.minimum, cap.maximum
                return None
        except Exception as e:  # noqa: BLE001 - GenICam features vary by camera/firmware.
            logger.warning(f"Could not get range for '{feature_name}': {e}")
            return None

    def get_feature_capability(self, feature_name: str):
        """Return the refreshed feature descriptor, if a camera is open."""
        if not self.device:
            return None
        try:
            with QMutexLocker(self.lock):
                return inspect_feature(self.device, resolve_feature_aliases(feature_name))
        except Exception as exc:  # noqa: BLE001 - this is an optional capability query.
            logger.debug("Could not inspect feature %s: %s", feature_name, exc)
            return None

    def is_feature_writable(self, feature_name: str) -> bool:
        if not self.device:
            return False
        try:
            with QMutexLocker(self.lock):
                cap = inspect_feature(self.device, resolve_feature_aliases(feature_name))
                return cap.available and cap.writable
        except Exception as exc:  # noqa: BLE001 - capability queries are best-effort.
            logger.debug("Could not inspect writability for %s: %s", feature_name, exc)
            return False

    def get_control_metadata(self, *, refresh: bool = False) -> dict[str, Any] | None:
        """Return cached exposure/gain/gamma ranges, writability, and values."""
        if (
            self.device is None
            or "get_feature_range" in self.__dict__
            or "get_gain" in self.__dict__
            or "is_feature_writable" in self.__dict__
        ):
            return None
        try:
            with QMutexLocker(self.lock):
                device = self.device
                if device is None:
                    return None
                if (
                    not refresh
                    and self._cached_control_metadata is not None
                    and self._cached_control_metadata_device is device
                ):
                    meta = dict(self._cached_control_metadata)
                else:
                    meta = dict(self._inspect_control_metadata_locked(device))
                meta["exposure_us"] = self.settings.exposure_us
                meta["gamma"] = self.settings.gamma
                meta["gain_db"] = self.settings.gain_db
                return meta
        except Exception as exc:  # noqa: BLE001 - control metadata queries are best-effort.
            logger.warning("Could not inspect camera control metadata: %s", exc)
            return None

    def get_view_mode_geometry(self, *, refresh: bool = False) -> dict[str, dict[str, Any]] | None:
        """Return cached static ROI bounds required for view-mode preset matching."""
        if self.device is None or "get_capabilities" in self.__dict__:
            caps = self.get_capabilities()
            return caps.get("features") if isinstance(caps, dict) else None
        try:
            with QMutexLocker(self.lock):
                device = self.device
                if device is None:
                    return None
                if (
                    not refresh
                    and self._cached_view_mode_geometry is not None
                    and self._cached_view_mode_geometry_device is device
                ):
                    return self._cached_view_mode_geometry
                if not refresh and self._cached_capabilities is not None and self._cached_capabilities_device is device:
                    features = self._cached_capabilities.get("features", {})
                    geometry = {
                        key: dict(features.get(key, {})) for key in ("width_max", "height_max", "offset_x", "offset_y")
                    }
                    self._cached_view_mode_geometry = geometry
                    self._cached_view_mode_geometry_device = device
                    return geometry
                geometry = inspect_view_mode_geometry(device)
                self._cached_view_mode_geometry = geometry
                self._cached_view_mode_geometry_device = device
                return geometry
        except Exception as exc:  # noqa: BLE001 - diagnostics must not break streaming.
            logger.warning("Could not inspect camera view-mode geometry: %s", exc)
            return None

    def get_cached_roi(self) -> ROI | None:
        """Return the cached ROI when available without re-querying hardware."""
        if self.device is None or "get_roi" in self.__dict__:
            return self.get_roi()
        try:
            with QMutexLocker(self.lock):
                device = self.device
                if device is None:
                    return None
                if self._cached_roi is not None and self._cached_roi_device is device:
                    return self._cached_roi
                roi = read_roi(device)
                self._cached_roi = roi
                self._cached_roi_device = device
                return roi
        except Exception as exc:  # noqa: BLE001
            logger.warning("Could not read camera ROI: %s", exc)
            return None

    def _get_feature_value(self, feature_name: str, cache_attr: str, default: Any) -> Any:
        """Generic private helper to get a feature's value and update the cache."""
        if not self.device:
            return getattr(self.settings, cache_attr, default)
        try:
            with QMutexLocker(self.lock):
                if not self.device:
                    return getattr(self.settings, cache_attr, default)
                val = self.device.get_feature_by_name(feature_name).get()
                setattr(self.settings, cache_attr, val)
                return val
        except Exception as e:  # noqa: BLE001 - GenICam missing/unreadable errors are SDK-specific.
            logger.warning(f"Error getting feature '{feature_name}': {e}")
            return getattr(self.settings, cache_attr, default)

    def get_exposure(self) -> float:
        return self._get_feature_alias_value(FEATURE_ALIASES["exposure"], "exposure_us", 10000.0)

    def get_gain(self) -> float:
        return self._get_feature_alias_value(FEATURE_ALIASES["gain"], "gain_db", 0.0)

    def _get_feature_alias_value(self, aliases: tuple[str, ...], cache_attr: str, default: Any) -> Any:
        if not self.device:
            return getattr(self.settings, cache_attr, default)
        try:
            with QMutexLocker(self.lock):
                if not self.device:
                    return getattr(self.settings, cache_attr, default)
                cap = inspect_feature(self.device, aliases)
                if cap.readable:
                    setattr(self.settings, cache_attr, cap.value)
                    return cap.value
        except Exception as exc:  # noqa: BLE001 - optional feature failures are non-fatal.
            logger.warning("Could not read camera feature %s: %s", aliases[0], exc)
        return getattr(self.settings, cache_attr, default)

    def get_capabilities(self, *, refresh: bool = False) -> dict[str, Any] | None:
        """Return a best-effort capability report for an open camera (cached per device)."""
        if not self.device:
            return None
        try:
            with QMutexLocker(self.lock):
                device = self.device
                if not device:
                    return None
                if not refresh and self._cached_capabilities is not None and self._cached_capabilities_device is device:
                    return self._cached_capabilities
                report = inspect_camera(device)
                self._cached_capabilities = report
                self._cached_capabilities_device = device
                features = report.get("features", {})
                if isinstance(features, dict):
                    self._cached_view_mode_geometry = {
                        key: dict(features.get(key, {})) for key in ("width_max", "height_max", "offset_x", "offset_y")
                    }
                    self._cached_view_mode_geometry_device = device
                return report
        except Exception as exc:  # noqa: BLE001 - diagnostics must not break streaming.
            logger.warning("Could not inspect camera capabilities: %s", exc)
            return None

    def get_roi(self):
        if not self.device:
            return None
        try:
            with QMutexLocker(self.lock):
                device = self.device
                if not device:
                    return None
                roi = read_roi(device)
                self._cached_roi = roi
                self._cached_roi_device = device
                return roi
        except Exception as exc:  # noqa: BLE001
            logger.warning("Could not read camera ROI: %s", exc)
            return None

    def set_roi(self, roi) -> bool:
        """Apply an explicitly requested ROI, restoring the original on failure."""
        with QMutexLocker(self.lock):
            if not self.device or self.is_streaming:
                logger.warning("ROI changes require an open, stopped camera")
                return False
            try:
                apply_roi(self.device, roi)
                self._cached_roi = roi
                self._cached_roi_device = self.device
                self._cached_capabilities = None
                self._cached_capabilities_device = None
                return True
            except Exception as exc:  # noqa: BLE001
                logger.error("Could not set camera ROI: %s", exc)
                self.error.emit(f"ROI error: {exc}")
                return False

    def _rollback_view_mode_locked(
        self,
        device: Any,
        was_streaming: bool,
        previous_roi: ROI,
        previous_rate: Any,
        previous_enable: Any,
    ) -> tuple[bool, list[str]]:
        """Restore previous ROI/rate and restart streaming while holding L1 unless closing."""
        rollback_errors: list[str] = []
        if self._is_closing_locked():
            return False, rollback_errors
        try:
            with QMutexLocker(self.lock):
                if self._is_closing_locked():
                    return False, rollback_errors
                if self.device is not device:
                    raise RuntimeError("camera is no longer open")
                _lower_rate_before_roi_change(device, float(previous_rate.value))
                apply_roi(device, previous_roi)
                self._cached_roi = previous_roi
                self._cached_roi_device = device
                self._cached_capabilities = None
                self._cached_capabilities_device = None
                _write_view_mode_rate(device, float(previous_rate.value))
                if previous_enable.readable:
                    desired = _frame_rate_enable_is_enabled(previous_enable.value)
                    if desired is not None:
                        _set_view_mode_rate_enable(device, desired)
        except Exception as rollback_error:  # noqa: BLE001 - retain original failure and report rollback failures.
            rollback_errors.append(f"rollback: {rollback_error}")

        if not was_streaming or self._is_closing_locked():
            return False, rollback_errors
        try:
            return self._start_streaming_locked_transition(device), rollback_errors
        except Exception as restart_error:  # noqa: BLE001 - report failure to resume acquisition.
            rollback_errors.append(f"restart: {restart_error}")
            return False, rollback_errors

    def apply_view_mode(self, width: int, height: int, maximize_rate: bool = True) -> dict[str, Any]:
        """Stop, configure a centered ROI and legal rate, then restart acquisition.

        Streaming is stopped and restarted outside ``self.lock`` while serialized by
        ``_stream_transition_lock`` and active frame callbacks are drained before
        modifying camera geometry.
        """
        result: dict[str, Any] | None = None
        emit_zero_fps = False
        failure: tuple[Exception, list[str]] | None = None
        with self._stream_transition_lock:
            with QMutexLocker(self.lock):
                if self._is_closing_locked() or not self.device or not self.is_streaming:
                    raise RuntimeError("View mode changes require an open, streaming physical camera")
                device = self.device
                was_streaming = self.is_streaming
                previous_roi = read_roi(device)
                previous_rate = inspect_feature(device, FEATURE_ALIASES["frame_rate"])
                previous_enable = inspect_feature(device, FEATURE_ALIASES["frame_rate_enable"])
                if previous_rate.readable is False or previous_rate.value is None:
                    raise RuntimeError("Cannot read current acquisition frame rate for transactional view mode change")
                self.is_streaming = False

            self._stop_streaming_locked_transition(device, was_streaming)

            try:
                with QMutexLocker(self.lock):
                    if self._is_closing_locked() or self.device is not device:
                        raise RuntimeError("Camera closed during view mode change")
                    rate_cap = inspect_feature(device, FEATURE_ALIASES["frame_rate"])
                    enable_cap = inspect_feature(device, FEATURE_ALIASES["frame_rate_enable"])
                    enabled_before = _frame_rate_enable_is_enabled(enable_cap.value) if enable_cap.readable else None
                    if enable_cap.available and enabled_before is False:
                        _set_view_mode_rate_enable(device, True)
                    sensor_width = int(
                        inspect_feature(device, FEATURE_ALIASES["width_max"]).value or previous_roi.width
                    )
                    sensor_height = int(
                        inspect_feature(device, FEATURE_ALIASES["height_max"]).value or previous_roi.height
                    )
                    offset_x_cap = inspect_feature(device, FEATURE_ALIASES["offset_x"])
                    offset_y_cap = inspect_feature(device, FEATURE_ALIASES["offset_y"])
                    target = type(previous_roi)(
                        width,
                        height,
                        centered_offset(offset_x_cap, sensor_width, width),
                        centered_offset(offset_y_cap, sensor_height, height),
                    )
                    enlarging = width > previous_roi.width or height > previous_roi.height
                    if (
                        enlarging
                        and rate_cap.minimum is not None
                        and float(previous_rate.value) > float(rate_cap.minimum)
                    ):
                        # The feature minimum is the conservative legal rate before
                        # enlargement; the old ROI's maximum says nothing about the
                        # larger geometry's legal ceiling.
                        _write_view_mode_rate(device, float(rate_cap.minimum))
                    apply_roi(device, target)
                    actual_roi = read_roi(device)
                    if actual_roi != target:
                        raise RuntimeError(f"ROI readback {actual_roi} does not match requested {target}")
                    self._cached_roi = actual_roi
                    self._cached_roi_device = device
                    self._cached_capabilities = None
                    self._cached_capabilities_device = None
                    refreshed = inspect_feature(device, FEATURE_ALIASES["frame_rate"])
                    roi_cap = float(refreshed.maximum) if refreshed.maximum is not None else None
                    if maximize_rate and roi_cap is None:
                        raise RuntimeError("Could not query frame-rate maximum after applying ROI")
                    if maximize_rate:
                        assert roi_cap is not None
                        final_rate = _write_view_mode_rate(device, roi_cap)
                    else:
                        final_rate = _write_view_mode_rate(device, float(previous_rate.value))
                    if enabled_before is False:
                        _set_view_mode_rate_enable(device, False)
                if not self._start_streaming_locked_transition(device):
                    raise RuntimeError("Camera closed during view mode change")
                emit_zero_fps = True
                result = {
                    "roi": actual_roi,
                    "aspect_ratio": actual_roi.width / actual_roi.height,
                    "roi_cap_fps": roi_cap,
                    "frame_rate_fps": final_rate,
                }
            except Exception as original:  # noqa: BLE001 - rollback runs under L1, then error is re-raised after releasing L1.
                emit_zero_fps, rollback_errors = self._rollback_view_mode_locked(
                    device, was_streaming, previous_roi, previous_rate, previous_enable
                )
                failure = (original, rollback_errors)

        if emit_zero_fps:
            self.fps_updated.emit(0.0)
        if failure is not None:
            original, rollback_errors = failure
            detail = f"View mode change failed: {original}"
            if rollback_errors:
                detail += "; " + "; ".join(rollback_errors)
            raise RuntimeError(detail) from original
        assert result is not None
        return result

    def _write_baseline_features_locked(self, device: Any, baseline: dict[str, Any]) -> None:
        """Apply saved ROI, frame-rate, and enable baseline features under L1 -> L2."""
        with QMutexLocker(self.lock):
            if self._is_closing_locked() or self.device is not device:
                return
            original_rate = float(baseline["rate"])
            if not _is_finite_number(original_rate):
                raise ValueError(f"Non-finite baseline frame rate: {baseline['rate']!r}")
            _lower_rate_before_roi_change(device, original_rate)
            apply_roi(device, baseline["roi"])
            self._cached_roi = baseline["roi"]
            self._cached_roi_device = device
            self._cached_capabilities = None
            self._cached_capabilities_device = None
            refreshed = inspect_feature(device, FEATURE_ALIASES["frame_rate"])
            if refreshed.available and refreshed.writable:
                restored_rate = original_rate
                if refreshed.minimum is not None:
                    restored_rate = max(float(refreshed.minimum), restored_rate)
                if refreshed.maximum is not None:
                    restored_rate = min(float(refreshed.maximum), restored_rate)
                _, rate_feature = find_feature(device, FEATURE_ALIASES["frame_rate"])
                if rate_feature is not None:
                    rate_feature.set(restored_rate)
            enable = baseline.get("enable")
            if enable is not None and all(
                (enable.available, enable.readable, enable.writable, enable.value is not None)
            ):
                _, enable_feature = find_feature(device, FEATURE_ALIASES["frame_rate_enable"])
                if enable_feature is not None:
                    enable_feature.set(enable.value)

    def restore_view_mode_baseline(self, baseline: dict[str, Any], *, restart_streaming: bool = False) -> None:
        """Best-effort normal-shutdown restoration of ROI/rate state only."""
        with self._stream_transition_lock:
            if self._is_closing_locked():
                return
            with QMutexLocker(self.lock):
                device = self.device
                if not device:
                    return
                was_streaming = self.is_streaming
                self.is_streaming = False

            if was_streaming:
                self._stop_streaming_locked_transition(device, was_streaming)

            restarted = False
            try:
                self._write_baseline_features_locked(device, baseline)
            finally:
                if restart_streaming and was_streaming:
                    restarted = self._start_streaming_locked_transition(device)
                if not restarted:
                    with self._frame_callback_condition:
                        self._frame_callback_condition.wait_for(lambda: self._active_frame_callbacks == 0)
                    self.frame_monitor.reset()
                    self.frame_buffer.clear()

    def get_frame_rate_capability(self) -> dict[str, Any] | None:
        """Refresh the frame-rate feature/range from the current ROI state."""
        if not self.device:
            return None
        try:
            with QMutexLocker(self.lock):
                if not self.device:
                    return None
                rate = inspect_feature(self.device, FEATURE_ALIASES["frame_rate"])
                enabled = inspect_feature(self.device, FEATURE_ALIASES["frame_rate_enable"])
                return {
                    "feature": rate,
                    "enable_feature": enabled,
                    "enable_required": (
                        _frame_rate_enable_is_enabled(enabled.value) is False if enabled.readable else None
                    ),
                }
        except Exception as exc:  # noqa: BLE001 - optional feature query cannot break acquisition.
            logger.warning("Could not inspect frame-rate capability: %s", exc)
            return None

    def set_frame_rate(self, value_fps: float) -> bool:
        """Set an explicitly requested, freshly range-checked frame rate.

        This never runs during startup. Camera XML ranges are re-queried on each
        call because ROI changes can alter the legal maximum.
        """
        if not _is_finite_number(value_fps):
            logger.warning("Rejecting non-finite frame rate value: %r", value_fps)
            return False

        with QMutexLocker(self.lock):
            if self.is_streaming:
                logger.warning("Frame-rate changes require a stopped camera")
                return False

        def action():
            if self.is_streaming:
                raise ValueError("Frame-rate changes require a stopped camera")
            cap = inspect_feature(self.device, FEATURE_ALIASES["frame_rate"])
            if not cap.available or not cap.writable or cap.minimum is None or cap.maximum is None:
                raise ValueError("Acquisition frame-rate feature is unavailable or read-only")
            value = float(value_fps)
            if not cap.minimum <= value <= cap.maximum:
                raise ValueError(f"Requested frame rate {value:g} is outside [{cap.minimum}, {cap.maximum}]")
            if cap.increment:
                steps = (value - cap.minimum) / cap.increment
                if abs(steps - round(steps)) > 1e-5:
                    raise ValueError(f"Requested frame rate does not match increment {cap.increment}")
            _, rate_feature = find_feature(self.device, FEATURE_ALIASES["frame_rate"])
            original_rate = cap.value
            enable_cap = inspect_feature(self.device, FEATURE_ALIASES["frame_rate_enable"])
            changed_enable = enable_cap.available and _frame_rate_enable_is_enabled(enable_cap.value) is False
            enable_feature = None
            rate_write_attempted = False
            try:
                if changed_enable:
                    _, enable_feature = find_feature(self.device, FEATURE_ALIASES["frame_rate_enable"])
                    if not enable_cap.writable or enable_feature is None:
                        raise ValueError("Explicit frame-rate control is disabled and cannot be enabled")
                    values = {str(v).lower(): v for v in enable_cap.values}
                    enable_feature.set(values.get("on", True))
                    # Refresh range after enabling, just as after an ROI change.
                    cap = inspect_feature(self.device, FEATURE_ALIASES["frame_rate"])
                    if cap.minimum is not None and cap.maximum is not None and not cap.minimum <= value <= cap.maximum:
                        raise ValueError(
                            f"Requested frame rate {value:g} is outside refreshed range [{cap.minimum}, {cap.maximum}]"
                        )
                if rate_feature is None:
                    raise ValueError("Acquisition frame-rate feature disappeared")
                rate_write_attempted = True
                rate_feature.set(value)
                actual = rate_feature.get()
                if not np.isclose(float(actual), value, rtol=1e-5, atol=1e-5):
                    raise ValueError(f"Camera accepted frame rate {actual}, not {value}")
            except Exception:
                if rate_write_attempted and rate_feature is not None and original_rate is not None:
                    try:
                        rate_feature.set(original_rate)
                    except Exception as restore_error:  # noqa: BLE001 - log a failed rollback explicitly.
                        logger.error("Could not restore previous frame rate: %s", restore_error)
                if changed_enable and enable_feature is not None:
                    try:
                        values = {str(v).lower(): v for v in enable_cap.values}
                        enable_feature.set(values.get("off", False))
                    except Exception as restore_error:  # noqa: BLE001 - retain original failure, log rollback failure.
                        logger.error("Could not restore frame-rate enable state: %s", restore_error)
                raise

        return self._set_feature(action, "AcquisitionFrameRate")

    def get_gamma(self) -> float:
        return self._get_feature_value("Gamma", "gamma", 1.0)

    def _set_feature(self, func: Callable[[], Any], feature_name: str) -> bool:
        """Generic private helper to execute a feature-setting function within a lock."""
        if not self.device:
            logger.warning(f"Cannot set {feature_name}: Camera not connected.")
            return False
        try:
            with QMutexLocker(self.lock):
                if not self.device:
                    return False
                func()
                return True
        except VmbCameraError as e:
            error_msg = f"Error setting {feature_name}: {e}"
            logger.error(error_msg)
            self.error.emit(error_msg)
            return False
        except Exception as e:
            error_msg = f"Unexpected error setting {feature_name}: {e}"
            logger.exception(error_msg)
            self.error.emit(error_msg)
            return False

    def set_exposure(self, value_us: float) -> bool:
        if not _is_finite_number(value_us):
            logger.warning("Rejecting non-finite exposure value: %r", value_us)
            return False
        target_us = float(value_us)

        def action():
            _, auto_feat = find_feature(self.device, FEATURE_ALIASES["exposure_auto"])
            if auto_feat is not None and bool(_safe_call(auto_feat, "is_writeable", True)):
                try:
                    auto_feat.set("Off")
                except Exception as exc:  # noqa: BLE001 - auto selector is optional on some cameras.
                    logger.debug("Could not disable ExposureAuto before manual exposure write: %s", exc)
            _, feat = find_feature(self.device, FEATURE_ALIASES["exposure"])
            if feat is None:
                raise VmbCameraError("Exposure feature is unavailable")
            min_val, max_val = feat.get_range()
            set_val = max(min_val, min(max_val, target_us))
            feat.set(set_val)
            self.settings.exposure_us = set_val
            self.settings.is_auto_exposure_on = False

        return self._set_feature(action, "Exposure")

    def set_gain(self, value_db: float) -> bool:
        if not _is_finite_number(value_db):
            logger.warning("Rejecting non-finite gain value: %r", value_db)
            return False
        target_db = float(value_db)

        def action():
            _, auto_feat = find_feature(self.device, FEATURE_ALIASES["gain_auto"])
            if auto_feat is not None and bool(_safe_call(auto_feat, "is_writeable", True)):
                try:
                    auto_feat.set("Off")
                except Exception as exc:  # noqa: BLE001 - auto selector is optional on some cameras.
                    logger.debug("Could not disable GainAuto before manual gain write: %s", exc)
            _, feat = find_feature(self.device, FEATURE_ALIASES["gain"])
            if feat is None:
                raise VmbCameraError("Gain feature is unavailable")
            min_val, max_val = feat.get_range()
            set_val = max(min_val, min(max_val, target_db))
            try:
                increment = feat.get_increment()
            except Exception:  # noqa: BLE001 - not all GenICam feature types expose increments.
                increment = None
            if increment:
                set_val = min_val + round((set_val - min_val) / increment) * increment
                set_val = max(min_val, min(max_val, set_val))
            feat.set(set_val)
            self.settings.gain_db = feat.get()
            self.settings.is_auto_gain_on = False

        return self._set_feature(action, "Gain")

    def set_gamma(self, value: float) -> bool:
        if not _is_finite_number(value):
            logger.warning("Rejecting non-finite gamma value: %r", value)
            return False
        target_gamma = float(value)

        def action():
            feat = self.device.get_feature_by_name("Gamma")
            min_val, max_val = feat.get_range()
            set_val = max(min_val, min(max_val, target_gamma))
            feat.set(set_val)
            self.settings.gamma = set_val

        return self._set_feature(action, "Gamma")

    def set_auto_exposure_once(self) -> bool:
        def action():
            self.device.get_feature_by_name("ExposureAuto").set("Once")
            self.settings.is_auto_exposure_on = True

        return self._set_feature(action, "ExposureAuto Once")

    def set_auto_gain_once(self) -> bool:
        def action():
            self.device.get_feature_by_name("GainAuto").set("Once")
            self.settings.is_auto_gain_on = True

        return self._set_feature(action, "GainAuto Once")
