"""Collects the runs of the weather centres in the background, one at a time.

No forecast waits for it: a failure leaves a line in the log and the run is asked for again.
"""

import json
import logging
from abc import abstractmethod
from collections.abc import Collection, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from functools import lru_cache, partial
from time import monotonic
from typing import Protocol

from django.db import DatabaseError, IntegrityError, close_old_connections, connection, transaction
from django.db.models import Case, Q, TextField, When
from django.db.models.fields.json import KeyTextTransform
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
    WeatherFeed,
    WeatherFeedStatus,
    WeatherReceipt,
    WeatherService,
)
from pyracast.hosted_weather.plan import HistoryItem
from pyracast.hosted_weather.roads import ROAD_CLOSED, ask_open_road, roads_in_use
from pyracast.hosted_weather.selection import complete_store_response, held_named_runs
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
from pyracast.stored_data import DamagedStoredDataError, decoding
from pyracast.update_clock import in_morning_protection, morning_of

from . import point_history
from .boxes import cut_box
from .models import CentreRun, Gap, WeatherNextBox
from .point_history import (
    POINT_SOURCES,
    Coverage,
    WeatherPoint,
    collected_points,
    past_work,
    point_coverage,
    point_pairs,
    points_in_box,
    work_on_day,
)
from .reading.child import MOST_SECONDS, ReadRun, most_seconds, read_apart
from .reading.light import RefusedLightError
from .reading.paid_clouds import read_paid_clouds
from .reading.weathernext import RunReplacedError, read_weathernext
from .reading.weathernext_files import WRITTEN_LATE
from .reads import CAME_IN_TIME, FOR_TODAY, habits_by_cycle, same_at_every_shared_point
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
    weathernext_runs,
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
    claim_dispatch,
    claim_try,
    clear_dispatch,
    load_active_hosted_claims,
    load_boxes_and_states,
    record_outcome,
    record_store_wait,
    refusal_key,
    save_box_refusals,
    save_road_wait,
    store_is_open,
)
from .values import digest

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


class PaidMeter(Protocol):
    @abstractmethod
    def __call__(
        self, access: Access, *, purpose: str = "centre_run", points: Points | None = None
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
    renewal_deferred: bool = False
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


def _seconds_for(run: Run, now: datetime, *, morning_held: bool = False) -> float:
    """How long a reading may take that starts now; 0 when it may not start."""
    if now < first_ask_at(run):
        return 0
    most = most_seconds(run.source)
    if _waited_for(run, now):
        left = min((last_look(run.day) - now).total_seconds(), most)
        return left if left >= LEAST_SECONDS else 0
    if _in_morning_protection(now, most):
        if not _for_the_mail(run, now, morning_held=morning_held):
            return 0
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
    return (last_look(tomorrow) - now).total_seconds() < LEAST_SECONDS


def _old(run: Run, now: datetime) -> bool:
    return run.starts_at < now - GAP_AFTER


def _wanted(now: datetime, in_time: Collection[Run]) -> Iterator[Run]:
    """The runs that a forecast could read, newest day first."""
    newest = now.astimezone(UTC).date() + 2 * DAY
    for back in range(HISTORY_DAYS + 2):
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
        return run != bid_run(run.day) and now >= last_use(run)
    return run.day <= now.astimezone(UTC).date()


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


def _renewal_points(
    run: Run, points: set[WeatherPoint], earlier: Mapping[Run, Coverage], now: datetime
) -> set[WeatherPoint]:
    # Leave one full turn for ICON before the morning protection window.
    if _in_morning_protection(now, MOST_SECONDS + most_seconds(Source.ICON)):
        return set()
    if _wants_today(run, now):
        points = points_in_box(points)
    cover = earlier.get(run, Coverage())
    missing = points - cover.points - cover.gaps
    for held, newer in earlier.items():
        if held.source == run.source and held.day == run.day and held.starts_at > run.starts_at:
            missing -= newer.points
    day = run.day - DAY
    if day == now.astimezone(TIMEZONE).date():
        return {p for p in missing if now < _last_plan_gate(p, day)}
    return missing


def _load_centre_runs(
    now: datetime, first: date, tomorrow: date
) -> tuple[dict[Run, bool], dict[Run, Coverage], dict[Run, Coverage]]:
    today_start = morning_of(now).date()
    # ICON is live-only. WeatherNext history starts with the first genuine archived run.
    first_weathernext = min(FIRST_WEATHERNEXT_DAY, today_start)
    rows = (
        CentreRun.objects.filter(~FOR_TODAY | Q(day__gte=today_start), day__gte=first)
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
        )
    )
    on_record: dict[Run, bool] = {}
    primary: dict[Run, Coverage] = {}
    earlier: dict[Run, Coverage] = {}
    sources_by_id = {int(source): source for source in Source}
    parsed_points: dict[str | None, tuple[WeatherPoint, ...]] = {None: ()}
    for source_id, starts_at, gap, raw_points, archive_gap, in_time, part, target, road in rows:
        source = sources_by_id[source_id]
        run = Run(source, starts_at)
        if source not in POINT_SOURCES:
            on_record[run] = on_record.get(run, False) or bool(in_time)
            continue
        pts = parsed_points.get(raw_points)
        if pts is None:
            pts = tuple(point_pairs(json.loads(raw_points)))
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


