"""Hardware-independent safety, concurrency, and DLL lifecycle tests for PiezoController (PR-06)."""

from __future__ import annotations

import logging
import math
import threading
import time
from ctypes import POINTER, c_double, cast
from pathlib import Path
from typing import Any

import pytest

from hardware import piezo as piezo_module
from hardware.piezo import PiezoConnectionError, PiezoController, PiezoError


class FakeMDTDLL:
    """Fake Thorlabs MDT69xB DLL recording calls, enforcing limits, and checking concurrency."""

    signatures_configured = True

    def __init__(
        self,
        *,
        min_v: float = 0.0,
        max_v: float = 75.0,
        initial_v: float = 10.0,
        id_bytes: bytes = b"THORLABS MDT693B v1.0",
        get_id_rc: int = 0,
        close_rc: int = 0,
        io_delay_s: float = 0.0,
    ) -> None:
        self.min_v = min_v
        self.max_v = max_v
        self.voltages: dict[int, dict[str, float]] = {}
        self.initial_v = initial_v
        self.id_bytes = id_bytes
        self.get_id_rc = get_id_rc
        self.close_rc = close_rc
        self.io_delay_s = io_delay_s
        self._next_handle = 0
        self.calls: list[tuple[str, Any]] = []
        self.writes: list[tuple[int, str, float]] = []
        self.closed_handles: list[int] = []
        self._in_dll = 0
        self.max_concurrent_dll_calls = 0
        self._probe_lock = threading.Lock()

    def _enter_dll(self) -> None:
        with self._probe_lock:
            self._in_dll += 1
            self.max_concurrent_dll_calls = max(self.max_concurrent_dll_calls, self._in_dll)
        if self.io_delay_s > 0.0:
            time.sleep(self.io_delay_s)

    def _exit_dll(self) -> None:
        with self._probe_lock:
            self._in_dll -= 1

    def List(self, _buffer, size: int) -> int:
        self._enter_dll()
        try:
            self.calls.append(("List", size))
            return 2
        finally:
            self._exit_dll()

    def Open(self, port: bytes, baud: int, timeout: int) -> int:
        self._enter_dll()
        try:
            handle = self._next_handle
            self._next_handle += 1
            self.voltages[handle] = {"x": self.initial_v, "y": self.initial_v, "z": self.initial_v}
            self.calls.append(("Open", (port, baud, timeout, handle)))
            return handle
        finally:
            self._exit_dll()

    def GetId(self, handle: int, buffer) -> int:
        self._enter_dll()
        try:
            self.calls.append(("GetId", (handle, len(buffer))))
            if self.get_id_rc < 0:
                return self.get_id_rc
            for idx, byte in enumerate(self.id_bytes[: len(buffer) - 1]):
                buffer[idx] = bytes([byte])
            buffer[min(len(self.id_bytes), len(buffer) - 1)] = b"\x00"
            return 0
        finally:
            self._exit_dll()

    def Close(self, handle: int) -> int:
        self._enter_dll()
        try:
            self.calls.append(("Close", handle))
            self.closed_handles.append(handle)
            return self.close_rc
        finally:
            self._exit_dll()

    def _make_getter(self, axis: str, kind: str):
        def _getter(handle: int, ref) -> int:
            self._enter_dll()
            try:
                self.calls.append((f"Get{axis.upper()}{kind}", handle))
                if kind == "Min":
                    val = self.min_v
                elif kind == "Max":
                    val = self.max_v
                else:
                    val = self.voltages[handle][axis]
                cast(ref, POINTER(c_double))[0] = val
                return 0
            finally:
                self._exit_dll()

        return _getter

    def _make_setter(self, axis: str):
        def _setter(handle: int, value) -> int:
            self._enter_dll()
            try:
                val = float(value.value)
                self.voltages[handle][axis] = val
                self.writes.append((handle, axis, val))
                self.calls.append((f"Set{axis.upper()}", (handle, val)))
                return 0
            finally:
                self._exit_dll()

        return _setter

    def __getattr__(self, name: str):
        for axis in ("x", "y", "z"):
            up = axis.upper()
            if name == f"Get{up}AxisMinVoltage":
                return self._make_getter(axis, "Min")
            if name == f"Get{up}AxisMaxVoltage":
                return self._make_getter(axis, "Max")
            if name == f"Get{up}AxisVoltage":
                return self._make_getter(axis, "Voltage")
            if name == f"Set{up}AxisVoltage":
                return self._make_setter(axis)
        raise AttributeError(name)


def _make_connected_controller(
    monkeypatch,
    tmp_path: Path,
    dll: FakeMDTDLL,
    *,
    filename: str = "fake_mdt.dll",
    volts_per_nm: float | None = None,
) -> PiezoController:
    dll_path = tmp_path / filename
    monkeypatch.setattr(PiezoController, "_dll_cache", {dll_path.resolve(): dll})
    monkeypatch.setattr(PiezoController, "_primed_dlls", {})
    ctrl = PiezoController(dll_path, volts_per_nm=volts_per_nm)
    ctrl.connect("COM3")
    dll.calls.clear()
    dll.writes.clear()
    return ctrl


