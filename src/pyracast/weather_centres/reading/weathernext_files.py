"""Light of Google's WeatherNext 3 at points, from an open copy of Google's own files.

Each hour is one compressed array of the whole globe, row by row from the South Pole. It can only
be read from its front, and says neither its hour nor its place.
"""

import re
from collections.abc import Sequence
from compression.zstd import ZstdDecompressor, ZstdError, get_frame_info
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta

import numpy as np
import numpy.typing as npt

from pyracast.forecast_method.contract import Site
from pyracast.forecast_method.sun import hour_mid_elevation
from pyracast.openmeteo.client import OpenMeteoError
from pyracast.openmeteo.public_store.cells import WEST, nearest
from pyracast.openmeteo.public_store.hours import rounded
from pyracast.openmeteo.public_store.objects import ObjectMissingError, StoreObjects, unreadable

from ..runs import HOUR, Run, last_use, weathernext_arrival
from .content import Content, RenewalSlice, axis

HOURS = 24
_LEADS, _ROWS, _COLUMNS = 360, 1801, 3600
_SOUTH, _STEP = np.float32(-90), np.float32(0.1)
_VALUE_BYTES = 4
_FIELD = "surface_solar_radiation_downwards_1hr_mean"
_ENCODED = [
    {"name": "bytes", "configuration": {"endian": "little"}},
    {"name": "zstd", "configuration": {"level": 0, "checksum": False}},
]
_NOTE = {
    "shape": [_LEADS, _ROWS, _COLUMNS],
    "data_type": "float32",
    "chunk_grid": {"name": "regular", "configuration": {"chunk_shape": [1, _ROWS, _COLUMNS]}},
    "fill_value": "NaN",
    "codecs": _ENCODED,
    "dimension_names": ["lead_time", "lat_0p1", "lon_0p1"],
}
_MEANING = {
    "units": "J m**-2",
    "grid_degrees": 0.1,
    "step_type": "accumulated",
    # No number, as a double.
    "_FillValue": "AAAAAAAA+H8=",
}
_INIT_NOTE = {
    "shape": [],
    "data_type": "int64",
    "chunk_grid": {"name": "regular", "configuration": {"chunk_shape": []}},
    "codecs": _ENCODED,
}
_INIT_CALENDARS = frozenset({"proleptic_gregorian", "standard", "gregorian"})
_UNIT_NANOSECONDS: dict[str, int] = {
    "day": 86_400_000_000_000,
    "days": 86_400_000_000_000,
    "hour": 3_600_000_000_000,
    "hours": 3_600_000_000_000,
    "minute": 60_000_000_000,
    "minutes": 60_000_000_000,
    "second": 1_000_000_000,
    "seconds": 1_000_000_000,
    "millisecond": 1_000_000,
    "milliseconds": 1_000_000,
    "microsecond": 1_000,
    "microseconds": 1_000,
    "nanosecond": 1,
    "nanoseconds": 1,
}
_CF_UNITS = re.compile(
    r"^(days?|hours?|minutes?|seconds?|milliseconds?|microseconds?|nanoseconds?) since "
    r"(\d{4}-\d{2}-\d{2}(?:[ T]\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?)?(?:Z|\+00:00)?)$"
)
# With one of these a stored number would no longer be the light itself.
_RECODED = {"missing_value", "scale_factor", "add_offset"}
_HEAD_BYTES = 64
# What reaches the north of Turkey in nearly every hour: a request costs a second whatever it asks.
PART_BYTES = 18 * 1024 * 1024
# Of the sun in the middle of an hour: beyond it on either side there is surely light, or none.
_CLEAR_OF_THE_HORIZON_DEGREES = 10
# The model leaves one or two W/m² in the night.
_MOST_NIGHT_LIGHT = 10
WRITTEN_LATE = "weathernext_written_late"
BAD_INIT_TIME = "weathernext_bad_init_time"
_now = datetime.now


