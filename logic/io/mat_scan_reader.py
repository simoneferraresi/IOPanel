"""Hardened zero-SciPy MAT-v5 fast-path scan reader with transparent lazy SciPy fallback."""

from __future__ import annotations

import io
import math
import struct
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

from hardware.ct400_types import Detector
from logic.io.mat_security import (
    MAT_MI_MATRIX,
    MatStreamInspection,
    MatV5AllowedElement,
    check_mat_detector_cardinality,
    inspect_mat_stream,
)
from logic.io.schemas import (
    MAT_ALLOWED_FIELDS,
    MAT_REQUIRED_FIELDS,
    MAT_TRACE_KEYS,
    ScanImportError,
    ScanImportLimits,
    freeze_float64_array,
    parse_finite_float_text,
    parse_optional_finite_float_text,
    parse_scan_metadata,
    validate_wavelength_vector,
)

_MAT_V5_NUMERIC_MDTYPE_MAP: dict[int, tuple[str, int]] = {
    1: ("i1", 1),  # miINT8
    2: ("u1", 1),  # miUINT8
    3: ("i2", 2),  # miINT16
    4: ("u2", 2),  # miUINT16
    5: ("i4", 4),  # miINT32
    6: ("u4", 4),  # miUINT32
    7: ("f4", 4),  # miSINGLE
    9: ("f8", 8),  # miDOUBLE
    12: ("i8", 8),  # miINT64
    13: ("u8", 8),  # miUINT64
}

_FALLBACK_TO_SCIPY = object()


def decode_mat_string(value: Any, name: str, *, strip: bool = True) -> str:
    """Decode a MAT scalar string/char array to a plain Python ``str``."""
    array = np.asarray(value)
    if array.size == 0 and array.dtype.kind in {"U", "S"}:
        return ""
    if array.size == 1:
        scalar = array.reshape(-1)[0]
        if isinstance(scalar, (bytes, np.bytes_)):
            text = bytes(scalar).decode("utf-8")
            return text.strip() if strip else text
        if isinstance(scalar, (str, np.str_)):
            text = str(scalar)
            return text.strip() if strip else text
    raise ScanImportError(f"MAT field '{name}' must be a scalar string.")


def decode_mat_vector(value: Any, name: str, *, integer: bool = False) -> np.ndarray:
    """Validate and flatten a real 1D/row/column MAT numeric vector."""
    array = np.asarray(value)
    if np.iscomplexobj(array):
        raise ScanImportError(f"MAT field '{name}' must contain real numeric values.")
    if array.ndim not in (1, 2) or (array.ndim == 2 and min(array.shape) != 1):
        raise ScanImportError(f"MAT field '{name}' must be a vector, got shape {array.shape}.")
    try:
        values = np.asarray(array.reshape(-1), dtype=float)
    except (TypeError, ValueError) as error:
        raise ScanImportError(f"MAT field '{name}' must contain numeric values.") from error
    if integer and (not np.all(np.isfinite(values)) or not np.all(values == np.floor(values))):
        raise ScanImportError(f"MAT field '{name}' must contain finite integers.")
    return values.astype(int) if integer else values


@dataclass(frozen=True, slots=True)
class MatDecodeHooks:
    """Injectable decoding hooks preserving dynamic monkeypatch seams on logic.scan_import."""

    vector_decoder: Callable[..., np.ndarray] = decode_mat_vector
    string_decoder: Callable[..., str] = decode_mat_string
    metadata_parser: Callable[..., dict[str, Any]] = parse_scan_metadata


DEFAULT_MAT_DECODE_HOOKS = MatDecodeHooks()


def _scalar_int(value: Any, name: str) -> int:
    arr = np.asarray(value)
    if np.iscomplexobj(arr):
        raise ScanImportError(f"MAT field '{name}' must be a real finite integer.")
    if arr.size != 1:
        raise ScanImportError(f"MAT field '{name}' must be scalar.")
    number = float(arr.reshape(-1)[0])
    if not math.isfinite(number) or number != math.floor(number):
        raise ScanImportError(f"MAT field '{name}' must be a finite integer.")
    return int(number)


