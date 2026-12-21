"""Bounded streaming MAT-v4/v5 security inspector with Pass-1 allowed_fields RAM pre-filtering."""

from __future__ import annotations

import math
import struct
import sys
import zlib
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import BinaryIO

from logic.io.schemas import (
    FILE_BUFFER_BYTES,
    MAT_FLOAT64_TRACE_FIELDS,
    ScanImportError,
    ScanImportLimits,
    format_byte_limit,
)

MAT_MIN_HEADER_BYTES = 20
MAT_V5_HEADER_BYTES = 128
MAT_V5_HEADER_PREFIX_BYTES = 4096
MAT_MI_MATRIX = 14
MAT_MI_COMPRESSED = 15
MAT_STREAM_CHUNK_BYTES = 256 * 1024

# mclass -> decoded itemsize: 4=char(U1), 6=double, 7=single, 8/9=int8/uint8(logical), 10/11=i16/u16, 12/13=i32/u32, 14/15=i64/u64.
MAT_V5_ALLOWED_MCLASS_ITEMSIZE: dict[int, int] = {
    4: 4,
    6: 8,
    7: 4,
    8: 1,
    9: 1,
    10: 2,
    11: 2,
    12: 4,
    13: 4,
    14: 8,
    15: 8,
}
MAT_V5_MCLASS_NAMES: dict[int, str] = {1: "cell", 2: "struct", 3: "object", 5: "sparse", 16: "function", 17: "opaque"}
MAT_V5_VALID_DATA_MDTYPES = frozenset({1, 2, 3, 4, 5, 6, 7, 9, 12, 13, 16, 17, 18})
MAT_V5_VALID_CHAR_MDTYPES = frozenset({1, 2, 4, 16, 17, 18})
MAT_V4_P_ITEMSIZE: dict[int, int] = {0: 8, 1: 4, 2: 4, 3: 2, 4: 2, 5: 1}


@dataclass(frozen=True, slots=True)
class MatV5AllowedElement:
    """Validated, pre-filtered uncompressed MAT-v5 miMATRIX payload for an allowed field."""

    name: str
    endian: str
    mclass: int
    is_logical: bool
    dims: tuple[int, ...]
    data_mdtype: int
    data_nbytes: int
    data_is_small: bool
    data_offset: int
    matrix_body: bytes


@dataclass(frozen=True, slots=True)
class MatStreamInspection:
    """Result of bounded single-pass MAT-v4/v5 stream inspection."""

    version: int
    endian: str
    header_bytes: bytes
    found_allowed_names: tuple[str, ...]
    v5_elements: dict[str, MatV5AllowedElement]
    total_uncompressed_bytes: int
    allowed_array_bytes: int


@dataclass(frozen=True, slots=True)
class _MatV4VarHeader:
    mrows: int
    ncols: int
    imagf: int
    namlen: int
    itemsize: int
    t_digit: int


@dataclass(slots=True)
class _MatV5ScanState:
    endian: str
    budget: int
    limit_message: str
    allowed_fields: set[str] | frozenset[str]
    total_bytes: int = 0
    allowed_array_bytes: int = 0
    kept_by_name: dict[str, MatV5AllowedElement] = field(default_factory=dict)


@dataclass(slots=True)
class _CompressedV5Buffer:
    prefix: bytearray = field(default_factory=bytearray)
    kept_chunks: list[bytes] | None = field(default_factory=list)
    kept_bytes: int = 0
    max_needed: int | None = None
    classified: bool = False


def check_mat_detector_cardinality(name_str: str, element_count: int) -> None:
    """Reject oversized detector ID/mask vectors before array materialization or stringification."""
    if name_str == "active_detector_ids" and element_count > 4:
        raise ScanImportError("Active detector count does not match the detector identity list.")
    if name_str == "active_detector_mask" and element_count != 4:
        raise ScanImportError("Optical detector mask must contain four 0/1 values.")


def check_mat_char_shape(name_str: str, shape: tuple[int, ...]) -> None:
    """Reject multi-row mxCHAR_CLASS arrays so chars_as_strings=True cannot allocate N string rows."""
    if len(shape) >= 2 and math.prod(int(dim) for dim in shape[:-1]) > 1:
        raise ScanImportError(f"MAT field '{name_str}' must be a scalar string.")


