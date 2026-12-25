"""Light, temperature and wind of the German weather service's global model at points, from its own
GRIB files, as the hosted weather service answers for the finished run."""

import struct
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import timedelta
from typing import cast

import gribberish  # type: ignore[import-untyped]
import numpy as np
import numpy.typing as npt

from pyracast.forecast_method.contract import Site
from pyracast.forecast_method.weather_selection import daylight_starts
from pyracast.openmeteo.public_store.hours import rounded
from pyracast.openmeteo.public_store.named_run import Place, read_place, run_answer
from pyracast.openmeteo.public_store.objects import StoreObjects, unreadable
from pyracast.openmeteo.series import HOUR, Model, Point, Variable

from ..runs import Run
from .content import Content

type Floats = npt.NDArray[np.float32]
type Sections = Mapping[int, bytes]

# The days of the morning forecast.
STAMPS = 73
STREAMS = 8
# A place takes about fifteen small requests, one after the other.
PLACES_AT_ONCE = 24
_CELLS = 2_949_120
# Kind of grid, shape of the earth, then number, version and identity of the grid itself.
_GRID = bytes.fromhex("0065 06 00001a 01 a27b8de618c411e4820ab5b098c6a5c0")
# Every cell in Turkey lies before this one, and the packing is read from the front.
_COUNTRY_CELLS = 733_376
_FURTHER_BYTES = 256 * 1024
_HEADER_BYTES = 4096
_NO_BITMAP = 255
_ZERO_CELSIUS = np.float32(-273.15)
# A plant stands up to a hundredth of a degree beside its weather point.
_BESIDE_DEGREES = 0.1


@dataclass(frozen=True, slots=True)
class _Field:
    name: str
    # Category and number of the parameter, kind of level and its height in metres.
    code: tuple[int, int, int, int]
    # What reaches the last cell in Turkey in nearly every file.
    front_bytes: int
    # How many steps in a unit the hosted service keeps.
    scale: int = 1
    # The mean from the run's start; otherwise the value at the stamp.
    running_mean: bool = False


_FIELDS = {
    "direct_radiation": _Field("ASWDIR_S", (4, 198, 1, 0), 720_000, running_mean=True),
    "diffuse_radiation": _Field("ASWDIFD_S", (4, 199, 1, 0), 700_000, running_mean=True),
    "temperature_2m": _Field("T_2M", (0, 0, 103, 2), 960_000, scale=20),
    "wind_u_component_10m": _Field("U_10M", (2, 2, 103, 10), 1_080_000, scale=10),
    "wind_v_component_10m": _Field("V_10M", (2, 3, 103, 10), 1_080_000, scale=10),
}
_CLOUDS = [str(name) for name in Variable if name.unit == "%"]
# What is kept of an answer, and how each value becomes a positive number of whole tenths:
# times the second, plus the third.
_KEPT = (
    (Variable.SHORTWAVE_RADIATION, 1, 0),
    (Variable.DIRECT_NORMAL_IRRADIANCE, 1, 0),
    (Variable.DIFFUSE_RADIATION, 1, 0),
    (Variable.DIRECT_RADIATION, 1, 0),
    (Variable.TEMPERATURE_2M, 1, 100),
    (Variable.WIND_SPEED_10M, 10, 0),
)
_TENTHS = 10


def _sections(body: bytes) -> dict[int, bytes]:
    """The parts of a message by their number, the values as far as they were read."""
    sections: dict[int, bytes] = {}
    at = 16
    while 7 not in sections:
        size, number = struct.unpack(">IB", body[at : at + 5])
        sections[number] = body[at : at + size]
        at += max(size, 5)
    return sections


def _require_asked(sections: Sections, run: Run, field: _Field, step: int) -> None:
    """Refuses another run, hour, field or grid than the one that was asked for."""
    reference, grid, product = sections[1], sections[3], sections[4]
    minutes = step * 60
    said: list[object] = [
        struct.unpack(">H5B", reference[12:19]),
        int.from_bytes(grid[6:10]),
        grid[12:35],
        (*product[9:11], product[22], int.from_bytes(product[24:28])),
        # In minutes from the run's start.
        product[17],
        int.from_bytes(product[18:22]),
        sections[6][5],
    ]
    asked: list[object] = [
        run.starts_at.timetuple()[:6],
        _CELLS,
        _GRID,
        field.code,
        0,
        0 if field.running_mean else minutes,
        _NO_BITMAP,
    ]
    if field.running_mean:
        end = run.starts_at + timedelta(hours=step)
        # A mean, by its length and its end.
        said += [product[46], int.from_bytes(product[49:53]), struct.unpack(">H5B", product[34:41])]
        asked += [0, minutes, end.timetuple()[:6]]
    if said != asked:
        raise unreadable()


def _front(sections: Sections, count: int) -> npt.NDArray[np.float64] | None:
    """The first values of a message; none when the bytes that were read end before them."""
    points = count.to_bytes(4)
    grid, packing, held = sections[3], sections[5], sections[7]
    # The decoder takes whole messages, so the part read is made into a smaller one. It refuses
    # one whose bytes hold fewer values than it states.
    parts = (
        sections[1],
        grid[:6] + points + grid[10:],
        sections[4],
        packing[:5] + points + packing[9:],
        sections[6],
        len(held).to_bytes(4) + held[4:],
        b"7777",
    )
    size = 16 + sum(map(len, parts))
    message = b"GRIB\0\0\0\x02" + size.to_bytes(8) + b"".join(parts)
    try:
        return np.asarray(gribberish.parse_grib_array(message, 0, expected_len=count))
    except TypeError, ValueError:
        return None