def _state_due(state: RunState | None, now: datetime, *, local_box: bool = False) -> bool:
    if state is None:
        return True
    if not local_box and state.next_ask_at is not None and state.next_ask_at > now:
        return False
    return not (state.dispatched_at is not None and state.dispatched_at > now - DISPATCH_COOL)


def _has_local_box_work(
    run: Run,
    active_points: set[WeatherPoint],
    point_rows: Mapping[Run, Coverage],
    boxes: Collection[datetime],
    state: RunState | None,
    now: datetime,
) -> bool:
    if run.source != Source.WEATHERNEXT or run.starts_at not in boxes:
        return False
    cover = point_rows.get(run, Coverage())
    missing = active_points - cover.points - cover.gaps
    refused = state.box_refused if state is not None else frozenset()
    in_box = points_in_box(missing) - refused
    if not in_box:
        return False
    return not (run == bid_run(run.day) and now < last_use(run) and (missing - in_box - refused))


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
    if not open_points:
        return False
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
    past_only: bool,
    morning_held: bool,
) -> list[tuple[Model, datetime]]:
    """Hosted (model, first_hour) pairs eligible to start now; empty skips hosted-table reads."""
    if past_only:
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
            and _state_due(states.get(run), now, local_box=False)
            and _hosted_open_points(run, active_points, now)
            and _seconds_for(run, now, morning_held=morning_held)
        ):
            model = HOSTED_MODELS[run.source]
            pairs.append((model, run.starts_at))
            if run.source == Source.GFS:
                pairs.append((model, datetime.combine(run.day - DAY, time(0), UTC)))
    return list(dict.fromkeys(pairs))


def _bid_wanted(
    run: Run,
    active_points: set[WeatherPoint],
    point_rows: Mapping[Run, Coverage],
    earlier: Mapping[Run, Coverage],
    boxes: Collection[datetime],
    now: datetime,
) -> bool:
    if run not in point_rows:
        return True
    cover = point_rows[run]
    if (
        not cover.archive_gap
        and (now < last_use(run) or run.starts_at in boxes)
        and bool(active_points - cover.points - cover.gaps)
    ):
        return True
    return (
        run.starts_at in boxes
        and _wants_today(run, now)
        and bool(_renewal_points(run, active_points & cover.public_bid, earlier, now))
    )


