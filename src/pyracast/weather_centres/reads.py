"""What the forecast reads of the stored runs."""

import logging
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from functools import cached_property
from typing import Any

import numpy as np
from django.db import DatabaseError, connection
from django.db.models import (
    Count,
    Exists,
    F,
    IntegerField,
    Min,
    OuterRef,
    Q,
    QuerySet,
    Subquery,
)
from django.db.models.expressions import RawSQL
from django.db.models.functions import Cast, ExtractHour
from psycopg import sql

from pyracast.db import limited_transaction
from pyracast.hosted_weather.models import WeatherFeed, WeatherFeedStatus
from pyracast.hosted_weather.points import rounded_point
from pyracast.hosted_weather.selection import held_named_runs
from pyracast.openmeteo.access import Mode
from pyracast.openmeteo.client import OpenMeteoError
from pyracast.openmeteo.public_store.child import NOT_READY
from pyracast.openmeteo.series import HOUR, Model, Point, Variable, stamp

from .models import CentreRun
from .runs import (
    CENTRE_SOURCES,
    DAY,
    HOSTED_MODELS,
    HOSTED_SOURCES,
    LAST_LOOK_BEFORE_DAY,
    Run,
    Source,
    aifs_runs,
    bid_run,
    cloud_run,
    ensemble_run,
    evening_run,
    gfs_evening_run,
    icon_run,
    ifs_runs,
    later_runs,
    morning_run,
    weathernext_runs,
)
from .schedule import (
    FIRST_DELAY,
    GAP_AFTER,
    HABIT_RUNS,
    SILENCE_MARGIN,
    Habit,
    decision_deadline,
    habit_of,
)
from .values import MISSING_LIGHT, Values, unpacked

logger = logging.getLogger(__name__)
# One ten-kilometre cell can miss clouds over the plant.
MET_OFFICE_RING = 2
# A forecast waits for the stored run no longer than this; the other roads come next.
_QUERY_LIMIT = timedelta(seconds=2)
# By the last look for the run's day.
CAME_IN_TIME = Q(published_at__lte=F("day") - LAST_LOOK_BEFORE_DAY)
# WeatherNext runs initialised on or after the day before their valid day never enter history.
_AFTER_MORNING = Q(source=Source.WEATHERNEXT, starts_at__gte=F("day") - DAY)
# The earlier of two days supplied by the same initialisation has separate point coverage.
FOR_TODAY = Q(source=Source.WEATHERNEXT, starts_at__gt=F("day") - DAY)
# Primary arrivals exclude WeatherNext's earlier-day renewals except 06 UTC, whose only day is that.
PRIMARY_ARRIVAL = ~(FOR_TODAY & ~Q(starts_at__hour=6))
# The 06 and 12 UTC runs can already renew tomorrow. The 18 UTC run waits for its own day.
SAME_DAY_ONLY = Q(source=Source.WEATHERNEXT, starts_at__gte=F("day") - timedelta(hours=6))


def _runs_of_the_morning() -> QuerySet[CentreRun]:
    """Keep only morning runs in correction history."""
    return CentreRun.objects.exclude(_AFTER_MORNING)


def versioned_runs() -> QuerySet[CentreRun]:
    # A repair can replace a map without changing the source's identifier or declared digest.
    return CentreRun.objects.annotate(_map_version=RawSQL("ROW(xmin, ctid)::text", ()))


def runs_by_day(
    source: Source,
    first: date,
    last: date,
    known_at: datetime,
    *,
    include_bid: bool = False,
    include_today: bool = False,
    place: Point | None = None,
    missing: set[date] | None = None,
) -> dict[date, CentreRun]:
    """The newest available run for each day, checking the target point when supplied.
    The days before the last keep the run of their own morning, as the
    corrections learnt them; later WeatherNext runs are only read for the target
    day when explicitly requested and never enter history."""
    if include_today:
        target = Q(day=last)
    elif include_bid:
        target = Q(day=last) & ~SAME_DAY_ONLY
    else:
        target = Q(day=last) & ~_AFTER_MORNING
    history = CAME_IN_TIME & ~_AFTER_MORNING
    held = versioned_runs().filter(
        target | history,
        source=source,
        day__range=(first, last),
        gap="",
        published_at__lte=known_at,
    )
    if place is not None:
        held = held.filter(Q(read_at__lte=known_at) | (Q(part=0) & ~Q(day=last)))
    chosen: dict[date, CentreRun] = {}
    for run in held.defer("content").order_by("day", "-starts_at", "part"):
        if run.day in chosen:
            continue
        if place is not None:
            # A gridded history must still decode with its original coverage or fail the version.
            if (
                run.day == last or source in (Source.WEATHERNEXT, Source.CLOUD_LAYERS)
            ) and not covers(run, place):
                continue
            if run.day == last and not _readable(run, place):
                if missing is not None:
                    missing.add(last)
                continue
        chosen[run.day] = run
    return chosen


