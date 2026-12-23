"""SHG synchronized acquisition & PM5020 worker sync quarantine, timeout, and recovery shutdown lifecycle tests.

Auto-assigned to the ``instruments`` pytest partition via ``test_shg`` prefix.
"""

from __future__ import annotations

import threading
from pathlib import Path

import pytest
from PySide6.QtTest import QSignalSpy

from hardware.dummy_ct400 import DummyCT400
from hardware.dummy_pm5020 import DummyPM5020
from hardware.pm5020_types import BurstAcquisitionConfig, PM5020State
from logic.config_model import AppConfig
from logic.device_lease_registry import DeviceLeaseRegistry, DeviceResource, LeaseState
from logic.pm5020_monitor import PM5020MonitorWorker
from tests.qt_helpers import build_test_mainwindow
from ui.main_window import MainWindow
from ui.plots import matlab_fig_export


def _make_window(
    qtbot,
    monkeypatch,
    tmp_path: Path,
    extra_instruments: dict | None = None,
) -> MainWindow:
    monkeypatch.setattr(matlab_fig_export, "MATLAB_ENGINE_AVAILABLE", False)
    instruments: dict[str, object] = {"ct400_backend": "simulation"}
    if extra_instruments:
        instruments.update(extra_instruments)
    config = AppConfig.from_ini_dict({"Instruments": instruments})
    config.scan_defaults.input_port = 1
    config.scan_defaults.min_wavelength_nm = 1530
    config.scan_defaults.max_wavelength_nm = 1565
    config.scan_defaults.speed_nm_s = 10
    return build_test_mainwindow(
        qtbot,
        monkeypatch,
        config=config,
        settings_path=tmp_path / "prefs.ini",
    )


def test_pm5020_worker_shutdown_quarantines_sync_lease_on_close_error(qtbot):
    """IOP-038B/QT-013B: backend.close() failure during PM5020MonitorWorker.shutdown must quarantine sync_handoff.lease."""
    registry = DeviceLeaseRegistry()
    lease = registry.acquire("synchronized-acquisition", (DeviceResource.CT400, DeviceResource.PM5020))

    class FailingCloseDummyPM(DummyPM5020):
        def close(self):
            raise RuntimeError("close failed during sync shutdown")

    worker = PM5020MonitorWorker(simulator_factory=FailingCloseDummyPM, lease_registry=registry)
    worker.allow_simulated_sync()
    worker.initialize()
    worker.sync_handoff.token, worker.sync_handoff.generation = 1, 0
    worker.arm_synchronized(1, 0, lease, BurstAcquisitionConfig())
    worker.shutdown()
    snapshots = {item.resource: item for item in registry.snapshot()}
    assert snapshots[DeviceResource.PM5020].state is LeaseState.UNCERTAIN
    assert snapshots[DeviceResource.CT400].state is LeaseState.UNCERTAIN


@pytest.mark.parametrize("invalidate_mode", ["uncertain", "cancel"])
def test_pm5020_worker_sync_arm_and_retrieve_reject_uncertain_or_cancelled_leases(qtbot, invalidate_mode):
    """R2-02: arm_synchronized and retrieve_synchronized must reject UNCERTAIN or cancel_requested leases."""
    reg_arm = DeviceLeaseRegistry()
    lease_arm = reg_arm.acquire("synchronized-acquisition", (DeviceResource.CT400, DeviceResource.PM5020))
    (
        reg_arm.mark_uncertain(lease_arm, "quarantined")
        if invalidate_mode == "uncertain"
        else reg_arm.request_cancel(lease_arm)
    )
    factory_calls = 0

    def tracking_factory() -> DummyPM5020:
        nonlocal factory_calls
        factory_calls += 1
        return DummyPM5020()

    w_arm = PM5020MonitorWorker(simulator_factory=tracking_factory, lease_registry=reg_arm)
    w_arm.allow_simulated_sync()
    w_arm.initialize()
    w_arm.sync_handoff.token, w_arm.sync_handoff.generation = 1, 0
    armed_spy = QSignalSpy(w_arm.synchronized_armed)
    w_arm.arm_synchronized(1, 0, lease_arm, BurstAcquisitionConfig())
    assert armed_spy.count() == 1 and armed_spy.at(0)[:3] == [1, 0, False]
    assert "missing active synchronized pm reservation" in armed_spy.at(0)[3].lower()
    assert factory_calls == 0 and w_arm.backend is None and w_arm.sync_handoff.lease is None
    w_arm.shutdown()

    reg_ret = DeviceLeaseRegistry()
    lease_ret = reg_ret.acquire("synchronized-acquisition", (DeviceResource.CT400, DeviceResource.PM5020))
    retrieve_calls = 0

    class SpyBurstDummyPM(DummyPM5020):
        def retrieve_burst(self, *, max_samples=None, cancel_event=None):
            nonlocal retrieve_calls
            retrieve_calls += 1
            return super().retrieve_burst(max_samples=max_samples, cancel_event=cancel_event)

    w_ret = PM5020MonitorWorker(simulator_factory=SpyBurstDummyPM, lease_registry=reg_ret)
    w_ret.allow_simulated_sync()
    w_ret.initialize()
    w_ret.sync_handoff.token, w_ret.sync_handoff.generation = 2, 0
    arm_ok_spy = QSignalSpy(w_ret.synchronized_armed)
    w_ret.arm_synchronized(2, 0, lease_ret, BurstAcquisitionConfig())
    assert arm_ok_spy.count() == 1 and arm_ok_spy.at(0) == [2, 0, True, ""]
    assert w_ret.backend is not None and w_ret.backend.state is PM5020State.ARMED
    (
        reg_ret.mark_uncertain(lease_ret, "quarantined")
        if invalidate_mode == "uncertain"
        else reg_ret.request_cancel(lease_ret)
    )
    data_spy = QSignalSpy(w_ret.synchronized_data)
    w_ret.retrieve_synchronized(2, 0)
    assert data_spy.count() == 1 and data_spy.at(0)[:3] == [2, 0, None]
    assert "missing active synchronized pm reservation" in data_spy.at(0)[3].lower()
    assert retrieve_calls == 0 and w_ret.backend.state is PM5020State.ARMED
    w_ret.shutdown()


