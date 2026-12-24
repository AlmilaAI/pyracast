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


class LateRunError(Exception):
    """The run came to the source after the last look it was meant for."""

    def __init__(self, published_at: datetime) -> None:
        super().__init__(published_at)
        self.published_at = published_at


@dataclass(frozen=True, slots=True)
class Content:
    values: npt.NDArray[np.floating]
    # The meaning of each axis, in the order of the shape.
    layout: Mapping[str, object]
    # When the source last changed one of the run's own files.
    published_at: datetime | None
    per_unit: int = 16


def axis(first: float, step: float, count: int) -> dict[str, float]:
    return {"first": first, "step": step, "count": count}
