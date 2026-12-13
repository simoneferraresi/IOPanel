"""Safe regression coverage for identity-bound passive piezo discovery."""

import pytest
from PySide6.QtTest import QSignalSpy
from PySide6.QtWidgets import QApplication

from config_model import InstrumentsConfig
from hardware import piezo_init_worker
from hardware.piezo_ports import PiezoPortInfo, resolve_piezo_port, unique_usb_serials
from ui.main_window import PiezoConnectionWorker
from ui.piezo_configuration_dialog import PiezoConfigurationDialog


def port(name, serial="", description="Thorlabs MDT693B"):
    return PiezoPortInfo(
        device=name,
        description=description,
        manufacturer="Thorlabs",
        product="MDT693B",
        usb_serial=serial,
        vid=0x1313,
        pid=0x1003,
        hwid=f"USB VID:PID=1313:1003 SER={serial}",
    )


def test_port_resolution_usb_serial_fallback_and_duplicate_rules():
    ports = (port("COM17", "ABC"), port("COM5", "XYZ"))
    assert resolve_piezo_port(ports, configured_port="COM3", usb_serial="abc") == "COM17"
    assert resolve_piezo_port(ports, configured_port="COM5", usb_serial="XYZ") == "COM5"
    dup_ports = (port("COM3", "OTHER"), port("COM4", "SERIAL"), port("COM7", "serial"))
    assert resolve_piezo_port(dup_ports, configured_port="COM3", usb_serial="MISSING") is None
    assert resolve_piezo_port(dup_ports, configured_port="COM4", usb_serial="SERIAL") is None
    assert "serial" not in unique_usb_serials(dup_ports)
    legacy = (port("COM3"), port("COM4"))
    assert resolve_piezo_port(legacy, configured_port="com3") == "COM3"
    assert resolve_piezo_port(legacy, configured_port="COM5") is None and resolve_piezo_port(legacy) is None


def test_worker_resolves_ports_without_native_open_and_prevents_duplicate_claim(monkeypatch, tmp_path):
    fake_dll = tmp_path / "fake.dll"
    fake_dll.touch()
    calls = []

    class StubPiezo:
        def __init__(self, _dll):
            calls.append("wrapper created")

        def is_connected(self):
            return False

    monkeypatch.setattr(piezo_init_worker, "PiezoController", StubPiezo)
    monkeypatch.setattr(
        piezo_init_worker, "enumerate_piezo_ports", lambda: (port("COM3", "LEFT"), port("COM4", "RIGHT"))
    )
    config = InstrumentsConfig(
        piezo_dll_path=str(fake_dll),
        piezo_left_serial="COM5",
        piezo_right_serial="COM6",
        piezo_left_usb_serial="LEFT",
        piezo_right_usb_serial="RIGHT",
    )
    worker = piezo_init_worker.PiezoInitWorker(config)
    observed = []
    worker.piezos_initialized.connect(lambda left, right: observed.append((left, right)))
    worker.run()
    assert len(observed) == 1 and observed[0][0].discovered_port == "COM3" and observed[0][1].discovered_port == "COM4"
    assert calls == ["wrapper created", "wrapper created"]

    # Accidentally assigning one physical USB identity to both sides must
    # fail closed rather than sharing a native controller across worker roles.
    worker = piezo_init_worker.PiezoInitWorker(config.model_copy(update={"piezo_right_usb_serial": "LEFT"}))
    observed.clear()
    worker.piezos_initialized.connect(lambda left, right: observed.append((left, right)))
    worker.run()
    assert observed == [(None, None)]


@pytest.mark.parametrize(
    ("ports", "expected_calls", "expect_success"),
    [
        ((port("COM9", "LEFT"), port("COM3", "OTHER")), [], False),
        ((port("COM3", "LEFT"),), ["COM3"], True),
    ],
)
def test_connect_rechecks_usb_identity_before_any_native_open(monkeypatch, ports, expected_calls, expect_success):
    calls = []

    class FakePiezo:
        def connect(self, selected):
            calls.append(selected)

    monkeypatch.setattr("hardware.piezo_ports.enumerate_piezo_ports", lambda: ports)
    worker = PiezoConnectionWorker(FakePiezo(), "left", "COM3", True, usb_serial="LEFT")
    failures = QSignalSpy(worker.signals.connection_failed)
    successes = QSignalSpy(worker.signals.connection_succeeded)
    worker.run()
    assert calls == expected_calls
    if expect_success:
        assert successes.count() == 1 and failures.count() == 0
    else:
        assert failures.count() == 1 and successes.count() == 0
        assert "identity changed" in failures.at(0)[1]


def test_passive_configuration_dialog_refuses_duplicate_or_unverified_bindings(qtbot, monkeypatch):
    monkeypatch.setattr(
        "ui.piezo_configuration_dialog.enumerate_piezo_ports",
        lambda: (port("COM3", "ONE"), port("COM4", "TWO"), port("COM5", "TWO")),
    )
    dialog = PiezoConfigurationDialog(InstrumentsConfig(piezo_left_serial="COM3", piezo_right_serial="COM4"))
    qtbot.addWidget(dialog)
    assert dialog.port_table.rowCount() == 3 and dialog.left_combo.count() == 2 and not dialog.copy_button.isEnabled()
    dialog.left_combo.setCurrentIndex(1)
    assert not dialog.copy_button.isEnabled()
    dialog.verified.setChecked(True)
    assert dialog.copy_button.isEnabled()
    dialog.copy_button.click()
    clip = QApplication.clipboard().text()
    assert "piezo_left_usb_serial = ONE" in clip and "piezo_right_usb_serial = " in clip
    dialog.close()
