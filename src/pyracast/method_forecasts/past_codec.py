"""Only the value types of a day's past, with binary arrays in traversal order."""

import json
import struct
import zlib
from collections.abc import Mapping
from dataclasses import dataclass, fields, is_dataclass
from datetime import date
from enum import StrEnum
from hashlib import sha256
from typing import Any

import numpy as np

from pyracast.forecast_method.contract import Member, Site
from pyracast.forecast_method.open_blend import World
from pyracast.shared_correction.centre_base import CentreModel
from pyracast.shared_correction.centre_version import (
    CentreVersion,
    DayMembers,
    DayPast,
    Fit,
    _BaseLevels,
)
from pyracast.shared_correction.last_days import LastDays
from pyracast.shared_correction.repaired_base import BasePast, SimilarHours, _LevelledRecord


@dataclass(frozen=True)
class KeptWeather:
    """Weather history evidence stored beside DayPast so reuse never unpacks history arrays."""

    first_day: date | None
    digests: tuple[tuple[str, str], ...]

    def history_sha256(self, selection_digest: str, first_day: date | None) -> str | None:
        if first_day != self.first_day:
            return None
        for key, digest in self.digests:
            if key == selection_digest:
                return digest
        return None


@dataclass(frozen=True)
class StoredPast:
    past: DayPast
    weather: KeptWeather


_RECORDS = {
    cls.__name__: cls
    for cls in (
        StoredPast,
        KeptWeather,
        DayPast,
        Site,
        CentreVersion,
        Fit,
        DayMembers,
        LastDays,
        _BaseLevels,
        BasePast,
        SimilarHours,
        _LevelledRecord,
        World,
    )
}
_ENUMS = {cls.__name__: cls for cls in (Member, CentreModel)}
_TYPES = {np.dtype(kind).str for kind in (np.float64, np.intp, np.bool_, "datetime64[s]")}
_LIMIT = 16 << 20
_LENGTH = struct.Struct(">I")


def _pack(value: Any, arrays: bytearray) -> Any:
    if isinstance(value, np.ndarray):
        if value.dtype.str not in _TYPES:
            raise ValueError(value.dtype)
        arrays.extend(value.tobytes())
        return ["array", value.dtype.str, value.shape]
    if isinstance(value, StrEnum):
        return [type(value).__name__, value.value]
    if isinstance(value, date):
        return ["day", value.toordinal()]
    if isinstance(value, Mapping):
        return ["map", *[_pack(pair, arrays) for pair in value.items()]]
    if isinstance(value, tuple):
        return ["tuple", *[_pack(item, arrays) for item in value]]
    if is_dataclass(value):
        return [
            type(value).__name__,
            *[_pack(getattr(value, f.name), arrays) for f in fields(value)],
        ]
    if isinstance(value, np.generic):
        return value.item()
    return value


def encode(past: StoredPast, key: bytes) -> bytes:
    arrays = bytearray()
    header = json.dumps(_pack(past, arrays), separators=(",", ":"), allow_nan=False).encode()
    plain = _LENGTH.pack(len(header)) + header + arrays
    if len(plain) > _LIMIT:
        raise ValueError("Past too large")
    body = zlib.compress(plain, 1)
    return sha256(key + body).digest() + body


class DamagedPastError(ValueError):
    pass


def decode(data: bytes, key: bytes) -> StoredPast:
    try:
        return _decode(data, key)
    except (ValueError, TypeError, LookupError, struct.error, zlib.error) as error:
        raise DamagedPastError("damaged") from error


def _unpack_array(values: list[Any], plain: bytes, pos: int) -> tuple[np.ndarray[Any, Any], int]:
    kind, shape = values
    if kind not in _TYPES or len(shape) > 3 or any(n < 0 or n > _LIMIT for n in shape):
        raise ValueError("Invalid array")
    result = np.ndarray(tuple(shape), dtype=kind, buffer=plain, offset=pos)
    return result, pos + result.nbytes


class _Unpacker:
    def __init__(self, plain: bytes, pos: int) -> None:
        self.plain = plain
        self.pos = pos

    def unpack(self, item: Any) -> Any:
        if not isinstance(item, list):
            return item
        tag, *values = item
        if tag == "array":
            result, self.pos = _unpack_array(values, self.plain, self.pos)
            return result
        if tag == "day":
            return date.fromordinal(*values)
        if tag in _ENUMS:
            return _ENUMS[tag](*values)
        parts = tuple(map(self.unpack, values))
        if tag == "tuple":
            return parts
        if tag == "map":
            return dict(parts)
        return _RECORDS[tag](*parts)


def _decode(data: bytes, key: bytes) -> StoredPast:
    checksum, body = data[:32], data[32:]
    if len(data) > 2 * _LIMIT or sha256(key + body).digest() != checksum:
        raise ValueError("Invalid past")
    stream = zlib.decompressobj()
    plain = stream.decompress(body, _LIMIT)
    if not stream.eof or stream.unused_data:
        raise ValueError("Invalid compressed size")
    pos = _LENGTH.size + _LENGTH.unpack_from(plain)[0]
    unpacker = _Unpacker(plain, pos)
    past = unpacker.unpack(json.loads(plain[_LENGTH.size : pos]))
    if not isinstance(past, StoredPast) or unpacker.pos != len(plain):
        raise ValueError("Invalid past size")
    return past