def test_shg_organic_pm_cleanup_failure_and_timeout_operator_recovery_restores_pm_and_shg(qtbot, monkeypatch, tmp_path):
    """F-02/IOP-010/IOP-038D: Organic PM close failure & arm timeout quarantine both, block EDFA lazy build, and recover."""
    window = _make_window(
        qtbot, monkeypatch, tmp_path, extra_instruments={"pm5020_backend": "simulation", "edfa_backend": "simulation"}
    )
    window.ct400_controller.init_coordinator.on_ct400_initialized(DummyCT400(scan_duration=0))
    shg, pm, action = window.shg_tab, window.pm5020_panel, window.pm5020_connect_action
    discard_calls: list[bool] = []

    class FailCloseOnceDummyPM(DummyPM5020):
        def close(self) -> None:
            self._set_state(PM5020State.ERROR)
            raise OSError("simulated PM sync close failure")

        def discard_after_operator_recovery(self, *, operator_confirmed: bool = False) -> None:
            discard_calls.append(operator_confirmed)
            if operator_confirmed:
                super().close()

    use_fail = {"once": True}
    pm.worker.set_backend_factories(
        simulator_factory=lambda: (
            (use_fail.__setitem__("once", False), FailCloseOnceDummyPM())[1] if use_fail["once"] else DummyPM5020()
        )
    )
    finished_spy = QSignalSpy(shg.finished)
    arm_entered, release_arm = threading.Event(), threading.Event()

    def _assert_recovered() -> None:
        assert not shg.quarantined and not pm.is_quarantined and action.isEnabled() is True
        assert action.text() == "Connect PM5020" and "Sim (Off)" in window.pm5020_status_label.text()
        assert pm.session.activity == "Disconnected" and pm.error_label.text() == "" and pm.error_label.isHidden()

    try:
        # 1) Organic cleanup_synchronized() close failure -> quarantine -> block start & lazy EDFA -> recover.
        shg.start_capture(destination_root=tmp_path / "run1")
        qtbot.waitUntil(lambda: finished_spy.count() == 1, timeout=5000)
        assert (
            finished_spy.at(0)[0] is False and not shg.active and shg.quarantined is True and pm.is_quarantined is True
        )
        assert (
            shg.quarantined_request is not None
            and pm.worker.sync_handoff.token is not None
            and pm.worker.backend is not None
        )
        assert (
            not action.isEnabled()
            and window.pm5020_status_label.text() == "PM5020: Error"
            and not pm.error_label.isHidden()
        )
        assert all(item.state is LeaseState.UNCERTAIN for item in window.device_lease_registry.snapshot())

        shg.start_capture(destination_root=tmp_path / "blocked")
        assert (
            not shg.active
            and "quarantined" in shg.status_label.text().lower()
            and window.initialized_panel("edfa") is None
        )

        assert shg.confirm_operator_recovery(operator_confirmed=True) is True
        qtbot.waitUntil(
            lambda: (
                pm.worker.sync_handoff.token is None
                and pm.worker.sync_handoff.lease is None
                and pm.worker.backend is None
            ),
            timeout=3000,
        )
        assert discard_calls == [True] and shg.quarantined_request is None
        assert all(item.state is None and item.owner is None for item in window.device_lease_registry.snapshot())
        _assert_recovered()

        # 2) Organic post-quiesce SlowArmDummyPM arm timeout -> quarantine -> recover -> PM connect & SHG archive succeed.
        class SlowArmDummyPM(DummyPM5020):
            def start_burst(self) -> None:
                arm_entered.set()
                release_arm.wait(timeout=3.0)
                super().start_burst()

        use_slow = {"once": True}
        pm.worker.set_backend_factories(
            simulator_factory=lambda: (
                (use_slow.__setitem__("once", False), SlowArmDummyPM())[1] if use_slow["once"] else DummyPM5020()
            )
        )
        shg.start_capture(destination_root=tmp_path / "run2")
        qtbot.waitUntil(arm_entered.is_set, timeout=3000)
        shg._on_timeout()
        release_arm.set()
        qtbot.waitUntil(lambda: finished_spy.count() == 2 and pm.worker.sync_handoff.token is None, timeout=5000)
        assert (
            finished_spy.at(1)[0] is False and not shg.active and shg.quarantined is True and pm.is_quarantined is True
        )
        assert not action.isEnabled() and window.pm5020_status_label.text() == "PM5020: Error"
        assert (
            pm.session.activity == "Recovery required" and bool(pm.error_label.text()) and not pm.error_label.isHidden()
        )

        assert shg.confirm_operator_recovery(operator_confirmed=True) is True
        qtbot.waitUntil(lambda: pm.worker.sync_handoff.token is None and pm.worker.backend is None, timeout=3000)
        _assert_recovered()

        pm.request_connect()
        qtbot.waitUntil(lambda: pm.session.backend_state is PM5020State.IDLE, timeout=3000)
        assert action.text() == "Disconnect PM5020"
        pm.request_disconnect()
        qtbot.waitUntil(lambda: pm.session.backend_state is PM5020State.DISCONNECTED, timeout=3000)

        shg.start_capture(destination_root=tmp_path / "run3")
        qtbot.waitUntil(lambda: finished_spy.count() == 3, timeout=5000)
        assert finished_spy.at(2)[0] is True and any((tmp_path / "run3").rglob("*"))
    finally:
        release_arm.set()
        window.close()
        qtbot.waitUntil(lambda: window.is_shutdown_complete(), timeout=5000)


