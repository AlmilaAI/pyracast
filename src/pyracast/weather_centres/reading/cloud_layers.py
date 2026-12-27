"""Low, middle and high cloud of ECMWF's 9 km model at points, from the provider's public store."""

from collections.abc import Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import numpy.typing as npt

from pyracast.openmeteo.client import OpenMeteoError
from pyracast.openmeteo.public_store.cells import (
    HEIGHT_GAP_ACCEPTED_M,
    KM_PER_DEGREE,
    METRES_PER_KM,
    SEA_HEIGHT,
    WORST_SCORE,
    Site,
    read_site,
)
from pyracast.openmeteo.public_store.child import NOT_READY
from pyracast.openmeteo.public_store.objects import StoredArray, StoreObjects, unreadable

from ..runs import Run
from .content import Content

LAYERS = ("low", "mid", "high")
# The Istanbul day and one hour more, so both ends of each of its hours are held.
HOURS = range(-3, 22)
STREAMS = 8
_DOMAIN = "ecmwf_ifs"
_NORTHERN_ROWS = 1280
_CELLS = 6_599_680
_ROW_STEP = 180 / (2 * _NORTHERN_ROWS + 0.5)


def _around(site: Site) -> Iterator[tuple[int, float, float, float]]:
    """Cells of the reduced Gaussian grid near a northern site: number, latitude, longitude, km.

    A row has 20 cells at the pole and four more with each step towards the equator.
    """
    nearest = round(_NORTHERN_ROWS - 1 - (float(site.latitude) - _ROW_STEP / 2) / _ROW_STEP)
    for row in range(nearest - 1, nearest + 2):
        columns = 20 + 4 * row
        step = 360 / columns
        middle = round(float(site.longitude) / step)
        latitude = (_NORTHERN_ROWS - row - 0.5) * _ROW_STEP
        for column in range(middle - 1, middle + 2):
            longitude = column * step
            degrees = np.hypot(latitude - site.latitude, longitude - site.longitude)
            yield (
                2 * row * row + 18 * row + column % columns,
                latitude,
                longitude,
                float(degrees) * KM_PER_DEGREE,
            )


def _cell(heights: StoredArray, site: Site) -> tuple[int, float, float, float]:
    """The nearest cell, or one near by whose height is closer to the site's: number and place."""
    near = sorted(_around(site), key=lambda cell: cell[3])

    def height(number: int) -> float:
        return float(heights.read(slice(0, 1), slice(number, number + 1)).item())

    number, latitude, longitude, _km = near[0]
    own = height(number)
    if abs(own - site.height_m) > HEIGHT_GAP_ACCEPTED_M:
        scored = [
            (
                abs(ground - site.height_m) + km * METRES_PER_KM,
                (number, latitude, longitude, ground),
            )
            for number, latitude, longitude, km in near
            if (ground := height(number)) > SEA_HEIGHT
        ]
        if scored and min(scored)[0] < WORST_SCORE:
            return min(scored)[1]
    return number, latitude, longitude, own


def read_cloud_layers(
    objects: StoreObjects, run: Run, points: Sequence[tuple[float, float]]
) -> Content:
    folder = f"data_run/{_DOMAIN}/{run.starts_at:%Y/%m/%d/%H%M}Z"
    # The store writes this description after every variable of the run.
    description = objects.document(f"{folder}/meta.json")
    start = int(run.starts_at.timestamp())
    if not isinstance(description, dict) or description.get("reference_time") != (
        f"{run.starts_at:%Y-%m-%dT%H:%M:%SZ}"
    ):
        raise unreadable()
    steps = [run.hours_to(hour) for hour in HOURS]
    needed = steps[-1] + 1
    grid = (1, _CELLS)
    layers = [StoredArray(objects, f"{folder}/cloud_cover_{name}.om", grid) for name in LAYERS]
    for layer in layers:
        all_times = layer.times()
        if layer.reference_time() != start or layer.shape != (*grid, len(all_times)):
            raise unreadable()
        times = all_times[:needed]
        if not len(times) or not np.array_equal(times, start + np.arange(len(times)) * 3600):
            raise unreadable()
        if len(times) < needed:
            raise OpenMeteoError(NOT_READY, retryable=True)
    published_at = objects.newest_change
    heights = StoredArray(objects, f"data/{_DOMAIN}/static/HSURF.om", grid)

    def read(point: tuple[float, float]) -> tuple[list[float], npt.NDArray[np.float32]]:
        number, *place = _cell(heights, read_site(objects, *point))
        cover = [layer.read(0, number, slice(steps[0], steps[-1] + 1)) for layer in layers]
        return [round(value, 4) for value in place], np.stack(cover)

    with ThreadPoolExecutor(STREAMS) as pool:
        parts = list(pool.map(read, points))
    cover = np.stack([values for _place, values in parts])
    return Content(
        cover,
        {
            "points": [list(point) for point in points],
            "layers": list(LAYERS),
            "instants_utc": list(HOURS),
            "cells": [place for place, _values in parts],
        },
        published_at,
        per_unit=1,
    )
