"""How the values of a run are stored: whole numbers of 16 bits, packed."""

import zlib
from collections.abc import Sequence
from hashlib import sha256
from math import prod

import numpy as np
import numpy.typing as npt

MISSING_LIGHT = 4095

type Values = npt.NDArray[np.float64]

_MOST_BYTES = 8 * 1024 * 1024
_LARGEST = np.iinfo(np.uint16).max


class ValuesError(ValueError):
    pass


def packed(values: npt.NDArray[np.floating], per_unit: int) -> bytes:
    scaled = np.rint(np.asarray(values, dtype=np.float64) * per_unit)
    if not ((scaled >= 0) & (scaled <= _LARGEST)).all():
        raise ValuesError("Values outside the stored range.")
    # High and low bytes apart, which packs a third better than whole numbers.
    whole = np.frombuffer(scaled.astype("<u2").tobytes(), np.uint8).reshape(-1, 2)
    return zlib.compress(whole.T.tobytes(), 6)


def unpacked(
    content: bytes, shape: Sequence[int], per_unit: int, *, said: str | None = None
) -> Values:
    """`said` is the digest that was stored with the content."""
    reader = zlib.decompressobj()
    try:
        halves = np.frombuffer(reader.decompress(content, _MOST_BYTES), np.uint8)
    except zlib.error as error:
        raise ValuesError("Stored values cannot be unpacked.") from error
    if halves.size != 2 * prod(shape) or not reader.eof:
        raise ValuesError("Stored values have another shape.")
    if said is not None and sha256(halves).hexdigest() != said:
        raise ValuesError("Stored values are not those that were read.")
    whole = halves.reshape(2, -1).T.tobytes()
    values: Values = np.frombuffer(whole, "<u2").reshape(tuple(shape)) / per_unit
    return values


def is_whole(content: bytes, said: str) -> bool:
    try:
        return digest(content) == said
    except zlib.error:
        return False


def digest(content: bytes) -> str:
    """Of the numbers, so another packing of the same ones keeps it."""
    return sha256(zlib.decompress(content)).hexdigest()