def _due_runs_with_mode(
    now: datetime,
    *,
    without: Collection[int] = (),
    past_only: bool = False,
    points: Collection[WeatherPoint] | None = None,
) -> list[tuple[Run, bool]]:
    active_points = set(_points() if points is None else points)
    if not active_points:
        return []
    today = now.astimezone(UTC).date()
    tomorrow = today + DAY
    first = today - (max(HISTORY_DAYS, point_history.HISTORY_DAYS) - 1) * DAY
    on_record, point_rows, earlier = _load_centre_runs(now, first, tomorrow)
    in_time = {run for run, came in on_record.items() if came}
    evening, afternoon = later_runs(morning_of(now).date() + DAY)
    since = datetime.combine(first - 2 * DAY, time(), UTC)
    morning_held = morning_run(tomorrow) in in_time
    boxes, states = load_boxes_and_states(since)
    hosted_pairs = _hosted_query_pairs(
        tomorrow,
        active_points,
        states,
        now,
        without=without,
        past_only=past_only,
        morning_held=morning_held,
    )
    store_open = bool(hosted_pairs) and store_is_open(now)
    hosted_covered = (
        held_named_runs(hosted_pairs, [Point(*p) for p in active_points], now) if store_open else {}
    )

    def wanted(run: Run) -> bool:
        if run.source in HOSTED_SOURCES:
            return _hosted_wanted(run, active_points, hosted_covered, now, store_open=store_open)
        if run.source not in POINT_SOURCES:
            return run not in on_record
        if run == bid_run(run.day):
            return _bid_wanted(run, active_points, point_rows, earlier, boxes, now)
        if run in (evening, afternoon) or (
            not past_only and run.starts_at in boxes and _wants_today(run, now)
        ):
            if _renewal_points(run, active_points, earlier, now):
                return True
            if run == afternoon:
                return False
        if _past(run, now):
            return False
        cover = point_rows.get(run, Coverage())
        return not cover.archive_gap and bool(active_points - cover.points - cover.gaps)

    live = [run for run in _wanted(now, in_time) if wanted(run)]
    history = [run for run, _points in past_work(now, active_points, point_rows, boxes=boxes)]
    absent: list[tuple[Run, bool]] = []
    for run in (*live, *history):
        if run.job in without or (past_only and not _past(run, now)):
            continue
        local_box = _has_local_box_work(run, active_points, point_rows, boxes, states.get(run), now)
        if _state_due(states.get(run), now, local_box=local_box) and _seconds_for(
            run, now, morning_held=morning_held
        ):
            absent.append((run, local_box))

    def priority(item: tuple[Run, bool]) -> tuple[bool, int, datetime, bool, datetime, int]:
        run = item[0]
        past = _past(run, now)
        touch = _failed_touch(states.get(run)) if past else None
        return (
            past,
            0 if _for_the_mail(run, now, morning_held=morning_held) else 1,
            _MAX_TIME if past else last_use(run),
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
    """The highest-priority run due now; mail runs first, then nearest last use, then history."""
    due = _due_runs_with_mode(now, without=without, past_only=past_only)
    return due[0][0] if due else None


@contextmanager
def _only_reading() -> Iterator[bool]:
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
    chosen: Run | None = None
    with transaction.atomic(durable=True), connection.cursor() as cursor:
        # SET LOCAL executes before PostgreSQL locks hosted_weather_weatherfeed for the SELECT,
        # preserving the 1 s deadline under table locks within the dispatcher statement budget.
        cursor.execute(
            sql.SQL(
                "SET LOCAL statement_timeout = {}; "
                "WITH gate AS MATERIALIZED (SELECT pg_try_advisory_xact_lock({}) AS free) "
                "SELECT DISTINCT f.latitude, f.longitude "
                "FROM gate "
                "JOIN hosted_weather_weatherfeed f "
                "  ON gate.free AND f.mode = {} AND f.status <> {} "
                "ORDER BY f.latitude, f.longitude"
            ).format(
                sql.Literal(QUERY_LIMIT // timedelta(milliseconds=1)),
                sql.Literal(_READING_LOCK),
                sql.Literal(Mode.PAID),
                sql.Literal(WeatherFeedStatus.STOPPED),
            )
        )
        cursor.nextset()
        points = [(float(latitude), float(longitude)) for latitude, longitude in cursor.fetchall()]
        if points:
            for run, local_box in _due_runs_with_mode(now, points=points):
                if claim_dispatch(run, now, allow_waiting=local_box):
                    chosen = run
                    break
    if chosen is None or queue_full(actor, logger):
        return 0
    actor.send(chosen.job)
    return 1


def deliver_centre_run(job: int, *, paid_meter: PaidMeter, batch: bool = True) -> None:
    run = Run.of_job(job)
    until = monotonic() + HISTORY_TURN_SECONDS
    with _only_reading() as free:
        if not free:
            return
        now = timezone.now()
        _, afternoon = later_runs(run.day - DAY)
        if run == afternoon:
            _run_afternoon(run, now)
            return
        if not batch or not _past(run, now) or _wants_today(run, now):
            _run_live_or_single(run, paid_meter)
            return
        while until - monotonic() >= LEAST_SECONDS:
            if not _run_live_or_single(run, paid_meter, until=until, include_renewal=False):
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
        source=morning.source, starts_at=morning.starts_at, day=morning.day, gap=""
    ).exists()


def _record_road_error(
    attempt: _Attempt, run: Run, road: Road, error: OpenMeteoError, now: datetime
) -> None:
    _log_not_read(run, road, error)
    if error.code == NOT_READY:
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
    if len(ROADS[run.source]) > 1:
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
            held_at=now if has_values and not attempt.renewal_deferred else None,
            road_waits=attempt.road_waits,
            point_refusals=attempt.point_refusals,
        )
        return
    open_roads = [road for road in eligible_roads if attempt.road_waits.get(road, now) <= now]
    waits = [attempt.road_waits[road] for road in eligible_roads if road in attempt.road_waits]
    if paid_opens_at is not None and now < paid_opens_at:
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
        if now >= run.starts_at + OLD_AFTER:
            wait = max(wait, OLD_STEP)
        next_ask = now + wait
        broken = attempt.broken_answers
        last_error = attempt.last_error
    else:
        resolved = habit if habit is not None else _habit_for(run)
        next_ask = next_ask_at(run, now, resolved)
        if run == morning_run(run.day):
            reserve_start = last_look(run.day) - MORNING_WAIT
            if now < reserve_start < next_ask:
                next_ask = reserve_start
            elif reserve_start <= now < last_look(run.day):
                next_ask = min(next_ask, now + FAST_STEP)
        has_paused_road = len(open_roads) < len(eligible_roads)
        broken = (
            attempt.broken_answers
            if attempt.had_broken
            else (max(attempt.broken_answers - 1, 0) if has_paused_road else 0)
        )
        last_error = attempt.last_error or NOT_READY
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
    )


