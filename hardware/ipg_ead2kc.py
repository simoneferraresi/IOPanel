"""Explicitly opened read-only GPIB/VISA backend for the IPG EAD-2K-C.

Never opens a bus on import/initialization, never searches addresses, and never
sends an emission, reset, mode, gain, power, or current *write* command.
A GPIB session may nonetheless enter remote mode: physical use is operator gated.
"""

from __future__ import annotations

import importlib
import logging
import re
import threading
from collections.abc import Callable
from enum import Enum
from typing import Protocol, Self, override

from hardware.edfa_gpib import EXTENDED_READ_QUERIES, GPIBQuerySession, GPIBReadOnlyReader, parse_status
from hardware.edfa_types import (
    EDFACommunicationError,
    EDFAConfiguration,
    EDFAProtocolError,
    EDFAState,
    EDFAStateError,
    EDFAStatus,
    EDFATelemetry,
)
from hardware.interfaces import AbstractEDFA

logger = logging.getLogger("LabApp.IPGEAD2KC")

GPIB_RESOURCE_PATTERN = r"GPIB(?:0|[1-9][0-9]*)::(?:[1-9]|[12][0-9]|30)::INSTR"
_GPIB_RESOURCE = re.compile(GPIB_RESOURCE_PATTERN)
_REQUIRED_IDENTITY_TOKEN = "EAD-2K-C"
_CONSISTENCY_BITS = (1 << 18) | (1 << 21) | (1 << 22)
_CONFIGURATION_CONSISTENCY_BITS = _CONSISTENCY_BITS | (1 << 0) | (1 << 9) | (1 << 16) | (1 << 20)
_TERMINATIONS = {"none": None, "lf": "\n", "cr": "\r", "crlf": "\r\n"}

# Standard NI-VISA viGpibControlREN operation codes (VISA specification / PyVISA RENLineOperation).
# Kept as pure integer constants so importing this module never eagerly imports pyvisa.
VI_GPIB_REN_DEASSERT_GTL = 2
VI_GPIB_REN_ADDRESS_GTL = 6


class GPIBLocalOnCloseMode(str, Enum):
    """Configurable VISA Go-To-Local (GTL) policy on close() pending Gate Q3-B qualification.

    NONE: Default before lab qualification — do not invoke control_ren() on close.
    ADDRESS_GTL: Issue addressed GTL to this instrument only (VI_GPIB_REN_ADDRESS_GTL = 6),
        leaving the bus-wide REN line untouched (safe on shared GPIB0 Topology 2).
    DEASSERT_GTL: Issue GTL and deassert the REN line (VI_GPIB_REN_DEASSERT_GTL = 2);
        only appropriate when the EDFA is isolated on its own GPIB bus (Topology 1).
    """

    NONE = "none"
    ADDRESS_GTL = "address_gtl"
    DEASSERT_GTL = "deassert_gtl"


_GTL_MODES: dict[str, GPIBLocalOnCloseMode] = {mode.value: mode for mode in GPIBLocalOnCloseMode}
_GTL_VISA_OPERATIONS: dict[GPIBLocalOnCloseMode, int] = {
    GPIBLocalOnCloseMode.ADDRESS_GTL: VI_GPIB_REN_ADDRESS_GTL,
    GPIBLocalOnCloseMode.DEASSERT_GTL: VI_GPIB_REN_DEASSERT_GTL,
}


class VisaSession(GPIBQuerySession, Protocol):
    timeout: int
    write_termination: str | None
    read_termination: str | None

    def close(self) -> None: ...


class VisaResourceManager(Protocol):
    def open_resource(self, resource_name: str) -> VisaSession: ...

    def close(self) -> None: ...


def _default_manager_factory() -> VisaResourceManager:
    """Delay importing PyVISA and selecting the local VISA backend until Connect."""
    try:
        pyvisa = importlib.import_module("pyvisa")
    except ImportError as exc:
        logger.warning("Failed to import PyVISA for EDFA GPIB connection: %s: %s", type(exc).__name__, exc)
        raise EDFACommunicationError(
            f"PyVISA could not be imported ({type(exc).__name__}: {exc}). "
            "Verify PyVISA is installed (or bundled in frozen builds) along with a compatible VISA runtime."
        ) from exc
    try:
        return pyvisa.ResourceManager()
    except Exception as exc:
        logger.warning("Failed to initialize VISA resource manager: %s: %s", type(exc).__name__, exc)
        raise EDFACommunicationError(
            f"Unable to initialize the installed VISA resource manager ({type(exc).__name__}: {exc})"
        ) from exc


