"""Zero-Qt CT400 abstract signature contract, close safety, external sync, and power ABI tests."""

from __future__ import annotations

import inspect
from ctypes import POINTER, c_double, c_int32, c_uint64

import numpy as np
import pytest

from hardware.ct400 import CT400, CT400CommunicationError, CT400InitializationError
from hardware.ct400_types import Enable, LaserInput, LaserSource
from hardware.dummy_ct400 import DummyCT400
from hardware.interfaces import AbstractCT400


@pytest.mark.parametrize(
    "method_name", ["set_laser", "cmd_laser", "set_detector_array", "set_external_synchronization"]
)
def test_concrete_laser_methods_match_abstract_signatures(method_name):
    expected = inspect.signature(getattr(AbstractCT400, method_name))
    expected_parameters = tuple(expected.parameters.values())[1:]

    for concrete in (CT400, DummyCT400):
        actual = inspect.signature(getattr(concrete, method_name))
        assert tuple(actual.parameters.values())[1:] == expected_parameters
        assert actual.return_annotation == expected.return_annotation


def test_dummy_laser_and_detector_methods_follow_the_shared_contract():
    device = DummyCT400()
    device.set_laser(LaserInput.LI_1, Enable.ENABLE, 1, LaserSource.LS_TunicsT100s_HP, 1500.0, 1600.0, 1)
    assert device.is_connected()
    device.cmd_laser(LaserInput.LI_1, Enable.ENABLE, 1550.0, 1.0)
    assert device._laser_enabled
    device.cmd_laser(laser_input=LaserInput.LI_1, enable=Enable.DISABLE, wavelength=1550.0, power=1.0)
    # Disabling laser output must NOT silently mark the CT400 disconnected (TEST-010/IOP-046).
    assert device.is_connected()
    assert not device._laser_enabled
    assert device.cmd_laser_calls == [
        ((), {"laser_input": LaserInput.LI_1, "enable": Enable.ENABLE, "wavelength": 1550.0, "power": 1.0}),
        ((), {"laser_input": LaserInput.LI_1, "enable": Enable.DISABLE, "wavelength": 1550.0, "power": 1.0}),
    ]
    device.set_detector_array(Enable.ENABLE, Enable.DISABLE, Enable.ENABLE, Enable.DISABLE)
    device.close()
    assert not device.is_connected()


def test_ct400_sync_file_rejects_an_uninitialized_handle():
    device = CT400.__new__(CT400)
    device.handle = None

    with pytest.raises(CT400CommunicationError, match="without an initialized CT400 handle"):
        device.save_scan_wavelength_sync_file("unused.txt")


# =============================================================================
# Close Safety (Never Issues Laser Commands on Native Handle Release)
# =============================================================================


def test_ct400_close_and_context_exit_release_live_handle_without_laser_command():
    for action in (lambda d: (d.close(), d.close()), lambda d: d.__exit__(None, None, None)):
        device = _mocked_ct400(configure_signatures=False)
        action(device)
        assert device.dll.functions["CT400_Close"].calls == [(0x1234,)]
        assert device.dll.functions["CT400_CmdLaser"].calls == []
        assert device.handle is None


def test_ct400_close_failure_is_logged_and_handle_is_not_reused(caplog):
    device = _mocked_ct400(close_result=-1, configure_signatures=False)

    with caplog.at_level("WARNING", logger="LabApp.CT400"):
        device.close()

    assert device.dll.functions["CT400_Close"].calls == [(0x1234,)]
    assert device.dll.functions["CT400_CmdLaser"].calls == []
    assert device.handle is None and "CT400_Close failed with return code -1" in caplog.text


# =============================================================================
# External Synchronization & Resampled Power Native ABI
# =============================================================================


class _FakeNativeFunction:
    def __init__(self, result=0, *, values=(), returned=None):
        self.result = result
        self.values = values
        self.returned = returned
        self.calls: list[tuple[object, ...]] = []
        self.argtypes = None
        self.restype = None

    def __call__(self, *args):
        self.calls.append(args)
        if self.values and len(args) == 3:
            _handle, buffer, count = args
            for i, value in enumerate(self.values[:count]):
                buffer[i] = value
            return count if self.returned is None else self.returned
        if self.returned is not None and len(args) == 3:
            return self.returned
        return self.result


class _FakeCT400DLL:
    def __init__(
        self, *, has_sync=True, sync_result=0, close_result=0, power_values=(0.2, -0.3, 1.5), power_returned=None
    ):
        self.functions: dict[str, _FakeNativeFunction] = {
            "CT400_Close": _FakeNativeFunction(close_result),
            "CT400_CmdLaser": _FakeNativeFunction(),
        }
        self.sync = _FakeNativeFunction(sync_result) if has_sync else None
        if self.sync is not None:
            self.functions["CT400_SetExternalSynchronization"] = self.sync
        self.power = _FakeNativeFunction(values=power_values, returned=power_returned)
        self.functions["CT400_ScanGetPowerResampledArray"] = self.power

    def __getattr__(self, name: str):
        if name == "CT400_SetExternalSynchronization":
            if self.sync is None:
                raise AttributeError(name)
            return self.sync
        if name.startswith("CT400_"):
            return self.functions.setdefault(name, _FakeNativeFunction())
        raise AttributeError(name)