def _first_parts_with_values() -> QuerySet[CentreRun]:
    kept = _runs_of_the_morning().filter(gap="")
    earlier_part = kept.filter(
        source=OuterRef("source"),
        starts_at=OuterRef("starts_at"),
        day=OuterRef("day"),
        part__lt=OuterRef("part"),
    )
    return kept.filter(~Exists(earlier_part))


type Cycle = tuple[Source, int]


def watched_sources(centre_sources: Collection[Source] = CENTRE_SOURCES) -> tuple[Source, ...]:
    """Every weather source watched for silence: centre runs, DWD ICON and hosted store runs."""
    return tuple(dict.fromkeys((*centre_sources, Source.ICON, *HOSTED_SOURCES)))


def _arrival_runs_sql(sources: Collection[Source]) -> tuple[sql.Composable, list[Any]]:
    """Compiles the arrival-runs CTE from `PRIMARY_ARRIVAL` and `CentreRunState`."""
    centre = [s for s in sources if s in CENTRE_SOURCES]
    hosted = [s for s in sources if s in HOSTED_SOURCES]
    branches: list[sql.Composable] = []
    params: list[Any] = []
    if centre:
        qs = (
            CentreRun.objects.filter(PRIMARY_ARRIVAL, gap="", source__in=centre)
            .values("source", "starts_at")
            .annotate(
                cycle=Cast(ExtractHour("starts_at", tzinfo=UTC), IntegerField()),
                delay=Min("published_at") - F("starts_at"),
            )
            .values("source", "cycle", "starts_at", "delay")
        )
        centre_sql, centre_params = qs.query.sql_with_params()
        branches.append(sql.SQL(centre_sql))
        params.extend(centre_params)
    if hosted:
        branches.append(
            sql.SQL(
                """
                SELECT
                    source,
                    EXTRACT(HOUR FROM starts_at AT TIME ZONE 'UTC')::int AS cycle,
                    starts_at,
                    first_seen_at - starts_at AS delay
                FROM weather_centres_centrerunstate
                WHERE source = ANY(%s::smallint[])
                  AND first_seen_at IS NOT NULL
                  AND held_at IS NOT NULL
                """
            )
        )
        params.append([int(source) for source in hosted])
    return sql.SQL(" UNION ALL ").join(branches), params


def _arrivals_and_habits(
    sources: Collection[Source],
) -> tuple[dict[Source, datetime], dict[Cycle, Habit]]:
    """Latest arrived start time and learnt per-cycle habit from CentreRun and CentreRunState."""
    runs_sql, runs_params = _arrival_runs_sql(sources)
    latest: dict[Source, datetime] = {}
    delays: dict[Cycle, list[timedelta]] = {}
    with connection.cursor() as cursor:
        cursor.execute(
            sql.SQL(
                """
                WITH runs AS MATERIALIZED ({runs}),
                ranked AS (
                    SELECT
                        source,
                        cycle,
                        delay,
                        ROW_NUMBER() OVER (PARTITION BY source, cycle ORDER BY starts_at DESC) AS rn
                    FROM runs
                    WHERE delay >= INTERVAL '0' AND delay < make_interval(secs => %s)
                )
                SELECT 0, source, NULL::int, MAX(starts_at), NULL::interval
                FROM runs
                GROUP BY source
                UNION ALL
                SELECT 1, source, cycle, NULL::timestamptz, delay
                FROM ranked
                WHERE rn <= %s
                """
            ).format(runs=runs_sql),
            [*runs_params, int(GAP_AFTER.total_seconds()), HABIT_RUNS],
        )
        for kind, source_id, cycle, starts_at, delay in cursor.fetchall():
            source = Source(source_id)
            if kind == 0:
                latest[source] = starts_at
            else:
                delays.setdefault((source, int(cycle)), []).append(delay)
    return latest, {key: habit_of(key[0], values) for key, values in delays.items()}