class IPGEAD2KCGPIB(AbstractEDFA):
    """An exclusive read-only session with conservative recovery semantics.

    The session owns the manager and instrument handles. All operations are
    serialized. A connection or query failure requires explicit close/reconnect.
    Its state represents communication, not confirmed optical emission state.
    """

    def __init__(
        self,
        resource_name: str,
        *,
        timeout_ms: int = 3000,
        write_termination: str = "none",
        read_termination: str = "none",
        go_to_local_on_close: GPIBLocalOnCloseMode | str = GPIBLocalOnCloseMode.NONE,
        manager_factory: Callable[[], VisaResourceManager] | None = None,
    ) -> None:
        if not isinstance(resource_name, str) or _GPIB_RESOURCE.fullmatch(resource_name) is None:
            raise ValueError("Use one explicit GPIB primary address, for example GPIB0::10::INSTR (not autodiscovery)")
        if type(timeout_ms) is not int or not 100 <= timeout_ms <= 60_000:
            raise ValueError("timeout_ms must be an integer between 100 and 60000")
        if write_termination not in _TERMINATIONS or read_termination not in _TERMINATIONS:
            raise ValueError("GPIB termination must be one of: none, lf, cr, crlf")
        if isinstance(go_to_local_on_close, GPIBLocalOnCloseMode):
            gtl_mode = go_to_local_on_close
        elif isinstance(go_to_local_on_close, str) and go_to_local_on_close in _GTL_MODES:
            gtl_mode = _GTL_MODES[go_to_local_on_close]
        else:
            raise ValueError("go_to_local_on_close must be one of: none, address_gtl, deassert_gtl")
        self.resource_name = resource_name
        self.timeout_ms = timeout_ms
        self.write_termination = write_termination
        self.read_termination = read_termination
        self.go_to_local_on_close = gtl_mode
        self._manager_factory = manager_factory or _default_manager_factory
        self._manager: VisaResourceManager | None = None
        self._session: VisaSession | None = None
        self._identity: str | None = None
        self._last_go_to_local_error: str | None = None
        self._state = EDFAState.DISCONNECTED
        self._lock = threading.RLock()

    @property
    def last_go_to_local_error(self) -> str | None:
        with self._lock:
            return self._last_go_to_local_error

    @property
    @override
    def state(self) -> EDFAState:
        with self._lock:
            return self._state

    @override
    def is_connected(self) -> bool:
        return self.state is not EDFAState.DISCONNECTED

    @override
    def connect(self) -> None:
        """Only caller-triggered connect; the sole initial device query is *IDN?."""
        with self._lock:
            if self._state is not EDFAState.DISCONNECTED:
                raise EDFAStateError("EDFA session is already open or needs explicit recovery")
            try:
                self._manager = self._manager_factory()
                self._session = self._manager.open_resource(self.resource_name)
                self._session.timeout = self.timeout_ms
                self._session.write_termination = _TERMINATIONS[self.write_termination]
                self._session.read_termination = _TERMINATIONS[self.read_termination]
                identity = GPIBReadOnlyReader(self._session).identify()
                if _REQUIRED_IDENTITY_TOKEN.casefold() not in identity.casefold():
                    raise EDFAProtocolError(
                        "GPIB identification does not establish EAD-2K-C identity; "
                        f"received {identity!r} at {self.resource_name!r}. Refusing telemetry."
                    )
                self._identity = identity
                self._last_go_to_local_error = None
                self._state = EDFAState.IDLE
            except Exception as exc:
                problems = self._close_owned_resources(attempt_gtl=False)
                self._state = EDFAState.ERROR if problems else EDFAState.DISCONNECTED
                if problems:
                    exc.add_note("Failed to release one or more VISA resources after unsuccessful connection")
                if isinstance(exc, (EDFAProtocolError, EDFACommunicationError)):
                    raise
                raise EDFACommunicationError(
                    f"Could not establish read-only EDFA GPIB session at {self.resource_name}"
                ) from exc

    @override
    def identify(self) -> str:
        with self._lock:
            self._require_idle()
            assert self._identity is not None
            return self._identity

    @override
    def read_telemetry(self) -> EDFATelemetry:
        with self._lock:
            session = self._require_idle()
            reader = GPIBReadOnlyReader(session)
            try:
                result = reader.read_telemetry()
                # Reject a snapshot if its documented unit/capability flags
                # changed while the sequential responses were being collected.
                # Matching endpoints still cannot establish true atomicity.
                end_status = parse_status(session.query("SOUR:POW:STAT?"))
                if (result.status.raw_word ^ end_status.raw_word) & _CONSISTENCY_BITS:
                    raise EDFAProtocolError(
                        "EDFA power-unit or monitor-capability status changed during a multi-query snapshot"
                    )
                return result
            except Exception as exc:
                self._state = EDFAState.ERROR
                if isinstance(exc, EDFAProtocolError):
                    raise
                raise EDFACommunicationError("EDFA GPIB telemetry read failed; explicit recovery required") from exc

    @override
    def read_configuration(self) -> EDFAConfiguration:
        """Explicit on-demand readback; never part of the telemetry timer."""
        with self._lock:
            session = self._require_idle()
            try:
                report = GPIBReadOnlyReader(session).read_configuration()
                end_status = parse_status(session.query("SOUR:POW:STAT?"))
                if (report.status.raw_word ^ end_status.raw_word) & _CONFIGURATION_CONSISTENCY_BITS:
                    raise EDFAProtocolError("EDFA mode, units or capabilities changed during configuration readback")
                return report
            except Exception as exc:
                self._state = EDFAState.ERROR
                if isinstance(exc, EDFAProtocolError):
                    raise
                raise EDFACommunicationError("EDFA configuration readback failed; explicit recovery required") from exc

    def read_qualification_query(self, command: str) -> tuple[str, float, EDFAStatus]:
        """Single non-mutating manual candidate, for supervised CLI qualification.

        This command cannot be selected by the GUI and cannot be arbitrary SCPI.
        Any unexpected response or communication failure requires close/reconnect.
        """
        if command not in EXTENDED_READ_QUERIES:
            raise EDFAProtocolError(f"Not an approved EDFA qualification query: {command!r}")
        with self._lock:
            session = self._require_idle()
            try:
                start = parse_status(session.query("SOUR:POW:STAT?"))
                if command.startswith("SOUR:GAIN:") and not start.agc_available:
                    raise EDFAProtocolError("AGC capability is not advertised; refusing gain readback")
                result = GPIBReadOnlyReader(session).read_qualification_value(command)
                end = parse_status(session.query("SOUR:POW:STAT?"))
                if (start.raw_word ^ end.raw_word) & _CONFIGURATION_CONSISTENCY_BITS:
                    raise EDFAProtocolError("EDFA mode, units or capabilities changed during qualification readback")
                return (*result, start)
            except Exception as exc:
                self._state = EDFAState.ERROR
                if isinstance(exc, EDFAProtocolError):
                    raise
                raise EDFACommunicationError("EDFA qualification readback failed; explicit recovery required") from exc

    @override
    def close(self) -> None:
        """Release both VISA objects. A failed close leaves an ERROR state."""
        with self._lock:
            if self._state is EDFAState.DISCONNECTED and self._manager is None and self._session is None:
                return
            problems = self._close_owned_resources(attempt_gtl=self._identity is not None)
            if problems:
                self._state = EDFAState.ERROR
                error = EDFACommunicationError("Could not confirm complete VISA resource release")
                for label, problem in problems:
                    error.add_note(f"{label} close: {type(problem).__name__}: {problem}")
                raise error
            self._state = EDFAState.DISCONNECTED
            self._identity = None

    def _require_idle(self) -> VisaSession:
        if self._state is not EDFAState.IDLE or self._session is None:
            raise EDFAStateError(f"EDFA is not ready for queries ({self._state.name.lower()})")
        return self._session

    def _attempt_go_to_local(self, session: VisaSession) -> None:
        """Optionally issue VISA GPIB Go-To-Local before closing the session.

        Never sends SCPI writes and never prevents session or manager release.
        """
        self._last_go_to_local_error = None
        if self.go_to_local_on_close is GPIBLocalOnCloseMode.NONE:
            return
        control_ren = getattr(session, "control_ren", None)
        if not callable(control_ren):
            message = (
                "VISA session does not expose control_ren(); cannot issue "
                f"{self.go_to_local_on_close.value} before close"
            )
            logger.warning(message)
            self._last_go_to_local_error = message
            return
        operation = _GTL_VISA_OPERATIONS[self.go_to_local_on_close]
        try:
            control_ren(operation)
        except Exception as exc:  # noqa: BLE001 - vendor VISA control_ren errors must never block session.close().
            message = f"{type(exc).__name__}: {exc}"
            logger.warning(
                "EDFA GPIB Go-To-Local (%s) failed before close: %s",
                self.go_to_local_on_close.value,
                message,
            )
            self._last_go_to_local_error = message

    def _close_owned_resources(self, *, attempt_gtl: bool = False) -> list[tuple[str, Exception]]:
        problems: list[tuple[str, Exception]] = []
        if self._session is not None:
            if attempt_gtl:
                self._attempt_go_to_local(self._session)
            try:
                self._session.close()
            except Exception as exc:
                logger.exception("EDFA GPIB resource close failed")
                problems.append(("session", exc))
            else:
                self._session = None
        # Preserve the manager while a session remains unclosed. Retrying a
        # session close through an already-disposed manager is not reliable.
        if self._manager is not None and self._session is None:
            try:
                self._manager.close()
            except Exception as exc:
                logger.exception("EDFA VISA resource manager close failed")
                problems.append(("manager", exc))
            else:
                self._manager = None
        return problems

    def __enter__(self) -> Self:
        with self._lock:
            self._require_idle()
            return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()
