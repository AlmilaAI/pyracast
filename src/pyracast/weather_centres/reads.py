"""What the forecast reads of the stored runs."""

import json
import logging
import math
import sys
from array import array
from bisect import bisect_left, bisect_right
from collections import OrderedDict
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from enum import StrEnum
from functools import cached_property
from hashlib import blake2b
from threading import Lock
from typing import Any, cast

import numpy as np
from django.db import DatabaseError, connection, connections
from django.db.backends.base.base import BaseDatabaseWrapper
from django.db.models import (
    BooleanField,
    Exists,
    Expression,
    F,
    IntegerField,
    Min,
    OuterRef,
    Q,
    QuerySet,
    TextField,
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

from .damaged_runs import EMPTIED
from .models import CentreRun, CentreRunState, CountryRun
from .runs import (
    CENTRE_SOURCES,
    DAY,
    FIRST_WEATHERNEXT_DAY,
    HOSTED_SOURCES,
    LAST_LOOK_BEFORE_DAY,
    Road,
    Run,
    Source,
    aifs_runs,
    bid_run,
    cloud_run,
    ensemble_run,
    gfs_evening_run,
    icon_run,
    ifs_runs,
    later_runs,
    weathernext_runs,
    younger_runs,
)
from .schedule import (
    FIRST_DELAY,
    GAP_AFTER,
    HABIT_RUNS,
    SILENCE_MARGIN,
    WATCH_FROM,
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
_RENEWING = Q(source__in=(Source.MET_OFFICE, Source.WEATHERNEXT))
# What a run brings for the day before its own, which only renews that day's forecast.
FOR_TODAY = _RENEWING & Q(starts_at__gt=F("day") - DAY)
# Never enters history. WeatherNext's 00 UTC run comes after the morning, Met Office's before.
_AFTER_MORNING = FOR_TODAY | Q(source=Source.WEATHERNEXT, starts_at=F("day") - DAY)
# Primary arrivals exclude the earlier-day renewals except 06 UTC, whose only day is that, and
# WeatherNext's archived runs, whose arrivals are assumed.
PRIMARY_ARRIVAL = ~(FOR_TODAY & ~Q(Exact(ExtractHour("starts_at", tzinfo=UTC), 6))) & ~Q(
    source=Source.WEATHERNEXT, day__lt=FIRST_WEATHERNEXT_DAY
)
# The 06 and 12 UTC runs can already renew tomorrow. The 18 UTC run waits for its own day.
SAME_DAY_ONLY = _RENEWING & Q(starts_at__gte=F("day") - timedelta(hours=6))
# The paid road does not say when a cloud run was published: one cut for the past is dated by our
# own reading, months later. No source is days late, so it counts from its usual arrival.
_DATED_BY_READING = Q(source=Source.CLOUD_LAYERS, published_at__gte=F("starts_at") + GAP_AFTER)
_CLOUDS_TAKE = FIRST_DELAY[Source.CLOUD_LAYERS]


def arrived_at(run: CentreRun) -> datetime:
    """When the source had published it."""
    published_at = cast(datetime, run.published_at)
    if run.source == Source.CLOUD_LAYERS and published_at >= run.starts_at + GAP_AFTER:
        return run.starts_at + _CLOUDS_TAKE
    return published_at


# A repair can replace a map without changing the source's identifier or declared digest.
_MAP_VERSION = RawSQL("ROW(xmin, ctid)::text", (), output_field=TextField())


def versioned_runs() -> QuerySet[CentreRun]:
    return CentreRun.objects.annotate(
        _map_version=_MAP_VERSION,
        _tx_has_writes=RawSQL(
            "pg_current_xact_id_if_assigned() IS NOT NULL",
            (),
            output_field=BooleanField(),
        ),
    )


type RowVersions = dict[date, frozenset[tuple[int, str]]]


def row_versions(source: Source, first: date, until: date) -> RowVersions:
    """What is stored for each day before `until`, without its layouts and values: another set for
    a day after every run that is added, replaced or removed."""
    rows = CentreRun.objects.filter(source=source, day__gte=first, day__lt=until)
    held: dict[date, set[tuple[int, str]]] = {}
    for day, number, version in rows.values_list("day", "pk", _MAP_VERSION):
        held.setdefault(day, set()).add((number, version))
    return {day: frozenset(versions) for day, versions in held.items()}


def _target_condition(
    last: date,
    *,
    include_bid: bool,
    include_today: bool,
    published_before: datetime | None = None,
) -> Q:
    if published_before is not None:
        # Another point's row of the same run may say that it was late.
        late = CentreRun.objects.filter(
            source=OuterRef("source"),
            starts_at=OuterRef("starts_at"),
            published_at__gte=published_before,
            published_at__lt=F("starts_at") + GAP_AFTER,
        )
        usually = (
            _DATED_BY_READING & Q(starts_at__lt=published_before - _CLOUDS_TAKE) & Q(~Exists(late))
        )
        return Q(day=last) & (Q(published_at__lt=published_before) | usually)
    if include_today:
        return Q(day=last)
    if include_bid:
        return Q(day=last) & ~SAME_DAY_ONLY
    return Q(day=last) & ~_AFTER_MORNING


def runs_by_day(
    source: Source,
    first: date,
    last: date,
    known_at: datetime,
    *,
    include_bid: bool = False,
    include_today: bool = False,
    published_before: datetime | None = None,
    place: Point | None = None,
    missing: set[date] | None = None,
    shared: bool = True,
) -> dict[date, CentreRun]:
    """The newest available run for each day, checking the target point when supplied.
    The days before the last keep the run of their own morning, as the
    corrections learnt them; later WeatherNext runs are only read for the target
    day when explicitly requested and never enter history. `published_before`, the closing
    of a market decision, is the whole rule of a target that names one."""
    target = _target_condition(
        last,
        include_bid=include_bid,
        include_today=include_today,
        published_before=published_before,
    )
    history = Q(day__lt=last) & CAME_IN_TIME & ~_AFTER_MORNING
    held = versioned_runs().filter(
        ~EMPTIED,
        target | history,
        source=source,
        day__range=(first, last),
        gap="",
        published_at__lte=known_at,
    )
    if place is not None:
        held = held.filter(Q(read_at__lte=known_at) | (Q(part=0) & ~Q(day=last)))
    if place is not None and shared and source in _POINT_SOURCES:
        return _select_point_runs_by_day(held, last, place, missing)
    chosen: dict[date, CentreRun] = {}
    for run in held.defer("content").order_by("day", "-starts_at", "part"):
        if run.day in chosen:
            continue
        if place is not None:
            # A gridded history must still decode with its original coverage or fail the version.
            if (run.day == last or source in _POINT_SOURCES) and not covers(run, place):
                continue
            if run.day == last and not _readable(run, place, shared=shared):
                if missing is not None:
                    missing.add(last)
                continue
        if shared:
            stamp_versioned_run(run)
        chosen[run.day] = run
    return chosen


def held_since(source: Source, last: date, place: Point) -> dict[date, datetime]:
    """When the first run that the past of a day can read came to the place, by day until `last`."""
    runs = CentreRun.objects.filter(
        CAME_IN_TIME & ~_AFTER_MORNING, source=source, day__lte=last, gap=""
    )
    # The earliest of a day is the last to be put in.
    newest_first = runs.defer("content").order_by("-read_at")
    return {run.day: run.read_at for run in newest_first if covers(run, place)}


def recorded_publications(
    first: datetime, until: datetime
) -> dict[tuple[Source, datetime], datetime]:
    """When each hosted run that began in the span was published, where that was recorded: by its
    centre or, at the latest, when we first saw it. A file that is `GAP_AFTER` younger than its
    run was written again."""
    began = Q(starts_at__gte=first, starts_at__lt=until)
    published = began & Q(published_at__lt=F("starts_at") + GAP_AFTER)
    centre = CountryRun.objects.filter(published, content__isnull=False)
    german = CentreRun.objects.filter(published, source=Source.ICON)
    seen = CentreRunState.objects.filter(
        began,
        source__in=(Source.ICON, *HOSTED_SOURCES),
        first_seen_at__lt=F("starts_at") + GAP_AFTER,
    )
    columns = "source", "starts_at", "published_at"
    rows = centre.values_list(*columns).union(
        german.values_list(*columns),
        seen.values_list("source", "starts_at", "first_seen_at"),
        all=True,
    )
    known: dict[tuple[Source, datetime], datetime] = {}
    for source, starts_at, at in rows:
        run, moment = (Source(source), starts_at), cast(datetime, at)
        known[run] = min(moment, known.get(run, moment))
    return known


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
        return [run for day in days for run in younger_runs(day)]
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


def _silence_ctes_sql(
    now: datetime, sources: Collection[Source]
) -> tuple[sql.Composable, list[Any]]:
    """Shared CTEs computing latest arrivals and silence thresholds via bounded index scans."""
    expected = _expected_columns(now, sources)
    centre_ids = [int(s) for s in sources if s in CENTRE_SOURCES]
    hosted_ids = [int(s) for s in sources if s in HOSTED_SOURCES]
    state_ids = [int(s) for s in sources if s in HOSTED_SOURCES or s == Source.ICON]
    primary_where, primary_params = _primary_arrival_where()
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
        latest_state AS (
            SELECT s.source, r.starts_at, r.first_seen_at AS arrived_at
            FROM UNNEST(%s::smallint[]) AS s(source)
            CROSS JOIN LATERAL (
                SELECT starts_at, first_seen_at
                FROM weather_centres_centrerunstate
                WHERE source = s.source
                  AND first_seen_at IS NOT NULL
                ORDER BY starts_at DESC
                LIMIT 1
            ) AS r
        ),
        arrived AS (
            SELECT DISTINCT ON (source) source, starts_at, arrived_at
            FROM (
                SELECT source, starts_at, arrived_at, 0 AS priority FROM latest_centre
                UNION ALL
                SELECT source, starts_at, arrived_at, 1 AS priority FROM latest_state
            ) AS all_arrived
            ORDER BY source, starts_at DESC, priority
        ),
        missing_expected AS MATERIALIZED (
            SELECT e.*
            FROM expected e
            LEFT JOIN arrived a USING (source)
            WHERE (a.starts_at < e.starts_at OR (a.starts_at IS NULL AND e.starts_at >= %s))
              -- Hosted ICON can end silence, but only DWD starts monitoring.
              AND (e.source <> %s OR EXISTS (SELECT FROM latest_centre c WHERE c.source = e.source))
        ),
        missing_cycles AS (
            SELECT DISTINCT source, cycle
            FROM missing_expected
            WHERE NOT dec_passed
        ),
        -- A separate hour predicate makes PostgreSQL underestimate matches and sort the
        -- entire source history. Keep cycle and delay together so LIMIT can stop the index scan.
        recent_delays AS (
            SELECT c.source, c.cycle, r.delay
            FROM missing_cycles c
            CROSS JOIN LATERAL (
                SELECT MIN(published_at) - starts_at AS delay
                FROM weather_centres_centrerun
                WHERE weather_centres_centrerun.source = c.source
                  AND ({primary})
                GROUP BY starts_at
                HAVING CASE WHEN EXTRACT(HOUR FROM starts_at AT TIME ZONE 'UTC')::int = c.cycle
                    THEN MIN(published_at) - starts_at >= INTERVAL '0'
                     AND MIN(published_at) - starts_at < %s
                END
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
                  AND CASE WHEN EXTRACT(HOUR FROM starts_at AT TIME ZONE 'UTC')::int = c.cycle
                      THEN first_seen_at - starts_at >= INTERVAL '0'
                       AND first_seen_at - starts_at < %s
                  END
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
    ).format(primary=primary_where)
    return ctes, [
        *expected,
        centre_ids,
        *primary_params,
        state_ids,
        WATCH_FROM,
        int(Source.ICON),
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


def silent_sources_sql(
    now: datetime, sources: Collection[Source] = tuple(Source)
) -> tuple[sql.Composable, list[Any]]:
    if not sources:
        return sql.SQL("SELECT NULL::smallint AS source WHERE FALSE"), []
    ctes_sql, params = _silence_ctes_sql(now, sources)
    return sql.SQL("WITH {ctes} SELECT source FROM silent_src").format(ctes=ctes_sql), params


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
    ctes_sql, ctes_params = _silence_ctes_sql(now, ordered)
    source_ids = [int(source) for source in ordered]
    statement = sql.SQL(
        """
        WITH {ctes},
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


type RunCacheKey = tuple[str, int, str, str, str]

_POINT_SOURCES = (Source.WEATHERNEXT, Source.CLOUD_LAYERS)
# Separate from `kept_light`'s 128 MiB plant-array budget: compact sorted coordinates + bitsets.
_POINT_CACHE_MAX_BYTES = 1024 * 1024
_POINT_CACHE_MAX_RUNS = 128
_POINT_CACHE_MAX_POINTS = 32_768
_ENTRY_OVERHEAD_BYTES = 256
_MAX_EXACT_INT = 1 << 53
_MAX_EXACT_COORD = float(_MAX_EXACT_INT)


class _PointOutcome(StrEnum):
    READABLE = "readable"
    UNREADABLE = "unreadable"
    NOT_COVERED = "not_covered"
    STALE = "stale"


@dataclass(frozen=True, slots=True)
class _PointIndex:
    latitudes: array[float]
    longitudes: array[float]
    readable: bytes
    byte_size: int

    @property
    def point_count(self) -> int:
        return len(self.latitudes)

    def find(self, point: Point) -> int:
        lat = float(point.latitude) + 0.0
        lon = float(point.longitude) + 0.0
        lo = bisect_left(self.latitudes, lat)
        hi = bisect_right(self.latitudes, lat, lo)
        idx = bisect_left(self.longitudes, lon, lo, hi)
        if idx < hi and math.isclose(self.longitudes[idx], lon, rel_tol=0.0, abs_tol=0.0):
            return idx
        return -1

    def covers(self, point: Point) -> bool:
        return self.find(point) >= 0


@dataclass(slots=True)
class _PointCacheTotals:
    byte_size: int = 0
    point_count: int = 0


_point_cache: OrderedDict[RunCacheKey, _PointIndex] = OrderedDict()
_point_cache_totals = _PointCacheTotals()
_point_cache_lock = Lock()


_MISSING = object()


@dataclass(frozen=True, slots=True)
class _VersionStamp:
    layout: object
    content: object
    layout_digest: str


def _db_identity(alias: str) -> str:
    cfg = connections.databases.get(alias) or {}
    return f"{alias}:{cfg.get('HOST') or ''}:{cfg.get('PORT') or ''}:{cfg.get('NAME') or ''}"


def _db_xact_has_writes(db: str) -> bool:
    if db not in connections.databases:
        return False
    conn = connections[db]
    if conn.connection is None or (not conn.in_atomic_block and conn.get_autocommit()):
        return False
    with conn.cursor() as cursor:
        cursor.execute("SELECT pg_current_xact_id_if_assigned() IS NOT NULL")
        row = cursor.fetchone()
    return bool(row and row[0])


def cache_transaction_has_writes(run: CentreRun, db: str) -> bool:
    annotated = run.__dict__.get("_tx_has_writes")
    if isinstance(annotated, bool):
        return annotated
    return _db_xact_has_writes(db)


def _layout_digest(layout: object) -> str:
    try:
        encoded = json.dumps(layout, sort_keys=True, separators=(",", ":")).encode()
    except TypeError, ValueError:
        return f"id:{id(layout)}"
    return blake2b(encoded, digest_size=8).hexdigest()


def stamp_versioned_run(run: CentreRun) -> None:
    layout = run.__dict__.get("layout", _MISSING)
    content = run.__dict__.get("content", _MISSING)
    previous = run.__dict__.get("_trusted_snapshot")
    if isinstance(previous, _VersionStamp) and previous.layout is layout:
        digest = previous.layout_digest
    else:
        digest = _layout_digest(layout)
    run.__dict__["_trusted_snapshot"] = _VersionStamp(layout, content, digest)


def run_cache_key(run: CentreRun) -> tuple[str, RunCacheKey] | None:
    stamp = run.__dict__.get("_trusted_snapshot")
    if not isinstance(stamp, _VersionStamp):
        return None
    if stamp.layout is not run.__dict__.get(
        "layout", _MISSING
    ) or stamp.content is not run.__dict__.get("content", _MISSING):
        return None
    pk = run.__dict__.get("id")
    db = run._state.db
    map_version = run.__dict__.get("_map_version")
    if run._state.adding or not isinstance(pk, int) or db is None or map_version is None:
        return None
    return db, (_db_identity(db), pk, str(run.sha256), str(map_version), stamp.layout_digest)


def _point_cache_key(run: CentreRun) -> tuple[str, RunCacheKey] | None:
    if run.source not in _POINT_SOURCES:
        return None
    return run_cache_key(run)


def _clear_point_cache() -> None:
    with _point_cache_lock:
        _point_cache.clear()
        _point_cache_totals.byte_size = 0
        _point_cache_totals.point_count = 0


def _get_cached_point_index(key: RunCacheKey) -> _PointIndex | None:
    with _point_cache_lock:
        index = _point_cache.get(key)
        if index is not None:
            _point_cache.move_to_end(key)
        return index


def _store_cached_point_index(key: RunCacheKey, index: _PointIndex) -> None:
    with _point_cache_lock:
        max_runs = _POINT_CACHE_MAX_RUNS
        max_bytes = _POINT_CACHE_MAX_BYTES
        max_points = _POINT_CACHE_MAX_POINTS
        if max_runs < 1 or index.byte_size > max_bytes or index.point_count > max_points:
            return
        previous = _point_cache.pop(key, None)
        if previous is not None:
            _point_cache_totals.byte_size -= previous.byte_size
            _point_cache_totals.point_count -= previous.point_count
        while _point_cache and (
            len(_point_cache) >= max_runs
            or _point_cache_totals.byte_size + index.byte_size > max_bytes
            or _point_cache_totals.point_count + index.point_count > max_points
        ):
            _, evicted = _point_cache.popitem(last=False)
            _point_cache_totals.byte_size -= evicted.byte_size
            _point_cache_totals.point_count -= evicted.point_count
        _point_cache[key] = index
        _point_cache_totals.byte_size += index.byte_size
        _point_cache_totals.point_count += index.point_count


def _valid_coord(value: object) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return float(value) if abs(value) <= _MAX_EXACT_INT else None
    if isinstance(value, float) and math.isfinite(value) and abs(value) <= _MAX_EXACT_COORD:
        return value + 0.0
    return None


def _first_point_indices(raw_points: object) -> tuple[dict[tuple[float, float], int], int] | None:
    if not isinstance(raw_points, list):
        return None
    first_index: dict[tuple[float, float], int] = {}
    for idx, entry in enumerate(raw_points):
        if not isinstance(entry, list) or len(entry) != 2:
            return None
        lat = _valid_coord(entry[0])
        lon = _valid_coord(entry[1])
        if lat is None or lon is None:
            return None
        pair = (lat, lon)
        if pair not in first_index:
            first_index[pair] = idx
    return first_index, len(raw_points)


def _valid_shape(raw_shape: object, expected_points: int) -> tuple[int, ...] | None:
    if isinstance(raw_shape, str | bytes) or not isinstance(raw_shape, Sequence) or not raw_shape:
        return None
    dims: list[int] = []
    for dim in raw_shape:
        if isinstance(dim, bool) or not isinstance(dim, int) or dim < 0:
            return None
        dims.append(dim)
    if dims[0] != expected_points:
        return None
    return tuple(dims)


def _valid_scale(raw_scale: object) -> int | None:
    if isinstance(raw_scale, bool) or not isinstance(raw_scale, int) or raw_scale <= 0:
        return None
    return raw_scale


def _prepare_point_decode(
    layout: object,
) -> tuple[dict[tuple[float, float], int], tuple[int, ...], int] | None:
    if not isinstance(layout, Mapping):
        return None
    indexed = _first_point_indices(layout.get("points"))
    if indexed is None:
        return None
    first_index, point_total = indexed
    shape = _valid_shape(layout.get("shape"), point_total)
    scale = _valid_scale(layout.get("per_unit"))
    if shape is None or scale is None:
        return None
    return first_index, shape, scale


def _pack_point_index(
    key: RunCacheKey, first_index: dict[tuple[float, float], int], values: Values
) -> _PointIndex:
    ordered = sorted(first_index.items())
    latitudes = array("d", (pair[0] for pair, _ in ordered))
    longitudes = array("d", (pair[1] for pair, _ in ordered))
    bits = bytearray((len(ordered) + 7) // 8)
    for bit_index, (_, raw_index) in enumerate(ordered):
        if bool(np.isfinite(values[raw_index]).all()):
            bits[bit_index >> 3] |= 1 << (bit_index & 7)
    readable = bytes(bits)
    key_bytes = sys.getsizeof(key) + sum(sys.getsizeof(part) for part in key)
    payload_bytes = sys.getsizeof(latitudes) + sys.getsizeof(longitudes) + sys.getsizeof(readable)
    return _PointIndex(
        latitudes, longitudes, readable, key_bytes + payload_bytes + _ENTRY_OVERHEAD_BYTES
    )


def _outcome_from_index(index: _PointIndex, point: Point) -> _PointOutcome:
    idx = index.find(point)
    if idx < 0:
        return _PointOutcome.NOT_COVERED
    readable = bool((index.readable[idx >> 3] >> (idx & 7)) & 1)
    return _PointOutcome.READABLE if readable else _PointOutcome.UNREADABLE


def _fetch_versioned_point_row(
    db: str, pk: int
) -> tuple[bytes | memoryview | None, Any, str, str, bool] | None:
    row = versioned_runs().using(db).only("content", "layout", "sha256").filter(pk=pk).first()
    if row is None:
        return None
    tx_writes = bool(row.__dict__.get("_tx_has_writes", False))
    return row.content, row.layout, str(row.sha256), row.row_version, tx_writes


def _snapshot_run(
    run: CentreRun,
    content: bytes | memoryview | None,
    layout: Any,
    sha256: str = "",
) -> CentreRun:
    return CentreRun(
        pk=run.pk,
        source=run.source,
        layout=layout,
        sha256=sha256,
        content=None if content is None else bytes(content),
    )


def _attach_verified_content(
    run: CentreRun, content: bytes | memoryview | None, *, tx_has_writes: bool
) -> None:
    run.content = None if content is None else bytes(content)
    run.__dict__["_tx_has_writes"] = tx_has_writes
    stamp_versioned_run(run)


def _resolved_run(run: CentreRun) -> CentreRun:
    if "content" in run.__dict__:
        return run
    target = run_cache_key(run)
    if target is None:
        return run
    db, key = target
    fetched = _fetch_versioned_point_row(db, key[1])
    if fetched is None:
        return _snapshot_run(run, b"", run.layout, run.sha256)
    content, layout, sha256, current_version, tx_has_writes = fetched
    if (sha256, current_version) == (run.sha256, run.row_version):
        _attach_verified_content(run, content, tx_has_writes=tx_has_writes)
        return run
    return _snapshot_run(run, content, layout, sha256)


def _values(run: CentreRun) -> Values:
    resolved = _resolved_run(run)
    with np.errstate(divide="ignore", invalid="ignore", over="ignore"):
        return unpacked(
            bytes(resolved.content or b""),
            resolved.layout["shape"],
            resolved.layout["per_unit"],
            said=resolved.sha256,
        )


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
    if run.source in _POINT_SOURCES:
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


def _direct_readable(run: CentreRun, point: Point) -> bool:
    try:
        values = values_at_point(run, point.latitude, point.longitude)
        return values is not None and bool(np.isfinite(values).all())
    except LookupError, TypeError, ValueError, ArithmeticError:
        logger.warning("invalid_centre_values run=%s", run.pk)
        return False


def _decode_loaded_point(
    db: str,
    key: RunCacheKey,
    run: CentreRun,
    content: bytes | memoryview | None,
    layout: Any,
    point: Point,
) -> _PointOutcome:
    prepared = _prepare_point_decode(layout)
    if prepared is None:
        readable = _direct_readable(_snapshot_run(run, content, layout, run.sha256), point)
        return _PointOutcome.READABLE if readable else _PointOutcome.UNREADABLE
    first_index, shape, scale = prepared
    try:
        with np.errstate(divide="ignore", invalid="ignore", over="ignore"):
            values = unpacked(bytes(content or b""), shape, scale, said=run.sha256)
    except LookupError, TypeError, ValueError, ArithmeticError:
        logger.warning("invalid_centre_values run=%s", run.pk)
        return _PointOutcome.UNREADABLE
    index = _pack_point_index(key, first_index, values)
    if not cache_transaction_has_writes(run, db):
        _store_cached_point_index(key, index)
    return _outcome_from_index(index, point)


def _read_versioned_point(
    db: str,
    key: RunCacheKey,
    run: CentreRun,
    place: Point,
    point: Point,
) -> _PointOutcome:
    cached = _get_cached_point_index(key)
    if cached is not None:
        return _outcome_from_index(cached, point)
    if not covers(run, place):
        return _PointOutcome.NOT_COVERED
    if "content" in run.__dict__:
        return _decode_loaded_point(db, key, run, run.content, run.layout, point)
    fetched = _fetch_versioned_point_row(db, key[1])
    if fetched is None:
        return _PointOutcome.STALE
    content, layout, sha256, map_version, tx_has_writes = fetched
    if (sha256, map_version) != (run.sha256, run.row_version):
        return _PointOutcome.STALE
    _attach_verified_content(run, content, tx_has_writes=tx_has_writes)
    return _decode_loaded_point(db, key, run, content, layout, point)


def _scan_point_targets(
    candidates: Iterable[CentreRun], place: Point
) -> tuple[CentreRun | None, bool, bool]:
    point = rounded_point(place.latitude, place.longitude)
    saw_unreadable = False
    for run in candidates:
        stamp_versioned_run(run)
        stamp: _VersionStamp = run.__dict__["_trusted_snapshot"]
        db = str(run._state.db)
        key = (_db_identity(db), run.id, str(run.sha256), run.row_version, stamp.layout_digest)
        outcome = _read_versioned_point(db, key, run, place, point)
        if outcome == _PointOutcome.STALE:
            return None, False, True
        if outcome == _PointOutcome.NOT_COVERED:
            continue
        if outcome == _PointOutcome.UNREADABLE:
            saw_unreadable = True
            continue
        return run, saw_unreadable, False
    return None, saw_unreadable, False


def _choose_point_target(
    target_runs: Sequence[CentreRun],
    held: QuerySet[CentreRun],
    last: date,
    place: Point,
    missing: set[date] | None,
) -> CentreRun | None:
    winner, saw_unreadable, saw_stale = _scan_point_targets(target_runs, place)
    if saw_stale:
        # Load filtered target candidates with `content` in one atomic SELECT so eligibility
        # (`known_at`, `read_at`, `gap`) and payload come from the same snapshot.
        refreshed = held.filter(day=last).order_by("-starts_at", "part")
        winner, saw_unreadable, _ = _scan_point_targets(refreshed, place)
    if saw_unreadable and missing is not None:
        missing.add(last)
    return winner


def refresh_point_target(
    source: Source,
    last: date,
    known_at: datetime,
    place: Point,
    *,
    include_bid: bool = False,
    include_today: bool = False,
    published_before: datetime | None = None,
    missing: set[date] | None = None,
) -> CentreRun | None:
    target = _target_condition(
        last,
        include_bid=include_bid,
        include_today=include_today,
        published_before=published_before,
    )
    candidates = (
        versioned_runs()
        .filter(
            ~EMPTIED,
            target,
            source=source,
            day=last,
            gap="",
            published_at__lte=known_at,
            read_at__lte=known_at,
        )
        .order_by("-starts_at", "part")
    )
    winner, saw_unreadable, _ = _scan_point_targets(candidates, place)
    if saw_unreadable and missing is not None:
        missing.add(last)
    return winner


def _select_point_runs_by_day(
    held: QuerySet[CentreRun],
    last: date,
    place: Point,
    missing: set[date] | None,
) -> dict[date, CentreRun]:
    chosen: dict[date, CentreRun] = {}
    target_runs: list[CentreRun] = []
    for run in held.defer("content").order_by("day", "-starts_at", "part"):
        if run.day == last:
            target_runs.append(run)
            continue
        if run.day in chosen or not covers(run, place):
            continue
        stamp_versioned_run(run)
        chosen[run.day] = run
    if target_runs:
        winner = _choose_point_target(target_runs, held, last, place, missing)
        if winner is not None:
            chosen[last] = winner
    return chosen


def _readable(run: CentreRun, place: Point, *, shared: bool = True) -> bool:
    if run.source not in _POINT_SOURCES:
        return True
    point = rounded_point(place.latitude, place.longitude)
    if not shared or (target := _point_cache_key(run)) is None:
        return _direct_readable(run, point)
    outcome = _read_versioned_point(target[0], target[1], run, place, point)
    if outcome == _PointOutcome.STALE:
        return _direct_readable(run, point)
    return outcome == _PointOutcome.READABLE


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
    one, other = _resolved_run(one), _resolved_run(other)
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
    def _resolved(self) -> CentreRun:
        return _resolved_run(self.run)

    @cached_property
    def _all(self) -> Values:
        return _values(self._resolved)

    def at(self, place: Place) -> Values | None:
        if not isinstance(place, Point):
            return _light(self._all, place)
        points = self._resolved.layout["points"]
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
