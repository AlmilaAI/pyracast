import json
from functools import cache
from importlib.resources import files
from itertools import pairwise
from typing import cast

from pyracast.update_clock import qualified_zone

ISTANBUL_ZONE = "Europe/Istanbul"

type Point = tuple[float, float]
type Ring = list[Point]


@cache
def _istanbul_outline() -> list[Ring]:
    path = files("pyracast.regions").joinpath("zone_outlines", "europe_istanbul.json")
    with path.open(encoding="utf-8") as source:
        return cast(list[Ring], json.load(source))


def _contains(ring: Ring, x: float, y: float) -> bool:
    inside = False
    for (left_x, left_y), (right_x, right_y) in pairwise(ring):
        cross = (right_x - left_x) * (y - left_y) - (right_y - left_y) * (x - left_x)
        if (
            abs(cross) <= 1e-12
            and min(left_x, right_x) <= x <= max(left_x, right_x)
            and min(left_y, right_y) <= y <= max(left_y, right_y)
        ):
            return True
        if (left_y > y) != (right_y > y) and (cross > 0) == (right_y > left_y):
            inside = not inside
    return inside


def zone_at(latitude: float, longitude: float) -> str | None:
    if qualified_zone(ISTANBUL_ZONE) and any(
        _contains(ring, longitude, latitude) for ring in _istanbul_outline()
    ):
        return ISTANBUL_ZONE
    return None
