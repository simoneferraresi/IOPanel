"""Attended, opt-in CT400 ETA campaign dispatching solely through CT400ControlPanel.run_calibration_scan."""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, override

import shiboken6
from PySide6 import QtWidgets
from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QCloseEvent

from hardware.ct400 import CT400
from hardware.ct400_types import LaserInput
from logic import ct400_calibration as cal
from logic import ct400_campaign_controller as ctrl
from ui.primitives.forms import DirectoryBrowseRow
from ui.primitives.lifecycle import DeferredCloseGuard
from ui.primitives.modals import confirm_guarded_action

if TYPE_CHECKING:
    from ui.host_protocols import MainWindowHostProtocol

logger = logging.getLogger("LabApp.ct400_calibration_campaign")


def _btn(layout: QtWidgets.QBoxLayout, label: str, slot: Callable[[], Any]) -> QtWidgets.QPushButton:
    button = QtWidgets.QPushButton(label)
    button.clicked.connect(slot)
    layout.addWidget(button)
    return button


class CT400SupervisedCampaignDialog(QtWidgets.QDialog):
    """Single supervised session, no auto-resume across application restarts."""

    _INTER_RUN_DELAY_MS = 2500

    def __init__(self, window: MainWindowHostProtocol) -> None:
        super().__init__(window if isinstance(window, QtWidgets.QWidget) else None)
        self.host: MainWindowHostProtocol = window
        self.panel: Any = window.control_panel
        self.runs = cal.build_calibration_matrix()
        meta = {"supervised": True, "planned_run_count": len(self.runs)}
        self.campaign = cal.CalibrationCampaign(self.runs[0].campaign_id, datetime.now(UTC).isoformat(), meta)
        self.next_index, self.state = 0, "ready"
        self.active_run: cal.CalibrationRun | None = None
        self._timing: dict[str, Any] | None = None
        self._original_fields: dict[str, Any] | None = None
        self._device: CT400 | None = None
        self._laser_input: LaserInput | None = None
        self._power_mw: float | None = None
        self._speed_checkpoint_approved: float | None = None
        self._owns_panel = self._stop_requested = self._in_close_deferral = False
        self._closing_or_closed = self._shutdown_requested = self._resume_window_close_on_finish = False
        self._close_guard, self._next_timer = DeferredCloseGuard(self), QTimer(self)
        self._next_timer.setSingleShot(True)
        self._next_timer.timeout.connect(self._dispatch_next)
        self._build_ui()
        self.panel.scan_timing_ready.connect(self._receive_timing)
        self.panel.operation_finished.connect(self._scan_operation_finished)
        self._refresh_controls()

    def _build_ui(self) -> None:
        self.setWindowTitle("CT400 ETA Campaign — Operator Supervised")
        self.setMinimumWidth(700)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, False)
        layout = QtWidgets.QVBoxLayout(self)
        self.notice = QtWidgets.QLabel(
            "PHYSICAL CT400 OPERATION — attended use only. Start explicitly arms a real 18-run campaign via the "
            "normal ScanWorker. No automatic Connect/Disconnect, no automatic speed change, no unattended scheduling. "
            "Stop requests the normal scan cancellation and prevents all later runs."
        )
        self.progress = QtWidgets.QLabel("Not started. 18 planned runs (15 at 10 nm/s; 3 at 5 nm/s).")
        for label in (self.notice, self.progress):
            label.setWordWrap(True)
            layout.addWidget(label)

        form = QtWidgets.QFormLayout()
        default_dir = Path.home() / "Documents" / "IOPanel" / "CT400-ETA-calibration"
        self.export_dir_row = DirectoryBrowseRow(
            initial_path=default_dir, dialog_title="Select CT400 Calibration Output Directory", parent=self
        )
        self.export_directory = self.export_dir_row.line_edit
        form.addRow("Output directory:", self.export_dir_row)
        layout.addLayout(form)

        self.confirm_safe = QtWidgets.QCheckBox(
            "I am present and have independently verified the approved optical safe state, range, power, "
            "connected laser input, detector wiring and laboratory authorization."
        )
        self.confirm_safe.toggled.connect(self._refresh_controls)
        self.confirm_extra = QtWidgets.QCheckBox("DE2–DE4 are connected and approved for case F; otherwise skip F.")
        self.auto_next = QtWidgets.QCheckBox(
            "Automatically continue within an approved speed block (2.5 s between runs)."
        )
        for box in (self.confirm_safe, self.confirm_extra, self.auto_next):
            layout.addWidget(box)

        row, speed_row = QtWidgets.QHBoxLayout(), QtWidgets.QHBoxLayout()
        self.start_button = _btn(row, "Start supervised campaign", self.start_campaign)
        self.continue_button = _btn(row, "Continue next run", self.continue_campaign)
        self.pause_button = _btn(row, "Pause after current run", self._pause)
        self.stop_button = _btn(row, "Stop campaign", self.stop_campaign)
        self.prepare_initial_speed_button = _btn(
            speed_row, "Set next Connect to 10 nm/s", self.prepare_initial_connect_speed
        )
        self.prepare_speed_button = _btn(speed_row, "Set next Connect to 5 nm/s", self.prepare_next_connect_speed)
        self.ack_speed_button = _btn(speed_row, "Confirm reconnected speed + resume", self.acknowledge_speed_checkpoint)
        layout.addLayout(row)
        layout.addLayout(speed_row)
        self.close_button = _btn(layout, "Close", self.close)

    active = property(lambda self: self._owns_panel)
    _close_after_stop = property(
        lambda self: self._close_guard.close_pending,
        lambda self, v: self._close_guard.mark_close_pending() if v else self._close_guard.clear_close_pending(),
    )

    def is_shutdown_requested(self) -> bool:
        local = self._shutdown_requested or self._close_after_stop or self._closing_or_closed
        return bool(local or self.host.is_shutdown_in_progress())

    _is_closing_or_shutting_down = is_shutdown_requested

    def is_physical_ready(self, required_speed: float) -> bool:
        snap = self.host.ct400_connection_snapshot()
        closing, phys = self._is_closing_or_shutting_down(), isinstance(snap.device, CT400)
        sel, dev, inp = self.panel.input_port.currentData(), self._device, self._laser_input
        return ctrl.is_physical_ct400_ready(
            ctrl.PhysicalReadinessCheck(snap, self.panel, required_speed, closing, phys, sel, dev, inp)
        )

    def _validate_preflight(self) -> None:
        cfg = self.host.config.scan_defaults
        closing, safe = self._is_closing_or_shutting_down(), self.confirm_safe.isChecked()
        ready = self.is_physical_ready(self.runs[self.next_index].speed_block_nm_s)
        lo, hi = cfg.min_wavelength_nm, cfg.max_wavelength_nm
        pwr, out, cid = self.panel.get_laser_power_mw(), self.export_directory.text(), self.campaign.campaign_id
        power, _ = ctrl.validate_campaign_preflight(
            ctrl.CampaignPreflightInput(closing, safe, ready, lo, hi, self.runs, pwr, out, cid)
        )
        snap = self.host.ct400_connection_snapshot()
        self._power_mw, self._laser_input = power, snap.connected_laser_input
        self._device = snap.device if isinstance(snap.device, CT400) else None

    def _can_commit_start(self) -> bool:
        spd = self.runs[self.next_index].speed_block_nm_s
        return self._can_act("ready") and self.confirm_safe.isChecked() and self.is_physical_ready(spd)

    def _can_act(self, expected_state: str) -> bool:
        return self.state == expected_state and not self._stop_requested and not self._is_closing_or_shutting_down()

    def _snapshot_panel_fields(self) -> dict[str, Any]:
        p = self.panel
        return {
            "start": p.initial_wl.text(),
            "end": p.final_wl.text(),
            "resolution": p.resolution.text(),
            "speed": p.motor_speed.text(),
            "power": p.laser_power.text(),
            "power_unit": p.power_unit.currentText(),
            "input_port": p.input_port.currentData(),
            "detectors": tuple(p.selected_scan_detectors()),
        }

    def start_campaign(self) -> None:
        if self.state != "ready" or self._is_closing_or_shutting_down():
            return
        try:
            self._validate_preflight()
        except (ValueError, OSError) as exc:
            self._status(f"Preflight blocked: {exc}")
            return
        msg, valid = ctrl.START_CONFIRM_MESSAGE, self._can_commit_start
        if not confirm_guarded_action(self, "Confirm physical CT400 campaign", msg, still_valid=valid, context="start"):
            if shiboken6.isValid(self) and self.state == "ready" and not self._can_commit_start():
                self._status("Campaign start cancelled: shutdown requested or CT400 is no longer ready.")
            return
        self._original_fields = self._snapshot_panel_fields()
        try:
            self.panel.reserve_calibration(self)
            self.host.histogram_control.set_calibration_blocked(True)
        except RuntimeError as exc:
            self._status(f"Unable to reserve CT400: {exc}")
            return
        self._owns_panel = True
        assert self._laser_input is not None
        out_dir, extra = str(Path(self.export_directory.text().strip())), self.confirm_extra.isChecked()
        s = self.campaign.settings
        s["laser_input"], s["entered_power_mw"], s["export_directory"] = self._laser_input.name, self._power_mw, out_dir
        s["case_f_approved"], s["simulated"] = extra, False
        self.state, self._speed_checkpoint_approved = "running", float(self.runs[0].speed_block_nm_s)
        self._refresh_controls()
        self._dispatch_next()

    def _dispatch_next(self) -> None:
        st, own, active, stop = self.state, self._owns_panel, self.active_run is not None, self._stop_requested
        cl, safe, ext = (
            self._is_closing_or_shutting_down(),
            self.confirm_safe.isChecked(),
            self.confirm_extra.isChecked(),
        )
        ctx = ctrl.DispatchContext(
            st, own, active, stop, cl, safe, ext, self.next_index, self.runs, self._speed_checkpoint_approved
        )
        dec = ctrl.evaluate_next_dispatch(ctx, is_physical_ready=self.is_physical_ready)
        if dec.action == "noop":
            return
        if dec.action == "finish":
            assert dec.next_state is not None
            self._finish(dec.next_state, dec.message)
            return
        if dec.action in ("pause", "checkpoint"):
            assert dec.next_state is not None
            self.state = dec.next_state
            if dec.clear_confirm_safe:
                self.confirm_safe.setChecked(False)
            self._status(dec.message)
            self._refresh_controls()
            return
        assert dec.run is not None
        if dec.action == "skip":
            self._record(dec.run, "skipped", None, dec.message)
            if self.state != "failed":
                self.next_index += 1
                QTimer.singleShot(0, self, self._dispatch_next)
            return
        self._start_run(dec.run)

    def _start_run(self, run: cal.CalibrationRun) -> None:
        self.active_run, self._timing, self.state = run, None, "in_run"
        self._refresh_controls()
        try:
            assert self._power_mw is not None and self._laser_input is not None
            self.panel.run_calibration_scan(self, run=run, laser_power_mw=self._power_mw, laser_input=self._laser_input)
        except Exception as exc:  # noqa: BLE001  # Unexpected dispatch failure must not schedule later physical scans.
            if self.panel.scan_thread is not None or self.panel.scanning:
                self._stop_requested, self.state = True, "stopping"
                self.panel.request_cancel_scan()
                self._status(f"Dispatch failed after worker creation; Stop requested: {exc}")
            else:
                self.active_run = self._timing = None
                self._finish("failed", f"Scan dispatch failed before worker ownership: {exc}")

    def _receive_timing(self, summary: object) -> None:
        if self.active_run is None or not isinstance(summary, dict):
            return
        if summary.get("scan_id") == self.active_run.run_id:
            self._timing = dict(summary)
        else:
            self._stop_requested = True
            self._status("Unexpected scan ID received; campaign will halt after worker cleanup")

    def _scan_operation_finished(self) -> None:
        if self.active_run is not None:
            QTimer.singleShot(0, self, self._finalize_active_run)

    def _finalize_active_run(self) -> None:
        run = self.active_run
        if run is None:
            return
        busy = self.panel.scanning or self.panel.scan_thread is not None
        if busy or self.host.ct400_connection_snapshot().operation_state_name != "IDLE":
            self._stop_requested = True
            self._status("Waiting for CT400 worker cleanup/operation ownership")
            QTimer.singleShot(100, self, self._finalize_active_run)
            return
        res = ctrl.classify_run_timing(run.run_id, self._timing)
        self._record(run, res.outcome, self._timing, res.reason)
        self.active_run = self._timing = None
        if self.state == "failed":
            return
        self.next_index += 1
        auto, stop = self.auto_next.isChecked(), self._stop_requested
        tr = ctrl.decide_post_run_transition(
            outcome=res.outcome, reason=res.reason, stop_requested=stop, state=self.state, auto_next=auto
        )
        if tr.action == "finish":
            self._finish(tr.next_state, tr.reason)
            return
        self.state = tr.next_state
        if tr.message:
            self._status(tr.message)
        self._refresh_controls()
        if tr.action == "schedule_next":
            self._next_timer.start(self._INTER_RUN_DELAY_MS)

    def _record(self, run: cal.CalibrationRun, outcome: str, timing: dict[str, Any] | None, reason: str) -> None:
        inp = self._laser_input.name if self._laser_input is not None else None
        spd = self.host.ct400_connection_snapshot().connected_speed_nm_s
        ctx = ctrl.CampaignRecordContext(inp, self._power_mw, spd)
        try:
            row = ctrl.build_campaign_record(run, outcome, timing, reason, ctx)
            cal.append_calibration_record(Path(self.export_directory.text().strip()), self.campaign, row)
        except Exception as exc:
            logger.exception("Supervised CT400 calibration journal failure")
            self._finish("failed", f"Journal write failed; inspect JSONL before any new scan: {exc}")

    def continue_campaign(self) -> None:
        blocked = self.active_run is not None or self._stop_requested or self._is_closing_or_shutting_down()
        if self.state != "paused" or blocked:
            return
        if not self.confirm_safe.isChecked():
            self._status("Reconfirm the approved optical setup before continuing")
            return
        self.state = "running"
        self._dispatch_next()

    def _pause(self) -> None:
        self.state, stop_timer = ctrl.pause_transition(self.state)
        if stop_timer:
            self._next_timer.stop()
        self._status("Campaign paused; current ScanWorker is not interrupted")
        self._refresh_controls()

    def stop_campaign(self) -> None:
        if ctrl.is_stop_ignored_state(self.state):
            return
        self._next_timer.stop()
        self._stop_requested = True
        if self.active_run is not None:
            self.state = "stopping"
            self.panel.request_cancel_scan()
            self._status("Stop requested. Waiting for worker cleanup; no later runs will start.")
            self._refresh_controls()
        else:
            self._finish("stopped")

    def request_shutdown(self) -> None:
        if self._shutdown_requested:
            return
        self._shutdown_requested = True
        self._close_guard.mark_close_pending()
        self._resume_window_close_on_finish = self._owns_panel
        self.stop_campaign()
        if not self._owns_panel and not self._closing_or_closed:
            self.close()

    def _disconnected(self, require_no_recovery: bool) -> bool:
        snap = self.host.ct400_connection_snapshot()
        return ctrl.is_ct400_disconnected_for_speed_change(snap, require_no_recovery_disconnect=require_no_recovery)

    def _prepare_connect_speed(self, spec: ctrl.ConnectSpeedPromptSpec) -> None:
        if not self._can_act(spec.expected_state):
            return
        if not self._disconnected(spec.require_no_recovery_disconnect):
            self._status(spec.not_disconnected_status)
            return
        valid = lambda: self._can_act(spec.expected_state) and self._disconnected(spec.require_no_recovery_disconnect)
        if confirm_guarded_action(self, spec.modal_title, spec.modal_message, still_valid=valid, context=spec.context):
            self.host.set_ct400_next_connect_speed_override(spec.target_speed_nm_s)
            self._status(spec.configured_status)

    def prepare_initial_connect_speed(self) -> None:
        self._prepare_connect_speed(ctrl.INITIAL_CONNECT_SPEED_SPEC)

    def prepare_next_connect_speed(self) -> None:
        self._prepare_connect_speed(ctrl.CHECKPOINT_CONNECT_SPEED_SPEC)

    def acknowledge_speed_checkpoint(self) -> None:
        if not self._can_act("checkpoint"):
            return
        if not self.confirm_safe.isChecked():
            self._status("Fresh operator optical safety confirmation required for the new speed block")
            return
        spd = self.runs[self.next_index].speed_block_nm_s
        if not self.is_physical_ready(spd):
            self._status("Not ready: ordinary Connect must succeed at the new configured speed and same input")
            return
        valid = lambda: self._can_act("checkpoint") and self.confirm_safe.isChecked() and self.is_physical_ready(spd)
        msg = ctrl.format_checkpoint_approval_message(spd)
        if confirm_guarded_action(self, "Approve reconnected speed block", msg, still_valid=valid, context="ack_speed"):
            self._speed_checkpoint_approved, self.state = spd, "running"
            self._dispatch_next()

    def _finish(self, state: str, reason: str = "") -> None:
        self._next_timer.stop()
        self.state = state
        if self._owns_panel and self.panel.scan_thread is None and not self.panel.scanning:
            try:
                self.panel.release_calibration(self)
            except RuntimeError:
                logger.exception("Unable to release CT400 calibration scan reservation")
                self._status("CT400 calibration reservation release failed; shutdown deferred.")
                return
            self.host.histogram_control.set_calibration_blocked(False)
            self._owns_panel = False
            self._restore_fields()
        if not self._owns_panel:
            self.active_run = self._timing = None
            self._clear_next_connect_speed_override()
        rec, tot, out = self.next_index, len(self.runs), self.export_directory.text()
        msg = ctrl.format_campaign_finish_summary(
            state=state, recorded_count=rec, total_runs=tot, reason=reason, export_directory=out
        )
        self._status(msg)
        self._refresh_controls()
        can_close = self._close_guard.close_pending and not self._owns_panel and not self._closing_or_closed
        if can_close and not self._in_close_deferral:
            self._close_guard.clear_close_pending()
            self.close()
        if self._resume_window_close_on_finish and not self._owns_panel:
            self._resume_window_close_on_finish = False
            self.host.request_deferred_close()

    def _restore_fields(self) -> None:
        f, p = self._original_fields, self.panel
        if f is None:
            return
        for widget, key in ((p.initial_wl, "start"), (p.final_wl, "end"), (p.resolution, "resolution")):
            widget.setText(f[key])
        p.motor_speed.setText(str(p.connected_speed_nm_s) if p.connected_speed_nm_s is not None else f["speed"])
        p.set_laser_power_input(f["power"], f["power_unit"])
        if (idx := p.input_port.findData(f["input_port"])) >= 0:
            p.input_port.setCurrentIndex(idx)
        for detector, checkbox in p.scan_detector_cbs.items():
            checkbox.setChecked(detector in f["detectors"])

    def _status(self, message: str) -> None:
        self.progress.setText(message)
        logger.info("CT400 calibration: %s", message)

    def _refresh_controls(self, *_args: object) -> None:
        closing, safe = self._is_closing_or_shutting_down(), self.confirm_safe.isChecked()
        avail = ctrl.compute_campaign_controls(state=self.state, closing=closing, confirm_safe=safe)
        for name, enabled in avail.as_widget_flags():
            getattr(self, name).setEnabled(enabled)

    def _defer_close_for_owned_panel(self) -> bool:
        if not self._owns_panel:
            return False
        self._close_guard.mark_close_pending()
        self._in_close_deferral = True
        try:
            self.stop_campaign()
        finally:
            self._in_close_deferral = False
        return self._owns_panel

    def _clear_next_connect_speed_override(self) -> None:
        self.host.set_ct400_next_connect_speed_override(None)

    def _finalize_dialog_teardown(self) -> None:
        self._close_guard.clear_close_pending()
        self._next_timer.stop()
        self._clear_next_connect_speed_override()
        self._closing_or_closed = True

    @override
    def reject(self) -> None:
        if not self._defer_close_for_owned_panel():
            self._finalize_dialog_teardown()
            super().reject()

    @override
    def done(self, result: int) -> None:
        if not self._defer_close_for_owned_panel():
            self._finalize_dialog_teardown()
            super().done(result)

    @override
    def closeEvent(self, event: QCloseEvent) -> None:
        def _begin_close() -> None:
            self._defer_close_for_owned_panel()

        if self._close_guard.handle_close_event(
            event, is_ready_to_close=lambda: not self._owns_panel, begin_shutdown=_begin_close
        ):
            self._finalize_dialog_teardown()
            super().closeEvent(event)
