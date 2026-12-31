from base64 import b64decode, b64encode
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime

import numpy as np
import numpy.typing as npt

# The box that holds every plant.
NORTH, SOUTH, WEST, EAST = 42.0, 36.0, 26.0, 45.0
MOST_LIGHT = 1500
# Light just below zero is rounding, light further down a damaged file; W/m².
LEAST_LIGHT = -1
# J/m². Since October 2026 ECMWF packs its sums of light in steps of up to this size, so rounding
# alone can let a sum fall by as much.
PACKING_STEP = 2**17


@dataclass(frozen=True, slots=True)
class RenewalSlice:
    versions: tuple[str, ...]
    # Unrounded hourly W/m², little-endian float32.
    values: bytes

    def encoded(self) -> dict[str, object]:
        return {"versions": self.versions, "values": b64encode(self.values).decode()}

    @classmethod
    def decode(cls, versions: list[str], values: str) -> RenewalSlice:
        return cls(tuple(versions), b64decode(values))


@dataclass(frozen=True, slots=True)
class Content:
    values: npt.NDArray[np.floating]
    # The meaning of each axis, in the order of the shape.
    layout: Mapping[str, object]
    # When the source last changed one of the run's own files, or else when all were read.
    published_at: datetime | None
    per_unit: int = 16
    renewal: RenewalSlice | None = None


def axis(first: float, step: float, count: int) -> dict[str, float]:
    return {"first": first, "step": step, "count": count}