def _needs_renewal(run: Run, now: datetime) -> bool:
    day = run.day - DAY
    if _wants_today(run, now):
        if not WeatherNextBox.objects.filter(pk=run.starts_at).exists():
            return False
    elif run not in later_runs(morning_of(now).date() + DAY):
        return False
    _, earlier = collected_points(now, day=day)
    wanted = set(_points(run))
    if run == bid_run(run.day):
        wanted &= point_coverage(now, day=run.day).get(run, Coverage()).public_bid
    return bool(_renewal_points(run, wanted, earlier, now))


def _run_afternoon(run: Run, now: datetime) -> None:
    if not _seconds_for(run, now) or not _needs_renewal(run, now):
        return
    claimed = claim_try(run, now)
    if claimed is None:
        return
    attempt = _Attempt(claimed.broken_answers, claimed.road_waits, claimed.point_refusals)
    _deliver_renewal(run, timezone.now(), attempt)
    _finish_attempt(run, attempt, timezone.now(), eligible_roads=(Road.GOOGLE,))


@dataclass(frozen=True, slots=True)
class _PrimaryWork:
    points: Points
    part: int
    past: bool
    box: WeatherNextBox | None


def _prepare_primary_work(run: Run, now: datetime) -> _PrimaryWork | None:
    if run.source in HOSTED_SOURCES:
        if OpenMeteoRoad.STORE not in roads_in_use(Mode.PAID):
            return None
        points = sorted(_hosted_open_points(run, _points(run), now))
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
    point_run = run.source in POINT_SOURCES
    if (not point_run and _held(run)) or (
        run.source == Source.WEATHERNEXT and run.day < FIRST_WEATHERNEXT_DAY
    ):
        return None
    points = _points(run)
    past = _past(run, now)
    boxes = (
        WeatherNextBox.objects.defer("content").in_bulk(
            [wanted.starts_at for wanted in weathernext_runs(run.day)] if past else [run.starts_at]
        )
        if run.source == Source.WEATHERNEXT
        else {}
    )
    part = 0
    if point_run:
        if not points:
            return None
        held = point_coverage(now, day=run.day)
        cover = held.get(run, Coverage())
        part = cover.last_part + 1
        if past:
            work = dict(work_on_day(run.day, set(points), points_in_box(points), held, boxes=boxes))
            if run not in work:
                return None
            points = sorted(work[run])
        else:
            if (
                run == bid_run(run.day)
                and run in held
                and now >= last_use(run)
                and run.starts_at not in boxes
            ):
                return None
            points = sorted(set(points) - cover.points - cover.gaps)
            if not points or cover.archive_gap:
                return None
    return _PrimaryWork(points=points, part=part, past=past, box=boxes.get(run.starts_at))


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
    include_renewal: bool = True,
) -> bool:
    now = timezone.now()
    morning_held = (
        _morning_held(now) if _in_morning_protection(now, most_seconds(run.source)) else False
    )
    seconds = _seconds_for(run, now, morning_held=morning_held)
    if until is not None:
        seconds = min(seconds, until - monotonic())
    if seconds < LEAST_SECONDS:
        return False
    work = _prepare_primary_work(run, now)
    renewal_possible = include_renewal and run.source == Source.WEATHERNEXT
    if work is None and not (renewal_possible and _needs_renewal(run, now)):
        return False
    now = timezone.now()
    seconds = _seconds_for(run, now, morning_held=morning_held)
    if until is not None:
        seconds = min(seconds, until - monotonic())
    if seconds < LEAST_SECONDS:
        return False
    claimed = claim_try(run, now)
    if claimed is None:
        if work is not None and work.box is not None and points_in_box(work.points):
            return _cut_local_box(run, work.box, work, now)
        return False
    attempt = _Attempt(claimed.broken_answers, claimed.road_waits, claimed.point_refusals)
    habit: Habit | None = None
    paid_opens_at: datetime | None = None
    eligible_roads: tuple[Road, ...] = ROADS[run.source]
    progressed = False
    if work is not None:
        progressed, habit, eligible_roads, paid_opens_at = _deliver(
            run, work, paid_meter, attempt, now=now, seconds=seconds
        )
    if renewal_possible:
        primary_done = not attempt.remaining
        _deliver_renewal(run, timezone.now(), attempt)
        if primary_done and attempt.remaining:
            eligible_roads = (Road.GOOGLE,)
            paid_opens_at = None
    _finish_attempt(
        run,
        attempt,
        timezone.now(),
        eligible_roads=eligible_roads,
        habit=habit,
        paid_opens_at=paid_opens_at,
    )
    return progressed or bool(attempt.stored_rows)