def _bad_init_time() -> OpenMeteoError:
    return OpenMeteoError(BAD_INIT_TIME, retryable=True)


def _parse_cf_time_units(raw: object) -> tuple[datetime, int]:
    if not isinstance(raw, str):
        raise _bad_init_time()
    match = _CF_UNITS.fullmatch(raw)
    if match is None:
        raise _bad_init_time()
    unit, stamp = match.groups()
    try:
        origin = (
            datetime.fromisoformat(stamp)
            if len(stamp) > 10
            else datetime.combine(date.fromisoformat(stamp), time(), UTC)
        )
    except ValueError as error:
        raise _bad_init_time() from error
    if origin.tzinfo is None:
        origin = origin.replace(tzinfo=UTC)
    return origin.astimezone(UTC), _UNIT_NANOSECONDS[unit]


def _init_scalar(objects: StoreObjects, path: str) -> int:
    try:
        body = objects.whole(path, _HEAD_BYTES)
    except ObjectMissingError as error:
        raise _bad_init_time() from error
    except OpenMeteoError as error:
        if error.code == "invalid_provider_schema":
            raise _bad_init_time() from error
        raise
    try:
        if get_frame_info(body).decompressed_size != 8:
            raise _bad_init_time()
        reader = ZstdDecompressor()
        raw = reader.decompress(body, 8)
    except ZstdError as error:
        raise _bad_init_time() from error
    if len(raw) != 8 or not reader.eof or reader.unused_data:
        raise _bad_init_time()
    return int(np.frombuffer(raw, "<i8").item())


