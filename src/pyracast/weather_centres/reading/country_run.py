"""A run of IFS or AIFS over the country, from ECMWF's open GRIB files."""

import json
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta

import gribberish  # type: ignore[import-untyped]
import numpy as np

from pyracast.openmeteo.light import light_refusals, refusal_summary
from pyracast.openmeteo.public_store.hours import rounded
from pyracast.openmeteo.public_store.objects import ObjectMissingError, StoreObjects, unreadable

from ..country import (
    CELL_DEGREES,
    COLUMNS,
    EASTWARD,
    FIRST_COLUMN,
    FIRST_ROW,
    LIGHT,
    NORTHWARD,
    ROWS,
    STEPS,
    TEMPERATURE,
    Field,
    Floats,
    stored_numbers,
)
from ..runs import Run, Source
from .content import Content
from .light import RefusedLightError

STREAMS = 4
_INDEX_BYTES = 1024 * 1024
_FOLDERS = {Source.IFS: "ifs", Source.AIFS: "aifs-single"}
# Runs of 06 and 18 UTC stood in a stream of their own in some months.
_STREAMS_OF_THE_CENTRE = ("oper", "scda")
_WHOLE_GRID = (721, 1440)
# J/m². Since October 2026 the sums of light are packed in 10 bits: 2**15 in the first hours of a
# run, this much from about the third day on.
_PACKING_STEP = 2**18
_KELVIN = np.float32(273.15)


@dataclass(frozen=True, slots=True)
class _Message:
    field: Field
    abbreviation: str
    process: str | None = None


_MESSAGES = {
    "ssrd": _Message(LIGHT, "dswrf", "accumulation"),
    "2t": _Message(TEMPERATURE, "TMP"),
    "10u": _Message(EASTWARD, "UGRD"),
    "10v": _Message(NORTHWARD, "VGRD"),
}


def _path(run: Run, stream: str, step: int, ending: str) -> str:
    at = run.starts_at
    name = f"{at:%Y%m%d%H}0000-{step}h-{stream}-fc.{ending}"
    return f"{at:%Y%m%d}/{at:%H}z/{_FOLDERS[run.source]}/0p25/{stream}/{name}"


def _places(objects: StoreObjects, run: Run, stream: str, step: int) -> dict[str, tuple[int, int]]:
    """Where each message stands in the file of a step; light is a sum, which starts after 0."""
    wanted = {param for param in _MESSAGES if step or param != "ssrd"}
    held = {}
    try:
        for line in objects.whole(_path(run, stream, step, "index"), _INDEX_BYTES).splitlines():
            entry = json.loads(line)
            if entry["param"] in wanted and entry["levtype"] == "sfc":
                held[str(entry["param"])] = int(entry["_offset"]), int(entry["_length"])
    except (ValueError, KeyError, TypeError) as error:
        raise unreadable() from error
    if held.keys() != wanted:
        raise unreadable()
    return held


def _stream(objects: StoreObjects, run: Run, step: int) -> tuple[str, dict[str, tuple[int, int]]]:
    first, second = _STREAMS_OF_THE_CENTRE
    try:
        return first, _places(objects, run, first, step)
    except ObjectMissingError:
        return second, _places(objects, run, second, step)


def _cut(body: bytes, starts_at: datetime, step: int, param: str) -> Floats:
    # The decoder trusts the length that the message states.
    if body[:4] != b"GRIB" or int.from_bytes(body[8:16]) != len(body) or body[-4:] != b"7777":
        raise unreadable()
    at = starts_at + timedelta(hours=step)
    kind = _MESSAGES[param]
    begins, ends = (starts_at, at) if kind.process else (at, None)
    try:
        message = gribberish.parse_grib_message(body, 0)
        about = message.metadata
        said = (
            about.var_abbrev,
            about.statistical_process,
            about.reference_date,
            about.forecast_date,
            about.forecast_date_end if kind.process else None,
            tuple(about.grid_shape),
        )
        latitudes, longitudes = about.latlng()
        whole = np.asarray(message.data(), dtype=np.float64).reshape(_WHOLE_GRID)
        # In May 2026 AIFS came with columns from Greenwich on instead of the date line.
        turned = (longitudes + 180) % 360
        columns = np.argsort(turned, kind="stable")
        regular = np.array_equal(
            turned[columns], np.arange(_WHOLE_GRID[1]) * CELL_DEGREES
        ) and np.array_equal(latitudes, 90 - np.arange(_WHOLE_GRID[0]) * CELL_DEGREES)
    except (TypeError, ValueError) as error:
        raise unreadable() from error
    expected = (kind.abbreviation, kind.process, starts_at, begins, ends, _WHOLE_GRID)
    if said != expected or not regular:
        raise unreadable()
    cells = whole[::-1][
        FIRST_ROW : FIRST_ROW + ROWS, columns[FIRST_COLUMN : FIRST_COLUMN + COLUMNS]
    ]
    return cells.astype(np.float32)


def _mean_light(sums: Floats, hours: int) -> Floats:
    """W/m² over each step, from J/m² since the run."""
    means = np.diff(sums, axis=0) * np.float32(1 / np.float32(hours * 3600))
    return np.concatenate([np.zeros_like(sums[:1]), rounded(means, 1)])


def _check(run: Run, values: Mapping[Field, Floats]) -> None:
    """Refuses a run that is damaged anywhere: all later points read this copy."""
    for field, held in values.items():
        if not ((held >= field.least) & (held <= field.most)).all():
            raise unreadable()
    light = values[LIGHT]
    hours = STEPS[run.source].hours
    latitudes = (FIRST_ROW + np.arange(ROWS)) * CELL_DEGREES - 90
    longitudes = (FIRST_COLUMN + np.arange(COLUMNS)) * CELL_DEGREES - 180
    reasons = light_refusals(
        np.moveaxis(light[1:], 0, -1).astype(np.float64),
        int(run.starts_at.timestamp()) + np.arange(len(light) - 1) * hours * 3600,
        latitudes[:, None],
        longitudes[None, :],
        hours=hours,
        rounding=round(_PACKING_STEP / (hours * 3600)),
    )
    if (reasons != "").any():
        raise RefusedLightError(refusal_summary(reasons))


def read_country_run(objects: StoreObjects, run: Run) -> Content:
    hours, count = STEPS[run.source].hours, STEPS[run.source].count
    steps = [index * hours for index in range(count)]
    with ThreadPoolExecutor(STREAMS) as pool:
        # The last step first: it comes last, and without it nothing else is worth asking for.
        stream, last = _stream(objects, run, steps[-1])
        places = [*pool.map(lambda step: _places(objects, run, stream, step), steps[:-1]), last]
        wanted = [
            (step, param, place)
            for step, held in zip(steps, places, strict=True)
            for param, place in held.items()
        ]

        def read(item: tuple[int, str, tuple[int, int]]) -> Floats:
            step, param, (offset, length) = item
            body = objects.part(_path(run, stream, step, "grib2"), offset, length)
            return _cut(body, run.starts_at, step, param)

        cells = dict(
            zip([(step, param) for step, param, _ in wanted], pool.map(read, wanted), strict=True)
        )
    cells[0, "ssrd"] = np.zeros((ROWS, COLUMNS), np.float32)
    values = {}
    for param, message in _MESSAGES.items():
        held = np.stack([cells[step, param] for step in steps])
        if param == "ssrd":
            values[LIGHT] = _mean_light(held, hours)
        else:
            values[message.field] = rounded(
                held - _KELVIN if param == "2t" else held, message.field.scale
            )
    _check(run, values)
    return Content(stored_numbers(values), {}, objects.newest_change, per_unit=1)