def habits_by_cycle(sources: Collection[Source] = tuple(Source)) -> dict[Cycle, Habit]:
    """Learns each (source, UTC cycle hour) arrival habit from its last 14 arrivals."""
    return _arrivals_and_habits(sources)[1] if sources else {}


def newest_arrived_runs(sources: Collection[Source]) -> QuerySet[CentreRun]:
    """The newest non-gap arrival of each centre source, including late, pre-bid and 06 UTC runs."""
    centre = [s for s in sources if s in CENTRE_SOURCES]
    latest = (
        CentreRun.objects.filter(PRIMARY_ARRIVAL, gap="", source__in=centre)
        .order_by("source", "-starts_at", "part")
        .distinct("source")
        .values("pk")
    )
    return CentreRun.objects.filter(pk__in=Subquery(latest))


def _expected_runs(source: Source, now: datetime) -> list[Run]:
    today = now.astimezone(UTC).date()
    days = [today + offset * DAY for offset in range(-2, 3)]
    if source == Source.ENSEMBLE:
        return [ensemble_run(day) for day in days]
    if source == Source.MET_OFFICE:
        return [run for day in days for run in (evening_run(day), morning_run(day))]
    if source == Source.CLOUD_LAYERS:
        return [cloud_run(day) for day in days]
    if source == Source.ICON:
        return [icon_run(day) for day in days]
    if source == Source.IFS:
        return [run for day in days for run in ifs_runs(day)]
    if source == Source.AIFS:
        return [run for day in days for run in aifs_runs(day)]
    if source == Source.GFS:
        return [gfs_evening_run(day) for day in days]
    return [
        run for day in days for run in (*weathernext_runs(day), bid_run(day), later_runs(day)[1])
    ]


_HOSTED_SILENCE_MODELS: Mapping[Source, Model] = {
    Source.ICON: Model.ICON_GLOBAL,
    **HOSTED_MODELS,
}


def _active_hosted_points() -> list[Point] | None:
    points = [
        Point(float(lat), float(lon))
        for lat, lon in WeatherFeed.objects.filter(mode=Mode.PAID)
        .exclude(status=WeatherFeedStatus.STOPPED)
        .values_list("latitude", "longitude")
        .distinct()
    ]
    return points or None


def _is_overdue(run: Run, now: datetime, habit: Habit | None) -> bool:
    decision = decision_deadline(run)
    if decision is not None and decision <= now:
        return True
    limit = now - run.starts_at - SILENCE_MARGIN
    first_delay = FIRST_DELAY[run.source]
    if habit is None or habit.second_latest is None:
        return limit >= first_delay + SILENCE_MARGIN
    if habit.count >= HABIT_RUNS:
        return habit.second_latest <= limit
    return limit >= first_delay and habit.second_latest <= limit


def silent_sources(now: datetime, sources: Collection[Source] = tuple(Source)) -> list[Source]:
    """Watched sources past their habit or decision deadline without an arrived run."""
    if not sources:
        return []
    latest, habits = _arrivals_and_habits(sources)
    expected = {
        source: [run for run in _expected_runs(source, now) if run.starts_at < now]
        for source in sources
    }
    hosted_pairs: list[tuple[Model, datetime]] = []
    for source, runs in expected.items():
        model = _HOSTED_SILENCE_MODELS.get(source)
        if model is None:
            continue
        if source in latest:
            hosted_pairs.extend(
                (model, run.starts_at) for run in runs if run.starts_at > latest[source]
            )
        elif source in HOSTED_SOURCES:
            hosted_pairs.extend((model, run.starts_at) for run in runs)
    if hosted_pairs:
        held = held_named_runs(hosted_pairs, _active_hosted_points(), now)
        for source, model in _HOSTED_SILENCE_MODELS.items():
            held_hours = [hour for (m, hour), by_point in held.items() if m == model and by_point]
            if held_hours and (source in HOSTED_SOURCES or source in latest):
                newest = max(held_hours)
                latest[source] = max(newest, latest[source]) if source in latest else newest
    return sorted(
        source
        for source, runs in expected.items()
        if source in latest
        and any(
            run.starts_at > latest[source]
            and _is_overdue(run, now, habits.get((source, run.starts_at.hour)))
            for run in runs
        )
    )