def test_shg_pre_quiesce_timeout_rejected_connect_and_delayed_quiesce_close_failure(qtbot, monkeypatch, tmp_path):
    """F-05 + R2-03: Pre-quiesce timeout unwinds cleanly, rejected connect resets, and late close failure quarantines."""
    window = _make_window(
        qtbot, monkeypatch, tmp_path, extra_instruments={"pm5020_backend": "simulation", "edfa_backend": "simulation"}
    )
    window.ct400_controller.init_coordinator.on_ct400_initialized(DummyCT400(scan_duration=0))
    shg, pm = window.shg_tab, window.pm5020_panel
    close_entered, release_close = threading.Event(), threading.Event()
    mode = {"fail_close": False, "armed": True}

    class SlowCloseDummyPM(DummyPM5020):
        def close(self) -> None:
            if mode["armed"]:
                mode["armed"] = False
                close_entered.set()
                release_close.wait(timeout=3.0)
                if mode["fail_close"]:
                    self._set_state(PM5020State.ERROR)
                    raise RuntimeError("delayed quiesce close failure")
            super().close()

    pm.worker.set_backend_factories(simulator_factory=SlowCloseDummyPM)

    try:
        # 1) Clean pre-quiesce timeout unwinds without quarantine, self-cleans delayed & orphaned quiesce, and clears rejected connect.
        pm.request_connect()
        qtbot.waitUntil(lambda: pm.session.backend_state is PM5020State.IDLE, timeout=3000)
        shg.start_capture(destination_root=tmp_path / "pre_quiesce")
        assert (
            close_entered.wait(timeout=3.0)
            and shg.active
            and not shg.sync_state_snapshot().pm_quiesced
            and not shg.has_lease_request
        )
        shg._on_timeout()
        assert not shg.active and not shg.quarantined
        assert (
            "before lease reservation" in shg.status_label.text().lower()
            and "quarantined" not in shg.status_label.text().lower()
        )

        quiesced_spy, cleaned_spy = (
            QSignalSpy(pm.worker.synchronized_quiesced),
            QSignalSpy(pm.worker.synchronized_cleaned),
        )
        release_close.set()
        qtbot.waitUntil(
            lambda: (
                quiesced_spy.count() >= 1
                and cleaned_spy.count() >= 1
                and pm.worker.sync_handoff.token is None
                and pm.session.backend_state is PM5020State.DISCONNECTED
            ),
            timeout=3000,
        )
        qb, cb = quiesced_spy.count(), cleaned_spy.count()
        pm.sync_quiesce_requested.emit(999, pm.worker.connection_generation)
        qtbot.waitUntil(
            lambda: (
                quiesced_spy.count() >= qb + 1
                and cleaned_spy.count() >= cb + 1
                and pm.worker.sync_handoff.token is None
            ),
            timeout=3000,
        )

        prior_gen = pm.worker.connection_generation
        pm.worker.sync_handoff.token = 777
        pm.request_connect()
        assert (
            pm.session.connection_request_pending is True
            and window.pm5020_connect_action.text() == "Connecting PM5020…"
        )
        qtbot.waitUntil(lambda: not pm.session.connection_request_pending, timeout=3000)
        assert (
            window.pm5020_connect_action.text() == "Connect PM5020" and window.pm5020_connect_action.isEnabled() is True
        )
        assert "reserved for synchronized acquisition" in pm.error_label.text().lower()
        assert pm.worker.connection_generation == prior_gen
        pm.worker.sync_handoff.token = None

        # 2) R2-03: Late quiesce close failure after pre-quiesce timeout surfaces quarantine in PM & MainWindow UI.
        close_entered.clear()
        release_close.clear()
        mode["fail_close"] = True
        mode["armed"] = True
        pm.request_connect()
        qtbot.waitUntil(
            lambda: pm.session.backend_state is PM5020State.IDLE and pm.session.configuration_applied, timeout=3000
        )
        shg.start_capture(destination_root=tmp_path / "late_quiesce_fail")
        assert (
            close_entered.wait(timeout=3.0)
            and shg.active
            and not shg.sync_state_snapshot().pm_quiesced
            and not shg.has_lease_request
        )
        shg._on_timeout()
        assert (
            not shg.active and shg.sync_state_snapshot().token is None and not shg.quarantined and not pm.is_quarantined
        )

        qb2, error_spy = quiesced_spy.count(), QSignalSpy(pm.worker.error_occurred)
        release_close.set()
        qtbot.waitUntil(
            lambda: (
                quiesced_spy.count() >= qb2 + 1
                and error_spy.count() >= 1
                and pm.is_quarantined
                and pm.session.activity == "Recovery required"
                and "delayed quiesce close failure" in pm.error_label.text()
            ),
            timeout=3000,
        )
        assert quiesced_spy.at(qb2)[2] is False and "delayed quiesce close failure" in quiesced_spy.at(qb2)[3]
        assert (
            not pm.error_label.isHidden()
            and "Synchronized PM handoff failed: delayed quiesce close failure" in pm.error_label.text()
        )
        assert (
            "recovery" in window.pm5020_connect_action.text().lower()
            and "error" in window.pm5020_status_label.text().lower()
        )
        snap = pm.worker.pm5020_lease_snapshot()
        assert (
            snap is not None
            and snap.state is LeaseState.UNCERTAIN
            and snap.reason is not None
            and "delayed quiesce close failure" in snap.reason
        )
    finally:
        release_close.set()
        pm.worker.sync_handoff.token = None
        window.close()
        qtbot.waitUntil(lambda: window.is_shutdown_complete(), timeout=5000)

    # Worker emits Recovery required & error even if failing close() leaves backend state IDLE.
    registry = DeviceLeaseRegistry()

    class IdleFailingCloseDummyPM(DummyPM5020):
        def close(self) -> None:
            raise RuntimeError("close failed while idle")

    worker = PM5020MonitorWorker(simulator_factory=IdleFailingCloseDummyPM, lease_registry=registry)
    worker.allow_simulated_sync()
    worker.initialize()
    worker.connect_instrument("Simulator", "", 1)
    act_spy, err_spy, q_spy = (
        QSignalSpy(worker.activity_state),
        QSignalSpy(worker.error_occurred),
        QSignalSpy(worker.synchronized_quiesced),
    )
    worker.quiesce_for_synchronized(1, 1)
    snap_idle = worker.pm5020_lease_snapshot()
    assert snap_idle is not None and snap_idle.state is LeaseState.UNCERTAIN
    assert act_spy.count() >= 1 and act_spy.at(act_spy.count() - 1)[0] == "Recovery required"
    assert err_spy.count() == 1 and "Synchronized PM handoff failed: close failed while idle" in err_spy.at(0)[0]
    assert q_spy.count() == 1 and q_spy.at(0) == [1, 1, False, "close failed while idle"]
    worker.shutdown()
