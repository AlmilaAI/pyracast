"""What the forecast reads of the stored runs."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

from django.db import DatabaseError
from django.db.models import Count, Q

from pyracast.db import limited_transaction
from pyracast.openmeteo.client import OpenMeteoError
from pyracast.openmeteo.public_store.child import NOT_READY
from pyracast.openmeteo.series import HOUR, Model, Point, Variable, stamp

from .models import CentreRun
from .runs import Source
from .values import Values, unpacked

# A forecast waits for the stored run no longer than this; the other roads come next.
_QUERY_LIMIT = timedelta(seconds=2)


def runs_by_day(
    source: Source, first: date, last: date, known_at: datetime
) -> dict[date, CentreRun]:
    """The newest run for each day that had come by then, without the days that have none and
    without the values."""
    held = CentreRun.objects.filter(
        source=source, day__range=(first, last), gap="", published_at__lte=known_at
    )
    return {run.day: run for run in held.defer("content").order_by("starts_at")}


@dataclass(frozen=True)
class SourceState:
    source: Source
    last: CentreRun | None
    days: int
    days_missing: int


def source_states() -> list[SourceState]:
    """The last run of each source, the days it is held for and those without any run in time."""
    days = {
        source: (held, asked - held)
        for source, held, asked in CentreRun.objects.values("source")
        .annotate(
            held=Count("day", distinct=True, filter=Q(gap="")), asked=Count("day", distinct=True)
        )
        .values_list("source", "held", "asked")
    }
    last = {
        run.source: run
        for run in CentreRun.objects.filter(gap="")
        .defer("content", "layout")
        .order_by("source", "-starts_at")
        .distinct("source")
    }
    return [SourceState(source, last.get(source), *days.get(source, (0, 0))) for source in Source]


def _values(run: CentreRun) -> Values:
    return unpacked(bytes(run.content or b""), run.layout["shape"], run.layout["per_unit"])


def _nearest(along: Mapping[str, Any], degrees: float, *, ring: int = 0) -> slice:
    index = round((degrees - along["first"]) / along["step"])
    if not ring <= index < along["count"] - ring:
        raise ValueError("The place lies outside the stored box.")
    return slice(index - ring, index + ring + 1)


def light_at(run: CentreRun, latitude: float, longitude: float, *, ring: int = 0) -> Values:
    """W/m² at a place, the mean of its cell and the rings of cells around it.

    The other axes stay as the run's layout names them: time and member, or field and time.
    """
    rows = _nearest(run.layout["latitudes"], latitude, ring=ring)
    columns = _nearest(run.layout["longitudes"], longitude, ring=ring)
    light: Values = _values(run)[..., rows, columns].mean(axis=(-2, -1))
    return light


def clouds_at(run: CentreRun, latitude: float, longitude: float) -> Values | None:
    """Percent by layer and instant; none for a point that came after the reading."""
    try:
        place = run.layout["points"].index([latitude, longitude])
    except ValueError:
        return None
    clouds: Values = _values(run)[place]
    return clouds


def icon_answer(model: Model, point: Point, run: datetime, hours: int) -> dict[str, object]:
    """The German run at a weather point as the hosted service answers, without the clouds and the
    hours of night."""
    not_ready = OpenMeteoError(NOT_READY, retryable=True)
    if model != Model.ICON_GLOBAL:
        raise not_ready
    try:
        with limited_transaction(_QUERY_LIMIT):
            row = CentreRun.objects.filter(source=Source.ICON, starts_at=run, gap="").first()
    except DatabaseError:
        raise OpenMeteoError("provider_request_failed", retryable=True) from None
    place = [point.latitude, point.longitude]
    if row is None or place not in row.layout.get("points", ()):
        raise not_ready
    try:
        return _answer(row, row.layout["points"].index(place), hours)
    except (KeyError, IndexError, TypeError, ValueError) as error:
        raise OpenMeteoError("invalid_provider_schema", retryable=True) from error


def _answer(row: CentreRun, index: int, hours: int) -> dict[str, object]:
    stamps = row.layout["stamps"]
    values = _values(row)[index]
    columns = {}
    for (name, times, plus), kept in zip(row.layout["fields"], values, strict=True):
        column: list[float | None] = [None] * hours
        for at, value in zip(stamps, kept, strict=True):
            column[at] = round((float(value) - plus) / times, 2)
        columns[name] = column
    latitude, longitude, elevation = row.layout["cells"][index]
    return {
        "latitude": latitude,
        "longitude": longitude,
        "elevation": elevation,
        "utc_offset_seconds": 0,
        "hourly_units": {"time": "iso8601", **{name: Variable(name).unit for name in columns}},
        "hourly": {"time": [stamp(row.starts_at + at * HOUR) for at in range(hours)], **columns},
    }
