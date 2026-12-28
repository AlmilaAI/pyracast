"""What the forecast reads of the stored runs."""

import logging
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from functools import cached_property
from typing import Any

import numpy as np
from django.db import DatabaseError, connection
from django.db.backends.base.base import BaseDatabaseWrapper
from django.db.models import (
    BooleanField,
    Count,
    Exists,
    Expression,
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
from django.db.models.sql.compiler import SQLCompiler
from psycopg import sql

from pyracast.db import limited_transaction
from pyracast.hosted_weather.completeness import LEADING_GAP
from pyracast.hosted_weather.contracts import CONTRACT_VERSION, contract_sha256
from pyracast.hosted_weather.points import rounded_point
from pyracast.hosted_weather.selection import MAX_ELEVATION_M, MIN_ELEVATION_M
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


def habits_by_cycle(sources: Collection[Source] = tuple(Source)) -> dict[Cycle, Habit]:
    """Learns each (source, UTC cycle hour) arrival habit from its last 14 arrivals."""
    if not sources:
        return {}
    runs_sql, runs_params = _arrival_runs_sql(sources)
    delays: dict[Cycle, list[timedelta]] = {}
    with connection.cursor() as cursor:
        cursor.execute(
            sql.SQL(
                """
                WITH runs AS ({runs}),
                ranked AS (
                    SELECT
                        source,
                        cycle,
                        delay,
                        ROW_NUMBER() OVER (PARTITION BY source, cycle ORDER BY starts_at DESC) AS rn
                    FROM runs
                    WHERE delay >= INTERVAL '0' AND delay < make_interval(secs => %s)
                )
                SELECT source, cycle, delay
                FROM ranked
                WHERE rn <= %s
                """
            ).format(runs=runs_sql),
            [*runs_params, int(GAP_AFTER.total_seconds()), HABIT_RUNS],
        )
        for source_id, cycle, delay in cursor.fetchall():
            delays.setdefault((Source(source_id), int(cycle)), []).append(delay)
    return {key: habit_of(key[0], values) for key, values in delays.items()}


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


type _ExpectedColumns = tuple[
    list[int],
    list[datetime],
    list[int],
    list[timedelta],
    list[bool],
    list[bool],
    list[bool],
]


def _expected_columns(now: datetime, sources: Collection[Source]) -> _ExpectedColumns:
    src_col: list[int] = []
    starts_col: list[datetime] = []
    cycle_col: list[int] = []
    lim_col: list[timedelta] = []
    dec_col: list[bool] = []
    first_col: list[bool] = []
    fb_col: list[bool] = []
    for source in sources:
        first_delay = FIRST_DELAY[source]
        for run in _expected_runs(source, now):
            if run.starts_at >= now:
                continue
            decision = decision_deadline(run)
            limit = now - run.starts_at - SILENCE_MARGIN
            src_col.append(int(source))
            starts_col.append(run.starts_at)
            cycle_col.append(run.starts_at.hour)
            lim_col.append(limit)
            dec_col.append(decision is not None and decision <= now)
            first_col.append(limit >= first_delay)
            fb_col.append(limit >= first_delay + SILENCE_MARGIN)
    return src_col, starts_col, cycle_col, lim_col, dec_col, first_col, fb_col


_HOSTED_SILENCE_MODELS: Mapping[Source, Model] = {
    Source.ICON: Model.ICON_GLOBAL,
    **HOSTED_MODELS,
}


def _required_mask(model: Model) -> str:
    leading_hours = int(LEADING_GAP[model] // HOUR)
    bits = ((1 << 72) - 1) ^ ((1 << leading_hours) - 1)
    return f"{bits:018x}"


def _hosted_latest_sql(
    now: datetime, sources: Collection[Source]
) -> tuple[sql.Composable, list[Any]] | None:
    """Pure-SQL newest eligible complete HostedRun per watched source."""
    watched = [s for s in sources if s in _HOSTED_SILENCE_MODELS]
    if not watched:
        return None
    models = [_HOSTED_SILENCE_MODELS[s].value for s in watched]
    source_ids = [int(s) for s in watched]
    contracts = [
        contract_sha256(Mode.PAID, _HOSTED_SILENCE_MODELS[s], "single_run") for s in watched
    ]
    req_masks = [_required_mask(_HOSTED_SILENCE_MODELS[s]) for s in watched]
    query = sql.SQL(
        """
        SELECT m.source, MAX(h.first_hour) AS latest_at
        FROM (
            WITH RECURSIVE pts(latitude, longitude) AS (
                (
                    SELECT latitude, longitude
                    FROM hosted_weather_hostedrun
                    ORDER BY latitude, longitude
                    LIMIT 1
                )
                UNION ALL
                SELECT next_pt.latitude, next_pt.longitude
                FROM pts
                CROSS JOIN LATERAL (
                    SELECT r.latitude, r.longitude
                    FROM hosted_weather_hostedrun r
                    WHERE (r.latitude, r.longitude) > (pts.latitude, pts.longitude)
                    ORDER BY r.latitude, r.longitude
                    LIMIT 1
                ) next_pt
            )
            SELECT latitude, longitude FROM pts
        ) pts
        CROSS JOIN UNNEST(%s::text[], %s::smallint[], %s::text[], %s::text[])
            AS m(model, source, sha, req_mask)
        CROSS JOIN LATERAL (
            SELECT r.first_hour
            FROM hosted_weather_hostedrun r
            JOIN hosted_weather_hostedrunevidence e
              ON e.run_id = r.id
             AND e.contract_version = %s
             AND e.contract_sha256 = m.sha
            JOIN hosted_weather_hostedrunavailability a
              ON a.run_id = r.id
             AND a.available_at <= %s
            LEFT JOIN hosted_weather_hostedrunwithdrawal w
              ON w.run_id = r.id
            WHERE r.latitude = pts.latitude
              AND r.longitude = pts.longitude
              AND r.model = m.model
              AND r.kind = 'single_run'
              AND r.mode = %s
              AND r.hour_count = 72
              AND (e.legacy
                   OR (r.cell_latitude BETWEEN -90 AND 90
                       AND r.cell_longitude BETWEEN -180 AND 180
                       AND r.elevation_m >= %s
                       AND r.elevation_m < %s))
              AND (w.run_id IS NULL OR w.withdrawn_at > %s)
              AND ((('x' || e.ghi_mask)::bit(72)
                    & ('x' || e.dni_mask)::bit(72)
                    & ('x' || e.dhi_mask)::bit(72)
                    & ('x' || e.temperature_2m_mask)::bit(72))
                   & ('x' || m.req_mask)::bit(72))
                  = ('x' || m.req_mask)::bit(72)
            ORDER BY r.first_hour DESC, r.version DESC
            LIMIT 1
        ) h
        GROUP BY m.source
        """
    )
    params: list[Any] = [
        models,
        source_ids,
        contracts,
        req_masks,
        CONTRACT_VERSION,
        now,
        Mode.PAID.value,
        MIN_ELEVATION_M,
        MAX_ELEVATION_M,
        now,
    ]
    return query, params


def silent_sources_sql(
    now: datetime, sources: Collection[Source] = tuple(Source)
) -> tuple[sql.Composable, list[Any]] | None:
    """Pure-SQL query returning one `source` row for each silent source among `sources`."""
    expected = _expected_columns(now, sources)
    if not expected[0]:
        return None
    runs_sql, runs_params = _arrival_runs_sql(sources)
    hosted = _hosted_latest_sql(now, sources)
    latest_parts: list[sql.Composable] = [
        sql.SQL("SELECT source, MAX(starts_at) AS latest_at FROM runs GROUP BY source")
    ]
    latest_params: list[Any] = []
    if hosted is not None:
        hosted_sql, hosted_params = hosted
        latest_parts.append(hosted_sql)
        latest_params.extend(hosted_params)
    latest_union = sql.SQL(" UNION ALL ").join(latest_parts)
    statement = sql.SQL(
        """
        WITH expected AS (
            SELECT * FROM UNNEST(
                %s::smallint[],
                %s::timestamptz[],
                %s::int[],
                %s::interval[],
                %s::boolean[],
                %s::boolean[],
                %s::boolean[]
            ) AS t(source, starts_at, cycle, lim, dec_passed, first_ok, fb_ok)
        ),
        runs AS MATERIALIZED ({runs}),
        latest AS (
            SELECT source, MAX(latest_at) AS latest_at
            FROM ({latest_union}) AS all_latest
            GROUP BY source
        ),
        ranked AS (
            SELECT
                source,
                cycle,
                delay,
                ROW_NUMBER() OVER (PARTITION BY source, cycle ORDER BY starts_at DESC) AS rn
            FROM runs
            WHERE delay >= INTERVAL '0' AND delay < %s
        ),
        cycle_stats AS (
            SELECT
                source,
                cycle,
                COUNT(*) AS valid_cnt,
                ARRAY_AGG(delay ORDER BY delay DESC) AS desc_delays
            FROM ranked
            WHERE rn <= %s
            GROUP BY source, cycle
        )
        SELECT DISTINCT l.source
        FROM latest l
        JOIN expected e
          ON e.source = l.source
         AND l.latest_at < e.starts_at
        LEFT JOIN cycle_stats s
          ON s.source = e.source
         AND s.cycle = e.cycle
        WHERE e.dec_passed
           OR (COALESCE(s.valid_cnt, 0) >= %s AND s.desc_delays[2] <= e.lim)
           OR (
               COALESCE(s.valid_cnt, 0) BETWEEN 2 AND %s - 1
               AND e.first_ok
               AND s.desc_delays[2] <= e.lim
           )
           OR (COALESCE(s.valid_cnt, 0) = 1 AND e.first_ok AND s.desc_delays[1] <= e.lim)
           OR (COALESCE(s.valid_cnt, 0) = 0 AND e.fb_ok)
        """
    ).format(runs=runs_sql, latest_union=latest_union)
    return statement, [
        *expected,
        *runs_params,
        *latest_params,
        GAP_AFTER,
        HABIT_RUNS,
        HABIT_RUNS,
        HABIT_RUNS,
    ]


def silent_sources(now: datetime, sources: Collection[Source] = tuple(Source)) -> list[Source]:
    """Watched sources past their habit or decision deadline without an arrived run."""
    built = silent_sources_sql(now, sources)
    if built is None:
        return []
    statement, params = built
    with connection.cursor() as cursor:
        cursor.execute(statement, params)
        return sorted(Source(source_id) for (source_id,) in cursor.fetchall())


class _SilentSource(Expression):
    output_field = BooleanField()
    conditional = True

    def __init__(self, statement: sql.Composable, params: list[Any]) -> None:
        super().__init__()
        self.statement = statement
        self.params = params

    def as_sql(
        self,
        compiler: SQLCompiler,
        db_connection: BaseDatabaseWrapper,
    ) -> tuple[str, tuple[Any, ...]]:
        wrapped = sql.SQL("weather_centres_centrerun.source IN ({})").format(self.statement)
        return wrapped.as_string(db_connection.connection), tuple(self.params)


def silent_condition(now: datetime, sources: Collection[Source] = CENTRE_SOURCES) -> Q:
    """Of each watched centre source: a run past its habit or decision deadline has not arrived."""
    built = silent_sources_sql(now, sources)
    if built is None:
        # Never return Q(pk__in=[]): Django raises EmptyResultSet inside ExpressionWrapper.
        return Q(source__in=[-1])
    return Q(_SilentSource(*built))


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