def _check_mat_v5_subelement_bounds(offset: int, sub_nbytes: int, is_small: bool, matrix_total_bytes: int) -> None:
    if (offset + 8 if is_small else offset + 8 + sub_nbytes) > matrix_total_bytes:
        raise ScanImportError("MAT file is truncated inside a variable element.")


def _read_exact(stream: BinaryIO, count: int) -> bytes:
    data = stream.read(count)
    if len(data) < count:
        raise ScanImportError("MAT file is truncated.")
    return data


def read_mat_v5_subelement_tag(buf: bytes | bytearray | memoryview, offset: int, endian: str) -> tuple[int, int, bool]:
    """Read a MAT-v5 subelement tag (regular or Small Data Element) -> (mdtype, nbytes, is_small)."""
    if offset + 8 > len(buf):
        raise ScanImportError("MAT file is truncated inside a variable header.")
    tag_word, second_word = struct.unpack_from(f"{endian}II", buf, offset)
    if (tag_word >> 16) != 0:
        sub_nbytes = (tag_word >> 16) & 0xFFFF
        sub_mdtype = tag_word & 0xFFFF
        if sub_nbytes > 4:
            raise ScanImportError("MAT file contains an invalid small data element.")
        return sub_mdtype, sub_nbytes, True
    return tag_word, second_word, False