@pytest.mark.parametrize(
    "bad_voltage",
    [float("nan"), float("inf"), float("-inf"), True, False, "10.0", None],
)
def test_set_voltage_rejects_non_finite_and_bool_with_zero_dll_calls(monkeypatch, tmp_path, bad_voltage):
    """IOP-004 / BLIND-002: NaN/Inf/bool must raise ValueError immediately without slamming the rail."""
    dll = FakeMDTDLL(max_v=150.0)
    ctrl = _make_connected_controller(monkeypatch, tmp_path, dll)

    with pytest.raises(ValueError, match="finite real number"):
        ctrl.set_voltage("z", bad_voltage)  # type: ignore[arg-type]

    assert dll.calls == []
    assert dll.writes == []


@pytest.mark.parametrize("bad_distance", [float("nan"), float("inf"), float("-inf"), True, False])
def test_move_nm_rejects_non_finite_and_bool_with_zero_dll_calls(monkeypatch, tmp_path, bad_distance):
    dll = FakeMDTDLL()
    ctrl = _make_connected_controller(monkeypatch, tmp_path, dll)

    with pytest.raises(ValueError, match="finite real number"):
        ctrl.move_nm("x", bad_distance)  # type: ignore[arg-type]

    assert dll.calls == []
    assert dll.writes == []


def test_set_voltage_clamps_finite_out_of_range_and_logs_warning(monkeypatch, tmp_path, caplog):
    dll = FakeMDTDLL(min_v=0.0, max_v=75.0)
    ctrl = _make_connected_controller(monkeypatch, tmp_path, dll)

    with caplog.at_level(logging.WARNING, logger="LabApp.Piezo"):
        ctrl.set_voltage("x", 99.0)
        ctrl.set_voltage("y", -5.0)

    assert dll.writes == [(0, "x", 75.0), (0, "y", 0.0)]
    assert "out of range" in caplog.text


@pytest.mark.parametrize("bad_axis", ["q", "", "xy", "axis_x", 1, None])
def test_invalid_axis_raises_value_error_not_attribute_error(monkeypatch, tmp_path, bad_axis):
    """IOP-027: invalid axis raises ValueError with zero DLL calls across all axis APIs."""
    dll = FakeMDTDLL()
    ctrl = _make_connected_controller(monkeypatch, tmp_path, dll)

    for method in (
        lambda a: ctrl.get_voltage(a),
        lambda a: ctrl.get_min_voltage(a),
        lambda a: ctrl.get_max_voltage(a),
        lambda a: ctrl.set_voltage(a, 5.0),
        lambda a: ctrl.move_nm(a, 10.0),
    ):
        with pytest.raises(ValueError, match="Invalid piezo axis"):
            method(bad_axis)  # type: ignore[arg-type]

    assert dll.calls == []
    assert dll.writes == []


def test_axis_validation_normalizes_uppercase_and_whitespace(monkeypatch, tmp_path):
    dll = FakeMDTDLL()
    ctrl = _make_connected_controller(monkeypatch, tmp_path, dll)

    ctrl.set_voltage(" Z ", 22.5)
    assert ctrl.get_voltage("z") == pytest.approx(22.5)
    assert dll.writes == [(0, "z", 22.5)]


def test_dll_io_rlock_serializes_concurrent_multi_stage_access(monkeypatch, tmp_path):
    """IOP-027 / NEW-006: concurrent Left/Right piezo threads never overlap inside the DLL."""
    dll = FakeMDTDLL(io_delay_s=0.002)
    dll_path = tmp_path / "shared_mdt.dll"
    monkeypatch.setattr(PiezoController, "_dll_cache", {dll_path.resolve(): dll})
    monkeypatch.setattr(PiezoController, "_primed_dlls", {})

    left = PiezoController(dll_path)
    right = PiezoController(dll_path)
    left.connect("COM3")
    right.connect("COM4")

    errors: list[Exception] = []
    barrier = threading.Barrier(2)

    def _drive(ctrl: PiezoController, base_v: float) -> None:
        try:
            barrier.wait(timeout=2.0)
            for idx in range(8):
                ctrl.set_voltage("x", base_v + idx * 0.5)
                _ = ctrl.get_voltage("x")
                ctrl.move_nm("z", 100.0)
                _ = ctrl.get_id()
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    t1 = threading.Thread(target=_drive, args=(left, 10.0))
    t2 = threading.Thread(target=_drive, args=(right, 30.0))
    t1.start()
    t2.start()
    t1.join(timeout=10.0)
    t2.join(timeout=10.0)

    assert not t1.is_alive() and not t2.is_alive()
    assert errors == []
    assert dll.max_concurrent_dll_calls == 1


