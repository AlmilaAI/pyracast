"""What the forecast reads of the stored runs."""

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

import numpy as np
from django.db import DatabaseError
from django.db.models import Count, Exists, F, OuterRef, Q, QuerySet

from pyracast.db import limited_transaction
from pyracast.hosted_weather.points import rounded_point
from pyracast.openmeteo.client import OpenMeteoError
from pyracast.openmeteo.public_store.child import NOT_READY
from pyracast.openmeteo.series import HOUR, Model, Point, Variable, stamp

from .models import CentreRun
from .runs import DAY, LAST_LOOK_BEFORE_DAY, Source, last_day_looked_for
from .values import Values, unpacked

logger = logging.getLogger(__name__)
# One ten-kilometre cell can miss clouds over the plant.
MET_OFFICE_RING = 2
# The forecast can do without any one of them, so nothing else says that one fell silent. A source
# that is no longer asked for has to leave the list.
_LIGHT = (Source.ENSEMBLE, Source.MET_OFFICE, Source.WEATHERNEXT)
_SILENT_AFTER = timedelta(days=3)
# A forecast waits for the stored run no longer than this; the other roads come next.
_QUERY_LIMIT = timedelta(seconds=2)
# By the last look for the run's day.
CAME_IN_TIME = Q(published_at__lte=F("day") - LAST_LOOK_BEFORE_DAY)
_FOR_THE_BID = Q(source=Source.WEATHERNEXT, starts_at__gte=F("day") - DAY)


def _runs_of_the_morning() -> QuerySet[CentreRun]:
    """Without WeatherNext's run for the bid, which is kept but which no forecast reads yet."""
    return CentreRun.objects.exclude(_FOR_THE_BID)


def runs_by_day(
    source: Source,
    first: date,
    last: date,
    known_at: datetime,
    *,
    include_bid: bool = False,
    place: Point | None = None,
) -> dict[date, CentreRun]:
    """The newest available run for each day, checking the target point when supplied.
    The days before the last keep the run of their own morning, as the
    corrections learnt them; WeatherNext's pre-bid run is only read for the target day when
    `include_bid` is set and never enters history."""
    base = CentreRun.objects if include_bid else _runs_of_the_morning()
    history = CAME_IN_TIME & ~_FOR_THE_BID if include_bid else CAME_IN_TIME
    held = base.filter(
        Q(day=last) | history,
        (~Q(day=last) | Q(read_at__lte=known_at)) if place else Q(),
        source=source,
        day__range=(first, last),
        gap="",
        published_at__lte=known_at,
    )
    return {
        run.day: run
        for run in held.defer("content").order_by("starts_at")
        if place is None or (covers(run, place) and (run.day != last or _readable(run, place)))
    }


def newest_light_runs() -> QuerySet[CentreRun]:
    """The last run of each source of light that came in time; none of a source without one."""
    kept = _runs_of_the_morning().filter(CAME_IN_TIME, gap="")
    later = kept.filter(source=OuterRef("source"), starts_at__gt=OuterRef("starts_at"))
    return kept.filter(~Exists(later), source__in=_LIGHT)


def silent_condition(now: datetime) -> Q:
    """Of a source's last run in time: there is none for the last three days."""
    return Q(day__lte=last_day_looked_for(now) - _SILENT_AFTER)


@dataclass(frozen=True)
class SourceState:
    source: Source
    last: CentreRun | None
    days: int
    days_late: int
    days_missing: int


def source_states() -> list[SourceState]:
    """The last run of each source, the days it is held for, those with a run that came after the
    last look and those without any run."""
    days = {
        source: (held, late, asked - held)
        for source, held, late, asked in _runs_of_the_morning()
        .values("source")
        .annotate(
            held=Count("day", distinct=True, filter=Q(gap="")),
            late=Count("day", distinct=True, filter=Q(gap="") & ~CAME_IN_TIME),
            asked=Count("day", distinct=True),
        )
        .values_list("source", "held", "late", "asked")
    }
    last = {
        run.source: run
        for run in _runs_of_the_morning()
        .filter(gap="")
        .defer("content", "layout")
        .order_by("source", "-starts_at")
        .distinct("source")
    }
    return [
        SourceState(source, last.get(source), *days.get(source, (0, 0, 0))) for source in Source
    ]


def _values(run: CentreRun) -> Values:
    return unpacked(bytes(run.content or b""), run.layout["shape"], run.layout["per_unit"])


def _nearest(along: Mapping[str, Any], degrees: float, *, ring: int = 0) -> slice:
    index = round((degrees - along["first"]) / along["step"])
    if not ring <= index < along["count"] - ring:
        raise ValueError("The place lies outside the stored box.")
    return slice(index - ring, index + ring + 1)


def covers(run: CentreRun, place: Point) -> bool:
    try:
        if run.source in (Source.WEATHERNEXT, Source.CLOUD_LAYERS):
            point = rounded_point(place.latitude, place.longitude)
            return [point.latitude, point.longitude] in run.layout["points"]
        ring = MET_OFFICE_RING if run.source == Source.MET_OFFICE else 0
        _nearest(run.layout["latitudes"], place.latitude, ring=ring)
        _nearest(run.layout["longitudes"], place.longitude, ring=ring)
    except ValueError:
        return False
    except LookupError, TypeError, ArithmeticError:
        logger.warning("invalid_centre_layout run=%s", run.pk)
        return False
    return True


def _readable(run: CentreRun, place: Point) -> bool:
    if run.source not in (Source.WEATHERNEXT, Source.CLOUD_LAYERS):
        return True
    point = rounded_point(place.latitude, place.longitude)
    try:
        values = values_at_point(run, point.latitude, point.longitude)
        return values is not None and bool(np.isfinite(values).all())
    except LookupError, TypeError, ValueError, ArithmeticError:
        logger.warning("invalid_centre_values run=%s", run.pk)
        return False


def light_at(run: CentreRun, latitude: float, longitude: float, *, ring: int = 0) -> Values:
    """W/m² at a place, the mean of its cell and the rings of cells around it.

    The other axes stay as the run's layout names them: time and member, or field and time.
    """
    rows = _nearest(run.layout["latitudes"], latitude, ring=ring)
    columns = _nearest(run.layout["longitudes"], longitude, ring=ring)
    light: Values = _values(run)[..., rows, columns].mean(axis=(-2, -1))
    return light


def same_at_every_shared_point(one: CentreRun, other: CentreRun) -> bool:
    """Of two runs that are kept by weather point; no if they share none. The digest also knows
    the numbers of one whose content is damaged."""
    if (one.sha256, one.layout["points"]) == (other.sha256, other.layout["points"]):
        return True
    said, held = (
        dict(zip(map(tuple, run.layout["points"]), _values(run), strict=True))
        for run in (one, other)
    )
    shared = said.keys() & held.keys()
    return bool(shared) and all(np.array_equal(said[point], held[point]) for point in shared)


def values_at_point(run: CentreRun, latitude: float, longitude: float) -> Values | None:
    """Of a run that is kept by weather point; none for one that came after the reading."""
    points, place = run.layout["points"], [latitude, longitude]
    if place not in points:
        return None
    values: Values = _values(run)[points.index(place)]
    return values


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