def _scalar_number(value: Any, name: str) -> float:
    arr = np.asarray(value)
    if np.iscomplexobj(arr):
        raise ScanImportError(f"MAT field '{name}' must be a real number.")
    if arr.size != 1:
        raise ScanImportError(f"MAT field '{name}' must be scalar.")
    return parse_finite_float_text(str(arr.reshape(-1)[0]), name)


def _mat_string_or_number(value: Any, name: str, string_decoder: Callable[..., str]) -> str:
    try:
        return string_decoder(value, name)
    except ScanImportError:
        return str(_scalar_number(value, name))


def _mat_optional_number_text(value: Any, name: str, string_decoder: Callable[..., str]) -> str | None:
    try:
        text = string_decoder(value, name)
    except ScanImportError as exc:
        arr = np.asarray(value)
        if arr.size != 1:
            raise ScanImportError(f"MAT field '{name}' must be scalar.") from exc
        text = str(arr.reshape(-1)[0])
    parsed = parse_optional_finite_float_text(text, name)
    return None if parsed is None else repr(parsed)


def _decode_v5_utf8_char(raw_bytes: bytes, target_cols: int) -> Any:
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return _FALLBACK_TO_SCIPY
    utf16_units = len(text.encode("utf-16-le")) // 2
    if len(text) == target_cols or utf16_units == target_cols:
        return np.array([text])
    return _FALLBACK_TO_SCIPY


def _decode_v5_utf16_char(elem: MatV5AllowedElement, raw_bytes: bytes, element_count: int, target_cols: int) -> Any:
    if elem.data_nbytes != element_count * 2:
        return _FALLBACK_TO_SCIPY
    codec = "utf-16-le" if elem.endian == "<" else "utf-16-be"
    try:
        text = raw_bytes.decode(codec)
    except UnicodeDecodeError:
        return _FALLBACK_TO_SCIPY
    if len(text) != target_cols:
        return _FALLBACK_TO_SCIPY
    if elem.data_mdtype == 4 and not text.isascii():
        return _FALLBACK_TO_SCIPY
    return np.array([text])


def _decode_v5_char_fast(elem: MatV5AllowedElement, payload_start: int) -> Any:
    """Fast-path decode for mxCHAR_CLASS; returns ``_FALLBACK_TO_SCIPY`` on uncommon encodings."""
    dims = elem.dims
    if len(dims) == 1:
        target_cols = dims[0]
    elif len(dims) == 2:
        target_cols = dims[1]
    else:
        return _FALLBACK_TO_SCIPY
    element_count = math.prod(dims)
    if element_count == 0:
        return np.array([], dtype="<U1") if elem.data_nbytes == 0 else _FALLBACK_TO_SCIPY
    raw_bytes = elem.matrix_body[payload_start : payload_start + elem.data_nbytes]
    if elem.data_mdtype == 16:
        return _decode_v5_utf8_char(raw_bytes, target_cols)
    if elem.data_mdtype in (4, 17):
        return _decode_v5_utf16_char(elem, raw_bytes, element_count, target_cols)
    if elem.data_mdtype == 2 and elem.data_nbytes == element_count and raw_bytes.isascii():
        return np.array([raw_bytes.decode("ascii")])
    return _FALLBACK_TO_SCIPY


def _decode_v5_element_fast(elem: MatV5AllowedElement) -> Any:
    """Decode one validated MAT-v5 element without SciPy, or return ``_FALLBACK_TO_SCIPY``."""
    payload_start = elem.data_offset + 4 if elem.data_is_small else elem.data_offset + 8
    if elem.mclass == 4:
        return _decode_v5_char_fast(elem, payload_start)
    mdtype_spec = _MAT_V5_NUMERIC_MDTYPE_MAP.get(elem.data_mdtype)
    if mdtype_spec is None:
        return _FALLBACK_TO_SCIPY
    dtype_code, itemsize = mdtype_spec
    element_count = math.prod(elem.dims)
    expected_nbytes = element_count * itemsize
    if elem.data_nbytes != expected_nbytes:
        raise ScanImportError(
            f"MAT field '{elem.name}' data length mismatch: expected {expected_nbytes} bytes, got {elem.data_nbytes}."
        )
    arr = np.frombuffer(
        elem.matrix_body,
        dtype=np.dtype(f"{elem.endian}{dtype_code}"),
        count=element_count,
        offset=payload_start,
    )
    return arr.reshape(elem.dims, order="F")


