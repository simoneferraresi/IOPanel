"""Bounded exact-ID discovery helpers for Vimba camera systems."""

from __future__ import annotations

import logging
import math
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from typing import Any, TypedDict, Unpack

DISCOVERY_TIMEOUT_SECONDS = 10.0
DISCOVERY_POLL_INTERVAL_SECONDS = 0.25
VIMBA_UNAVAILABLE_MESSAGE = (
    "Vimba camera support is unavailable. Use a VmbPy binding compatible with the installed Vimba X/VmbC runtime."
)

_POLL_OPTION_FIELDS = frozenset({"timeout_s", "poll_interval_s", "cancel_event", "clock", "sleeper"})
_DEFAULT_CAMERA_LOGGER = logging.getLogger("LabApp.camera")


class CameraDiscoveryError(RuntimeError):
    """Base error for a camera discovery operation."""


class CameraNotFoundError(CameraDiscoveryError):
    """Raised when the requested exact camera IDs do not appear in time."""

    def __init__(self, camera_ids: tuple[str, ...], timeout_s: float, visible_ids: tuple[str, ...]):
        missing = tuple(camera_id for camera_id in camera_ids if camera_id not in visible_ids)
        self.camera_ids = camera_ids
        self.missing_ids = missing
        self.timeout_s = timeout_s
        self.visible_ids = visible_ids
        missing_text = ", ".join(missing)
        visible_text = ", ".join(visible_ids) if visible_ids else "none"
        super().__init__(
            f"Timed out after {timeout_s:g}s waiting for exact camera ID(s): {missing_text}. "
            f"VmbSystem was active; visible camera IDs at timeout: {visible_text}."
        )


class CameraDiscoveryCancelled(CameraDiscoveryError):
    """Raised when a caller cancels a pending discovery wait."""


@dataclass(frozen=True)
class DiscoveryPollOptions:
    """Bounded polling timing, cancellation, and clock hooks for Vimba discovery."""

    timeout_s: float = DISCOVERY_TIMEOUT_SECONDS
    poll_interval_s: float = DISCOVERY_POLL_INTERVAL_SECONDS
    cancel_event: threading.Event | None = None
    clock: Callable[[], float] = time.monotonic
    sleeper: Callable[[float], None] = time.sleep


class _WaitCamerasKwargs(TypedDict, total=False):
    timeout_s: float
    poll_interval_s: float
    cancel_event: threading.Event | None
    on_wait: Callable[[], None] | None
    on_visible: Callable[[tuple[str, ...]], None] | None
    clock: Callable[[], float]
    sleeper: Callable[[float], None]


class _PollCameraKwargs(TypedDict, total=False):
    timeout_s: float
    poll_interval_s: float
    cancel_event: threading.Event | None
    on_update: Callable[[list[Any]], None] | None
    clock: Callable[[], float]
    sleeper: Callable[[float], None]


def _validate_poll_bounds(timeout_s: float, poll_interval_s: float) -> None:
    if (
        isinstance(timeout_s, bool)
        or isinstance(poll_interval_s, bool)
        or not math.isfinite(timeout_s)
        or not math.isfinite(poll_interval_s)
        or timeout_s < 0
        or poll_interval_s <= 0
    ):
        raise ValueError("timeout_s must be finite and non-negative and poll_interval_s must be finite and positive")


def _resolve_poll_options(
    options: DiscoveryPollOptions | None,
    raw_kwargs: dict[str, Any],
    *,
    allowed_extra: frozenset[str],
    caller: str,
) -> tuple[DiscoveryPollOptions, dict[str, Any]]:
    unknown = set(raw_kwargs) - _POLL_OPTION_FIELDS - allowed_extra
    if unknown:
        unexpected = ", ".join(sorted(unknown))
        raise TypeError(f"{caller}() got unexpected keyword argument(s): {unexpected}")
    base = options if options is not None else DiscoveryPollOptions()
    poll_updates = {key: raw_kwargs[key] for key in _POLL_OPTION_FIELDS if key in raw_kwargs}
    resolved = replace(base, **poll_updates) if poll_updates else base
    _validate_poll_bounds(resolved.timeout_s, resolved.poll_interval_s)
    extras = {key: raw_kwargs.get(key) for key in allowed_extra}
    return resolved, extras