def _deliver(
    run: Run,
    work: _PrimaryWork,
    paid_meter: PaidMeter,
    attempt: _Attempt,
    *,
    now: datetime,
    seconds: float,
) -> tuple[bool, Habit | None, tuple[Road, ...], datetime | None]:
    started = monotonic()
    box_stored = False
    habit: Habit | None = None
    eligible_roads: tuple[Road, ...] = ROADS[run.source]
    paid_opens_at: datetime | None = None
    if run.source in HOSTED_SOURCES:
        stored_any = _read_hosted(run, work.points, now, seconds, attempt)
        return stored_any, None, ROADS[run.source], None
    if run.source == Source.WEATHERNEXT:
        habit = _habit_for(run)
        results, box_stored, eligible_roads, paid_opens_at = _read_weathernext(
            run,
            work.points,
            now,
            seconds,
            paid_meter,
            work.box,
            past=work.past,
            attempt=attempt,
            habit=habit,
        )
    elif run.source == Source.CLOUD_LAYERS:
        results = _read_clouds(run, work.part, work.points, now, seconds, paid_meter, attempt)
    else:
        eligible_roads = _roads(run, waiting=_waited_for(run, now))
        row = _read(run, work.points, now, seconds, attempt)
        results = [row] if row is not None else []
    if results:
        if not _keep(run, results, work.part, started, asked=len(work.points)):
            return box_stored, habit, eligible_roads, paid_opens_at
        attempt.stored_rows.extend(results)
        if run.source in POINT_SOURCES and not _all_points_covered(work.points, results):
            attempt.remaining = True
    elif not box_stored or work.points:
        attempt.remaining = True
    return bool(results) or box_stored, habit, eligible_roads, paid_opens_at


def _keep(run: Run, rows: list[CentreRun], part: int, started: float, *, asked: int) -> bool:
    for offset, row in enumerate(rows):
        row.part = part + offset
        row.seconds = round(monotonic() - started, 1)
        row.read_at = timezone.now()
    if not _save_rows(rows):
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


def _save_rows(rows: list[CentreRun]) -> bool:
    try:
        with transaction.atomic():
            CentreRun.objects.bulk_create(rows)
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