def _check_init_time(objects: StoreObjects, folder: str, run: Run) -> None:
    try:
        root = objects.document(f"{folder}/zarr.json")
    except ObjectMissingError as error:
        raise _bad_init_time() from error
    except OpenMeteoError as error:
        if error.code == "invalid_provider_schema":
            raise _bad_init_time() from error
        raise
    consolidated = root.get("consolidated_metadata") if isinstance(root, dict) else None
    metadata = consolidated.get("metadata") if isinstance(consolidated, dict) else None
    init_note = metadata.get("init_time") if isinstance(metadata, dict) else None
    if not isinstance(init_note, dict) or not isinstance(init_note.get("attributes"), dict):
        raise _bad_init_time()
    attributes = init_note["attributes"]
    calendar = attributes.get("calendar")
    if (
        any(init_note.get(name) != value for name, value in _INIT_NOTE.items())
        or attributes.get("standard_name") != "forecast_reference_time"
        or not isinstance(calendar, str)
        or calendar not in _INIT_CALENDARS
        or (_RECODED | {"_FillValue"}) & attributes.keys()
    ):
        raise _bad_init_time()
    origin, unit_ns = _parse_cf_time_units(attributes.get("units"))
    scalar = _init_scalar(objects, f"{folder}/init_time/c")
    offset_ns = scalar * unit_ns
    if offset_ns % 1_000 != 0:
        raise _bad_init_time()
    try:
        embedded = origin + timedelta(microseconds=offset_ns // 1_000)
    except OverflowError as error:
        raise _bad_init_time() from error
    if embedded != run.starts_at:
        raise _bad_init_time()


def _check_note(objects: StoreObjects, folder: str, run: Run) -> None:
    note = objects.document(f"{folder}/{_FIELD}/zarr.json")
    if not isinstance(note, dict) or not isinstance(note.get("attributes"), dict):
        raise unreadable()
    attributes = note["attributes"]
    if (
        any(note.get(name) != value for name, value in _NOTE.items())
        or any(attributes.get(name) != value for name, value in _MEANING.items())
        or _RECODED & attributes.keys()
    ):
        raise unreadable()
    path, count = f"{folder}/lead_time/c/0", _LEADS * 8
    leads = _front(objects, path, _packed_bytes(objects, path, count), count)
    if not np.array_equal(np.frombuffer(leads, "<i8"), np.arange(1, _LEADS + 1)):
        raise unreadable()
    _check_init_time(objects, folder, run)


@dataclass(frozen=True, slots=True)
class _Header:
    size: int
    head: bytes
    version: str


def _packed_bytes(objects: StoreObjects, path: str, count: int) -> _Header:
    """The size of an object that unpacks to so many bytes; it fixes the version that is read."""
    size, head = objects.opened(path, _HEAD_BYTES)
    try:
        whole = get_frame_info(head).decompressed_size
    except ZstdError as error:
        raise unreadable() from error
    if whole != count:
        raise unreadable()
    version = objects.version(path)
    if not re.fullmatch(r'"[!#-~\x80-\xff]*"', version):
        raise unreadable()
    return _Header(size, head, version)


def _front(objects: StoreObjects, path: str, header: _Header, count: int) -> bytearray:
    """The first bytes of an object once they are unpacked."""
    reader = ZstdDecompressor()
    at = len(header.head)
    try:
        front = bytearray(reader.decompress(header.head, count))
        while len(front) < count:
            body = objects.part(path, at, min(PART_BYTES, header.size - at))
            at += len(body)
            front += reader.decompress(body, count - len(front))
    except ZstdError as error:
        raise unreadable() from error
    return front


def _cell(latitude: float, longitude: float) -> tuple[int, int]:
    """As the paid service chooses it, also halfway between two cells."""
    row = nearest(np.float32(latitude) - _SOUTH, _STEP)
    # The service counts from 180° W, the files from Greenwich.
    column = nearest(np.float32(longitude) - WEST, _STEP) - _COLUMNS // 2
    return row, column % _COLUMNS


_FIRST_ROW, _FIRST_COLUMN = _cell(35.8, 25.6)
_LAST_ROW, _LAST_COLUMN = _cell(42.3, 45.0)
BOX_SHAPE = (HOURS, _LAST_ROW - _FIRST_ROW + 1, _LAST_COLUMN - _FIRST_COLUMN + 1)


def box_cell(latitude: float, longitude: float) -> tuple[int, int] | None:
    row, column = _cell(latitude, longitude)
    if _FIRST_ROW <= row <= _LAST_ROW and _FIRST_COLUMN <= column <= _LAST_COLUMN:
        return row - _FIRST_ROW, column - _FIRST_COLUMN
    return None


def _publication(
    run: Run, written: datetime | None, now: datetime, *, day: date | None = None
) -> datetime | None:
    if written is None:
        cutoff = last_use(run) if day is None else datetime.combine(run.day, time(), UTC)
        if now >= cutoff:
            raise unreadable()
    elif not run.starts_at <= written <= now:
        raise unreadable()
    elif weathernext_arrival(run, written) > datetime.combine(run.day, time(), UTC):
        raise OpenMeteoError(WRITTEN_LATE, retryable=False)
    return written


def _follows_the_sun(
    light: npt.NDArray[np.float32], day: date, points: Sequence[tuple[float, float]]
) -> npt.NDArray[np.bool_]:
    """Whether the hours and places are the ones meant: a shifted grid is as finite as this one."""
    midnight = np.datetime64(datetime.combine(day, time()), "s")
    starts = midnight + np.arange(HOURS) * np.timedelta64(1, "h")
    sun = np.stack([hour_mid_elevation(Site(*point, 0.0), starts) for point in points])
    return ((sun <= _CLEAR_OF_THE_HORIZON_DEGREES) | (light > 0)).all(axis=1) & (
        (sun >= -_CLEAR_OF_THE_HORIZON_DEGREES) | (light <= _MOST_NIGHT_LIGHT)
    ).all(axis=1)


def _point_content(
    light: npt.NDArray[np.float32],
    day: date,
    points: Sequence[tuple[float, float]],
    published: datetime,
    renewal: RenewalSlice | None = None,
) -> Content:
    follows_sun = _follows_the_sun(light, day, points)
    if renewal is None and not follows_sun.any():
        raise unreadable()
    light[~follows_sun] = np.nan
    return Content(
        np.where(light < 0, light, rounded(light, 1)),
        {"points": [list(p) for p in points], "hours_end_utc": list(range(1, HOURS + 1))},
        published,
        per_unit=1,
        renewal=renewal,
    )


def renewal_points(
    renewal: RenewalSlice,
    day: date,
    points: Sequence[tuple[float, float]],
    published: datetime,
) -> Content:
    cells = [box_cell(*point) for point in points]
    if None in cells:
        raise unreadable()
    rows, columns = np.array(cells).T
    box = np.frombuffer(renewal.values, "<f4").reshape(BOX_SHAPE)
    return _point_content(box[:, rows, columns].T, day, points, published, renewal)


def read_weathernext_files(
    objects: StoreObjects,
    run: Run,
    points: Sequence[tuple[float, float]],
    *,
    day: date | None = None,
    cached: RenewalSlice | None = None,
) -> Content:
    """The mean of each hour of the target UTC day in whole W/m², as the paid service gives it."""
    target = run.day if day is None else day
    folder = f"zarr/2026_to_present/{run.starts_at:%Y%m%d_%H}hr_01_preds/predictions.zarr"
    # The first array ends an hour after the run's start.
    ends = range(1, HOURS + 1)
    paths = [f"{folder}/{_FIELD}/c/{run.hours_to(end, day=target) - 1}/0/0" for end in ends]
    size = _ROWS * _COLUMNS * _VALUE_BYTES
    headers, written = [], []
    for hour, path in enumerate(paths):
        headers.append(_packed_bytes(objects, path, size))
        written.append(_publication(run, objects.generation(path), _now(UTC), day=day))
        if hour == 0:
            _check_note(objects, folder, run)
    published = (
        max(value for value in written if value is not None) if None not in written else None
    )

    renewal = day is not None and run.starts_at.hour in (18, 0)
    places = points or ((35.8, 25.6), (39.0, 35.0), (42.3, 45.0))
    rows, columns = np.array([_cell(*point) for point in places]).T
    box = np.empty(BOX_SHAPE, "<f4") if renewal or not points else None
    previous = np.frombuffer(cached.values, "<f4").reshape(BOX_SHAPE) if cached else None
    count = (
        (max(int(rows.max()), _LAST_ROW if box is not None else 0) + 1) * _COLUMNS * _VALUE_BYTES
    )
    light = np.empty((len(places), HOURS), np.float32)
    for hour, (path, header) in enumerate(zip(paths, headers, strict=True)):
        if (
            renewal
            and box is not None
            and previous is not None
            and cached is not None
            and cached.versions[hour] == header.version
        ):
            box[hour] = previous[hour]
            continue
        globe = np.frombuffer(_front(objects, path, header, count), "<f4").reshape(-1, _COLUMNS)
        if not renewal:
            light[:, hour] = globe[rows, columns] / np.float32(HOUR.total_seconds())
        if box is not None:
            box[hour] = globe[
                _FIRST_ROW : _LAST_ROW + 1, _FIRST_COLUMN : _LAST_COLUMN + 1
            ] / np.float32(HOUR.total_seconds())
    stamp = published or _now(UTC)
    if box is None:
        return _point_content(light, target, places, stamp)
    if renewal:
        return renewal_points(
            RenewalSlice(tuple(h.version for h in headers), box.tobytes()), target, points, stamp
        )
    if not _follows_the_sun(light, target, places).any():
        raise unreadable()
    return Content(
        np.where(box < 0, box, rounded(box, 1)),
        {
            "hours_end_utc": list(ends),
            "latitudes": axis(35.8, 0.1, BOX_SHAPE[1]),
            "longitudes": axis(25.6, 0.1, BOX_SHAPE[2]),
        },
        stamp,
        per_unit=1,
    )