def _sleep_or_cancel(
    delay: float,
    cancel_event: threading.Event | None,
    sleeper: Callable[[float], None],
) -> bool:
    """Wait up to *delay* seconds and return True if *cancel_event* was triggered."""
    if cancel_event is None:
        sleeper(delay)
        return False
    return bool(cancel_event.wait(delay))


def _validate_requested_camera_ids(camera_ids: Iterable[str]) -> tuple[str, ...]:
    requested = tuple(dict.fromkeys(camera_ids))
    if not requested or any(not camera_id for camera_id in requested):
        raise ValueError("At least one non-empty exact camera ID is required")
    return requested


def wait_for_cameras_by_id(
    system: Any,
    camera_ids: Iterable[str],
    *,
    options: DiscoveryPollOptions | None = None,
    **kwargs: Unpack[_WaitCamerasKwargs],
) -> dict[str, Any]:
    """Return all requested camera objects, polling one shared bounded deadline.

    The system is queried immediately and every result is matched by exact ID.
    No camera is opened here. SDK errors are allowed to propagate so runtime
    failures remain distinct from a camera that did not appear before timeout.
    """
    requested = _validate_requested_camera_ids(camera_ids)
    opts, callbacks = _resolve_poll_options(
        options,
        dict(kwargs),
        allowed_extra=frozenset({"on_wait", "on_visible"}),
        caller="wait_for_cameras_by_id",
    )
    on_wait: Callable[[], None] | None = callbacks["on_wait"]
    on_visible: Callable[[tuple[str, ...]], None] | None = callbacks["on_visible"]

    deadline = opts.clock() + opts.timeout_s
    did_wait = False
    while True:
        if opts.cancel_event is not None and opts.cancel_event.is_set():
            raise CameraDiscoveryCancelled("Camera discovery was cancelled")

        by_id = {camera.get_id(): camera for camera in system.get_all_cameras()}
        visible_ids = tuple(by_id)
        if on_visible is not None:
            on_visible(visible_ids)
        if all(camera_id in by_id for camera_id in requested):
            return {camera_id: by_id[camera_id] for camera_id in requested}

        remaining = deadline - opts.clock()
        if remaining <= 0:
            raise CameraNotFoundError(requested, opts.timeout_s, visible_ids)

        if not did_wait:
            did_wait = True
            if on_wait is not None:
                on_wait()
        if _sleep_or_cancel(min(opts.poll_interval_s, remaining), opts.cancel_event, opts.sleeper):
            raise CameraDiscoveryCancelled("Camera discovery was cancelled")


def wait_for_camera_by_id(
    system: Any,
    camera_id: str,
    *,
    options: DiscoveryPollOptions | None = None,
    **kwargs: Unpack[_WaitCamerasKwargs],
) -> Any:
    """Return one camera selected by its exact ID after bounded discovery."""
    return wait_for_cameras_by_id(system, (camera_id,), options=options, **kwargs)[camera_id]


def poll_camera_list(
    system: Any,
    *,
    options: DiscoveryPollOptions | None = None,
    **kwargs: Unpack[_PollCameraKwargs],
) -> list[Any]:
    """Publish camera-list changes during a bounded discovery observation.

    This is intended for the manual discovery dialog, which has no requested
    exact ID and can display early results while waiting for later devices.
    """
    opts, callbacks = _resolve_poll_options(
        options,
        dict(kwargs),
        allowed_extra=frozenset({"on_update"}),
        caller="poll_camera_list",
    )
    on_update: Callable[[list[Any]], None] | None = callbacks["on_update"]
    deadline = opts.clock() + opts.timeout_s
    last_ids: tuple[str, ...] | None = None
    cameras: list[Any] = []
    while True:
        if opts.cancel_event is not None and opts.cancel_event.is_set():
            return cameras
        cameras = list(system.get_all_cameras())
        camera_ids = tuple(camera.get_id() for camera in cameras)
        if camera_ids != last_ids:
            last_ids = camera_ids
            if on_update is not None:
                on_update(cameras)
        remaining = deadline - opts.clock()
        if remaining <= 0:
            return cameras
        if _sleep_or_cancel(min(opts.poll_interval_s, remaining), opts.cancel_event, opts.sleeper):
            return cameras


