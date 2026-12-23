"""Operator-gated, stand-alone *read-only* EDFA GPIB commissioning helper.

Normal execution is a dry run: no VISA import, no resource manager, no query.
Physical operation requires two explicit flags and a reviewed local INI file.
Never executes on IOPanel startup; does not open the CT400 or the PM5020.
"""

from __future__ import annotations

import argparse
import configparser
import json
import logging
from pathlib import Path

from hardware.edfa_gpib import EXTENDED_READ_QUERIES
from hardware.edfa_types import EDFAConfiguration, EDFAOpticalPower, EDFATelemetry
from hardware.ipg_ead2kc import IPGEAD2KCGPIB
from logic.config_model import AppConfig

logger = logging.getLogger(__name__)


def read_configuration(path: Path) -> AppConfig:
    parser = configparser.ConfigParser()
    with path.open(encoding="utf-8") as file:
        parser.read_file(file)
    return AppConfig.from_ini_dict({section: dict(parser.items(section)) for section in parser.sections()})


def _power(power: EDFAOpticalPower | None) -> dict[str, str | float] | None:
    if power is None:
        return None
    payload: dict[str, str | float] = {"value": power.value, "unit": power.unit.value}
    if power.raw_negative_offset is not None:
        payload["raw_negative_offset"] = power.raw_negative_offset
    return payload


def summarize_telemetry(report: EDFATelemetry) -> dict[str, object]:
    return {
        "status_raw_word": report.status.raw_word,
        "control_mode": report.status.control_mode.name if report.status.control_mode else None,
        "interlock_open": report.status.interlock_open,
        "overtemperature": report.status.overtemperature,
        "input_power_low": report.status.input_power_low,
        "back_reflection_alarm": report.status.back_reflection_alarm,
        "emission_starting": report.status.emission_starting,
        "three_second_startup": report.status.three_second_startup,
        "output_power": _power(report.output_power),
        "output_power_non_numeric_reply": report.output_power_non_numeric_reply,
        "input_power": _power(report.input_power),
        "minimum_input_power": _power(report.minimum_input_power),
        "power_setpoint": _power(report.power_setpoint),
        "diode_current_a": report.diode_current_a,
        "case_temperature_c": report.case_temperature_c,
        "back_reflection_percent_of_max": report.back_reflection_percent_of_max,
        "captured_utc": report.acquired_at_utc.isoformat(),
        "note": "READ-ONLY OBSERVATIONS; NOT CERTIFICATION OF SAFE EMISSION OR OPTICAL STATE",
    }


def summarize_configuration(report: EDFAConfiguration) -> dict[str, object]:
    return {
        "status_raw_word": report.status.raw_word,
        "control_mode": report.status.control_mode.name if report.status.control_mode else None,
        "power_limit": _power(report.power_limit),
        "diode_current_setpoint_a": report.diode_current_setpoint_a,
        "diode_current_limit_a": report.diode_current_limit_a,
        "gain_setpoint_db": report.gain_setpoint_db,
        "gain_limit_db": report.gain_limit_db,
        "gain_unavailable_reason": None if report.status.agc_available else "AGC capability bit is clear",
        "raw_replies": dict(report.raw_replies),
        "captured_utc": report.acquired_at_utc.isoformat(),
        "note": "UNQUALIFIED NEW PHYSICAL READBACKS UNTIL SEPARATE LAB TEST; NO SAFETY INFERENCE",
    }


def run(
    config: AppConfig,
    *,
    connect_readonly: bool,
    operator_confirmed: bool,
    backend_factory=IPGEAD2KCGPIB,
    extended_configuration: bool = False,
    qualification_query: str | None = None,
) -> dict[str, object]:
    profile = config.instruments
    if qualification_query is not None and qualification_query not in EXTENDED_READ_QUERIES:
        raise ValueError("Only the five audited extended readback commands can be qualified")
    if qualification_query and extended_configuration:
        raise ValueError("Select either one qualification query or the full configuration readback")
    if not connect_readonly and (qualification_query or extended_configuration):
        raise ValueError("Extended readbacks require --connect-readonly and explicit operator confirmation")
    if not connect_readonly:
        return {
            "mode": "dry-run",
            "edfa_backend": profile.edfa_backend,
            "resource_configured": bool(profile.edfa_gpib_resource_name),
            "message": "No VISA resource manager created; no GPIB command sent.",
        }
    if not operator_confirmed:
        raise ValueError("Physical EDFA query requires --operator-confirmed (remote/local state may change)")
    if profile.edfa_backend != "physical":
        raise ValueError("Configure edfa_backend = physical explicitly in a reviewed lab INI")
    if not profile.edfa_gpib_resource_name:
        raise ValueError("Configure the verified EDFA GPIB address; no address discovery is supported")
    device = backend_factory(
        profile.edfa_gpib_resource_name,
        timeout_ms=profile.edfa_gpib_timeout_ms,
        write_termination=profile.edfa_gpib_write_termination,
        read_termination=profile.edfa_gpib_read_termination,
    )
    primary_error: BaseException | None = None
    try:
        device.connect()
        identity = device.identify()
        report = device.read_telemetry()
        result: dict[str, object] = {
            "mode": "physical-readonly",
            "resource": profile.edfa_gpib_resource_name,
            "identity": identity,
            "telemetry": summarize_telemetry(report),
        }
        if qualification_query:
            raw_reply, value, qualification_status = device.read_qualification_query(qualification_query)
            unit = (
                "A"
                if ":CURR:" in qualification_query
                else "dB"
                if ":GAIN:" in qualification_query
                else "dBm"
                if qualification_status.logarithmic_power_units
                else "W"
            )
            result["qualification"] = {
                "command": qualification_query,
                "raw_reply": raw_reply,
                "numeric_value": value,
                "status_raw_word": qualification_status.raw_word,
                "reported_unit": unit,
                "physically_qualified": False,
            }
        elif extended_configuration:
            result["configuration"] = summarize_configuration(device.read_configuration())
        return result
    except BaseException as exc:
        primary_error = exc
        raise
    finally:
        try:
            device.close()
        except Exception as close_exc:
            if primary_error is None:
                raise
            logger.warning("EDFA close failed after %s: %s", type(primary_error).__name__, close_exc)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="IPG EAD-2K-C read-only GPIB validation (default: dry run)")
    parser.add_argument("--config", type=Path, default=Path("config.ini"))
    parser.add_argument("--connect-readonly", action="store_true", help="Explicitly open the configured GPIB device")
    parser.add_argument(
        "--operator-confirmed", action="store_true", help="Confirm supervised physical setup and approval"
    )
    extended = parser.add_mutually_exclusive_group()
    extended.add_argument(
        "--qualification-query",
        choices=sorted(EXTENDED_READ_QUERIES),
        help="ONE unqualified model-specific readback; requires physical flags; no automatic retry",
    )
    extended.add_argument(
        "--extended-configuration",
        action="store_true",
        help="Read all five new configuration queries, only AFTER individual lab qualification",
    )
    arguments = parser.parse_args(argv)
    try:
        result = run(
            read_configuration(arguments.config),
            connect_readonly=arguments.connect_readonly,
            operator_confirmed=arguments.operator_confirmed,
            qualification_query=arguments.qualification_query,
            extended_configuration=arguments.extended_configuration,
        )
    except Exception as exc:  # noqa: BLE001 - CLI must report errors while still closing VISA resources.
        parser.exit(2, f"EDFA read-only probe failed: {type(exc).__name__}: {exc}\n")
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
