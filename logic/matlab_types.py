"""Pure MATLAB Engine lifecycle state types with zero Qt or vendor imports."""

from __future__ import annotations

from enum import Enum, auto


class MatlabEngineState(Enum):
    UNAVAILABLE = auto()
    IDLE = auto()
    STARTING = auto()
    READY = auto()
    FAILED = auto()
    SHUTTING_DOWN = auto()
    SHUT_DOWN = auto()
    SHUTDOWN_FAILED = auto()