def test_connect_verifies_get_id_and_rolls_back_handle_on_failure(monkeypatch, tmp_path):
    """IOP-027: connect() verifies GetId() and closes handle on error rc, empty ID, or garbage bytes."""
    for label, kwargs in (
        ("negative_rc", {"get_id_rc": -3}),
        ("empty_id", {"id_bytes": b""}),
        ("whitespace_id", {"id_bytes": b"   \t\n"}),
        ("invalid_utf8_only", {"id_bytes": b"\xff\xfe"}),
    ):
        dll = FakeMDTDLL(**kwargs)
        dll_path = tmp_path / f"mdt_{label}.dll"
        monkeypatch.setattr(PiezoController, "_dll_cache", {dll_path.resolve(): dll})
        monkeypatch.setattr(PiezoController, "_primed_dlls", {})
        ctrl = PiezoController(dll_path)

        with pytest.raises(PiezoConnectionError, match="GetId verification"):
            ctrl.connect("COM3")

        assert not ctrl.is_connected(), label
        assert ctrl.hdl is None and ctrl.port is None and ctrl.device_id is None
        assert dll.closed_handles == [0], label


def test_get_id_decodes_invalid_utf8_with_replacement_and_bounded_buffer(monkeypatch, tmp_path):
    """IOP-027: get_id() uses a 256-byte bounded buffer and errors='replace' instead of UnicodeDecodeError."""
    dll = FakeMDTDLL(id_bytes=b"THORLABS MDT\xff\xfe693B")
    ctrl = _make_connected_controller(monkeypatch, tmp_path, dll)

    device_id = ctrl.get_id()

    assert device_id == "THORLABS MDT\ufffd\ufffd693B"
    assert ("GetId", (0, 256)) in dll.calls


def test_disconnect_checks_close_return_code_and_logs_error(monkeypatch, tmp_path, caplog):
    """IOP-027: nonzero Close() return code is logged and raised as PiezoError."""
    dll = FakeMDTDLL(close_rc=-1)
    ctrl = _make_connected_controller(monkeypatch, tmp_path, dll)

    with caplog.at_level(logging.ERROR, logger="LabApp.Piezo"), pytest.raises(PiezoError, match="DLL error code: -1"):
        ctrl.disconnect()

    assert dll.closed_handles == [0]
    assert not ctrl.is_connected()
    assert ctrl.hdl is None and ctrl.port is None and ctrl.device_id is None
    assert "Piezo Close() failed" in caplog.text

    # Repeating disconnect when already closed is a safe no-op.
    ctrl.disconnect()
    assert dll.closed_handles == [0]


def test_dll_cache_is_keyed_by_resolved_path(monkeypatch, tmp_path):
    """IOP-027: distinct DLL paths load distinct DLL handles; cached path never masks nonexistent path."""
    dll_a_path = tmp_path / "dir_a" / "MDT_COMMAND_LIB_x64.dll"
    dll_b_path = tmp_path / "dir_b" / "MDT_COMMAND_LIB_x64.dll"
    dll_a_path.parent.mkdir()
    dll_b_path.parent.mkdir()
    dll_a_path.write_bytes(b"stub-a")
    dll_b_path.write_bytes(b"stub-b")

    loaded: list[str] = []

    def fake_win_dll(path_str: str) -> FakeMDTDLL:
        loaded.append(path_str)
        return FakeMDTDLL(id_bytes=f"MDT-{Path(path_str).parent.name}".encode())

    monkeypatch.setattr(PiezoController, "_dll_cache", {})
    monkeypatch.setattr(PiezoController, "_primed_dlls", {})
    monkeypatch.setattr(piezo_module, "WinDLL", fake_win_dll)

    ctrl_a1 = PiezoController(dll_a_path)
    ctrl_a2 = PiezoController(dll_a_path.parent / "." / dll_a_path.name)
    ctrl_b = PiezoController(dll_b_path)

    assert ctrl_a1._dll is ctrl_a2._dll
    assert ctrl_a1._dll is not ctrl_b._dll
    assert len(loaded) == 2

    # Nonexistent path must still raise FileNotFoundError even though other DLLs are cached.
    with pytest.raises(FileNotFoundError, match="Piezo DLL not found"):
        PiezoController(tmp_path / "definitely-missing.dll")


def test_configurable_volts_per_nm_and_validation(monkeypatch, tmp_path):
    """IOP-004 / IOP-016: PiezoController preserves class default and supports validated custom volts_per_nm."""
    dll = FakeMDTDLL(initial_v=10.0)
    default_ctrl = _make_connected_controller(monkeypatch, tmp_path, dll)
    assert math.isclose(PiezoController.VOLTS_PER_NM, 0.0037)
    assert math.isclose(default_ctrl.volts_per_nm, 0.0037)
    default_ctrl.move_nm("x", 1000.0)
    assert dll.writes[-1] == (0, "x", pytest.approx(13.7))

    custom_ctrl = _make_connected_controller(monkeypatch, tmp_path, dll, filename="custom.dll", volts_per_nm=0.0075)
    assert math.isclose(custom_ctrl.volts_per_nm, 0.0075)
    custom_ctrl.move_nm("y", 1000.0)
    assert dll.writes[-1] == (1, "y", pytest.approx(17.5))

    for bad_scale in (0.0, -0.001, float("nan"), float("inf"), True, False):
        with pytest.raises(ValueError, match="volts_per_nm"):
            PiezoController(tmp_path / "unused.dll", volts_per_nm=bad_scale)  # type: ignore[arg-type]
