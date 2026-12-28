"""What the forecast reads of the stored runs."""

import json
import logging
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from functools import cached_property
from typing import Any, Literal

import numpy as np
from django.db import DatabaseError, connection
from django.db.backends.base.base import BaseDatabaseWrapper
from django.db.models import (
    BooleanField,
    Expression,
    F,
    IntegerField,
    Min,
    Q,
    QuerySet,
)
from django.db.models.expressions import RawSQL
from django.db.models.functions import Cast, ExtractHour
from django.db.models.lookups import Exact
from django.db.models.sql.compiler import SQLCompiler
from psycopg import sql

from pyracast.db import limited_transaction
from pyracast.hosted_weather.points import rounded_point
from pyracast.openmeteo.access import Road as OpenMeteoRoad
from pyracast.openmeteo.client import OpenMeteoError
from pyracast.openmeteo.public_store.child import NOT_READY
from pyracast.openmeteo.series import HOUR, Model, Point, Variable, stamp

from .models import CentreRun
from .runs import (
    CENTRE_SOURCES,
    DAY,
    HOSTED_SOURCES,
    LAST_LOOK_BEFORE_DAY,
    Road,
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
PRIMARY_ARRIVAL = ~(FOR_TODAY & ~Q(Exact(ExtractHour("starts_at", tzinfo=UTC), 6)))
# The 06 and 12 UTC runs can already renew tomorrow. The 18 UTC run waits for its own day.
SAME_DAY_ONLY = Q(source=Source.WEATHERNEXT, starts_at__gte=F("day") - timedelta(hours=6))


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


def _primary_arrival_where() -> tuple[sql.Composable, list[Any]]:
    """Compiles `PRIMARY_ARRIVAL` and `gap = ''` from the ORM `Q` object so the rule stands once."""
    compiled, params = (
        CentreRun.objects.filter(PRIMARY_ARRIVAL, gap="").values("pk").query.sql_with_params()
    )
    _, _, where = compiled.partition(" WHERE ")
    return sql.SQL(where), list(params)


def newest_arrived_runs(sources: Collection[Source]) -> QuerySet[CentreRun]:
    """The newest non-gap arrival of each centre source, including late, pre-bid and 06 UTC runs."""
    centre = [int(s) for s in sources if s in CENTRE_SOURCES]
    primary_where, primary_params = _primary_arrival_where()
    statement = sql.SQL(
        """
        SELECT r.id
        FROM UNNEST(%s::smallint[]) AS s(source)
        CROSS JOIN LATERAL (
            SELECT id
            FROM weather_centres_centrerun
            WHERE weather_centres_centrerun.source = s.source
              AND ({primary})
            ORDER BY starts_at DESC, part ASC
            LIMIT 1
        ) AS r
        """
    ).format(primary=primary_where)
    return CentreRun.objects.filter(
        Q(_SqlIn("weather_centres_centrerun.id", statement, [centre, *primary_params]))
    )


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


# Watchdog silence preserves main's held_at contract; console warnings and Settings use write-once
# first_seen_at so a retry claim for another point never reopens an arrived hosted source.
type _HostedArrival = Literal["held", "first_seen"]


def _silence_ctes_sql(
    now: datetime, sources: Collection[Source], *, hosted_arrival: _HostedArrival
) -> tuple[sql.Composable, list[Any]]:
    """Shared CTEs computing latest arrivals and silence thresholds via bounded index scans."""
    expected = _expected_columns(now, sources)
    centre_ids = [int(s) for s in sources if s in CENTRE_SOURCES]
    hosted_ids = [int(s) for s in sources if s in HOSTED_SOURCES]
    icon_ids = [int(Source.ICON)] if Source.ICON in sources else []
    primary_where, primary_params = _primary_arrival_where()
    held_clause = (
        sql.SQL("") if hosted_arrival == "first_seen" else sql.SQL("AND held_at IS NOT NULL")
    )
    icon_pred = (
        sql.SQL("(first_seen_at IS NOT NULL OR held_at IS NOT NULL)")
        if hosted_arrival == "first_seen"
        else sql.SQL("held_at IS NOT NULL")
    )
    ctes = sql.SQL(
        """
        expected AS (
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
        latest_centre AS MATERIALIZED (
            SELECT s.source, r.starts_at, r.arrived_at
            FROM UNNEST(%s::smallint[]) AS s(source)
            CROSS JOIN LATERAL (
                SELECT starts_at, MIN(published_at) AS arrived_at
                FROM weather_centres_centrerun
                WHERE weather_centres_centrerun.source = s.source
                  AND ({primary})
                GROUP BY starts_at
                ORDER BY starts_at DESC
                LIMIT 1
            ) AS r
        ),
        latest_hosted AS MATERIALIZED (
            SELECT s.source, r.starts_at, r.first_seen_at AS arrived_at
            FROM UNNEST(%s::smallint[]) AS s(source)
            CROSS JOIN LATERAL (
                SELECT starts_at, first_seen_at
                FROM weather_centres_centrerunstate
                WHERE source = s.source
                  AND first_seen_at IS NOT NULL
                  {held_clause}
                ORDER BY starts_at DESC
                LIMIT 1
            ) AS r
        ),
        latest_icon_state AS MATERIALIZED (
            SELECT s.source, r.starts_at, COALESCE(r.first_seen_at, r.held_at) AS arrived_at
            FROM UNNEST(%s::smallint[]) AS s(source)
            CROSS JOIN LATERAL (
                SELECT starts_at, first_seen_at, held_at
                FROM weather_centres_centrerunstate
                WHERE source = s.source
                  AND {icon_pred}
                ORDER BY starts_at DESC
                LIMIT 1
            ) AS r
        ),
        latest AS (
            SELECT source, MAX(starts_at) AS latest_at
            FROM (
                SELECT source, starts_at FROM latest_centre
                UNION ALL
                SELECT source, starts_at FROM latest_hosted
                UNION ALL
                SELECT i.source, i.starts_at
                FROM latest_icon_state i
                WHERE EXISTS (SELECT 1 FROM latest_centre c WHERE c.source = i.source)
            ) AS all_latest
            GROUP BY source
        ),
        missing_expected AS MATERIALIZED (
            SELECT e.*
            FROM latest l
            JOIN expected e
              ON e.source = l.source
             AND l.latest_at < e.starts_at
        ),
        missing_cycles AS (
            SELECT DISTINCT source, cycle
            FROM missing_expected
            WHERE NOT dec_passed
        ),
        recent_delays AS (
            SELECT c.source, c.cycle, r.delay
            FROM missing_cycles c
            CROSS JOIN LATERAL (
                SELECT MIN(published_at) - starts_at AS delay
                FROM weather_centres_centrerun
                WHERE weather_centres_centrerun.source = c.source
                  AND ({primary})
                  AND EXTRACT(HOUR FROM starts_at AT TIME ZONE 'UTC')::int = c.cycle
                GROUP BY starts_at
                HAVING MIN(published_at) - starts_at >= INTERVAL '0'
                   AND MIN(published_at) - starts_at < %s
                ORDER BY starts_at DESC
                LIMIT %s
            ) AS r
            WHERE c.source = ANY(%s::smallint[])
            UNION ALL
            SELECT c.source, c.cycle, r.delay
            FROM missing_cycles c
            CROSS JOIN LATERAL (
                SELECT first_seen_at - starts_at AS delay
                FROM weather_centres_centrerunstate
                WHERE source = c.source
                  AND first_seen_at IS NOT NULL
                  {held_clause}
                  AND EXTRACT(HOUR FROM starts_at AT TIME ZONE 'UTC')::int = c.cycle
                  AND first_seen_at - starts_at >= INTERVAL '0'
                  AND first_seen_at - starts_at < %s
                ORDER BY starts_at DESC
                LIMIT %s
            ) AS r
            WHERE c.source = ANY(%s::smallint[])
        ),
        cycle_stats AS (
            SELECT
                source,
                cycle,
                COUNT(*) AS valid_cnt,
                ARRAY_AGG(delay ORDER BY delay DESC) AS desc_delays
            FROM recent_delays
            GROUP BY source, cycle
        ),
        silent_src AS (
            SELECT DISTINCT e.source
            FROM missing_expected e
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
        )
        """
    ).format(primary=primary_where, held_clause=held_clause, icon_pred=icon_pred)
    return ctes, [
        *expected,
        centre_ids,
        *primary_params,
        hosted_ids,
        icon_ids,
        *primary_params,
        GAP_AFTER,
        HABIT_RUNS,
        centre_ids,
        GAP_AFTER,
        HABIT_RUNS,
        hosted_ids,
        HABIT_RUNS,
        HABIT_RUNS,
    ]


def _silent_query(
    now: datetime, sources: Collection[Source], *, hosted_arrival: _HostedArrival
) -> tuple[sql.Composable, list[Any]]:
    if not sources:
        return sql.SQL("SELECT NULL::smallint AS source WHERE FALSE"), []
    ctes_sql, params = _silence_ctes_sql(now, sources, hosted_arrival=hosted_arrival)
    return sql.SQL("WITH {ctes} SELECT source FROM silent_src").format(ctes=ctes_sql), params


def silent_sources_sql(
    now: datetime, sources: Collection[Source] = tuple(Source)
) -> tuple[sql.Composable, list[Any]]:
    """Watchdog silence query returning one `source` row for each silent source among `sources`."""
    return _silent_query(now, sources, hosted_arrival="held")


def console_silent_sources_sql(
    now: datetime, sources: Collection[Source] = tuple(Source)
) -> tuple[sql.Composable, list[Any]]:
    """Console silence query using durable hosted arrivals (`first_seen_at`)."""
    return _silent_query(now, sources, hosted_arrival="first_seen")


def silent_sources(now: datetime, sources: Collection[Source] = tuple(Source)) -> list[Source]:
    """Watched sources past their habit or decision deadline without an arrived run."""
    statement, params = silent_sources_sql(now, sources)
    with connection.cursor() as cursor:
        cursor.execute(statement, params)
        return sorted(Source(source_id) for (source_id,) in cursor.fetchall())


class _SqlIn(Expression):
    output_field = BooleanField()
    conditional = True

    def __init__(self, column: str, statement: sql.Composable, params: list[Any]) -> None:
        super().__init__()
        self.column = column
        self.statement = statement
        self.params = params

    def as_sql(
        self,
        compiler: SQLCompiler,
        db_connection: BaseDatabaseWrapper,
    ) -> tuple[str, tuple[Any, ...]]:
        wrapped = sql.SQL("{} IN ({})").format(sql.SQL(self.column), self.statement)
        return wrapped.as_string(db_connection.connection), tuple(self.params)


def silent_condition(now: datetime, sources: Collection[Source] = CENTRE_SOURCES) -> Q:
    """Of each watched centre source: a run past its habit or decision deadline has not arrived."""
    return Q(_SqlIn("weather_centres_centrerun.source", *silent_sources_sql(now, sources)))


_SOURCE_DETAIL_WINDOW = timedelta(days=3)


@dataclass(frozen=True, slots=True)
class WatchedSourceState:
    source: Source
    last_starts_at: datetime | None
    last_arrived_at: datetime | None
    silent: bool
    pending_starts_at: datetime | None = None
    last_error: str = ""
    last_asked_at: datetime | None = None
    road_waits: tuple[tuple[Road, datetime], ...] = ()
    store_paused_until: datetime | None = None
    store_disabled: bool = False


def _active_road_waits(
    raw: Mapping[str, object], now: datetime
) -> tuple[tuple[Road, datetime], ...]:
    waits = [
        (Road(name), until)
        for name, value in raw.items()
        if (until := datetime.fromisoformat(str(value)).astimezone(UTC)) > now
    ]
    waits.sort(key=lambda pair: (pair[1], pair[0].value))
    return tuple(waits)


type _PendingEvidence = tuple[datetime, str, datetime | None, tuple[tuple[Road, datetime], ...]]


def _pick_pending_evidence(
    raw_rows: Sequence[Mapping[str, Any]],
    now: datetime,
    last_starts: datetime | None,
) -> _PendingEvidence | None:
    """Picks the most relevant unresolved hold or refusal among bounded unheld runs, so a newly
    queued untried run never hides an active road wait or refusal on an earlier run."""
    candidates: list[tuple[tuple[int, int, datetime], _PendingEvidence]] = []
    for row in raw_rows:
        starts_at = datetime.fromisoformat(row["starts_at"]).astimezone(UTC)
        last_error = str(row["last_error"] or "")
        waits = _active_road_waits(row["road_waits"] or {}, now)
        if not waits and (not last_error or (last_starts is not None and starts_at <= last_starts)):
            continue
        asked_raw = row["last_asked_at"]
        last_asked_at = (
            datetime.fromisoformat(asked_raw).astimezone(UTC) if asked_raw is not None else None
        )
        rank = (int(bool(waits)), int(last_error != "not_ready"), starts_at)
        candidates.append((rank, (starts_at, last_error, last_asked_at, waits)))
    return max(candidates, key=lambda item: item[0])[1] if candidates else None


def watched_source_states(
    now: datetime, sources: Collection[Source] = watched_sources()
) -> list[WatchedSourceState]:
    """The last usable run, arrival, silence state and unresolved hold/refusal evidence for each
    watched source, read atomically in one query sharing the silence calculation's arrival CTE."""
    ordered = tuple(dict.fromkeys(sources))
    if not ordered:
        return []
    ctes_sql, ctes_params = _silence_ctes_sql(now, ordered, hosted_arrival="first_seen")
    source_ids = [int(source) for source in ordered]
    statement = sql.SQL(
        """
        WITH {ctes},
        arrived AS (
            SELECT DISTINCT ON (source) source, starts_at, arrived_at
            FROM (
                SELECT source, starts_at, arrived_at, 0 AS priority FROM latest_centre
                UNION ALL
                SELECT source, starts_at, arrived_at, 0 AS priority FROM latest_hosted
                UNION ALL
                SELECT source, starts_at, arrived_at, 1 AS priority FROM latest_icon_state
            ) AS all_arrived
            ORDER BY source, starts_at DESC, priority ASC
        ),
        unheld AS (
            SELECT
                source,
                jsonb_agg(
                    jsonb_build_object(
                        'starts_at', starts_at,
                        'last_error', last_error,
                        'last_asked_at', last_asked_at,
                        'road_waits', road_waits
                    )
                    ORDER BY starts_at DESC
                ) AS rows
            FROM weather_centres_centrerunstate
            WHERE source = ANY(%s::smallint[])
              AND held_at IS NULL
              AND starts_at >= %s
            GROUP BY source
        ),
        store_svc AS (
            SELECT in_use, rate_limited_until
            FROM hosted_weather_weatherservice
            WHERE mode = %s
            LIMIT 1
        )
        SELECT
            w.source,
            a.starts_at,
            a.arrived_at,
            (sl.source IS NOT NULL) AS is_silent,
            COALESCE(u.rows, '[]'::jsonb) AS unheld_rows,
            (SELECT in_use FROM store_svc) AS store_in_use,
            (SELECT rate_limited_until FROM store_svc) AS store_rate_limited_until
        FROM UNNEST(%s::smallint[]) WITH ORDINALITY AS w(source, ord)
        LEFT JOIN arrived a ON a.source = w.source
        LEFT JOIN silent_src sl ON sl.source = w.source
        LEFT JOIN unheld u ON u.source = w.source
        ORDER BY w.ord
        """
    ).format(ctes=ctes_sql)
    params = [
        *ctes_params,
        source_ids,
        now - _SOURCE_DETAIL_WINDOW,
        OpenMeteoRoad.STORE.value,
        source_ids,
    ]
    with connection.cursor() as cursor:
        cursor.execute(statement, params)
        fetched = cursor.fetchall()

    result: list[WatchedSourceState] = []
    for (
        source_id,
        last_starts,
        last_arrived,
        is_silent,
        unheld_json,
        store_in_use,
        store_limited,
    ) in fetched:
        source = Source(source_id)
        issue = _pick_pending_evidence(json.loads(unheld_json), now, last_starts)
        if issue is not None:
            pending_starts, last_error, last_asked_at, road_waits = issue
        else:
            pending_starts, last_error, last_asked_at, road_waits = None, "", None, ()
        hosted = source in HOSTED_SOURCES
        store_disabled = hosted and store_in_use is False
        store_paused = (
            store_limited if hosted and store_limited is not None and store_limited > now else None
        )
        result.append(
            WatchedSourceState(
                source=source,
                last_starts_at=last_starts,
                last_arrived_at=last_arrived,
                silent=bool(is_silent),
                pending_starts_at=pending_starts,
                last_error=last_error,
                last_asked_at=last_asked_at,
                road_waits=road_waits,
                store_paused_until=store_paused,
                store_disabled=store_disabled,
            )
        )
    return result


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
