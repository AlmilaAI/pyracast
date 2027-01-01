"""Collects the runs of the weather centres in the background, one at a time.

No forecast waits for it: a failure leaves a line in the log and the run is asked for again.
"""

import logging
from abc import abstractmethod
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from functools import lru_cache, partial
from itertools import takewhile
from time import monotonic
from typing import Any, Protocol

from django.db import DatabaseError, IntegrityError, close_old_connections, connection, transaction
from django.db.models import Case, F, OuterRef, Q, Subquery, TextField, When
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Greatest
from django.utils import timezone
from dramatiq import Actor
from psycopg import sql
from psycopg.errors import UniqueViolation

from pyracast.background.deadlines import PROVIDER_REQUEST
from pyracast.background.failures import queue_full
from pyracast.db import limited_transaction
from pyracast.epias import TIMEZONE
from pyracast.forecast_method.contract import Site
from pyracast.forecast_method.weather_selection import daylight_starts, hours_on
from pyracast.hosted_weather.light import check_light
from pyracast.hosted_weather.models import (
    AttemptStatus,
    WeatherFeedStatus,
    WeatherReceipt,
    WeatherService,
)
from pyracast.hosted_weather.plan import HistoryItem
from pyracast.hosted_weather.points import coordinate_decimal_sql
from pyracast.hosted_weather.roads import ROAD_CLOSED, ask_open_road, roads_in_use
from pyracast.hosted_weather.selection import (
    at_points,
    complete_store_response,
    current_point_feeds,
    held_named_runs,
)
from pyracast.hosted_weather.store import SeriesMismatch, publish_availability, store_named_run
from pyracast.openmeteo.access import OPEN_FILES, Access, Mode, configured_access
from pyracast.openmeteo.access import Road as OpenMeteoRoad
from pyracast.openmeteo.client import Endpoint, ExchangeKind, ExchangeMeter, OpenMeteoError
from pyracast.openmeteo.fetch import fetch_from_files
from pyracast.openmeteo.public_store.child import (
    MAX_BATCH_POINTS,
    NOT_READY,
    point_answer,
    read_runs_apart,
)
from pyracast.openmeteo.series import HOUR, HourWindow, Model, Point
from pyracast.plants.layout import forecast_day_sql, layout_filters, with_latest_capacity_id
from pyracast.plants.models import Plant, PlantCapacityRow
from pyracast.plants.morning_work import customers_await_morning, issuable_plant
from pyracast.stored_data import DamagedStoredDataError, decoding
from pyracast.update_clock import in_morning_protection, morning_of

from . import point_history
from .archive import PastRuns, days_beyond_a_year, past_runs
from .boxes import cut_box, cut_renewal
from .damaged_runs import EMPTIED, filled_again
from .models import CentreRun, CentreRunState, Gap, WeatherNextBox, WeatherNextRenewal
from .point_history import (
    POINT_SOURCES,
    Coverage,
    WeatherPoint,
    collected_points,
    past_work,
    point_coverage,
    point_pairs,
    points_in_box,
    stored_points,
    work_on_day,
)
from .reading.child import MOST_SECONDS, ReadRun, most_seconds, read_apart
from .reading.content import RenewalSlice
from .reading.light import RefusedLightError
from .reading.paid_clouds import read_paid_clouds
from .reading.weathernext import RunReplacedError, read_weathernext
from .reading.weathernext_files import WRITTEN_LATE
from .reads import CAME_IN_TIME, FOR_TODAY, Cycle, habits_by_cycle, same_at_every_shared_point
from .runs import (
    DAY,
    FIRST_WEATHERNEXT_DAY,
    HISTORY_DAYS,
    HOSTED_MODELS,
    HOSTED_SOURCES,
    ROADS,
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
    last_look,
    last_use,
    later_runs,
    morning_run,
    weathernext_arrival,
    weathernext_runs,
    younger_runs,
)
from .schedule import (
    FAST_STEP,
    GAP_AFTER,
    OLD_AFTER,
    OLD_STEP,
    Habit,
    broken_wait,
    first_ask_at,
    habit_of,
    next_ask_at,
    reserve_from,
)
from .state import (
    DISPATCH_COOL,
    RENEWAL_REFUSAL_LIMIT,
    RunState,
    box_refusal_key,
    box_refusals,
    claim_dispatch,
    claim_try,
    clear_dispatch,
    load_active_hosted_claims,
    load_boxes_and_states,
    parse_road_waits,
    record_outcome,
    record_store_wait,
    refusal_key,
    save_box_refusals,
    save_road_wait,
    store_is_open,
)
from .values import ValuesError, digest

logger = logging.getLogger(__name__)
# From 05:46 until the last look, reserved for Met Office 00 UTC unless already held.
MORNING_WAIT = timedelta(minutes=4)
LEAST_SECONDS = 20
HISTORY_TURN_SECONDS = 100
PAID_WEATHERNEXT_READ_LIMIT = 6
# Of one question of the dispatcher, whose next work is the mail.
QUERY_LIMIT = timedelta(seconds=1)
# Advisory lock "PYWC": one reading at a time, held by the connection of the worker that reads.
_READING_LOCK = 0x50595743
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_MAX_TIME = datetime.max.replace(tzinfo=UTC)
_GRIDS = (Source.ENSEMBLE, Source.MET_OFFICE)
_FAILURES = {NOT_READY: Gap.MISSING, "invalid_provider_schema": Gap.UNREADABLE}
_RETRYABLE_CLOUD_OUTCOMES = (
    *ROAD_CLOSED,
    "provider_request_failed",
    "processing_busy",
    "reset_pending",
    "insufficient_capacity",
    "monthly_limit",
    "no_safe_capacity_bound",
)

type Points = list[WeatherPoint]


@dataclass(frozen=True, slots=True)
class _Demand:
    live: set[WeatherPoint]
    history: set[WeatherPoint]


def _demand_statement(now: datetime) -> tuple[sql.Composed, tuple[Any, ...]]:
    plants = Plant.objects.filter(
        issuable_plant(),
        region__tenant__is_internal=False,
        current_configuration__region_revision=F("region__revision"),
        current_configuration__timezone=F("region__timezone"),
    )
    # A day checks every row begun by then. Once a row fails, every later day fails too.
    # Join the first row of the latest revision once for all layout checks.
    first = (
        PlantCapacityRow.objects.filter(capacity_id=OuterRef("capacity_revisions__pk"))
        .order_by("first_day")
        .values("first_day")[:1]
    )
    candidates = (
        with_latest_capacity_id(plants, now)
        .filter(
            capacity_revisions__pk=F("latest_capacity_id"),
            capacity_revisions__rows__first_day=Subquery(first),
            capacity_revisions__rows__first_day__lte=F("last_forecast_day"),
        )
        .alias(
            latest_capacity_id=F("capacity_revisions__pk"),
            last_forecast_day=Greatest(
                forecast_day_sql(now, 0), F("capacity_revisions__rows__first_day")
            ),
        )
        .filter(layout_filters().computable)
        .annotate(
            lat=coordinate_decimal_sql("region__latitude"),
            lon=coordinate_decimal_sql("region__longitude"),
        )
        .order_by()
        .values_list("lat", "lon")
        .distinct()
    )
    live_sql, params = candidates.query.sql_with_params()
    history_sql, history_params = (
        current_point_feeds()
        .exclude(status=WeatherFeedStatus.STOPPED)
        .order_by()
        .values_list("latitude", "longitude")
        .query.sql_with_params()
    )
    query = sql.SQL(
        "SELECT true, lat, lon FROM ({}) AS live "
        "UNION ALL SELECT false, latitude, longitude FROM ({}) AS history"
    ).format(sql.SQL(live_sql), sql.SQL(history_sql))
    return query, (*params, *history_params)


# Compile the layout predicates once. Bind the clock anew and read both sets on every call.
_DEMAND_SQL, _DEMAND_PARAMS = _demand_statement(_EPOCH)