def _deliver_renewal(run: Run, now: datetime, attempt: _Attempt) -> None:
    day = run.day - DAY
    if _wants_today(run, now):
        if not WeatherNextBox.objects.filter(pk=run.starts_at).exists():
            return
    elif run not in later_runs(morning_of(now).date() + DAY):
        return
    if not _seconds_for(run, now) or _in_morning_protection(
        now, MOST_SECONDS + most_seconds(Source.ICON)
    ):
        attempt.renewal_deferred = True
        return
    _, earlier = collected_points(now, day=day)
    wanted = set(_points(run))
    if run == bid_run(run.day):
        wanted &= point_coverage(now, day=run.day).get(run, Coverage()).public_bid
    points = sorted(_renewal_points(run, wanted, earlier, now))
    if not points:
        return
    if attempt.road_waits.get(Road.GOOGLE, now) > now:
        attempt.remaining = True
        return
    part = earlier.get(run, Coverage()).last_part + 1
    started = monotonic()
    try:
        answer = read_apart(run, Road.GOOGLE, points, seconds=most_seconds(run.source), day=day)
    except OpenMeteoError as error:
        _record_road_error(attempt, run, Road.GOOGLE, error, timezone.now())
        if error.code not in (WRITTEN_LATE, "invalid_provider_schema"):
            attempt.remaining = True
            return
        answer = None
    rows, unresolved = _point_rows(
        run, points, Road.GOOGLE, answer, day=day, refusals=attempt.point_refusals
    )
    if rows and _keep(run, rows, part, started, asked=len(points)):
        attempt.stored_rows.extend(rows)
    if unresolved:
        attempt.remaining = True
        attempt.had_broken = True
        attempt.last_error = attempt.last_error or "renewal_point_refused"


def _held(run: Run) -> bool:
    return CentreRun.objects.filter(
        source=run.source, starts_at=run.starts_at, day=run.day
    ).exists()


def _points(run: Run | None = None) -> Points:
    if run is not None and run.source not in (*POINT_SOURCES, Source.ICON, *HOSTED_SOURCES):
        return []
    # A point whose past is being loaded is only busy; it needs the newest runs like the others.
    feeds = (
        WeatherFeed.objects.filter(mode=Mode.PAID)
        .exclude(status=WeatherFeedStatus.STOPPED)
        .order_by("latitude", "longitude")
    )
    return [
        (float(latitude), float(longitude))
        for latitude, longitude in feeds.values_list("latitude", "longitude").distinct()
    ]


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
    run: Run, points: Points, now: datetime, seconds: float, attempt: _Attempt
) -> CentreRun | None:
    """The run over the first road that has it, or its gap once no road will have it."""
    if run.source == Source.ICON and now >= last_look(run.day):
        # Nothing reads it any more, so its files are left alone.
        return _gap(run, Gap.MISSING)
    waiting = _waited_for(run, now)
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
            )
        except OpenMeteoError as error:
            _record_road_error(attempt, run, road, error, timezone.now())
            if error.code in _FAILURES:
                gaps.append(_FAILURES[error.code])
            continue
        return _row(run, road, answer)
    if len(gaps) < len(ROADS[run.source]) or now < run.starts_at + GAP_AFTER:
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
            return _buy_clouds(run, points, purpose, paid_meter, attempt)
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
    try:
        access = configured_access()
        if access.mode != Mode.PAID:
            raise OpenMeteoError("paid_mode_required", retryable=False)
        answer = ask_open_road(
            access,
            Endpoint.SINGLE_RUNS,
            lambda by_road: read_paid_clouds(
                run,
                points,
                by_road,
                paid_meter(by_road, purpose=_cloud_purpose(purpose, by_road.road), points=points),
                timezone.now,
            ),
            now=timezone.now,
            exclude=OPEN_FILES,
        )
    except OpenMeteoError as error:
        _record_road_error(attempt, run, Road.PAID, error, timezone.now())
        if error.code in _RETRYABLE_CLOUD_OUTCOMES:
            return []
        if error.code == "provider_run_unavailable":
            return [_gap(run, Gap.MISSING)]
        if gap := _sent_cloud_gap(run, purpose, error.code):
            return [gap]
        return []
    rows, _ = _point_rows(run, points, Road.PAID, answer)
    return rows