def describe_vimba_cameras(cameras: Iterable[Any], *, logger: logging.Logger | None = None) -> list[dict[str, Any]]:
    """Extract normalized discovery metadata dictionaries from VmbPy camera handles."""
    log = logger or _DEFAULT_CAMERA_LOGGER
    result: list[dict[str, Any]] = []
    for index, cam in enumerate(cameras):
        info: dict[str, Any] = {"numeric_index": index}
        try:
            info["id"] = cam.get_id()
            info["serial"] = cam.get_serial()
            info["model"] = cam.get_model()
            info["name"] = cam.get_name()
            result.append(info)
            log.debug("  Found Cam %d: ID=%s, Serial=%s", index, info["id"], info.get("serial"))
        except Exception as exc:  # noqa: BLE001 - metadata getters are optional.
            try:
                cam_id_for_log = cam.get_id()
            except Exception:  # noqa: BLE001 - retain index if ID lookup also fails.
                cam_id_for_log = f"at index {index}"
            log.warning("Could not fully query camera '%s': %s", cam_id_for_log, exc)
    return result


def list_vimba_cameras(
    vmb_system_cls: Any,
    *,
    on_update: Callable[[list[dict[str, Any]]], None] | None = None,
    cancel_event: threading.Event | None = None,
    logger: logging.Logger | None = None,
) -> list[dict[str, Any]]:
    """Enumerate cameras through *vmb_system_cls*, optionally streaming discovery updates."""
    log = logger or _DEFAULT_CAMERA_LOGGER
    cameras_info: list[dict[str, Any]] = []
    try:
        with vmb_system_cls.get_instance() as vmb:

            def publish(cameras: list[Any]) -> None:
                nonlocal cameras_info
                cameras_info = describe_vimba_cameras(cameras, logger=log)
                log.info("Total cameras currently detected: %d", len(cameras_info))
                if on_update is not None:
                    on_update(cameras_info)

            if on_update is None:
                publish(list(vmb.get_all_cameras()))
            else:
                poll_camera_list(vmb, cancel_event=cancel_event, on_update=publish)
        return cameras_info
    except Exception as exc:  # Preserve VmbPy metadata and enumeration fallbacks.
        log.error("Error while listing Vimba cameras: %s", exc)
        if on_update is not None:
            raise
        return []


def exit_camera_device_safely(
    device: Any,
    camera_name: str,
    *,
    context_label: str = "closing device",
    logger: logging.Logger | None = None,
) -> None:
    """Exit a VmbPy camera context manager without propagating cleanup exceptions."""
    log = logger or _DEFAULT_CAMERA_LOGGER
    try:
        device.__exit__(None, None, None)
    except Exception:
        log.exception("Failed %s for camera %s", context_label, camera_name)


def format_camera_open_error(identifier: str, exc: Exception, vmb_error_cls: type[Exception]) -> tuple[str, str, bool]:
    """Classify an open-sequence exception into ``(log_message, ui_message, include_traceback)``."""
    if isinstance(exc, CameraNotFoundError):
        return (f"Camera discovery timed out for {identifier}: {exc}", f"Camera discovery timeout: {exc}", False)
    if isinstance(exc, vmb_error_cls):
        return (f"Vimba error during camera open sequence: {exc}", f"Open error: {exc}", False)
    return ("Unexpected error during camera open sequence", f"Unexpected open error: {exc}", True)


def wait_for_recovery_delay(
    cancel_event: threading.Event,
    delay_s: float,
    sleep_fn: Callable[[float], None],
    original_sleep: Callable[[float], None],
) -> bool:
    """Wait *delay_s* seconds during camera recovery; return True if *cancel_event* was set."""
    if sleep_fn is original_sleep:
        return bool(cancel_event.wait(delay_s))
    sleep_fn(delay_s)
    return cancel_event.is_set()


def stop_camera_stream_safely(
    device: Any,
    camera_name: str,
    *,
    catch_types: tuple[type[Exception], ...] = (Exception,),
    context_label: str = "stopping Vimba streaming",
    logger: logging.Logger | None = None,
) -> None:
    """Call ``device.stop_streaming()``, logging any expected error without propagating."""
    log = logger or _DEFAULT_CAMERA_LOGGER
    try:
        device.stop_streaming()
    except catch_types as exc:
        log.error("Error %s for %s: %s", context_label, camera_name, exc)