def _load_v5_fallback_elements(
    header_bytes: bytes,
    fallback_elements: list[MatV5AllowedElement],
) -> dict[str, Any]:
    """Transparently delegate only non-fast-path MAT-v5 elements to lazy scipy.io.loadmat."""
    from scipy.io import loadmat

    chunks = [header_bytes]
    names: list[str] = []
    for elem in fallback_elements:
        chunks.append(struct.pack(f"{elem.endian}II", MAT_MI_MATRIX, len(elem.matrix_body)))
        chunks.append(elem.matrix_body)
        names.append(elem.name)
    loaded: dict[str, Any] = loadmat(
        io.BytesIO(b"".join(chunks)),
        variable_names=sorted(names),
        squeeze_me=False,
        chars_as_strings=True,
    )
    return {name: loaded[name] for name in names if name in loaded}


def _materialize_mat_fields(path: Path, inspection: MatStreamInspection) -> dict[str, Any]:
    """Decode all allowed fields from MAT-v5 fast path (+ lazy SciPy fallback) or MAT-v4."""
    if inspection.version == 4:
        from scipy.io import loadmat

        return loadmat(
            path,
            variable_names=list(inspection.found_allowed_names),
            squeeze_me=False,
            chars_as_strings=True,
        )

    decoded: dict[str, Any] = {}
    fallback_elements: list[MatV5AllowedElement] = []
    v5_elements = inspection.v5_elements
    for name in list(v5_elements):
        elem = v5_elements.pop(name)
        value = _decode_v5_element_fast(elem)
        if value is _FALLBACK_TO_SCIPY:
            fallback_elements.append(elem)
        else:
            decoded[name] = value
    if fallback_elements:
        decoded.update(_load_v5_fallback_elements(inspection.header_bytes, fallback_elements))
    return decoded


def _extract_mat_metadata(raw: dict[str, Any], hooks: MatDecodeHooks) -> dict[str, Any]:
    """Pop and validate schema-v2 MAT metadata fields using the configured hooks."""
    str_dec = hooks.string_decoder
    vec_dec = hooks.vector_decoder
    raw_ids = raw.pop("active_detector_ids")
    check_mat_detector_cardinality("active_detector_ids", int(np.asarray(raw_ids).size))
    raw_mask = raw.pop("active_detector_mask")
    check_mat_detector_cardinality("active_detector_mask", int(np.asarray(raw_mask).size))
    meta: dict[str, str] = {
        "SchemaVersion": str(_scalar_int(raw.pop("schema_version"), "schema_version")),
        "CompletedAtUTC": str_dec(raw.pop("completed_at_utc"), "completed_at_utc"),
        "Resolution(pm)": str(_scalar_int(raw.pop("res_pm"), "res_pm")),
        "Speed(nm/s)": _mat_string_or_number(raw.pop("speed_nms"), "speed_nms", str_dec),
        "LaserPower": (
            f"{_mat_string_or_number(raw.pop('lp_set'), 'lp_set', str_dec)} {str_dec(raw.pop('lp_unit'), 'lp_unit')}"
        ),
        "Input": str_dec(raw.pop("laser_input"), "laser_input"),
        "ActiveDetectorCount": str(_scalar_int(raw.pop("active_detector_count"), "active_detector_count")),
        "ActiveDetectors": ",".join(f"DE_{int(x)}" for x in vec_dec(raw_ids, "active_detector_ids", integer=True)),
        "OpticalDetectorMask(DE1-DE4)": ",".join(
            str(x) for x in vec_dec(raw_mask, "active_detector_mask", integer=True)
        ),
        "Backend": str_dec(raw.pop("backend"), "backend"),
        "Simulated": str(bool(_scalar_int(raw.pop("simulated"), "simulated"))),
        "ResultKind": str_dec(raw.pop("result_kind"), "result_kind"),
        "RawResultCode": str(_scalar_int(raw.pop("raw_result_code"), "raw_result_code")),
        "Comment": str_dec(raw.pop("comment"), "comment", strip=False),
    }
    if "pout_dBm" in raw:
        pout_raw = _mat_optional_number_text(raw.pop("pout_dBm"), "pout_dBm", str_dec)
        if pout_raw is not None:
            meta["Pout(dBm)"] = pout_raw
    if "detector_unit" in raw:
        meta["DetectorUnit"] = str_dec(raw.pop("detector_unit"), "detector_unit")
    if "detector_unit_status" in raw:
        meta["DetectorUnitStatus"] = str_dec(raw.pop("detector_unit_status"), "detector_unit_status")
    return hooks.metadata_parser(meta, comment_is_json=False)