def silent_condition(now: datetime, sources: Collection[Source] = CENTRE_SOURCES) -> Q:
    """Of each watched centre source: a run past its habit or decision deadline has not arrived."""
    silent = silent_sources(now, sources)
    # Never return Q(pk__in=[]): Django raises EmptyResultSet inside ExpressionWrapper.
    return Q(source__in=silent) if silent else Q(source__in=[-1])


@dataclass(frozen=True)
class SourceState:
    source: Source
    last: CentreRun | None
    days: int
    days_late: int
    days_missing: int


def source_states() -> list[SourceState]:
    """The last run of each centre source, the days it is held for, those with a run that came
    after the last look and those without any run."""
    asked = dict(
        _runs_of_the_morning()
        .values("source")
        .annotate(days=Count("day", distinct=True))
        .values_list("source", "days")
    )
    days = {
        source: (held, late)
        for source, held, late in _first_parts_with_values()
        .values("source")
        .annotate(
            held=Count("day", distinct=True),
            late=Count("day", distinct=True, filter=~CAME_IN_TIME),
        )
        .values_list("source", "held", "late")
    }
    last = {
        run.source: run
        for run in _runs_of_the_morning()
        .filter(gap="")
        .defer("content", "layout")
        .order_by("source", "-starts_at", "part")
        .distinct("source")
    }
    return [
        SourceState(source, last.get(source), held, late, asked.get(source, 0) - held)
        for source in CENTRE_SOURCES
        for held, late in (days.get(source, (0, 0)),)
    ]


def _values(run: CentreRun) -> Values:
    return unpacked(bytes(run.content or b""), run.layout["shape"], run.layout["per_unit"])


def _nearest(along: Mapping[str, Any], degrees: float, *, ring: int = 0) -> slice:
    index = round((degrees - along["first"]) / along["step"])
    if not ring <= index < along["count"] - ring:
        raise ValueError("The place lies outside the stored box.")
    return slice(index - ring, index + ring + 1)


type Cell = tuple[slice, slice]
type Place = Point | Cell


def _cell(run: CentreRun, place: Point, ring: int) -> Cell:
    return (
        _nearest(run.layout["latitudes"], place.latitude, ring=ring),
        _nearest(run.layout["longitudes"], place.longitude, ring=ring),
    )


def place_in_run(run: CentreRun, place: Point) -> Place:
    """Where the run keeps what it says of the place: around its cell, or at its weather point."""
    if run.source in (Source.WEATHERNEXT, Source.CLOUD_LAYERS):
        return rounded_point(place.latitude, place.longitude)
    return _cell(run, place, MET_OFFICE_RING if run.source == Source.MET_OFFICE else 0)


def covers(run: CentreRun, place: Point) -> bool:
    try:
        point = place_in_run(run, place)
        if isinstance(point, Point):
            return [point.latitude, point.longitude] in run.layout["points"]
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


def _light(grid: Values, cell: Cell) -> Values:
    """W/m² at a place, the mean of its cell and the rings of cells around it.

    The other axes stay as the run's layout names them: time and member, or field and time.
    """
    rows, columns = cell
    values = grid[..., rows, columns]
    present = values != MISSING_LIGHT
    count = present.sum(axis=(-2, -1))
    light: Values = np.divide(
        values.sum(axis=(-2, -1), where=present),
        count,
        out=np.full(count.shape, np.nan),
        where=count > 0,
    )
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
    return RunValues(run).at(Point(latitude, longitude))


@dataclass
class RunValues:
    run: CentreRun

    @cached_property
    def _all(self) -> Values:
        return _values(self.run)

    def at(self, place: Place) -> Values | None:
        if not isinstance(place, Point):
            return _light(self._all, place)
        points = self.run.layout["points"]
        pair = [place.latitude, place.longitude]
        if pair not in points:
            return None
        values: Values = self._all[points.index(pair)]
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