def _points(now: datetime, *, dispatch: bool = False) -> _Demand:
    query = _DEMAND_SQL
    params = tuple(now if value == _EPOCH else value for value in _DEMAND_PARAMS)
    if dispatch:
        # SET LOCAL must precede even the table locks taken while planning the SELECT.
        query = sql.SQL(
            "SET LOCAL statement_timeout = {}; "
            "WITH gate AS MATERIALIZED (SELECT pg_try_advisory_xact_lock({}) AS free) "
            "SELECT demand.* FROM gate JOIN ({}) AS demand ON gate.free"
        ).format(
            sql.Literal(QUERY_LIMIT // timedelta(milliseconds=1)), sql.Literal(_READING_LOCK), query
        )
    demand = _Demand(set(), set())
    with connection.cursor() as cursor:
        cursor.execute(query, params)
        if dispatch:
            cursor.nextset()
        for live, lat, lon in cursor.fetchall():
            (demand.live if live else demand.history).add((float(lat), float(lon)))
    return demand


def _lock_authority(points: Points, *, live: bool) -> bool:
    # Lock feeds before the service and receipt, then read demand again after any wait.
    feeds = (
        current_point_feeds()
        .filter(at_points([Point(*p) for p in points]))
        .exclude(status=WeatherFeedStatus.STOPPED)
        .order_by("latitude", "longitude")
        .select_for_update()
        .values_list("pk", flat=True)
    )
    if len(feeds) != len(points):
        return False
    demand = _points(timezone.now())
    return demand.history.issuperset(points) and (not live or demand.live.issuperset(points))


class PaidMeter(Protocol):
    @abstractmethod
    def __call__(
        self,
        access: Access,
        *,
        lock_authority: Callable[[], bool],
        purpose: str = "centre_run",
        points: Points | None = None,
    ) -> ExchangeMeter:
        """Meter paid requests, retaining the purpose and any points for recovery."""


@dataclass
class _Attempt:
    broken_answers: int
    road_waits: dict[Road, datetime]
    point_refusals: dict[str, int]
    stored_rows: list[CentreRun] = field(default_factory=list)
    hosted_stored: int = 0
    hosted_first_seen_at: datetime | None = None
    had_not_ready: bool = False
    had_broken: bool = False
    had_explicit_wait: bool = False
    last_error: str = ""
    remaining: bool = False
    renewal: bool = False
    poll_at: datetime | None = None
    busy_until: datetime | None = None


def _waited_for(run: Run, now: datetime) -> bool:
    """Whether this is the run that arrives minutes before the last look, and its minutes."""
    return (
        run.source == Source.MET_OFFICE
        and run.starts_at.hour == 0
        and last_look(run.day) - MORNING_WAIT <= now < last_look(run.day)
    )


def _for_the_mail(run: Run, now: datetime, *, morning_held: bool = False) -> bool:
    """Whether the 09:00 daily mail's morning round still uses this run."""
    tomorrow = now.astimezone(UTC).date() + DAY
    if run.day != tomorrow:
        return False
    if run.source in HOSTED_SOURCES:
        return run.starts_at.hour == 18 and now < last_use(run)
    return (
        run != bid_run(tomorrow)
        and not (morning_held and run == evening_run(tomorrow))
        and last_use(run) == last_look(tomorrow)
        and now < last_look(tomorrow)
    )


def _in_morning_protection(now: datetime, seconds: float) -> bool:
    return in_morning_protection(now, timedelta(seconds=seconds))


def _seconds_for(
    run: Run, now: datetime, *, morning_held: bool = False, younger: bool = False
) -> float:
    """How long a reading may take that starts now; 0 when it may not start. A `younger` one is
    of the day before the run's own, which no mail of tomorrow's forecast needs."""
    if now < first_ask_at(run):
        return 0
    most = most_seconds(run.source)
    if not younger and _waited_for(run, now):
        left = min((last_look(run.day) - now).total_seconds(), most)
        return left if left >= LEAST_SECONDS else 0
    if _in_morning_protection(now, most):
        if younger or not _for_the_mail(run, now, morning_held=morning_held):
            superseded = morning_held and not younger and run == evening_run(run.day)
            mail_has_its_runs = morning_held or now >= last_look(now.astimezone(UTC).date() + DAY)
            if superseded or _past(run, now) or not mail_has_its_runs:
                return 0
            return 0 if customers_await_morning(now) else most
        cutoff = last_use(run)
        if run.source not in HOSTED_SOURCES and run != morning_run(run.day) and not morning_held:
            cutoff -= MORNING_WAIT
        left = min((cutoff - now).total_seconds(), most)
        return left if left >= LEAST_SECONDS else 0
    return most


def _none_may_start(now: datetime) -> bool:
    """Whether every run has to wait, whatever is stored."""
    if not _in_morning_protection(now, MOST_SECONDS):
        return False
    tomorrow = now.astimezone(UTC).date() + DAY
    return timedelta() < last_look(tomorrow) - now < timedelta(seconds=LEAST_SECONDS)


def _asked_again(run: Run, read_at: datetime, asked_at: datetime | None, now: datetime) -> bool:
    """Whether a run without values is due once more: each time its age has doubled."""
    last = max(read_at, asked_at or read_at)
    return (
        (run.source in _GRIDS or run in weathernext_runs(run.day))
        and _past(run, now)
        and now - run.starts_at >= 2 * (last - run.starts_at)
    )


def _old(run: Run, now: datetime) -> bool:
    return run.starts_at < now - GAP_AFTER


def _wanted(now: datetime, in_time: Collection[Run], history: bool = True) -> Iterator[Run]:
    """The runs that a forecast could read, newest day first."""
    newest = now.astimezone(UTC).date() + 2 * DAY
    for back in range((HISTORY_DAYS + days_beyond_a_year(now) if history else 0) + 2):
        day = newest - back * DAY
        morning = morning_run(day)
        yield morning
        yield ensemble_run(day)
        # The run of the evening stands in unless the later one came in time.
        if morning not in in_time:
            yield evening_run(day)
        if back < 2:
            yield cloud_run(day)
            yield icon_run(day)
            yield from ifs_runs(day)
            yield from aifs_runs(day)
            yield gfs_evening_run(day)
            yield bid_run(day)
            yield from weathernext_runs(day)
            if day == morning_of(now).date() + 2 * DAY:
                yield later_runs(day - DAY)[1]


def _past(run: Run, now: datetime) -> bool:
    if run.source in HOSTED_SOURCES:
        if run.starts_at.hour == 0:
            return now >= datetime.combine(run.day, time(), UTC)
        return now >= last_use(run)
    if run.source == Source.WEATHERNEXT:
        if run == bid_run(run.day):
            return now >= datetime.combine(run.day, time(), UTC)
        return now >= last_use(run)
    return run.day <= now.astimezone(UTC).date()


def _batchable(run: Run, now: datetime, *, live: bool) -> bool:
    # Tomorrow's primary and today's renewal share one claim even after the last look.
    return _past(run, now) and not (
        live and run.source == Source.WEATHERNEXT and run.day == now.astimezone(UTC).date() + DAY
    )


def _hosted_open_points(
    run: Run, points: Collection[WeatherPoint], now: datetime
) -> set[WeatherPoint]:
    """Points still open for `run`: 18 UTC until 08:40, 00 UTC until each point's last plan gate."""
    if run.starts_at.hour == 0:
        day = run.day - DAY
        return {point for point in points if now < _last_plan_gate(point, day)}
    return set(points) if now < last_use(run) else set()


@lru_cache(maxsize=4096)
def _last_plan_gate(point: WeatherPoint, day: date) -> datetime:
    daylight = daylight_starts(Site(*point, 0.0), hours_on(day, TIMEZONE.key))
    return max(daylight, default=datetime.combine(day, time(), TIMEZONE)) - timedelta(minutes=30)


def _target_days(run: Run, now: datetime) -> tuple[date, ...]:
    primary = run.day
    if run.source != Source.WEATHERNEXT:
        return (primary,)
    earlier = primary - DAY
    if _wants_today(run, now):
        return (earlier, primary) if run.starts_at.hour == 18 else (primary, earlier)
    later = later_runs(morning_of(now).date() + DAY)
    if run.starts_at.hour == 6:
        return (earlier,) if run == later[1] else ()
    return (primary, earlier) if run == later[0] else (primary,)


def _renewal_open(now: datetime) -> bool:
    # Leave one full turn for ICON before the morning protection window.
    return not _in_morning_protection(now, MOST_SECONDS + most_seconds(Source.ICON))


def _renewal_points(
    run: Run, points: set[WeatherPoint], earlier: Mapping[Run, Coverage], now: datetime
) -> Iterator[WeatherPoint]:
    if _wants_today(run, now):
        points = points_in_box(points)
    cover = earlier.get(run, Coverage())
    missing = points - cover.points - cover.gaps
    for held, newer in earlier.items():
        if held.source == run.source and held.day == run.day and held.starts_at > run.starts_at:
            missing -= newer.points
    day = run.day - DAY
    if day == now.astimezone(TIMEZONE).date():
        yield from (p for p in missing if now < _last_plan_gate(p, day))
    else:
        yield from missing


def _younger_light(now: datetime, points: set[WeatherPoint], held: Collection[Run]) -> list[Run]:
    """Met Office's runs that are newer than what is held for a day whose forecast still renews:
    today until its last plan gate, and tomorrow by the 06 UTC run. What they bring for their own
    day is another read with its own tries (`_Due.job`)."""
    today = now.astimezone(TIMEZONE).date()
    wanted: list[Run] = []
    if any(now < _last_plan_gate(point, today) for point in points):
        wanted += takewhile(lambda run: run not in held, younger_runs(today))
    if points and (last := younger_runs(today + DAY)[-1]) not in held:
        wanted.append(last)
    return wanted


@lru_cache(maxsize=4)
def _centre_statement(
    today_start: date, first: date, tomorrow: date, first_weathernext: date
) -> tuple[str, tuple[Any, ...]]:
    # ICON is live-only.
    return (
        CentreRun.objects.filter(~EMPTIED, ~FOR_TODAY | Q(day__gte=today_start), day__gte=first)
        .exclude(
            Q(source=Source.ICON, starts_at__lt=icon_run(tomorrow).starts_at)
            | Q(
                source=Source.WEATHERNEXT,
                starts_at__lt=weathernext_runs(first_weathernext)[1].starts_at,
            )
        )
        .annotate(
            in_time=CAME_IN_TIME,
            raw_points=Case(
                When(source__in=POINT_SOURCES, then=KeyTextTransform("points", "layout")),
                output_field=TextField(),
            ),
            archive_gap=Case(
                When(source__in=POINT_SOURCES, then=KeyTextTransform("archive_gap", "layout")),
                output_field=TextField(),
            ),
        )
        .values_list(
            "source",
            "starts_at",
            "gap",
            "raw_points",
            "archive_gap",
            "in_time",
            "part",
            "day",
            "road",
            "read_at",
        )
        .query.sql_with_params()
    )


def _load_centre_runs(
    now: datetime,
    first: date,
    tomorrow: date,
    first_weathernext: date,
    states: Mapping[Run, RunState],
) -> tuple[dict[Run, bool], dict[Run, Coverage], dict[Run, Coverage]]:
    with connection.cursor() as cursor:
        today = morning_of(now).date()
        cursor.execute(*_centre_statement(today, first, tomorrow, min(first_weathernext, today)))
        rows = cursor.fetchall()
    on_record: dict[Run, bool] = {}
    primary: dict[Run, Coverage] = {}
    earlier: dict[Run, Coverage] = {}
    sources_by_id = {int(source): source for source in Source}
    parsed_points: dict[str | None, tuple[WeatherPoint, ...]] = {None: ()}
    for (
        source_id,
        starts_at,
        gap,
        raw_points,
        archive_gap,
        in_time,
        part,
        target,
        road,
        read_at,
    ) in rows:
        source = sources_by_id[source_id]
        run = Run(source, starts_at)
        if gap and raw_points is None and target == run.day:
            state = states.get(run)
            if _asked_again(run, read_at, state.last_asked_at if state else None, now):
                continue
        if source not in POINT_SOURCES:
            if target == run.day:
                on_record[run] = on_record.get(run, False) or bool(in_time)
            else:
                earlier[run] = Coverage()
            continue
        pts = parsed_points.get(raw_points)
        if pts is None:
            pts = stored_points(run, part, raw_points)
            parsed_points[raw_points] = pts
        held = primary if target == run.day else earlier
        cover = held.setdefault(run, Coverage())
        cover.last_part = max(cover.last_part, part)
        if gap:
            cover.gaps.update(pts)
            cover.archive_gap |= archive_gap == "true" or raw_points is None
        else:
            cover.points.update(pts)
            if road == Road.GOOGLE and run == bid_run(target):
                cover.public_bid.update(pts)
            if in_time:
                cover.in_time.update(pts)
    return on_record, primary, earlier


def _failed_touch(state: RunState | None) -> datetime | None:
    if state is None or not state.last_error:
        return None
    return max(
        (t for t in (state.last_asked_at, state.dispatched_at) if t is not None), default=None
    )


def _state_due(state: RunState | None, now: datetime) -> bool:
    if state is None:
        return True
    return (state.next_ask_at is None or state.next_ask_at <= now) and (
        state.dispatched_at is None or state.dispatched_at <= now - DISPATCH_COOL
    )


@dataclass(slots=True)
class _Candidate:
    primary: set[WeatherPoint] | None = None
    renewal: set[WeatherPoint] = field(default_factory=set)
    live: bool = False


@dataclass(frozen=True, slots=True)
class _Due:
    run: Run
    primary: bool
    renewal: bool
    local: bool
    live: bool

    @property
    def job(self) -> int:
        """The number of the message: below zero for the light of the day before the run's own."""
        younger = self.renewal and self.run.source == Source.MET_OFFICE
        return -self.run.job if younger else self.run.job


def _due_targets(
    run: Run,
    work: _Candidate,
    boxes: Collection[datetime],
    state: RunState | None,
    now: datetime,
    demand: _Demand,
    reserve_open: Callable[[Run], bool],
) -> _Due | None:
    if state and state.dispatched_at and state.dispatched_at > now - DISPATCH_COOL:
        return None
    primary = work.primary is not None and _state_due(state, now)
    if run.source != Source.WEATHERNEXT:
        asks_at = state.renewal_next_ask_at if state else None
        renewal = bool(work.renewal) and (asks_at is None or asks_at <= now)
        if not (primary or renewal):
            return None
        return _Due(run, primary, renewal, False, work.live or renewal)
    missing = work.primary or set()
    box = run.starts_at in boxes
    local = box and bool(points_in_box(missing).difference(state.box_refused if state else ()))
    waits = state.waits if state else {}
    if primary and not box and now < last_use(run) < now + timedelta(seconds=LEAST_SECONDS):
        primary = False
    if primary and Road.GOOGLE in waits and not box:
        primary = bool(
            now < last_use(run)
            and Road.PAID not in waits
            and missing & demand.live & demand.history
            and not _in_morning_protection(now, MOST_SECONDS)
            and reserve_open(run)
        )
    renewal = False
    live = work.live
    if work.renewal and _renewal_open(now):
        day = run.day - DAY
        if (
            state
            and state.cached_day == day
            and any(refusal_key(day, p) not in state.refusals for p in work.renewal)
        ):
            local = live = True
        due = state.renewal_next_ask_at if state else None
        if run.starts_at.hour == 6:
            primary = _state_due(state, now) and Road.GOOGLE not in waits
            live = True
        else:
            renewal = (due is None or due <= now) and Road.GOOGLE not in waits
    if not (primary or renewal or local):
        return None
    return _Due(run, primary, renewal, local, live or renewal)


def _hosted_wanted(
    run: Run,
    active_points: set[WeatherPoint],
    hosted_covered: Mapping[tuple[Model, datetime], Mapping[Point, int]],
    now: datetime,
    *,
    store_open: bool,
) -> bool:
    if not store_open:
        return False
    open_points = _hosted_open_points(run, active_points, now)
    model = HOSTED_MODELS[run.source]
    covered = {(p.latitude, p.longitude) for p in hosted_covered.get((model, run.starts_at), ())}
    if run.source == Source.GFS:
        gfs_morning = datetime.combine(run.day - DAY, time(0), UTC)
        covered |= {(p.latitude, p.longitude) for p in hosted_covered.get((model, gfs_morning), ())}
    return bool(open_points - covered)


def _hosted_query_pairs(
    tomorrow: date,
    active_points: set[WeatherPoint],
    states: Mapping[Run, RunState],
    now: datetime,
    *,
    without: Collection[int],
    morning_held: bool,
) -> list[tuple[Model, datetime]]:
    """Hosted (model, first_hour) pairs eligible to start now; empty skips hosted-table reads."""
    if not active_points:
        return []
    candidates = (
        ifs_runs(tomorrow)[0],
        aifs_runs(tomorrow)[0],
        gfs_evening_run(tomorrow),
        ifs_runs(tomorrow)[1],
        aifs_runs(tomorrow)[1],
        ifs_runs(tomorrow + DAY)[0],
        aifs_runs(tomorrow + DAY)[0],
        gfs_evening_run(tomorrow + DAY),
    )
    pairs: list[tuple[Model, datetime]] = []
    for run in candidates:
        if (
            run.job not in without
            and _state_due(states.get(run), now)
            and _seconds_for(run, now, morning_held=morning_held)
            and _hosted_open_points(run, active_points, now)
        ):
            model = HOSTED_MODELS[run.source]
            pairs.append((model, run.starts_at))
            if run.source == Source.GFS:
                pairs.append((model, datetime.combine(run.day - DAY, time(0), UTC)))
    return list(dict.fromkeys(pairs))


def _live_primary(
    run: Run,
    demand: _Demand,
    cover: Coverage,
    boxes: Collection[datetime],
    now: datetime,
    refused: Collection[WeatherPoint],
) -> set[WeatherPoint]:
    if cover.archive_gap:
        return set()
    missing = demand.live - cover.points - cover.gaps
    if run.source != Source.WEATHERNEXT:
        return missing
    if (
        run == bid_run(run.day)
        and now >= last_use(run)
        and run.starts_at not in boxes
        and cover.last_part >= 0
    ):
        return set()
    public = points_in_box(missing).difference(refused)
    return public | (missing & demand.history)


def _candidates(
    now: datetime,
    demand: _Demand,
    on_record: Mapping[Run, bool],
    point_rows: Mapping[Run, Coverage],
    earlier: Mapping[Run, Coverage],
    boxes: Collection[datetime],
    states: Mapping[Run, RunState],
    hosted_covered: Mapping[tuple[Model, datetime], Mapping[Point, int]],
    *,
    hosted_pairs: Collection[tuple[Model, datetime]],
) -> dict[Run, _Candidate]:
    active_points = demand.live
    in_time = {run for run, came in on_record.items() if came}
    candidates: dict[Run, _Candidate] = {}
    for run in _wanted(now, in_time, bool(demand.history)):
        if run in on_record:
            continue
        past = _past(run, now)
        if run.source not in POINT_SOURCES and run.source not in HOSTED_SOURCES:
            points = demand.history if past else active_points
            if points:
                candidates[run] = _Candidate(set(), live=not past)
            continue
        if not active_points:
            continue
        if run.source in HOSTED_SOURCES:
            if _hosted_wanted(
                run,
                active_points,
                hosted_covered,
                now,
                store_open=(HOSTED_MODELS[run.source], run.starts_at) in hosted_pairs,
            ):
                candidates[run] = _Candidate(set(), live=not past)
            continue
        cover = point_rows.get(run, Coverage())
        days = _target_days(run, now)
        if run.day - DAY in days:
            renew = active_points & cover.public_bid if run == bid_run(run.day) else active_points
            if points := set(_renewal_points(run, renew, earlier, now)):
                candidates[run] = _Candidate(renewal=points)
        if past or run.day not in days:
            continue
        state = states.get(run)
        if missing := _live_primary(
            run, demand, cover, boxes, now, state.box_refused if state else ()
        ):
            work = candidates.setdefault(run, _Candidate())
            work.primary = missing
            work.live = True

    refused = {
        run.starts_at: state.box_refused
        for run in weathernext_runs(now.astimezone(UTC).date() + DAY)
        if run.starts_at in boxes and (state := states.get(run)) and state.box_refused
    }
    for run, missing in past_work(
        now, demand.history, point_rows, boxes=boxes, live=active_points, refused=refused
    ):
        work = candidates.setdefault(run, _Candidate())
        work.primary = missing
        work.live |= run.day == now.astimezone(UTC).date() + DAY and bool(missing & active_points)
    return candidates


def _due_runs_with_mode(
    now: datetime,
    *,
    without: Collection[int] = (),
    demand: _Demand | None = None,
) -> list[_Due]:
    demand = demand or _points(now)
    active_points = demand.live
    if not active_points and not demand.history:
        return []
    today = now.astimezone(UTC).date()
    tomorrow = today + DAY
    first = today
    if demand.history:
        days = max(HISTORY_DAYS, point_history.HISTORY_DAYS) + days_beyond_a_year(now)
        first = today - (days - 1) * DAY
    since = datetime.combine(first - 2 * DAY, time(), UTC)
    boxes, states = load_boxes_and_states(since, now, now.astimezone(TIMEZONE).date())
    runs = past_runs(now, boxes=boxes)
    first_weathernext = min([runs.first_dawn, *(run.day for run in runs.others)])
    on_record, point_rows, earlier = _load_centre_runs(
        now, first, tomorrow, first_weathernext, states
    )
    morning_held = on_record.get(morning_run(tomorrow), False)
    hosted_pairs = _hosted_query_pairs(
        tomorrow,
        active_points,
        states,
        now,
        without=without,
        morning_held=morning_held,
    )
    store_open = bool(hosted_pairs) and store_is_open(now)
    hosted_covered = (
        held_named_runs(hosted_pairs, [Point(*p) for p in sorted(active_points)], now)
        if store_open
        else {}
    )

    candidates = _candidates(
        now,
        _Demand(active_points, demand.history),
        on_record,
        point_rows,
        earlier,
        boxes,
        states,
        hosted_covered,
        hosted_pairs=hosted_pairs if store_open else (),
    )
    reserve_habits: dict[Cycle, Habit] | None = None

    def reserve_open(run: Run) -> bool:
        nonlocal reserve_habits
        if reserve_habits is None:
            reserve_habits = habits_by_cycle([Source.WEATHERNEXT])
        habit = reserve_habits.get((run.source, run.starts_at.hour), habit_of(run.source, ()))
        return now >= reserve_from(run, habit)

    younger = _Candidate(renewal=active_points)
    reads = [
        *candidates.items(),
        *((run, younger) for run in _younger_light(now, active_points, earlier)),
    ]
    absent: list[_Due] = []
    for run, work in reads:
        if run.job in without:
            continue
        if not _seconds_for(run, now, morning_held=morning_held, younger=work is younger):
            continue
        if due := _due_targets(run, work, boxes, states.get(run), now, demand, reserve_open):
            absent.append(due)

    def priority(item: _Due) -> tuple[bool, int, datetime, bool, datetime, int]:
        run = item.run
        past = not item.live
        touch = _failed_touch(states.get(run)) if past else None
        own_day = item.primary or item.local
        return (
            past,
            0 if own_day and _for_the_mail(run, now, morning_held=morning_held) else 1,
            _MAX_TIME if past or _past(run, now) else last_use(run),
            touch is not None,
            touch or _EPOCH,
            -run.day.toordinal() if past else 0,
        )

    absent.sort(key=priority)
    return absent


def next_run(
    now: datetime,
    *,
    without: Collection[int] = (),
    past_only: bool = False,
) -> Run | None:
    """The highest-priority run due now; mail runs first, then nearest last use, then history.
    With `past_only` none while a live run is due or on its way to the worker."""
    due = _due_runs_with_mode(now, without=without)
    if not due or (past_only and _live_run_waits(due, now)):
        return None
    return due[0].run


def _live_run_waits(due: Sequence[_Due], now: datetime) -> bool:
    return any(first.live for first in due[:1]) or _live_run_sent(now)


def _live_run_sent(now: datetime) -> bool:
    sent = CentreRunState.objects.filter(dispatched_at__gt=now - DISPATCH_COOL)
    return any(
        not _batchable(Run(Source(source), starts_at), now, live=True)
        for source, starts_at in sent.values_list("source", "starts_at")
    )


@contextmanager
def only_reading() -> Iterator[bool]:
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_try_advisory_lock(%s)", [_READING_LOCK])
        taken = bool(cursor.fetchone()[0])
    try:
        yield taken
    finally:
        if taken:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_unlock(%s)", [_READING_LOCK])


def dispatch_centre_run(actor: Actor[[int], None], *, now: datetime) -> int:
    """Sends the next run to a worker; a failure stays here, as no forecast waits for them."""
    try:
        return _dispatch(actor, now)
    except Exception as error:
        logger.warning("centre_run_not_sent error_type=%s", type(error).__name__)
        close_old_connections()
        return 0


def _dispatch(actor: Actor[[int], None], now: datetime) -> int:
    if _none_may_start(now):
        return 0
    chosen: _Due | None = None
    with transaction.atomic(durable=True):
        demand = _points(now, dispatch=True)
        for due in _due_runs_with_mode(now, demand=demand):
            if claim_dispatch(
                due.run, now, primary=due.primary, renewal=due.renewal, local=due.local
            ):
                chosen = due
                break
    if chosen is None or queue_full(actor, logger):
        return 0
    actor.send(chosen.job)
    return 1


def deliver_centre_run(job: int, *, paid_meter: PaidMeter, batch: bool = True) -> None:
    run = Run.of_job(abs(job))
    until = monotonic() + HISTORY_TURN_SECONDS
    with only_reading() as free:
        if not free:
            # The turn that is under way sees that the run is due.
            clear_dispatch(run)
            return
        if job < 0:
            _run_younger(run)
            return
        now = timezone.now()
        if not batch or not _batchable(run, now, live=True):
            _run_live_or_single(run, paid_meter)
            return
        if until - monotonic() < LEAST_SECONDS:
            return
        with limited_transaction(QUERY_LIMIT):
            yields = _live_run_waits(_due_runs_with_mode(now), now)
        if yields:
            clear_dispatch(run)
            return
        while True:
            if not _run_live_or_single(run, paid_meter, until=until, past_only=True):
                break
            now = timezone.now()
            if until - monotonic() < LEAST_SECONDS or _in_morning_protection(now, LEAST_SECONDS):
                break
            with limited_transaction(QUERY_LIMIT):
                following = next_run(now, past_only=True)
            if following is None:
                break
            run = following


def _habit_for(run: Run) -> Habit:
    return habits_by_cycle([run.source]).get(
        (run.source, run.starts_at.hour), habit_of(run.source, ())
    )


def _morning_held(now: datetime) -> bool:
    tomorrow = now.astimezone(UTC).date() + DAY
    morning = morning_run(tomorrow)
    return CentreRun.objects.filter(
        ~EMPTIED, source=morning.source, starts_at=morning.starts_at, day=morning.day, gap=""
    ).exists()


def _record_road_error(
    attempt: _Attempt, run: Run, road: Road, error: OpenMeteoError, now: datetime
) -> None:
    _log_not_read(run, road, error)
    if error.code == NOT_READY and not (
        run.source == Source.WEATHERNEXT
        and (error.status_code in {429, 503} or error.retry_after_seconds is not None)
    ):
        attempt.had_not_ready = True
        attempt.last_error = attempt.last_error or NOT_READY
        return
    if error.status_code in {429, 503} or error.retry_after_seconds is not None:
        if error.retry_after_seconds is not None and error.retry_after_seconds > 0:
            wait = timedelta(seconds=error.retry_after_seconds)
            attempt.had_explicit_wait = True
        else:
            wait = broken_wait(attempt.broken_answers)
            attempt.had_broken = True
        until = now + wait
        attempt.road_waits[road] = max(attempt.road_waits.get(road, until), until)
        save_road_wait(run, road, attempt.road_waits[road])
        if run.source in HOSTED_SOURCES and (
            error.status_code == 429
            or (error.status_code == 503 and error.retry_after_seconds is not None)
        ):
            record_store_wait(attempt.road_waits[road])
        attempt.last_error = f"http_{error.status_code}" if error.status_code else error.code
        return
    attempt.had_broken = True
    attempt.last_error = error.code
    if len(ROADS[run.source]) > 1 and (run.source, road) != (Source.WEATHERNEXT, Road.GOOGLE):
        until = now + broken_wait(attempt.broken_answers)
        attempt.road_waits[road] = max(attempt.road_waits.get(road, until), until)
        save_road_wait(run, road, attempt.road_waits[road])


def _finish_attempt(
    run: Run,
    attempt: _Attempt,
    now: datetime,
    *,
    eligible_roads: Sequence[Road],
    habit: Habit | None = None,
    paid_opens_at: datetime | None = None,
) -> None:
    first_seen = min(
        (row.first_seen_at for row in attempt.stored_rows if not row.gap and row.first_seen_at),
        default=attempt.hosted_first_seen_at,
    )
    has_values = (
        any(not row.gap for row in attempt.stored_rows) or attempt.hosted_first_seen_at is not None
    )
    if not attempt.remaining:
        record_outcome(
            run,
            now=now,
            next_ask=None,
            broken_answers=0,
            last_error="",
            first_seen_at=first_seen,
            held_at=now if has_values and run.source != Source.WEATHERNEXT else None,
            road_waits=attempt.road_waits,
            point_refusals=attempt.point_refusals,
            renewal=attempt.renewal,
        )
        return
    open_roads = [road for road in eligible_roads if attempt.road_waits.get(road, now) <= now]
    waits = [attempt.road_waits[road] for road in eligible_roads if road in attempt.road_waits]
    if paid_opens_at is not None and now < paid_opens_at:
        paid_opens_at = max(paid_opens_at, attempt.road_waits.get(Road.PAID, now))
        waits.append(paid_opens_at)
    if not open_roads and waits:
        next_ask: datetime | None = min(waits)
        broken = (
            attempt.broken_answers if attempt.had_broken else max(attempt.broken_answers - 1, 0)
        )
        last_error = attempt.last_error
    elif (
        attempt.busy_until is not None
        and not attempt.had_broken
        and not attempt.had_not_ready
        and not attempt.had_explicit_wait
    ):
        next_ask = attempt.busy_until
        broken = max(attempt.broken_answers - 1, 0)
        last_error = ""
    elif (
        (attempt.stored_rows or attempt.hosted_stored > 0)
        and not attempt.had_broken
        and not attempt.had_not_ready
        and not attempt.had_explicit_wait
    ):
        next_ask = None
        broken = 0
        last_error = ""
    elif attempt.had_broken and not attempt.had_not_ready:
        wait = broken_wait(attempt.broken_answers)
        if now >= run.starts_at + OLD_AFTER and not attempt.renewal:
            wait = max(wait, OLD_STEP)
        next_ask = now + wait
        broken = attempt.broken_answers
        last_error = attempt.last_error
    else:
        resolved = habit if habit is not None else _habit_for(run)
        next_ask = next_ask_at(run, attempt.poll_at or now, resolved)
        if run == morning_run(run.day):
            reserve_start = last_look(run.day) - MORNING_WAIT
            if now < reserve_start < next_ask:
                next_ask = reserve_start
            elif reserve_start <= now < last_look(run.day):
                next_ask = min(next_ask, now + FAST_STEP)
        if attempt.had_broken:
            broken = attempt.broken_answers
        elif len(open_roads) < len(eligible_roads) and (
            run.source != Source.WEATHERNEXT or Road.PAID in attempt.road_waits
        ):
            broken = max(attempt.broken_answers - 1, 0)
        else:
            broken = 0
        last_error = attempt.last_error or NOT_READY
    if paid_opens_at and next_ask and now < paid_opens_at < next_ask:
        next_ask = paid_opens_at
    record_outcome(
        run,
        now=now,
        next_ask=next_ask,
        broken_answers=broken,
        last_error=last_error,
        first_seen_at=first_seen,
        held_at=None,
        road_waits=attempt.road_waits,
        point_refusals=attempt.point_refusals,
        renewal=attempt.renewal,
    )


@dataclass(frozen=True, slots=True)
class _PrimaryWork:
    points: Points
    part: int
    past: bool
    box: WeatherNextBox | None
    history: set[WeatherPoint] = field(default_factory=set)
    refused: frozenset[WeatherPoint] = frozenset()
    gap: CentreRun | None = None


def _prepare_hosted_work(run: Run, live: set[WeatherPoint], now: datetime) -> _PrimaryWork | None:
    if not live or OpenMeteoRoad.STORE not in roads_in_use(Mode.PAID):
        return None
    points = sorted(_hosted_open_points(run, live, now))
    if not points:
        return None
    model = HOSTED_MODELS[run.source]
    checked: tuple[tuple[Model, datetime], ...] = (
        ((model, run.starts_at), (model, datetime.combine(run.day - DAY, time(0), UTC)))
        if run.source == Source.GFS
        else ((model, run.starts_at),)
    )
    held_by_run = held_named_runs(checked, [Point(*p) for p in points], now)
    covered: set[WeatherPoint] = {
        (p.latitude, p.longitude) for by_point in held_by_run.values() for p in by_point
    }
    missing = sorted(set(points) - covered)
    if not missing:
        return None
    return _PrimaryWork(points=missing, part=0, past=False, box=None)


def _prepare_primary_work(
    run: Run, now: datetime, *, past_only: bool = False
) -> _PrimaryWork | None:
    demand = _points(now)
    if past_only and not _batchable(run, now, live=bool(demand.live)):
        return None
    if run.source in HOSTED_SOURCES:
        return _prepare_hosted_work(run, demand.live, now)
    past = _past(run, now)
    if run.source not in POINT_SOURCES:
        if not (demand.history if past else demand.live):
            return None
        gap = _gap_to_fill(run, now)
        if gap is None and _held(run):
            return None
        if run.source == Source.ICON and past:
            return None
        points = sorted(demand.live) if run.source == Source.ICON else []
        return _PrimaryWork(points=points, part=0, past=past, box=None, gap=gap)
    runs = PastRuns(FIRST_WEATHERNEXT_DAY, frozenset())
    if run.source == Source.WEATHERNEXT and past:
        runs = past_runs(now)
        if run.day < runs.first_dawn and run not in runs.others:
            return None
    tomorrow = now.astimezone(UTC).date() + DAY
    live = demand.live if run.day == tomorrow else set()
    if (past and not demand.history and not live) or (not past and not demand.live):
        return None
    boxes = (
        WeatherNextBox.objects.defer("content").in_bulk(
            {run.starts_at, *(wanted.starts_at for wanted in weathernext_runs(run.day) if past)}
        )
        if run.source == Source.WEATHERNEXT
        else {}
    )
    box = boxes.get(run.starts_at)
    refusals = box_refusals(boxes) if boxes and (not past or live) else {}
    refused = refusals.get(run.starts_at, frozenset())
    held = point_coverage(now, day=run.day)
    cover = held.get(run, Coverage())
    gap = _gap_to_fill(run, now) if cover.archive_gap else None
    if gap is not None:
        cover.archive_gap = False
        # The next part takes its place.
        cover.last_part = gap.part - 1
    if past:
        work = dict(
            work_on_day(
                run.day,
                demand.history,
                points_in_box(demand.history),
                held,
                runs,
                boxes=boxes,
                live=live,
                refused=refusals,
            )
        )
        if run not in work:
            return None
        points = sorted(work[run])
    else:
        points = sorted(_live_primary(run, demand, cover, boxes, now, refused))
        if not points:
            return None
    return _PrimaryWork(
        points=points,
        part=cover.last_part + 1,
        past=past,
        box=box,
        history=demand.history,
        refused=refused,
        gap=gap,
    )


def _all_points_covered(points: Points, results: list[CentreRun]) -> bool:
    if not points:
        return True
    covered: set[WeatherPoint] = set()
    for row in results:
        if row.gap and not row.layout.get("points"):
            return True
        covered.update(point_pairs(row.layout.get("points", [])))
    return not (set(points) - covered)


def _run_live_or_single(
    run: Run,
    paid_meter: PaidMeter,
    *,
    until: float | None = None,
    past_only: bool = False,
) -> bool:
    now = timezone.now()
    if run.source == Source.WEATHERNEXT:
        return _run_weathernext(run, paid_meter, now, until=until, past_only=past_only)
    morning_held = (
        _morning_held(now) if _in_morning_protection(now, most_seconds(run.source)) else False
    )
    seconds = _seconds_for(run, now, morning_held=morning_held)
    if until is not None:
        seconds = min(seconds, until - monotonic())
    if seconds < LEAST_SECONDS:
        return False
    work = _prepare_primary_work(run, now, past_only=past_only)
    if work is None:
        return False
    now = timezone.now()
    seconds = _seconds_for(run, now, morning_held=morning_held)
    if until is not None:
        seconds = min(seconds, until - monotonic())
    if seconds < LEAST_SECONDS:
        return False
    claimed = claim_try(run, now)
    if claimed is None:
        return False
    attempt = _Attempt(claimed.broken_answers, claimed.road_waits, claimed.point_refusals)
    progressed, roads = _deliver(run, work, paid_meter, attempt, now=now, seconds=seconds)
    _finish_attempt(run, attempt, timezone.now(), eligible_roads=roads)
    return progressed


def _run_younger(run: Run) -> None:
    """The light of the day before the run's own, which its source writes with the same files. Only
    a whole one is stored: without it the day keeps the older run."""
    now = timezone.now()
    held = {
        Run(run.source, starts_at)
        for starts_at in CentreRun.objects.filter(
            ~EMPTIED, FOR_TODAY, source=run.source, day__gte=now.astimezone(TIMEZONE).date()
        ).values_list("starts_at", flat=True)
    }
    if run not in _younger_light(now, _points(now).live, held):
        return
    morning_held = _in_morning_protection(now, MOST_SECONDS) and _morning_held(now)
    seconds = _seconds_for(run, now, morning_held=morning_held, younger=True)
    claimed = claim_try(run, now, renewal=True) if seconds else None
    if claimed is None:
        return
    attempt = _Attempt(
        claimed.broken_answers, claimed.road_waits, claimed.point_refusals, renewal=True
    )
    started = monotonic()
    row = _read(run, [], now, seconds, attempt, day=run.day - DAY)
    if row is None:
        attempt.remaining = True
    elif _keep(run, [row], 0, started, asked=0):
        attempt.stored_rows.append(row)
    _finish_attempt(run, attempt, timezone.now(), eligible_roads=ROADS[run.source])


def _deliver(
    run: Run,
    work: _PrimaryWork,
    paid_meter: PaidMeter,
    attempt: _Attempt,
    *,
    now: datetime,
    seconds: float,
) -> tuple[bool, tuple[Road, ...]]:
    started = monotonic()
    eligible_roads = ROADS[run.source]
    if run.source in HOSTED_SOURCES:
        return _read_hosted(run, work.points, now, seconds, attempt), eligible_roads
    if run.source == Source.CLOUD_LAYERS:
        results = _read_clouds(run, work.part, work.points, now, seconds, paid_meter, attempt)
    else:
        eligible_roads = _roads(run, waiting=_waited_for(run, now))
        row = _read(run, work.points, now, seconds, attempt)
        results = [row] if row is not None else []
    if results:
        if not _keep(run, results, work.part, started, asked=len(work.points), gap=work.gap):
            return False, eligible_roads
        attempt.stored_rows.extend(results)
        if run.source in POINT_SOURCES and not _all_points_covered(work.points, results):
            attempt.remaining = True
    else:
        attempt.remaining = True
    return bool(results), eligible_roads


def _keep(
    run: Run,
    rows: list[CentreRun],
    part: int,
    started: float,
    *,
    asked: int,
    gap: CentreRun | None = None,
) -> bool:
    # No history reads a run that came after its last look.
    if gap and not any(row.published_at and row.published_at <= last_look(run.day) for row in rows):
        return False
    for offset, row in enumerate(rows):
        row.part = part + offset
        row.seconds = round(monotonic() - started, 1)
        row.read_at = timezone.now()
    if not _save_rows(rows, instead_of=gap):
        return False
    for row in rows:
        logger.info(
            "centre_run_kept source=%s run=%s day=%s road=%s gap=%s seconds=%s bytes=%s "
            "points_asked=%s points_kept=%s",
            run.source.name,
            run.starts_at.isoformat(),
            row.day.isoformat(),
            row.road,
            row.gap,
            row.seconds,
            row.downloaded_bytes,
            0 if row.gap else asked,
            0 if row.gap else len(row.layout.get("points", ())),
        )
    return True


def _save_rows(rows: list[CentreRun], *, instead_of: CentreRun | None = None) -> bool:
    try:
        with transaction.atomic():
            if instead_of is not None:
                instead_of.delete()
            CentreRun.objects.bulk_create([row for row in rows if not filled_again(row)])
    except IntegrityError as error:
        cause = error.__cause__
        if (
            isinstance(cause, UniqueViolation)
            and cause.diag.constraint_name == "centrerun_run_uniq"
        ):
            return False
        raise
    return True


def _wants_today(run: Run, now: datetime) -> bool:
    return (
        run.source == Source.WEATHERNEXT
        and run in (weathernext_runs(run.day)[0], bid_run(run.day))
        and now.astimezone(TIMEZONE).date() == run.day - DAY
    )


@dataclass(slots=True)
class _Turn:
    until: float
    bulk_started: bool = False
    poll_at: datetime | None = None

    def seconds(self, run: Run, now: datetime, *, bulk: bool = False) -> float:
        held = _in_morning_protection(now, MOST_SECONDS) and _morning_held(now)
        left = min(self.until - monotonic(), _seconds_for(run, now, morning_held=held))
        # A second globe download can take 95 s plus decoder startup.
        if bulk and self.bulk_started and left < 100:
            return 0
        return left if left >= LEAST_SECONDS else 0

    def reserve_fits(self, run: Run) -> bool:
        now = timezone.now()
        return (
            now < last_use(run)
            and not _in_morning_protection(now, MOST_SECONDS)
            and self.seconds(run, now) >= PROVIDER_REQUEST.total_seconds()
        )

    def finish(
        self,
        run: Run,
        attempt: _Attempt,
        *,
        eligible_roads: Sequence[Road],
        habit: Habit | None = None,
        paid_opens_at: datetime | None = None,
    ) -> None:
        now = timezone.now()
        if attempt.had_not_ready and not attempt.had_broken:
            self.poll_at = self.poll_at or now
            attempt.poll_at = self.poll_at
        _finish_attempt(
            run,
            attempt,
            now,
            eligible_roads=eligible_roads,
            habit=habit,
            paid_opens_at=paid_opens_at,
        )


def _renewal_work(run: Run, now: datetime) -> tuple[Points, int]:
    day = run.day - DAY
    if day not in _target_days(run, now):
        return [], 0
    _, earlier = collected_points(now, day=day)
    wanted = _points(now).live
    if run == bid_run(run.day):
        wanted &= point_coverage(now, day=run.day).get(run, Coverage()).public_bid
    points = sorted(_renewal_points(run, wanted, earlier, now))
    return points, earlier.get(run, Coverage()).last_part + 1


def _run_weathernext(
    run: Run, paid_meter: PaidMeter, now: datetime, *, until: float | None, past_only: bool
) -> bool:
    turn = _Turn(until if until is not None else monotonic() + MOST_SECONDS)
    days = (run.day,) if past_only else _target_days(run, now)
    if not days or not turn.seconds(run, now):
        return False
    if not past_only:
        WeatherNextRenewal.objects.filter(day__lt=now.astimezone(TIMEZONE).date()).exclude(
            starts_at__hour=18
        ).delete()
    progressed = False
    for day in days:
        now = timezone.now()
        if day not in _target_days(run, now) or not turn.seconds(run, now):
            continue
        if day == run.day:
            work = _prepare_primary_work(run, now, past_only=past_only)
            if work is not None:
                progressed |= _deliver_primary(run, work, paid_meter, turn)
        elif _renewal_open(now):
            progressed |= _deliver_renewal(run, now, turn)
    if progressed and _completed(run, days, past_only=past_only):
        CentreRunState.objects.filter(source=run.source, starts_at=run.starts_at).update(
            held_at=timezone.now()
        )
    return progressed


def _completed(run: Run, days: tuple[date, ...], *, past_only: bool) -> bool:
    now = timezone.now()
    if run.day in days and _prepare_primary_work(run, now, past_only=past_only) is not None:
        return False
    if not past_only and _renewal_work(run, now)[0]:
        return False
    results = CentreRun.objects.filter(
        source=run.source, starts_at=run.starts_at, day__in=days
    ).values_list("day", "gap")
    supplied = {day for day, gap in results if not gap}
    return supplied.issuperset(days)


def _deliver_primary(run: Run, work: _PrimaryWork, paid_meter: PaidMeter, turn: _Turn) -> bool:
    habit = _habit_for(run)
    state, _ = CentreRunState.objects.get_or_create(source=run.source, starts_at=run.starts_at)
    now = timezone.now()
    waits = parse_road_waits(state.road_waits, now)
    bulk = work.box is None and Road.GOOGLE not in waits
    seconds = turn.seconds(run, now, bulk=bulk)
    if not seconds:
        return False
    reserve_deferred = (
        not bulk
        and not work.past
        and reserve_from(run, habit) <= now < last_use(run)
        and Road.PAID not in waits
        and seconds < PROVIDER_REQUEST.total_seconds()
    )
    if reserve_deferred or (state.next_ask_at and state.next_ask_at > now):
        if work.box and points_in_box(work.points) - work.refused:
            with transaction.atomic():
                return _cut_local_box(run, work.box, work, now)
        return False
    if work.box is None and not bulk:
        wake = waits[Road.GOOGLE]
        if not work.past and now < last_use(run) and _reserve_points(work.points, now):
            wake = min(wake, max(reserve_from(run, habit), waits.get(Road.PAID, now)))
        if wake > now or _in_morning_protection(now, MOST_SECONDS):
            CentreRunState.objects.filter(pk=state.pk).update(
                next_ask_at=wake, dispatched_at=None, held_at=None
            )
            return False
    if bulk and not work.past and now < last_use(run):
        seconds = min(seconds, (last_use(run) - now).total_seconds())
        if seconds < LEAST_SECONDS:
            return False
    claimed = claim_try(run, now)
    if claimed is None:
        return False
    attempt = _Attempt(claimed.broken_answers, claimed.road_waits, claimed.point_refusals.copy())
    started = monotonic()
    turn.bulk_started |= bulk
    rows, stored, roads, opens = _read_weathernext(
        run,
        work,
        now,
        seconds,
        paid_meter,
        attempt=attempt,
        habit=habit,
        turn=turn,
    )
    with transaction.atomic():
        if rows and _keep(run, rows, work.part, started, asked=len(work.points), gap=work.gap):
            attempt.stored_rows.extend(rows)
        elif rows:
            attempt.point_refusals = claimed.point_refusals
            attempt.remaining = _prepare_primary_work(run, timezone.now()) is not None
        if opens is not None or (roads and not _all_points_covered(work.points, rows)):
            attempt.remaining = True
        if not rows and not stored and roads:
            attempt.remaining = True
        turn.finish(run, attempt, eligible_roads=roads, habit=habit, paid_opens_at=opens)
    return stored or bool(attempt.stored_rows)


def _cut_local_renewal(
    run: Run, state: CentreRunState, stored: WeatherNextRenewal, fresh: Points, part: int
) -> bool:
    started = monotonic()
    day = stored.day
    answer = cut_renewal(run, stored, fresh)
    rows = [_row(run, Road.GOOGLE, answer, day=day)] if answer else []
    kept = set(point_pairs(answer.layout["points"])) if answer else set()
    # Zero suppresses repeated local cuts during a wait. Only a source check spends a refusal.
    for point in set(fresh) - kept:
        state.point_refusals[refusal_key(day, point)] = 0
    with transaction.atomic():
        if rows and not _keep(run, rows, part, started, asked=len(fresh)):
            return False
        CentreRunState.objects.filter(pk=state.pk).update(
            dispatched_at=None,
            held_at=None,
            point_refusals=state.point_refusals,
        )
    return bool(rows)


def _deliver_renewal(run: Run, now: datetime, turn: _Turn) -> bool:
    points, part = _renewal_work(run, now)
    if not points:
        return False
    day = run.day - DAY
    state, _ = CentreRunState.objects.get_or_create(source=run.source, starts_at=run.starts_at)
    stored = WeatherNextRenewal.objects.filter(starts_at=run.starts_at, day=day).first()
    due = state.next_ask_at if run.starts_at.hour == 6 else state.renewal_next_ask_at
    now = timezone.now()
    if not _renewal_open(now) or day not in _target_days(run, now) or not turn.seconds(run, now):
        return False
    if day == now.astimezone(TIMEZONE).date():
        points = [p for p in points if now < _last_plan_gate(p, day)]
        if not points:
            return False
    fresh = [p for p in points if refusal_key(day, p) not in state.point_refusals]
    waiting = (due is not None and now < due) or Road.GOOGLE in parse_road_waits(
        state.road_waits, now
    )
    cut = False
    if stored and fresh:
        cut = _cut_local_renewal(run, state, stored, fresh, part)
        if not waiting:
            points, part = _renewal_work(run, timezone.now())
    if waiting or not points:
        return cut
    return _read_renewal(run, turn, stored, points, part) or cut


def _read_renewal(
    run: Run, turn: _Turn, stored: WeatherNextRenewal | None, points: Points, part: int
) -> bool:
    day = run.day - DAY
    now = timezone.now()
    seconds = turn.seconds(run, now, bulk=True)
    if not seconds or not _renewal_open(now) or day not in _target_days(run, now):
        return False
    separate = run.starts_at.hour != 6
    claimed = claim_try(run, now, renewal=separate)
    if claimed is None:
        return False
    started = monotonic()
    attempt = _Attempt(
        claimed.broken_answers, claimed.road_waits, claimed.point_refusals.copy(), renewal=separate
    )
    turn.bulk_started = True
    try:
        if stored:
            cached = RenewalSlice(tuple(stored.versions), bytes(stored.content))
            answer = read_apart(run, Road.GOOGLE, points, seconds=seconds, day=day, cached=cached)
        else:
            answer = read_apart(run, Road.GOOGLE, points, seconds=seconds, day=day)
    except OpenMeteoError as error:
        _record_road_error(attempt, run, Road.GOOGLE, error, timezone.now())
        if error.code not in (WRITTEN_LATE, "invalid_provider_schema"):
            attempt.remaining = True
            turn.finish(run, attempt, eligible_roads=(Road.GOOGLE,))
            return False
        answer = None
    with transaction.atomic():
        if (
            answer
            and answer.renewal
            and (stored is None or tuple(stored.versions) != answer.renewal.versions)
        ):
            WeatherNextRenewal.objects.update_or_create(
                starts_at=run.starts_at,
                day=day,
                defaults={
                    "published_at": answer.published_at,
                    "first_seen_at": answer.first_seen_at,
                    "versions": answer.renewal.versions,
                    "content": answer.renewal.values,
                },
            )
        rows, unresolved = _point_rows(
            run,
            points,
            Road.GOOGLE,
            answer if answer and answer.layout["points"] else None,
            day=day,
            refusals=attempt.point_refusals,
        )
        if rows and _keep(run, rows, part, started, asked=len(points)):
            attempt.stored_rows.extend(rows)
        elif rows:
            attempt.point_refusals = claimed.point_refusals
            unresolved = set(_renewal_work(run, timezone.now())[0])
        if unresolved:
            attempt.remaining = True
            attempt.had_broken = True
            attempt.last_error = attempt.last_error or "renewal_point_refused"
        turn.finish(run, attempt, eligible_roads=(Road.GOOGLE,))
    return bool(attempt.stored_rows)


def _gap_to_fill(run: Run, now: datetime) -> CentreRun | None:
    gap = (
        CentreRun.objects.exclude(gap="")
        .filter(
            source=run.source, starts_at=run.starts_at, day=run.day, layout__points__isnull=True
        )
        .first()
    )
    if gap is None:
        return None
    state = CentreRunState.objects.filter(source=run.source, starts_at=run.starts_at).first()
    asked_at = state.last_asked_at if state else None
    return gap if _asked_again(run, gap.read_at, asked_at, now) else None


def _held(run: Run) -> bool:
    return CentreRun.objects.filter(
        ~EMPTIED, source=run.source, starts_at=run.starts_at, day=run.day
    ).exists()


def _roads(run: Run, *, waiting: bool) -> tuple[Road, ...]:
    # The second road has the run of the morning an hour after the last look.
    return ROADS[run.source][:1] if waiting else ROADS[run.source]


def _hosted_item(run: Run) -> HistoryItem:
    return HistoryItem(
        HOSTED_MODELS[run.source],
        "single_run",
        run.starts_at,
        HourWindow(run.starts_at, run.starts_at + 3 * DAY),
    )


def _identity_payload(payload: Mapping[str, object], *_args: object) -> Mapping[str, object]:
    return payload


def _store_hosted_point(
    run: Run,
    item: HistoryItem,
    access: Access,
    point: Point,
    raw: dict[str, object],
    attempt: _Attempt,
) -> tuple[bool, bool]:
    """Decodes, validates and stores one point independently. Returns (handled, stored)."""
    try:
        validated = point_answer(raw)
        series = fetch_from_files(
            partial(_identity_payload, validated),
            access,
            item.model,
            point,
            run.starts_at,
            item.window,
            now=timezone.now,
        )
        if not complete_store_response(point, item, series):
            raise OpenMeteoError(NOT_READY, retryable=True)
        check_light(series)
        outcome = store_named_run(item, series, point, clock=timezone.now)
    except (OpenMeteoError, SeriesMismatch) as error:
        err = (
            error
            if isinstance(error, OpenMeteoError)
            else OpenMeteoError("invalid_provider_schema", retryable=False)
        )
        _record_road_error(attempt, run, Road.AWS, err, timezone.now())
        return False, False
    if outcome == "busy":
        until = timezone.now() + timedelta(seconds=15)
        attempt.busy_until = until if attempt.busy_until is None else min(attempt.busy_until, until)
        return False, False
    if outcome in ("withdrawn_repeat", "conflict"):
        _record_road_error(
            attempt, run, Road.AWS, OpenMeteoError(outcome, retryable=False), timezone.now()
        )
        return False, False
    if outcome == "unpublished":
        _record_road_error(
            attempt,
            run,
            Road.AWS,
            OpenMeteoError("availability_not_published", retryable=True),
            timezone.now(),
        )
        return False, False
    return True, outcome == "stored"


def _retry_unpublished_hosted(
    run: Run, points: Points, now: datetime, attempt: _Attempt
) -> tuple[Points, int]:
    """Retries availability publication locally without S3 reads for stored complete rows."""
    model = HOSTED_MODELS[run.source]
    found = held_named_runs(
        ((model, run.starts_at),), [Point(*p) for p in points], now, published=False
    ).get((model, run.starts_at), {})
    unpublished = {(p.latitude, p.longitude): row_id for p, row_id in found.items()}
    handled = 0
    for row_id in unpublished.values():
        try:
            publish_availability(row_id, clock=timezone.now)
        except DatabaseError:
            _record_road_error(
                attempt,
                run,
                Road.AWS,
                OpenMeteoError("availability_not_published", retryable=True),
                timezone.now(),
            )
        else:
            handled += 1
    return [point for point in points if point not in unpublished], handled


def _store_wait_until(now: datetime) -> datetime | None:
    wait = (
        WeatherService.objects.filter(mode=OpenMeteoRoad.STORE.value)
        .values_list("rate_limited_until", flat=True)
        .first()
    )
    return wait if wait is not None and wait > now else None


def _read_hosted(
    run: Run, points: Points, now: datetime, seconds: float, attempt: _Attempt
) -> bool:
    """Reads a wanted hosted run from the public store for all missing plant points."""
    started = monotonic()
    until = started + seconds
    to_fetch, handled = _retry_unpublished_hosted(run, points, now, attempt)
    stored = 0
    if to_fetch:
        store_wait = _store_wait_until(now)
        if store_wait is not None:
            attempt.road_waits[Road.AWS] = max(
                attempt.road_waits.get(Road.AWS, store_wait), store_wait
            )
        if attempt.road_waits.get(Road.AWS, now) > now:
            attempt.remaining = True
            return handled > 0
        busy_claims = load_active_hosted_claims(run, to_fetch, timezone.now())
        if busy_claims:
            earliest = min(busy_claims.values())
            attempt.busy_until = (
                earliest if attempt.busy_until is None else min(attempt.busy_until, earliest)
            )
            to_fetch = [point for point in to_fetch if point not in busy_claims]
    item = _hosted_item(run)
    hours = (item.window.end - item.window.start) // HOUR + 1
    access = Access(key="", production=True).by(OpenMeteoRoad.STORE)
    for offset in range(0, len(to_fetch), MAX_BATCH_POINTS):
        left = until - monotonic()
        if left < LEAST_SECONDS:
            break
        batch = [Point(lat, lon) for lat, lon in to_fetch[offset : offset + MAX_BATCH_POINTS]]
        try:
            answers = read_runs_apart(item.model, batch, run.starts_at, hours, left)
        except OpenMeteoError as error:
            _record_road_error(attempt, run, Road.AWS, error, timezone.now())
            attempt.remaining = True
            break
        if len(answers) != len(batch):
            _record_road_error(
                attempt,
                run,
                Road.AWS,
                OpenMeteoError("invalid_provider_schema", retryable=False),
                timezone.now(),
            )
            attempt.remaining = True
            break
        for point, raw in zip(batch, answers, strict=True):
            pt_handled, pt_stored = _store_hosted_point(run, item, access, point, raw, attempt)
            handled += int(pt_handled)
            stored += int(pt_stored)
    attempt.hosted_stored += stored
    if handled < len(points):
        attempt.remaining = True
        return stored > 0
    attempt.hosted_first_seen_at = timezone.now()
    logger.info(
        "hosted_run_kept source=%s run=%s points_asked=%s points_stored=%s seconds=%s",
        run.source.name,
        run.starts_at.isoformat(),
        len(points),
        stored,
        round(monotonic() - started, 1),
    )
    return stored > 0 or handled > 0


def _read(
    run: Run,
    points: Points,
    now: datetime,
    seconds: float,
    attempt: _Attempt,
    *,
    day: date | None = None,
) -> CentreRun | None:
    """The run over the first road that has it, or its gap once no road will have it. For an
    earlier `day` than its own it never has one."""
    if run.source == Source.ICON and now >= last_look(run.day):
        # Nothing reads it any more, so its files are left alone.
        return _gap(run, Gap.MISSING)
    waiting = day is None and _waited_for(run, now)
    roads = tuple(
        road for road in _roads(run, waiting=waiting) if attempt.road_waits.get(road, now) <= now
    )
    if not roads:
        return None
    until = monotonic() + seconds
    gaps: list[Gap] = []
    for left, road in zip(range(len(roads), 0, -1), roads, strict=True):
        try:
            answer = read_apart(
                run,
                road,
                points,
                seconds=(until - monotonic()) / left,
                wait=waiting,
                day=day,
            )
        except OpenMeteoError as error:
            _record_road_error(attempt, run, road, error, timezone.now())
            if error.code in _FAILURES:
                gaps.append(_FAILURES[error.code])
            continue
        return _row(run, road, answer, day=day)
    if day or len(gaps) < len(ROADS[run.source]) or now < run.starts_at + GAP_AFTER:
        return None
    return _gap(run, next(gap for gap in Gap if gap in gaps))


def _point_rows(
    run: Run,
    points: Points,
    road: Road,
    answer: ReadRun | None,
    *,
    day: date | None = None,
    refusals: dict[str, int] | None = None,
) -> tuple[list[CentreRun], set[WeatherPoint]]:
    rows = []
    missing = set(points)
    if answer is not None:
        rows.append(_row(run, road, answer, day=day))
        kept = set(point_pairs(answer.layout["points"]))
        missing.difference_update(kept)
        if day is not None and refusals is not None:
            for point in kept:
                refusals.pop(refusal_key(day, point), None)
    unresolved: set[WeatherPoint] = set()
    if day is not None and refusals is not None:
        gapped: set[WeatherPoint] = set()
        for point in missing:
            key = refusal_key(day, point)
            count = refusals.get(key, 0) + 1
            if count >= RENEWAL_REFUSAL_LIMIT:
                gapped.add(point)
                refusals.pop(key, None)
            else:
                refusals[key] = count
                unresolved.add(point)
        missing = gapped
    if missing:
        gap = Gap.UNREADABLE if day is not None and answer is None else Gap.MISSING
        rows.append(_gap(run, gap, sorted(missing), day=day))
    return rows, unresolved


def _read_clouds(
    run: Run,
    part: int,
    points: Points,
    now: datetime,
    seconds: float,
    paid_meter: PaidMeter,
    attempt: _Attempt,
) -> list[CentreRun]:
    until = monotonic() + seconds
    purpose = f"cloud:{run.job}:{part}"
    if gap := _sent_cloud_gap(run, purpose):
        return [gap]
    if attempt.road_waits.get(Road.AWS, now) > now:
        return []
    try:
        answer = read_apart(run, Road.AWS, points, seconds=seconds)
    except OpenMeteoError as error:
        _record_road_error(attempt, run, Road.AWS, error, timezone.now())
        if not _old(run, now):
            return []
        if (
            error.code == NOT_READY
            and attempt.road_waits.get(Road.PAID, now) <= now
            and until - monotonic() >= PROVIDER_REQUEST.total_seconds()
        ):
            authorized = sorted(_points(timezone.now()).history.intersection(points))
            if authorized:
                return _buy_clouds(run, authorized, purpose, paid_meter, attempt)
        if error.code == "invalid_provider_schema":
            return [_gap(run, Gap.UNREADABLE, points)]
        return []
    rows, _ = _point_rows(run, points, Road.AWS, answer)
    return rows


def _sent_cloud_gap(run: Run, purpose: str, error: str = "") -> CentreRun | None:
    sent = (
        WeatherReceipt.objects.filter(
            Q(purpose=purpose) | Q(purpose__startswith=f"{purpose}:"),
            possible_transmission=True,
            request_points__isnull=False,
        )
        .exclude(status=AttemptStatus.SETTLED, outcome__in=_RETRYABLE_CLOUD_OUTCOMES)
        .order_by("-pk")
        .values_list("request_points", "outcome")
        .first()
    )
    if sent is None:
        return None
    points, outcome = sent
    if outcome == "provider_run_unavailable":
        return _gap(run, Gap.MISSING)
    return _gap(run, _FAILURES.get(error or outcome, Gap.MISSING), list(point_pairs(points or [])))


def _cloud_purpose(purpose: str, road: str) -> str:
    prefix = f"{purpose}:{road[0]}"
    prior = WeatherReceipt.objects.filter(
        purpose__startswith=prefix, possible_transmission=True, request_points__isnull=False
    ).count()
    return f"{prefix}{prior}"


def _buy_clouds(
    run: Run, points: Points, purpose: str, paid_meter: PaidMeter, attempt: _Attempt
) -> list[CentreRun]:
    def ask(by_road: Access) -> list[CentreRun]:
        authorized = sorted(_points(timezone.now()).history.intersection(points))
        if not authorized:
            return []
        answer = read_paid_clouds(
            run,
            authorized,
            by_road,
            paid_meter(
                by_road,
                purpose=_cloud_purpose(purpose, by_road.road),
                points=authorized,
                lock_authority=partial(_lock_authority, authorized, live=False),
            ),
            timezone.now,
        )
        rows, _ = _point_rows(run, authorized, Road.PAID, answer)
        return rows

    try:
        access = configured_access()
        if access.mode != Mode.PAID:
            raise OpenMeteoError("paid_mode_required", retryable=False)
        return ask_open_road(
            access,
            Endpoint.SINGLE_RUNS,
            ask,
            now=timezone.now,
            exclude=OPEN_FILES,
        )
    except OpenMeteoError as error:
        if error.code == "centre_demand_changed":
            return []
        _record_road_error(attempt, run, Road.PAID, error, timezone.now())
        if error.code in _RETRYABLE_CLOUD_OUTCOMES:
            return []
        if error.code == "provider_run_unavailable":
            return [_gap(run, Gap.MISSING)]
        if gap := _sent_cloud_gap(run, purpose, error.code):
            return [gap]
        return []


def _extract_box_rows(
    run: Run,
    box: WeatherNextBox,
    work: _PrimaryWork,
    now: datetime,
) -> tuple[list[CentreRun], Points, set[WeatherPoint]]:
    arrival = weathernext_arrival(run, box.published_at)
    if work.past and arrival > datetime.combine(run.day, time(), UTC):
        return [_gap(run, Gap.MISSING)], [], set()
    points = work.points
    try:
        cut = cut_box(box, [point for point in points if point not in work.refused])
    except ValuesError:
        # Without points nothing is bought: the next turn downloads the box again.
        logger.error("weathernext_box_damaged run=%s", run.starts_at.isoformat())
        box.delete()
        return [], [], set()
    kept = set(point_pairs(cut.layout["points"])) if cut else set()
    refused = points_in_box(points) - kept
    remaining = sorted((set(points) - kept) & work.history)
    rows = [_row(run, Road.GOOGLE, cut)] if cut else []
    if work.past or (
        run == bid_run(run.day)
        and (now >= last_use(run) or (cut and refused.issuperset(remaining)))
    ):
        if remaining:
            rows.append(_gap(run, Gap.MISSING, remaining))
        return rows, [], refused
    return rows, remaining, refused


def _cut_local_box(run: Run, box: WeatherNextBox, work: _PrimaryWork, now: datetime) -> bool:
    """Extracts locally cached WeatherNext points without disturbing active network waits."""
    started = monotonic()
    try:
        rows, _, refused_in_box = _extract_box_rows(run, box, work, now)
        if refused_in_box:
            save_box_refusals(run, refused_in_box)
        return bool(rows) and _keep(
            run, rows, work.part, started, asked=len(work.points), gap=work.gap
        )
    finally:
        clear_dispatch(run)


def _read_weathernext(
    run: Run,
    work: _PrimaryWork,
    now: datetime,
    seconds: float,
    paid_meter: PaidMeter,
    *,
    attempt: _Attempt,
    habit: Habit,
    turn: _Turn,
) -> tuple[list[CentreRun], bool, tuple[Road, ...], datetime | None]:
    box = work.box
    stored = False
    bid = run == bid_run(run.day)
    if bid and box is None and now >= last_use(run):
        return [_gap(run, Gap.MISSING)], stored, (Road.GOOGLE,), None
    if box is None and attempt.road_waits.get(Road.GOOGLE, now) <= now:
        try:
            answer = read_apart(run, Road.GOOGLE, [], seconds=seconds)
            box, stored = WeatherNextBox.objects.get_or_create(
                starts_at=run.starts_at,
                defaults={
                    "published_at": answer.published_at,
                    "first_seen_at": answer.first_seen_at,
                    "downloaded_bytes": answer.downloaded_bytes,
                    "content": answer.content,
                },
            )
        except OpenMeteoError as error:
            _record_road_error(attempt, run, Road.GOOGLE, error, timezone.now())
            if work.past and error.code in (NOT_READY, WRITTEN_LATE, "invalid_provider_schema"):
                if error.code == NOT_READY and now.astimezone(UTC).date() < run.day:
                    return [], stored, (Road.GOOGLE,), None
                return (
                    [_gap(run, _FAILURES.get(error.code, Gap.MISSING))],
                    stored,
                    (Road.GOOGLE,),
                    None,
                )
    rows: list[CentreRun] = []
    points = work.points
    if box is not None:
        rows, points, refused_in_box = _extract_box_rows(run, box, work, now)
        for point in refused_in_box:
            attempt.point_refusals[box_refusal_key(point)] = 1
    public = (Road.GOOGLE,) if box is None else ()
    if work.past or not points:
        return rows, stored, public, None
    roads, opens = _try_reserve(run, points, rows, public, paid_meter, habit, attempt, turn)
    return rows, stored, roads, opens


def _try_reserve(
    run: Run,
    points: Points,
    rows: list[CentreRun],
    public: tuple[Road, ...],
    paid_meter: PaidMeter,
    habit: Habit,
    attempt: _Attempt,
    turn: _Turn,
) -> tuple[tuple[Road, ...], datetime | None]:
    now = timezone.now()
    authorized = _reserve_points(points, now)
    if not authorized:
        return public, None
    paid_at = reserve_from(run, habit)
    if not paid_at <= now < last_use(run) or _in_morning_protection(now, most_seconds(run.source)):
        return public, paid_at
    eligible = (*public, Road.PAID)
    if not turn.reserve_fits(run):
        return eligible, None
    if attempt.road_waits.get(Road.PAID, now) > now:
        return eligible, None
    try:
        rows.extend(_from_the_paid_service(run, authorized, paid_meter, turn))
    except RunReplacedError:
        if run == bid_run(run.day):
            rows.append(_gap(run, Gap.MISSING, authorized))
    except OpenMeteoError as error:
        if error.code == "centre_demand_changed":
            return (eligible if _reserve_points(authorized, timezone.now()) else public), None
        _record_road_error(attempt, run, Road.PAID, error, timezone.now())
    if _all_points_covered(authorized, rows):
        return public, None
    return eligible, None


def _reserve_points(points: Points, now: datetime) -> Points:
    demand = _points(now)
    return sorted(demand.live.intersection(points) & demand.history)


def _from_the_paid_service(
    run: Run, points: Points, paid_meter: PaidMeter, turn: _Turn
) -> list[CentreRun]:
    purpose = f"weathernext:{run.job}"

    def authorized() -> bool:
        return _lock_authority(points, live=True) and turn.reserve_fits(run)

    def _ask(by_road: Access) -> ReadRun | None:
        nonlocal points
        points = _reserve_points(points, timezone.now())
        if not points or not turn.reserve_fits(run):
            return None
        # The paid servers switch to the named run at different times.
        if (
            WeatherReceipt.objects.filter(
                purpose=purpose, exchange_kind=ExchangeKind.ENSEMBLE, possible_transmission=True
            ).count()
            >= PAID_WEATHERNEXT_READ_LIMIT
        ):
            return None
        return read_weathernext(
            run,
            points,
            by_road,
            paid_meter(by_road, purpose=purpose, lock_authority=authorized),
            timezone.now,
        )

    access = configured_access()
    answer = ask_open_road(
        access,
        Endpoint.ENSEMBLE,
        _ask,
        now=timezone.now,
    )
    if answer is None:
        return []
    row = _row(run, Road.PAID, answer)
    if run == bid_run(run.day) and len(row.layout["points"]) + row.layout.get(
        "refused_points", 0
    ) < len(points):
        # Google's files, which have every point, are asked again within minutes.
        raise OpenMeteoError(NOT_READY, retryable=True)
    # A server that lags behind the note still answers with the run before, also when a point
    # has come or fallen out since.
    kept = CentreRun.objects.filter(source=run.source, day=run.day, gap="").exclude(
        starts_at=run.starts_at
    )
    if any(_repeats(row, before) for before in kept):
        raise OpenMeteoError(NOT_READY, retryable=True)
    rows, _ = _point_rows(run, points, Road.PAID, answer)
    return rows


def _repeats(row: CentreRun, before: CentreRun) -> bool:
    """No for a damaged earlier run: else the new one is asked and paid for again and again."""
    try:
        with decoding("centre_run", before.pk):
            return same_at_every_shared_point(row, before)
    except DamagedStoredDataError as damage:
        logger.warning("centre_run_not_compared run=%s error=%s", damage.identity, damage.fault)
        return False


def _log_not_read(run: Run, road: Road, error: OpenMeteoError) -> None:
    if isinstance(error, RefusedLightError):
        return
    logger.warning(
        "centre_run_not_read source=%s run=%s road=%s code=%s",
        run.source.name,
        run.starts_at.isoformat(),
        road.value,
        error.code,
    )


def _gap(run: Run, gap: Gap, points: Points | None = None, *, day: date | None = None) -> CentreRun:
    return CentreRun(
        source=run.source,
        starts_at=run.starts_at,
        day=run.day if day is None else day,
        gap=gap,
        layout={"points": points} if points is not None else {},
    )


def _row(run: Run, road: Road, answer: ReadRun, *, day: date | None = None) -> CentreRun:
    return CentreRun(
        source=run.source,
        starts_at=run.starts_at,
        day=run.day if day is None else day,
        road=road.value,
        published_at=answer.published_at,
        first_seen_at=answer.first_seen_at,
        downloaded_bytes=answer.downloaded_bytes,
        layout=dict(answer.layout),
        sha256=digest(answer.content),
        content=answer.content,
    )


@transaction.atomic
def keep_past_renewal(day: date, point: WeatherPoint, known_at: datetime) -> None:
    """Cut the same point as the live renewal, also for a plant that joined later."""
    run = weathernext_runs(day + DAY)[0]
    stored = (
        WeatherNextRenewal.objects.select_for_update()
        .filter(starts_at=run.starts_at, day=day, first_seen_at__lte=known_at)
        .first()
    )
    if stored is None:
        return
    parts = CentreRun.objects.filter(
        source=run.source, starts_at=run.starts_at, day=day
    ).values_list("part", "layout")
    if any(point in point_pairs(layout.get("points", [])) for _, layout in parts):
        return
    try:
        answer = cut_renewal(run, stored, [point])
    except OpenMeteoError, ValueError:
        return
    if answer is None:
        return
    row = _row(run, Road.GOOGLE, answer, day=day)
    row.published_at = weathernext_arrival(run, stored.published_at)
    if row.published_at != stored.published_at:
        row.layout["written_at"] = stored.published_at.isoformat()
    row.part = 1 + max((part for part, _ in parts), default=-1)
    row.read_at = stored.first_seen_at
    _save_rows([row])