def _mocked_ct400(*, has_sync=True, sync_result=0, close_result=0, power_returned=None, configure_signatures=True):
    device = CT400.__new__(CT400)
    device.handle = 0x1234
    device.dll = _FakeCT400DLL(
        has_sync=has_sync, sync_result=sync_result, close_result=close_result, power_returned=power_returned
    )
    if configure_signatures:
        device._configure_function_signatures()
    return device


def test_external_sync_declares_vendor_signature_and_only_changes_trigger_output():
    device = _mocked_ct400()
    sync = device.dll.sync
    assert sync is not None and sync.restype is c_int32 and sync.argtypes == [c_uint64, c_int32]
    device.set_external_synchronization(Enable.ENABLE)
    device.set_external_synchronization(Enable.DISABLE)
    assert sync.calls == [(0x1234, 1), (0x1234, 0)] and device.handle == 0x1234
    assert device.dll.functions["CT400_CmdLaser"].calls == [] and device.dll.functions["CT400_ScanStart"].calls == []


def test_external_sync_export_required_at_dll_signature_initialization():
    device = CT400.__new__(CT400)
    device.dll = _FakeCT400DLL(has_sync=False)
    with pytest.raises(CT400InitializationError, match="required entry point CT400_SetExternalSynchronization"):
        device._configure_function_signatures()
    assert device.dll.functions["CT400_SetScan"].argtypes is not None and device.dll.functions["CT400_Init"].calls == []


@pytest.mark.parametrize("argument", [0, 1, False, True, "ENABLE", None])
def test_external_sync_rejects_non_enum_input_before_touching_vendor_dll(argument):
    device = _mocked_ct400()
    with pytest.raises(TypeError, match="Enable"):
        device.set_external_synchronization(argument)
    assert device.dll.sync.calls == []


@pytest.mark.parametrize("vendor_result", [-1, 1, 99])
def test_external_sync_checks_every_nonzero_native_result(vendor_result):
    device = _mocked_ct400(sync_result=vendor_result)
    with pytest.raises(CT400CommunicationError, match=f"raw return code: {vendor_result}"):
        device.set_external_synchronization(Enable.ENABLE)


def test_external_sync_requires_live_handle_without_native_call():
    device = _mocked_ct400()
    device.handle = None
    with pytest.raises(CT400CommunicationError, match="without an initialized CT400 handle"):
        device.set_external_synchronization(Enable.ENABLE)
    assert device.dll.sync.calls == []


def test_simulated_external_sync_does_not_command_laser_or_start_scan():
    device = DummyCT400()
    device.set_external_synchronization(Enable.ENABLE)
    device.set_external_synchronization(Enable.DISABLE)
    assert device.external_synchronization_calls == [Enable.ENABLE, Enable.DISABLE]
    assert not device._external_synchronization_enabled and not device._is_scanning and device.cmd_laser_calls == []
    with pytest.raises(TypeError, match="Enable"):
        device.set_external_synchronization(1)


def test_vendor_power_abi_and_lossless_buffer_copy():
    device = _mocked_ct400()
    assert device.dll.power.argtypes == [c_uint64, POINTER(c_double), c_int32] and device.dll.power.restype is c_int32
    first = device.get_output_power_resampled(3)
    np.testing.assert_array_equal(first, [0.2, -0.3, 1.5])
    assert device.dll.power.calls[0][0] == 0x1234 and device.dll.power.calls[0][2] == 3
    first[0] = 123
    np.testing.assert_array_equal(device.get_output_power_resampled(3), [0.2, -0.3, 1.5])


@pytest.mark.parametrize("returned", [-1, 2])
def test_vendor_power_errors_are_not_mistaken_for_valid_samples(returned):
    device = _mocked_ct400(power_returned=returned)
    with pytest.raises(CT400CommunicationError):
        device.get_output_power_resampled(3)


def test_vendor_power_requires_handle_and_nonnegative_count():
    device = _mocked_ct400()
    device.handle = None
    with pytest.raises(CT400CommunicationError, match="initialized"):
        device.get_output_power_resampled(3)
    assert device.dll.power.calls == []
    device.handle = 0x1234
    with pytest.raises(ValueError, match="non-negative"):
        device.get_output_power_resampled(-1)
    assert device.get_output_power_resampled(0).shape == (0,) and device.dll.power.calls == []