def read_mat_v5_subelement(
    buf: bytes | bytearray | memoryview, offset: int, endian: str
) -> tuple[int, int, bytes, int]:
    """Read one MAT-v5 subelement (regular or Small Data Element) from ``buf`` at ``offset``."""
    sub_mdtype, sub_nbytes, is_small = read_mat_v5_subelement_tag(buf, offset, endian)
    if is_small:
        return sub_mdtype, sub_nbytes, bytes(buf[offset + 4 : offset + 4 + sub_nbytes]), offset + 8
    padded = ((sub_nbytes + 7) // 8) * 8
    payload_start = offset + 8
    payload_end = payload_start + sub_nbytes
    if payload_end > len(buf):
        raise ScanImportError("MAT file is truncated inside a variable header.")
    return sub_mdtype, sub_nbytes, bytes(buf[payload_start:payload_end]), payload_start + padded


def _slice_mat_v5_matrix_view(
    prefix: bytes | bytearray, endian: str, *, expect_inner_tag: bool, element_total_bytes: int
) -> tuple[memoryview, int]:
    if expect_inner_tag:
        if len(prefix) < 8 or element_total_bytes < 8:
            raise ScanImportError("MAT file is truncated inside a compressed variable.")
        inner_type, inner_num_bytes = struct.unpack_from(f"{endian}II", prefix, 0)
        if (inner_type >> 16) != 0 or inner_type != MAT_MI_MATRIX or inner_num_bytes == 0:
            raise ScanImportError("Compressed MAT entry does not contain a valid miMATRIX element.")
        matrix_total_bytes = min(element_total_bytes - 8, inner_num_bytes)
        return memoryview(prefix)[8 : 8 + min(len(prefix) - 8, matrix_total_bytes)], matrix_total_bytes
    return memoryview(prefix)[: min(len(prefix), element_total_bytes)], element_total_bytes


def _parse_v5_subelements_1_to_3(
    view: memoryview, endian: str, *, matrix_total_bytes: int, check_bounds: bool
) -> tuple[int, bool, bool, tuple[int, ...], str | None, int]:
    offset = 0
    flags_mdtype, flags_nbytes, flags_is_small = read_mat_v5_subelement_tag(view, offset, endian)
    if check_bounds:
        _check_mat_v5_subelement_bounds(offset, flags_nbytes, flags_is_small, matrix_total_bytes)
    if flags_mdtype != 6 or flags_nbytes != 8:
        raise ScanImportError("MAT variable contains an invalid array_flags subelement.")
    _, _, flags_payload, offset = read_mat_v5_subelement(view, offset, endian)
    flags_class, _nzmax = struct.unpack(f"{endian}2I", flags_payload)
    mclass, is_logical, is_complex = flags_class & 0xFF, bool(flags_class & 0x0200), bool(flags_class & 0x0800)

    dims_mdtype, dims_nbytes, dims_is_small = read_mat_v5_subelement_tag(view, offset, endian)
    if check_bounds:
        _check_mat_v5_subelement_bounds(offset, dims_nbytes, dims_is_small, matrix_total_bytes)
    if dims_mdtype != 5 or dims_nbytes % 4 != 0:
        raise ScanImportError("MAT variable contains an invalid dimensions subelement.")
    if dims_nbytes > 1024:
        raise ScanImportError("MAT variable declares too many dimensions.")
    _, _, dims_payload, offset = read_mat_v5_subelement(view, offset, endian)
    dim_count = dims_nbytes // 4
    dims = struct.unpack(f"{endian}{dim_count}i", dims_payload) if dim_count else ()

    name_mdtype, name_nbytes, name_is_small = read_mat_v5_subelement_tag(view, offset, endian)
    if check_bounds:
        _check_mat_v5_subelement_bounds(offset, name_nbytes, name_is_small, matrix_total_bytes)
    if name_mdtype not in (1, 16):
        raise ScanImportError("MAT variable contains an invalid name subelement.")
    if name_nbytes > 256:
        return mclass, is_logical, is_complex, dims, None, offset
    _, _, name_payload, offset = read_mat_v5_subelement(view, offset, endian)
    return mclass, is_logical, is_complex, dims, name_payload.decode("latin1"), offset


def _compute_v5_field_bytes(
    name_str: str, *, mclass: int, dims: tuple[int, ...], data_mdtype: int, data_nbytes: int, itemsize: int
) -> int:
    element_count = math.prod(dims)
    decoded_itemsize = max(itemsize, 8) if name_str in MAT_FLOAT64_TRACE_FIELDS else itemsize
    if mclass == 4:
        check_mat_char_shape(name_str, dims)
        if data_mdtype not in MAT_V5_VALID_CHAR_MDTYPES:
            raise ScanImportError(f"MAT field '{name_str}' has unsupported element data type {data_mdtype}.")
        if data_mdtype in (1, 2, 16):
            data_decoded_char_bytes = data_nbytes * 4
        elif data_mdtype in (4, 17):
            data_decoded_char_bytes = ((data_nbytes + 1) // 2) * 4
        else:
            data_decoded_char_bytes = data_nbytes
        return max(element_count * decoded_itemsize, data_decoded_char_bytes)
    if data_mdtype not in MAT_V5_VALID_DATA_MDTYPES:
        raise ScanImportError(f"MAT field '{name_str}' has unsupported element data type {data_mdtype}.")
    return element_count * decoded_itemsize


def _validate_allowed_v5_metadata(name_str: str, *, mclass: int, is_complex: bool, dims: tuple[int, ...]) -> int:
    itemsize = MAT_V5_ALLOWED_MCLASS_ITEMSIZE.get(mclass)
    if itemsize is None:
        class_label = MAT_V5_MCLASS_NAMES.get(mclass, f"code {mclass}")
        raise ScanImportError(f"MAT field '{name_str}' has unsupported MATLAB class '{class_label}'.")
    if is_complex:
        raise ScanImportError(f"MAT field '{name_str}' must contain real numeric values.")
    if not dims:
        raise ScanImportError(f"MAT field '{name_str}' declares empty dimensions.")
    if any(dim < 0 for dim in dims):
        raise ScanImportError(f"MAT field '{name_str}' declares negative dimensions.")
    check_mat_detector_cardinality(name_str, math.prod(dims))
    return itemsize


def _inspect_mat_v5_prefix(
    prefix: bytes | bytearray,
    state: _MatV5ScanState,
    *,
    expect_inner_tag: bool,
    element_total_bytes: int,
    check_bounds: bool,
) -> tuple[MatV5AllowedElement, int, int] | None:
    """Validate MAT-v5 prefix; return ``(template_element, matrix_total_bytes, field_bytes)`` or None."""
    view, matrix_total_bytes = _slice_mat_v5_matrix_view(
        prefix, state.endian, expect_inner_tag=expect_inner_tag, element_total_bytes=element_total_bytes
    )
    mclass, is_logical, is_complex, dims, name_str, data_offset = _parse_v5_subelements_1_to_3(
        view, state.endian, matrix_total_bytes=matrix_total_bytes, check_bounds=check_bounds
    )
    if name_str is None or name_str not in state.allowed_fields:
        return None
    itemsize = _validate_allowed_v5_metadata(name_str, mclass=mclass, is_complex=is_complex, dims=dims)
    data_mdtype, data_nbytes, data_is_small = read_mat_v5_subelement_tag(view, data_offset, state.endian)
    if check_bounds:
        _check_mat_v5_subelement_bounds(data_offset, data_nbytes, data_is_small, matrix_total_bytes)
    field_bytes = _compute_v5_field_bytes(
        name_str, mclass=mclass, dims=dims, data_mdtype=data_mdtype, data_nbytes=data_nbytes, itemsize=itemsize
    )
    if state.allowed_array_bytes + field_bytes > state.budget:
        raise ScanImportError(state.limit_message)
    template = MatV5AllowedElement(
        name_str, state.endian, mclass, is_logical, dims, data_mdtype, data_nbytes, data_is_small, data_offset, b""
    )
    return template, matrix_total_bytes, field_bytes


def _extract_matrix_body(chunks: list[bytes], *, skip_bytes: int, length: int) -> bytes:
    if len(chunks) == 1:
        return chunks[0][skip_bytes : skip_bytes + length]
    if skip_bytes and len(chunks[0]) >= skip_bytes:
        joined = b"".join((memoryview(chunks[0])[skip_bytes:], *chunks[1:]))
        return joined if len(joined) == length else joined[:length]
    return b"".join(chunks)[skip_bytes : skip_bytes + length]


def _try_early_classify_compressed(prefix: bytearray, state: _MatV5ScanState) -> int | None:
    inner_type, inner_num_bytes = struct.unpack_from(f"{state.endian}II", prefix, 0)
    if (inner_type >> 16) != 0 or inner_type != MAT_MI_MATRIX or inner_num_bytes == 0:
        raise ScanImportError("Compressed MAT entry does not contain a valid miMATRIX element.")
    parsed = _inspect_mat_v5_prefix(
        prefix, state, expect_inner_tag=True, element_total_bytes=8 + inner_num_bytes, check_bounds=False
    )
    return None if parsed is None else 8 + inner_num_bytes


def _account_decompressed_chunk(
    out: bytes, state: _MatV5ScanState, buf: _CompressedV5Buffer, *, allow_classify: bool = True
) -> None:
    state.total_bytes += len(out)
    if state.total_bytes > state.budget:
        raise ScanImportError(state.limit_message)
    if not out:
        return
    if len(buf.prefix) < MAT_V5_HEADER_PREFIX_BYTES:
        buf.prefix.extend(out[: MAT_V5_HEADER_PREFIX_BYTES - len(buf.prefix)])
    if allow_classify and not buf.classified and len(buf.prefix) >= MAT_V5_HEADER_PREFIX_BYTES:
        buf.classified = True
        buf.max_needed = _try_early_classify_compressed(buf.prefix, state)
        if buf.max_needed is None:
            buf.kept_chunks = None
            return
    if buf.kept_chunks is None:
        return
    if buf.max_needed is not None:
        remaining = buf.max_needed - buf.kept_bytes
        if remaining <= 0:
            return
        if len(out) > remaining:
            out = out[:remaining]
    buf.kept_chunks.append(out)
    buf.kept_bytes += len(out)


def _read_compressed_v5_element(stream: BinaryIO, num_bytes: int, next_pos: int, state: _MatV5ScanState) -> None:
    """Stream-decompress a MAT-v5 miCOMPRESSED entry, buffering payload ONLY for allowed fields."""
    decompressor = zlib.decompressobj()
    bytes_left, elem_bytes = num_bytes, 0
    buf = _CompressedV5Buffer()
    try:
        while bytes_left > 0 and not decompressor.eof:
            chunk = stream.read(min(MAT_STREAM_CHUNK_BYTES, bytes_left))
            if not chunk:
                raise ScanImportError("MAT file is truncated inside a compressed variable.")
            bytes_left -= len(chunk)
            pending = chunk
            while pending and not decompressor.eof:
                remaining_budget = state.budget - state.total_bytes
                out = decompressor.decompress(pending, min(MAT_STREAM_CHUNK_BYTES, remaining_budget + 1))
                elem_bytes += len(out)
                _account_decompressed_chunk(out, state, buf)
                pending = decompressor.unconsumed_tail
        flushed = decompressor.flush()
    except zlib.error as error:
        raise ScanImportError(f"Corrupted compressed MAT stream: {error}") from error
    stream.seek(next_pos)
    elem_bytes += len(flushed)
    _account_decompressed_chunk(flushed, state, buf, allow_classify=False)

    parsed = _inspect_mat_v5_prefix(
        buf.prefix, state, expect_inner_tag=True, element_total_bytes=elem_bytes, check_bounds=True
    )
    if parsed is None:
        return
    assert buf.kept_chunks is not None
    template, matrix_total_bytes, field_bytes = parsed
    matrix_body = _extract_matrix_body(buf.kept_chunks, skip_bytes=8, length=matrix_total_bytes)
    buf.kept_chunks.clear()
    state.allowed_array_bytes += field_bytes
    state.kept_by_name[template.name] = replace(template, matrix_body=matrix_body)


def _read_uncompressed_v5_element(stream: BinaryIO, num_bytes: int, next_pos: int, state: _MatV5ScanState) -> None:
    """Inspect a MAT-v5 miMATRIX prefix first and seek past unallowed entries without payload reads."""
    state.total_bytes += num_bytes
    if state.total_bytes > state.budget:
        raise ScanImportError(state.limit_message)
    prefix_len = min(num_bytes, MAT_V5_HEADER_PREFIX_BYTES)
    prefix = _read_exact(stream, prefix_len)
    parsed = _inspect_mat_v5_prefix(
        prefix, state, expect_inner_tag=False, element_total_bytes=num_bytes, check_bounds=True
    )
    if parsed is None:
        stream.seek(next_pos)
        return
    template, _matrix_total_bytes, field_bytes = parsed
    matrix_body = prefix if num_bytes <= prefix_len else prefix + _read_exact(stream, num_bytes - prefix_len)
    stream.seek(next_pos)
    state.allowed_array_bytes += field_bytes
    state.kept_by_name[template.name] = replace(template, matrix_body=matrix_body)


def _guess_mat_v4_endian(stream: BinaryIO) -> str:
    stream.seek(0)
    mopt_native = struct.unpack("=i", stream.read(4))[0]
    if mopt_native == 0:
        return "<"
    if mopt_native < 0 or mopt_native > 5000:
        return ">" if sys.byteorder == "little" else "<"
    return "<" if sys.byteorder == "little" else ">"


def _validate_mat_v4_header(hdr20: bytes, endian: str) -> _MatV4VarHeader:
    mopt, mrows, ncols, imagf, namlen = struct.unpack(f"{endian}5i", hdr20)
    if mopt < 0 or mopt >= 2000:
        raise ScanImportError(f"Unsupported MAT-v4 mopt header value {mopt}.")
    if (mopt // 100) % 10 != 0:
        raise ScanImportError(f"Invalid MAT-v4 mopt header value {mopt}.")
    p_digit = (mopt // 10) % 10
    itemsize = MAT_V4_P_ITEMSIZE.get(p_digit)
    if itemsize is None:
        raise ScanImportError(f"Unsupported MAT-v4 data type code {p_digit}.")
    t_digit = mopt % 10
    if t_digit not in (0, 1, 2):
        raise ScanImportError(f"Unsupported MAT-v4 matrix class code {t_digit}.")
    if imagf not in (0, 1):
        raise ScanImportError(f"Invalid MAT-v4 imagf flag {imagf}.")
    if mrows < 0 or ncols < 0:
        raise ScanImportError("MAT-v4 variable declares negative dimensions.")
    if namlen < 0:
        raise ScanImportError("MAT-v4 variable declares negative name length.")
    return _MatV4VarHeader(int(mrows), int(ncols), int(imagf), int(namlen), itemsize, int(t_digit))


def _validate_mat_v4_allowed_var(
    name_str: str, hdr: _MatV4VarHeader, *, budget: int, limit_message: str, allowed_decoded_bytes: int
) -> int:
    if hdr.t_digit == 2:
        raise ScanImportError(f"MAT field '{name_str}' has unsupported data class 'sparse'.")
    if hdr.imagf == 1:
        raise ScanImportError(f"MAT field '{name_str}' must contain real numeric values.")
    if hdr.t_digit == 1:
        check_mat_char_shape(name_str, (hdr.mrows, hdr.ncols))
    element_count = hdr.mrows * hdr.ncols
    check_mat_detector_cardinality(name_str, element_count)
    base_itemsize = 4 if hdr.t_digit == 1 else hdr.itemsize
    decoded_itemsize = max(base_itemsize, 8) if name_str in MAT_FLOAT64_TRACE_FIELDS else base_itemsize
    updated = allowed_decoded_bytes + element_count * decoded_itemsize
    if updated > budget:
        raise ScanImportError(limit_message)
    return updated


def _ensure_required_mat_fields(required_fields: set[str] | frozenset[str], found_names: set[str]) -> None:
    missing = sorted(required_fields - found_names)
    if missing:
        raise ScanImportError("Missing required MAT fields: " + ", ".join(missing))


def _inspect_mat_v4_stream(
    stream: BinaryIO,
    *,
    file_size: int,
    required_fields: set[str] | frozenset[str],
    allowed_fields: set[str] | frozenset[str],
    limits: ScanImportLimits,
) -> MatStreamInspection:
    budget = limits.max_mat_uncompressed_bytes
    limit_message = f"The selected MAT file exceeds the {format_byte_limit(budget)} uncompressed memory limit."
    endian = _guess_mat_v4_endian(stream)
    var_start, variable_count, total_bytes, allowed_decoded_bytes = 0, 0, 0, 0
    found_allowed: set[str] = set()
    while var_start < file_size:
        variable_count += 1
        if variable_count > limits.max_mat_variables:
            raise ScanImportError(
                f"The selected MAT file exceeds the {limits.max_mat_variables} variable import limit."
            )
        if file_size - var_start < MAT_MIN_HEADER_BYTES:
            raise ScanImportError("MAT file is truncated.")
        stream.seek(var_start)
        hdr = _validate_mat_v4_header(_read_exact(stream, MAT_MIN_HEADER_BYTES), endian)
        complex_factor = 2 if hdr.imagf == 1 and hdr.t_digit != 2 else 1
        entry_bytes = MAT_MIN_HEADER_BYTES + hdr.namlen + hdr.mrows * hdr.ncols * hdr.itemsize * complex_factor
        next_pos = var_start + entry_bytes
        if next_pos > file_size:
            raise ScanImportError("MAT file is truncated.")
        name_str = _read_exact(stream, hdr.namlen).strip(b"\x00").decode("latin1")
        if name_str in allowed_fields:
            found_allowed.add(name_str)
            allowed_decoded_bytes = _validate_mat_v4_allowed_var(
                name_str, hdr, budget=budget, limit_message=limit_message, allowed_decoded_bytes=allowed_decoded_bytes
            )
        total_bytes += entry_bytes
        if total_bytes > budget:
            raise ScanImportError(limit_message)
        var_start = next_pos

    _ensure_required_mat_fields(required_fields, found_allowed)
    return MatStreamInspection(4, endian, b"", tuple(sorted(found_allowed)), {}, total_bytes, allowed_decoded_bytes)


def _parse_mat_v5_header(header: bytes) -> str:
    if len(header) < MAT_V5_HEADER_BYTES:
        raise ScanImportError("MAT file is truncated.")
    endian_indicator = header[126:128]
    if endian_indicator == b"IM":
        endian = "<"
    elif endian_indicator == b"MI":
        endian = ">"
    else:
        raise ScanImportError(f"Unsupported MAT file endian indicator {endian_indicator!r}.")
    version = struct.unpack(f"{endian}H", header[124:126])[0]
    if (version >> 8) != 1:
        raise ScanImportError(f"Unsupported MAT file version 0x{version:04x}.")
    return endian


def _read_v5_top_level_tag(stream: BinaryIO, endian: str) -> tuple[int, int] | None:
    tag = stream.read(8)
    if not tag:
        return None
    if len(tag) < 8:
        raise ScanImportError("MAT file is truncated.")
    tag_type, num_bytes = struct.unpack(f"{endian}II", tag)
    if (tag_type >> 16) != 0:
        raise ScanImportError("MAT file contains an unsupported top-level small data element.")
    if num_bytes == 0:
        raise ScanImportError("MAT file contains an empty top-level variable element.")
    if tag_type not in (MAT_MI_MATRIX, MAT_MI_COMPRESSED):
        raise ScanImportError(f"MAT file contains unsupported top-level element type {tag_type}.")
    return tag_type, num_bytes


def _inspect_mat_v5_stream(
    stream: BinaryIO,
    *,
    header: bytes,
    file_size: int,
    required_fields: set[str] | frozenset[str],
    allowed_fields: set[str] | frozenset[str],
    limits: ScanImportLimits,
) -> MatStreamInspection:
    endian = _parse_mat_v5_header(header)
    budget = limits.max_mat_uncompressed_bytes
    limit_message = f"The selected MAT file exceeds the {format_byte_limit(budget)} uncompressed memory limit."
    state = _MatV5ScanState(endian=endian, budget=budget, limit_message=limit_message, allowed_fields=allowed_fields)
    variable_count = 0
    while True:
        top_tag = _read_v5_top_level_tag(stream, endian)
        if top_tag is None:
            break
        variable_count += 1
        if variable_count > limits.max_mat_variables:
            raise ScanImportError(
                f"The selected MAT file exceeds the {limits.max_mat_variables} variable import limit."
            )
        tag_type, num_bytes = top_tag
        next_pos = stream.tell() + num_bytes
        if next_pos > file_size:
            raise ScanImportError("MAT file is truncated.")
        if tag_type == MAT_MI_COMPRESSED:
            _read_compressed_v5_element(stream, num_bytes, next_pos, state)
        else:
            _read_uncompressed_v5_element(stream, num_bytes, next_pos, state)

    _ensure_required_mat_fields(required_fields, set(state.kept_by_name))
    return MatStreamInspection(
        5,
        endian,
        header,
        tuple(sorted(state.kept_by_name)),
        state.kept_by_name,
        state.total_bytes,
        state.allowed_array_bytes,
    )


def inspect_mat_stream(
    path: Path,
    *,
    required_fields: set[str] | frozenset[str],
    allowed_fields: set[str] | frozenset[str],
    limits: ScanImportLimits,
) -> MatStreamInspection:
    """Single-pass bounded MAT-v4/v5 stream validator and allowed-field pre-filter."""
    file_size = path.stat().st_size
    if file_size < MAT_MIN_HEADER_BYTES:
        raise ScanImportError("MAT file is truncated.")
    with path.open("rb", buffering=FILE_BUFFER_BYTES) as stream:
        header = stream.read(MAT_V5_HEADER_BYTES)
        if len(header) < MAT_MIN_HEADER_BYTES:
            raise ScanImportError("MAT file is truncated.")
        if header[:MAT_MIN_HEADER_BYTES].count(0) == MAT_MIN_HEADER_BYTES:
            raise ScanImportError("MAT file header is corrupt (all zero bytes).")
        if 0 in header[:4]:
            return _inspect_mat_v4_stream(
                stream,
                file_size=file_size,
                required_fields=required_fields,
                allowed_fields=allowed_fields,
                limits=limits,
            )
        return _inspect_mat_v5_stream(
            stream,
            header=header,
            file_size=file_size,
            required_fields=required_fields,
            allowed_fields=allowed_fields,
            limits=limits,
        )