def _extract_box_rows(
    run: Run, box: WeatherNextBox, points: Points, now: datetime, *, past: bool
) -> tuple[list[CentreRun], Points, bool, set[WeatherPoint]]:
    """Cuts local WeatherNextBox rows; returns (rows, remaining_points, settled, refused_in_box)."""
    if past and box.published_at > datetime.combine(run.day, time(), UTC):
        return [_gap(run, Gap.MISSING)], [], True, set()
    cut = cut_box(box, points)
    bid = run == bid_run(run.day)
    if past or (bid and now >= last_use(run)):
        cut_rows, _ = _point_rows(run, points, Road.GOOGLE, cut)
        return cut_rows, [], True, set()
    kept = set(point_pairs(cut.layout["points"])) if cut else set()
    refused_in_box = points_in_box(points) - kept
    if not cut:
        return [], points, False, refused_in_box
    remaining = sorted(set(points) - kept)
    if not remaining or (bid and cut.layout.get("refused_points") == len(remaining)):
        cut_rows, _ = _point_rows(run, points, Road.GOOGLE, cut)
        return cut_rows, [], True, set()
    if not bid or cut.layout.get("refused_points"):
        return [_row(run, Road.GOOGLE, cut)], remaining, False, refused_in_box
    return [], points, False, refused_in_box


def _cut_local_box(run: Run, box: WeatherNextBox, work: _PrimaryWork, now: datetime) -> bool:
    """Extracts locally cached WeatherNext points without disturbing active network waits."""
    started = monotonic()
    try:
        rows, _, _, refused_in_box = _extract_box_rows(run, box, work.points, now, past=work.past)
        if refused_in_box:
            save_box_refusals(run, refused_in_box)
        return bool(rows) and _keep(run, rows, work.part, started, asked=len(work.points))
    finally:
        clear_dispatch(run)


def _read_weathernext(
    run: Run,
    points: Points,
    now: datetime,
    seconds: float,
    paid_meter: PaidMeter,
    box: WeatherNextBox | None,
    *,
    past: bool,
    attempt: _Attempt,
    habit: Habit,
) -> tuple[list[CentreRun], bool, tuple[Road, ...], datetime | None]:
    stored = False
    bid = run == bid_run(run.day)
    paid_at = None if past else reserve_from(run, habit)
    if bid and box is None and now >= last_use(run):
        return [_gap(run, Gap.MISSING)], stored, (Road.GOOGLE,), None
    if box is None and attempt.road_waits.get(Road.GOOGLE, now) <= now:
        left = seconds
        if not past and now < last_use(run):
            left = min(left, (last_use(run) - now).total_seconds())
        try:
            answer = read_apart(run, Road.GOOGLE, [], seconds=left)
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
            if past and error.code in (NOT_READY, WRITTEN_LATE, "invalid_provider_schema"):
                if error.code == NOT_READY and now.astimezone(UTC).date() < run.day:
                    return [], stored, (Road.GOOGLE,), None
                return (
                    [_gap(run, _FAILURES.get(error.code, Gap.MISSING))],
                    stored,
                    (Road.GOOGLE,),
                    None,
                )
    rows: list[CentreRun] = []
    if box is not None:
        rows, points, settled, refused_in_box = _extract_box_rows(run, box, points, now, past=past)
        for point in refused_in_box:
            attempt.point_refusals[box_refusal_key(point)] = 1
        if settled:
            return rows, stored, (Road.GOOGLE,), None
    now = timezone.now()
    if (
        past
        or paid_at is None
        or not paid_at <= now < last_use(run)
        or _in_morning_protection(now, most_seconds(run.source))
    ):
        return rows, stored, () if box is not None else (Road.GOOGLE,), paid_at
    eligible: tuple[Road, ...] = (Road.PAID,) if box is not None else (Road.GOOGLE, Road.PAID)
    if attempt.road_waits.get(Road.PAID, now) > now:
        return rows, stored, eligible, None
    try:
        rows.extend(_from_the_paid_service(run, points, paid_meter))
    except RunReplacedError:
        if bid:
            return [_gap(run, Gap.MISSING)], stored, eligible, None
    except OpenMeteoError as error:
        _record_road_error(attempt, run, Road.PAID, error, timezone.now())
    return rows, stored, eligible, None


def _from_the_paid_service(run: Run, points: Points, paid_meter: PaidMeter) -> list[CentreRun]:
    purpose = f"weathernext:{run.job}"

    def _ask(by_road: Access) -> ReadRun | None:
        # The paid servers switch to the named run at different times.
        if (
            WeatherReceipt.objects.filter(
                purpose=purpose, exchange_kind=ExchangeKind.ENSEMBLE, possible_transmission=True
            ).count()
            >= PAID_WEATHERNEXT_READ_LIMIT
        ):
            return None
        return read_weathernext(
            run, points, by_road, paid_meter(by_road, purpose=purpose), timezone.now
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