def _path(run: Run, field: _Field, step: int) -> str:
    return f"{field.name}/r/{run.starts_at:%Y-%m-%dT%H:%M}/s/PT{step:03}H00M.grib2"


def _values(
    objects: StoreObjects, run: Run, field: _Field, step: int, cells: npt.NDArray[np.int64]
) -> npt.NDArray[np.float64]:
    path = _path(run, field, step)
    count = int(cells.max()) + 1
    size, body = objects.opened(path, field.front_bytes * count // _COUNTRY_CELLS + _HEADER_BYTES)
    try:
        # A file is one message, which states its length: half a file is seen by its front.
        if int.from_bytes(body[8:16]) != size:
            raise unreadable()
        while True:
            sections = _sections(body)
            _require_asked(sections, run, field, step)
            front = _front(sections, count)
            if front is not None:
                values = front[cells]
                if not np.isfinite(values).all():
                    raise unreadable()
                return values
            if len(body) == size:
                raise unreadable()
            body += objects.part(path, len(body), min(_FURTHER_BYTES, size - len(body)))
    except (struct.error, KeyError, IndexError) as error:
        raise unreadable() from error
    finally:
        objects.release(path)


def _sunlit_stamps(run: Run, places: Sequence[Place]) -> list[int]:
    """The hours from the run whose end closes an hour with sun at a place or just beside it."""
    starts = tuple(run.starts_at + hour * HOUR for hour in range(STAMPS - 1))
    sunlit = {
        start
        for place in places
        for aside in (-_BESIDE_DEGREES, _BESIDE_DEGREES)
        for start in daylight_starts(
            Site(
                float(place.site.latitude),
                float(place.site.longitude) + aside,
                float(place.site.height_m),
            ),
            starts,
        )
    }
    return [hour + 1 for hour, start in enumerate(starts) if start in sunlit]


def _hour_mean(mean: Floats, before: Floats | None, step: int) -> Floats:
    """In single precision and this order, as the hosted service computes it."""
    if before is None:
        return mean
    total = mean * np.float32(step) - before * np.float32(step - 1)
    return cast("Floats", total / (np.float32(step) - np.float32(step - 1)))


def _steps(
    field: _Field, stamps: Sequence[int], held: Mapping[int, npt.NDArray[np.float64]]
) -> dict[int, Floats]:
    single: dict[int, Floats] = {step: values.astype(np.float32) for step, values in held.items()}
    if field.running_mean:
        single = {step: _hour_mean(single[step], single.get(step - 1), step) for step in stamps}
    elif field is _FIELDS["temperature_2m"]:
        single = {step: cast("Floats", values + _ZERO_CELSIUS) for step, values in single.items()}
    return {step: rounded(single[step], field.scale) for step in stamps}


def _download(
    objects: StoreObjects, run: Run, stamps: Sequence[int], cells: npt.NDArray[np.int64]
) -> dict[tuple[str, int], npt.NDArray[np.float64]]:
    wanted = {
        (name, step): field
        for name, field in _FIELDS.items()
        for stamp in stamps
        for step in ((stamp - 1, stamp) if field.running_mean else (stamp,))
        if step
    }
    # The last hour first: it comes last, and without it nothing else is worth asking for.
    order = sorted(wanted, key=lambda item: item[1] != stamps[-1])
    pool = ThreadPoolExecutor(STREAMS)
    try:
        last = pool.map(
            lambda item: _values(objects, run, wanted[item], item[1], cells), order[: len(_FIELDS)]
        )
        values = [*last]
        values += pool.map(
            lambda item: _values(objects, run, wanted[item], item[1], cells), order[len(_FIELDS) :]
        )
    finally:
        pool.shutdown(cancel_futures=True)
    return dict(zip(order, values, strict=True))


def read_icon(
    objects: StoreObjects, store: StoreObjects, run: Run, points: Sequence[tuple[float, float]]
) -> Content:
    """The hours with sun of the days of the forecast at every point."""
    # One question, before the many for the places, while the run is not there yet.
    last = _path(run, _FIELDS["temperature_2m"], STAMPS - 1)
    objects.opened(last, _HEADER_BYTES)
    objects.release(last)
    with ThreadPoolExecutor(PLACES_AT_ONCE) as pool:
        places = list(
            pool.map(lambda point: read_place(store, Model.ICON_GLOBAL, Point(*point)), points)
        )
    stamps = _sunlit_stamps(run, places)
    held = _download(objects, run, stamps, np.array([place.cell.column for place in places]))
    steps = {
        name: _steps(
            field, stamps, {step: values for (of, step), values in held.items() if of == name}
        )
        for name, field in _FIELDS.items()
    }
    kept = np.empty((len(points), len(_KEPT), len(stamps)))
    cells = []
    for at, place in enumerate(places):
        series = {name: np.full(STAMPS, np.nan, dtype=np.float32) for name in (*_FIELDS, *_CLOUDS)}
        for name, by_stamp in steps.items():
            series[name][stamps] = [by_stamp[stamp][at] for stamp in stamps]
        answer = run_answer(Model.ICON_GLOBAL, run.starts_at, STAMPS, place, series)
        hourly = cast("dict[str, list[float]]", answer["hourly"])
        cells.append([answer[name] for name in ("latitude", "longitude", "elevation")])
        for row, (name, times, plus) in enumerate(_KEPT):
            kept[at, row] = np.array([hourly[name][stamp] for stamp in stamps]) * times + plus
    return Content(
        kept,
        {
            "points": [list(point) for point in points],
            "cells": cells,
            "fields": [list(field) for field in _KEPT],
            "stamps": stamps,
        },
        objects.newest_change,
        per_unit=_TENTHS,
    )