def _extract_mat_traces(
    raw: dict[str, Any],
    *,
    active_detectors: tuple[Detector, ...],
    vector_decoder: Callable[..., np.ndarray],
) -> tuple[np.ndarray, np.ndarray, np.ndarray | None]:
    """Extract immutable float64 wavelength, active detector, and optional output-power arrays."""
    wavelengths = vector_decoder(raw.pop("wl_nm"), "wl_nm")
    frozen_wavelengths = validate_wavelength_vector(wavelengths)
    del wavelengths

    detector_to_slot = {detector: slot for slot, detector in enumerate(active_detectors)}
    frozen_detectors = np.empty((len(active_detectors), frozen_wavelengths.size), dtype=np.float64)
    for det_id, key in enumerate(MAT_TRACE_KEYS, start=1):
        vec = vector_decoder(raw.pop(key), key)
        if vec.size != frozen_wavelengths.size:
            raise ScanImportError("Detector arrays must each contain exactly one sample per wavelength.")
        slot = detector_to_slot.get(Detector(det_id))
        if slot is not None:
            frozen_detectors[slot, :] = vec
        del vec
    frozen_detectors.setflags(write=False)

    frozen_power: np.ndarray | None = None
    if "laser_output_power_dBm" in raw:
        power_vec = vector_decoder(raw.pop("laser_output_power_dBm"), "laser_output_power_dBm")
        if power_vec.size != frozen_wavelengths.size:
            raise ScanImportError("Output power must contain exactly one sample per wavelength.")
        frozen_power = freeze_float64_array(power_vec)
        del power_vec
    raw.clear()
    return frozen_wavelengths, frozen_detectors, frozen_power


def load_mat_scan(
    path: Path,
    *,
    limits: ScanImportLimits,
    hooks: MatDecodeHooks = DEFAULT_MAT_DECODE_HOOKS,
) -> dict[str, Any]:
    """Inspect, pre-filter, and decode a schema-v2 MAT-v4/v5 scan export."""
    inspection = inspect_mat_stream(
        path,
        required_fields=MAT_REQUIRED_FIELDS,
        allowed_fields=MAT_ALLOWED_FIELDS,
        limits=limits,
    )
    raw = _materialize_mat_fields(path, inspection)
    missing = sorted(MAT_REQUIRED_FIELDS - raw.keys())
    if missing:
        raise ScanImportError("Missing required MAT fields: " + ", ".join(missing))
    metadata = _extract_mat_metadata(raw, hooks)
    wavelengths, detectors, power = _extract_mat_traces(
        raw,
        active_detectors=metadata["detectors"],
        vector_decoder=hooks.vector_decoder,
    )
    return {
        **metadata,
        "wavelengths_nm": wavelengths,
        "detector_data": detectors,
        "laser_output_power_dbm": power,
    }
