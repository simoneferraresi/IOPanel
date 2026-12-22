"""Pure Layer 2A ctypes ABI declarations for Yenista CT400_lib.dll.

Keeps ctypes function-signature setup isolated from driver methods so the
23-symbol vendor ABI can be audited and verified without Qt or hardware I/O.
"""

from __future__ import annotations

from ctypes import POINTER, c_char, c_double, c_int32, c_uint32, c_uint64
from typing import Any

from hardware.ct400_types import CT400InitializationError

CT400_ERROR_BUFFER_SIZE = 1024
CT400_SYNC_PATH_BUFFER_SIZE = 512

# Exact 23-symbol CT400_lib.dll ABI table: (symbol_name, restype, argtypes).
# CT400_SetExternalSynchronization MUST remain 23rd/last so legacy DLL detection
# configures earlier entry points before failing with CT400InitializationError.
CT400_FUNCTION_SIGNATURES: tuple[tuple[str, Any, tuple[Any, ...]], ...] = (
    ("CT400_Init", c_uint64, (POINTER(c_int32),)),
    ("CT400_CheckConnected", c_int32, (c_uint64,)),
    ("CT400_GetNbInputs", c_int32, (c_uint64,)),
    ("CT400_GetNbDetectors", c_int32, (c_uint64,)),
    ("CT400_GetCT400Type", c_int32, (c_uint64,)),
    (
        "CT400_ReadPowerDetectors",
        c_int32,
        (
            c_uint64,
            POINTER(c_double),
            POINTER(c_double),
            POINTER(c_double),
            POINTER(c_double),
            POINTER(c_double),
            POINTER(c_double),
        ),
    ),
    (
        "CT400_SetLaser",
        c_int32,
        (
            c_uint64,
            c_int32,
            c_int32,
            c_int32,
            c_int32,
            c_double,
            c_double,
            c_int32,
        ),
    ),
    (
        "CT400_CmdLaser",
        c_int32,
        (c_uint64, c_int32, c_int32, c_double, c_double),
    ),
    ("CT400_SetSamplingResolution", c_int32, (c_uint64, c_uint32)),
    (
        "CT400_SetDetectorArray",
        c_int32,
        (c_uint64, c_int32, c_int32, c_int32, c_int32),
    ),
    ("CT400_SetBNC", c_int32, (c_uint64, c_int32, c_double, c_double, c_int32)),
    ("CT400_SetScan", c_int32, (c_uint64, c_double, c_double, c_double)),
    ("CT400_ScanStart", c_int32, (c_uint64,)),
    ("CT400_ScanStop", c_int32, (c_uint64,)),
    ("CT400_ScanWaitEnd", c_int32, (c_uint64, c_char * CT400_ERROR_BUFFER_SIZE)),
    (
        "CT400_GetNbDataPoints",
        c_int32,
        (c_uint64, POINTER(c_int32), POINTER(c_int32)),
    ),
    ("CT400_GetNbDataPointsResampled", c_int32, (c_uint64,)),
    (
        "CT400_ScanGetWavelengthResampledArray",
        c_int32,
        (c_uint64, POINTER(c_double), c_int32),
    ),
    (
        "CT400_ScanGetDetectorResampledArray",
        c_int32,
        (c_uint64, c_int32, POINTER(c_double), c_int32),
    ),
    (
        "CT400_ScanGetPowerResampledArray",
        c_int32,
        (c_uint64, POINTER(c_double), c_int32),
    ),
    ("CT400_Close", c_int32, (c_uint64,)),
    (
        "CT400_ScanSaveWavelengthSyncFile",
        c_int32,
        (c_uint64, POINTER(c_char)),
    ),
    ("CT400_SetExternalSynchronization", c_int32, (c_uint64, c_int32)),
)


def configure_ct400_dll_signatures(dll: Any) -> None:
    """Apply ctypes ``restype`` and ``argtypes`` declarations to a CT400 DLL object."""
    for name, restype, argtypes in CT400_FUNCTION_SIGNATURES:
        try:
            func = getattr(dll, name)
        except AttributeError as exc:
            if name == "CT400_SetExternalSynchronization":
                raise CT400InitializationError(
                    "CT400_lib.dll is incompatible: required entry point "
                    "CT400_SetExternalSynchronization is missing. "
                    "Use the laboratory-verified CT400 DLL."
                ) from exc
            raise
        func.restype = restype
        func.argtypes = list(argtypes)
