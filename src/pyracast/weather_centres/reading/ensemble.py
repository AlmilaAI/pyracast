"""Mean light of ten members of ECMWF's ensemble, from its open GRIB files."""

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import gribberish  # type: ignore[import-untyped]
import numpy as np
import numpy.typing as npt

from pyracast.openmeteo.public_store.objects import StoreObjects, unreadable

from ..runs import Run
from .content import EAST, NORTH, SOUTH, WEST, Content, axis

# The control is left out: it is the single run that the forecast reads already.
MEMBERS = range(1, 11)
BLOCK_HOURS = 3
# Light is a sum from the run's start, so the first hour is only subtracted.
ENDS = range(3, 19, BLOCK_HOURS)
STREAMS = 6
_INDEX_BYTES = 4 * 1024 * 1024
_STEP_DEGREES = 0.25
_ROWS = slice(round((90 - NORTH) / _STEP_DEGREES), round((90 - SOUTH) / _STEP_DEGREES) + 1)
_COLUMNS = slice(round((WEST + 180) / _STEP_DEGREES), round((EAST + 180) / _STEP_DEGREES) + 1)
_WHOLE_GRID = (721, 1440)


def _path(run: Run, step: int, ending: str) -> str:
    at = run.starts_at
    return f"{at:%Y%m%d}/{at:%H}z/ifs/0p25/enfo/{at:%Y%m%d%H}0000-{step}h-enfo-ef.{ending}"


def _places(objects: StoreObjects, run: Run, step: int) -> list[tuple[int, int]]:
    """Where each member's light stands in the file of a step."""
    held: dict[int, tuple[int, int]] = {}
    try:
        for line in objects.whole(_path(run, step, "index"), _INDEX_BYTES).splitlines():
            if b'"ssrd"' in line:
                entry = json.loads(line)
                held[int(entry.get("number", 0))] = (int(entry["_offset"]), int(entry["_length"]))
        return [held[member] for member in MEMBERS]
    except (ValueError, KeyError, TypeError) as error:
        raise unreadable() from error


def _light(body: bytes, run: Run, step: int, member: int) -> npt.NDArray[np.float64]:
    """J/m² from the run's start over the box."""
    # The decoder trusts the length that the message states.
    if body[:4] != b"GRIB" or int.from_bytes(body[8:16]) != len(body) or body[-4:] != b"7777":
        raise unreadable()
    try:
        message = gribberish.parse_grib_message(body, 0)
        about = message.metadata
        said = (
            about.var_abbrev,
            about.statistical_process,
            about.perturbation_number,
            about.forecast_date,
            about.forecast_date_end,
            tuple(about.grid_shape),
        )
        latitudes, longitudes = about.latlng()
        whole = np.asarray(message.data(), dtype=np.float64).reshape(_WHOLE_GRID)
    except (TypeError, ValueError) as error:
        raise unreadable() from error
    end = run.starts_at + timedelta(hours=step)
    if said != ("dswrf", "accumulation", member, run.starts_at, end, _WHOLE_GRID) or (
        latitudes[_ROWS][0],
        latitudes[_ROWS][-1],
        longitudes[_COLUMNS][0],
        longitudes[_COLUMNS][-1],
    ) != (NORTH, SOUTH, WEST, EAST):
        raise unreadable()
    # A copy, or every message's whole globe stays in memory.
    return whole[_ROWS, _COLUMNS].copy()


def read_ensemble(objects: StoreObjects, run: Run) -> Content:
    steps = [run.hours_to(hour) for hour in ENDS]
    with ThreadPoolExecutor(STREAMS) as pool:
        # The last step first: it comes last, and without it nothing else is worth asking for.
        last = _places(objects, run, steps[-1])
        places = [*pool.map(lambda step: _places(objects, run, step), steps[:-1]), last]

        def read(item: tuple[int, int, tuple[int, int]]) -> npt.NDArray[np.float64]:
            step, member, (offset, length) = item
            body = objects.part(_path(run, step, "grib2"), offset, length)
            return _light(body, run, step, member)

        wanted = [
            (step, member, place)
            for step, held in zip(steps, places, strict=True)
            for member, place in zip(MEMBERS, held, strict=True)
        ]
        sums = np.stack(list(pool.map(read, wanted)))
    sums = sums.reshape(len(steps), len(MEMBERS), *sums.shape[1:])
    # Since October 2026 the sums are packed in steps of up to 131 kJ/m² (12 W/m² over a block),
    # so rounding alone can let a dark block's sum fall.
    energy = np.diff(sums, axis=0)
    light = np.where((energy >= -(2**17)) & (energy < 0), 0, energy) / (BLOCK_HOURS * 3600)
    rows, columns = light.shape[2:]
    return Content(
        light,
        {
            "block_ends_utc": list(ENDS)[1:],
            "members": list(MEMBERS),
            "latitudes": axis(NORTH, -_STEP_DEGREES, rows),
            "longitudes": axis(WEST, _STEP_DEGREES, columns),
        },
        objects.newest_change,
    )
