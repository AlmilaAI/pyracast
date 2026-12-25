import json
import math
import os
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

import numpy as np
import numpy.typing as npt

type Floats = npt.NDArray[np.float32]

_TYPES: dict[str, np.dtype[np.generic]] = {
    "I8": np.dtype("i1"),
    "F16": np.dtype("<f2"),
    "F32": np.dtype("<f4"),
}
_LENGTH_BYTES = 8


class WeightsError(Exception):
    """The file is absent, damaged or not the one this calculation reads."""


@dataclass(frozen=True, slots=True)
class _Tensor:
    dtype: np.dtype[np.generic]
    shape: tuple[int, ...]
    offset: int


class Weights:
    """A safetensors file read from the disk at each use, so memory holds only the matrix in use.

    One of 8-bit numbers has a second array, `<name>#scale`, with a factor for each row.
    """

    def __init__(self, path: Path) -> None:
        self._path = path
        try:
            with path.open("rb") as file:
                self._tensors = _tensors(file)
        except (OSError, ValueError, KeyError, TypeError) as error:
            raise WeightsError(f"{type(error).__name__}: {error}") from error

    @property
    def layers(self) -> int:
        blocks = (name for name in self._tensors if name.startswith("encoder.block."))
        return len({name.split(".")[2] for name in blocks})

    def __call__(self, name: str) -> Floats:
        stored = self._read(name)
        numbers: Floats = stored.astype(np.float32)
        if stored.dtype.kind == "i":
            numbers *= self(f"{name}#scale")[:, None]
        return numbers

    def _read(self, name: str) -> npt.NDArray[np.generic]:
        tensor = self._tensors.get(name)
        if tensor is None:
            raise WeightsError(f"no {name}")
        numbers = np.fromfile(
            self._path, tensor.dtype, math.prod(tensor.shape), offset=tensor.offset
        )
        return numbers.reshape(tensor.shape)


def _tensors(file: BinaryIO) -> dict[str, _Tensor]:
    """What the head names, once its lengths are proven: NumPy raises nothing for a short read."""
    length = os.fstat(file.fileno()).st_size
    head = int.from_bytes(file.read(_LENGTH_BYTES), "little")
    start = _LENGTH_BYTES + head
    if start > length:
        raise ValueError("shorter than its head")
    tensors = {}
    end = start
    for name, entry in json.loads(file.read(head)).items():
        if name == "__metadata__":
            continue
        first, last = entry["data_offsets"]
        tensor = _Tensor(_TYPES[entry["dtype"]], tuple(entry["shape"]), start + first)
        if last - first != math.prod(tensor.shape) * tensor.dtype.itemsize:
            raise ValueError(f"{name} has another length than its shape")
        tensors[name] = tensor
        end = max(end, start + last)
    if end != length:
        raise ValueError("another length than its head says")
    return tensors
