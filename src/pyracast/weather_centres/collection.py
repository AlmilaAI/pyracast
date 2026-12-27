"""Collects the runs of the weather centres in the background, one at a time.

No forecast waits for it: a failure leaves a line in the log and the run is asked for again.
"""

import logging
from abc import abstractmethod
from collections import Counter
from collections.abc import Collection, Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, date, datetime, time, timedelta
from functools import lru_cache
from time import monotonic
from typing import Protocol

from django.db import IntegrityError, close_old_connections, connection, transaction
from django.db.models import Q
from django.utils import timezone
from dramatiq import Actor
from psycopg.errors import UniqueViolation

from pyracast.background.deadlines import PROVIDER_REQUEST
from pyracast.background.failures import Deferrals, queue_full
from pyracast.db import limited_transaction
from pyracast.epias import TIMEZONE
from pyracast.forecast_method.contract import Site
from pyracast.forecast_method.weather_selection import daylight_starts, hours_on
from pyracast.hosted_weather.models import (
    AttemptStatus,
    WeatherFeed,
    WeatherFeedStatus,
    WeatherReceipt,
)
from pyracast.hosted_weather.roads import ROAD_CLOSED, ask_open_road
from pyracast.openmeteo.access import OPEN_FILES, Access, Mode, configured_access
from pyracast.openmeteo.client import Endpoint, ExchangeKind, ExchangeMeter, OpenMeteoError
from pyracast.openmeteo.public_store.child import NOT_READY
from pyracast.stored_data import DamagedStoredDataError, decoding
from pyracast.update_clock import morning_of, update_windows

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
from .reads import CAME_IN_TIME, same_at_every_shared_point
from .runs import (
    DAY,
    FIRST_WEATHERNEXT_DAY,
    HISTORY_DAYS,
    ROADS,
    Road,
    Run,
    Source,
    bid_run,
    cloud_run,
    ensemble_run,
    evening_run,
    icon_run,
    last_look,
    last_use,
    later_runs,
    morning_run,
    weathernext_runs,
)
from .values import digest

logger = logging.getLogger(__name__)
# From a run's start until its files have been there, as measured in December 2026.
USUAL_DELAY = {
    Source.ENSEMBLE: timedelta(hours=6, minutes=45),
    Source.MET_OFFICE: timedelta(hours=5, minutes=45),
    Source.CLOUD_LAYERS: timedelta(hours=5, minutes=30),
    Source.ICON: timedelta(hours=3, minutes=5),
    Source.WEATHERNEXT: timedelta(hours=6, minutes=40),
}
_WEATHERNEXT_ROADS = {
    Road.GOOGLE: USUAL_DELAY[Source.WEATHERNEXT],
    Road.PAID: timedelta(hours=9, minutes=15),
}
_BID_ROADS = {
    Road.GOOGLE: _WEATHERNEXT_ROADS[Road.GOOGLE],
    Road.PAID: timedelta(hours=8, minutes=40),
}
# From 05:46 until the last look, the only reading of the morning.
MORNING_WAIT = timedelta(minutes=4)
LEAST_SECONDS = 20
HISTORY_TURN_SECONDS = 100
PAID_WEATHERNEXT_READ_LIMIT = 6
# Sources publish late by hours, never by days.
GAP_AFTER = timedelta(days=2)
# From the latest end of a reading: old runs have their turn, and the source its rest.
RETRY_AFTER = timedelta(minutes=3)
RETRY_OLD_AFTER = timedelta(hours=1)
# Of one question of the dispatcher, whose next work is the mail.
QUERY_LIMIT = timedelta(seconds=1)
# Advisory lock "PYWC": one reading at a time, held by the connection of the worker that reads.
_READING_LOCK = 0x50595743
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


_deferred = Deferrals(RETRY_AFTER)
# How often this process sent each old run.
_tries: Counter[int] = Counter()


def _waited_for(run: Run, now: datetime) -> bool:
    """Whether this is the run that arrives minutes before the last look, and its minutes."""
    return (
        run.source == Source.MET_OFFICE
        and run.starts_at.hour == 0
        and last_look(run.day) - MORNING_WAIT <= now < last_look(run.day)
    )


def _weathernext_roads(run: Run) -> Mapping[Road, timedelta]:
    return _BID_ROADS if run == bid_run(run.day) else _WEATHERNEXT_ROADS


def _asked_from(run: Run) -> datetime:
    if run.source == Source.WEATHERNEXT:
        return run.starts_at + min(_weathernext_roads(run).values())
    return run.starts_at + USUAL_DELAY[run.source]


def _in_update_window(now: datetime, seconds: float) -> bool:
    return bool(update_windows(now, timedelta(seconds=seconds)))


def _seconds_for(run: Run, now: datetime) -> float:
    """How long a reading may take that starts now; 0 when it may not start."""
    most = most_seconds(run.source)
    if _waited_for(run, now):
        left = min((last_look(run.day) - now).total_seconds(), most)
        return left if left >= LEAST_SECONDS else 0
    if now < _asked_from(run) or _in_update_window(now, most):
        return 0
    return most


def _none_may_start(now: datetime) -> bool:
    """Whether every run has to wait, whatever is stored."""
    awaited = morning_run(now.astimezone(UTC).date() + DAY)
    return _in_update_window(now, MOST_SECONDS) and not _seconds_for(awaited, now)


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
        if now < last_look(day) or morning not in in_time:
            yield evening_run(day)
        if back < 2:
            yield cloud_run(day)
            yield icon_run(day)
            yield bid_run(day)
            yield from weathernext_runs(day)
            if day == morning_of(now).date() + 2 * DAY:
                yield later_runs(day - DAY)[1]


def _past(run: Run, now: datetime) -> bool:
    if run.source == Source.WEATHERNEXT:
        return run != bid_run(run.day) and now >= last_use(run)
    return run.day <= now.astimezone(UTC).date()


@lru_cache(maxsize=4096)
def _last_plan_gate(point: WeatherPoint, day: date) -> datetime:
    daylight = daylight_starts(Site(*point, 0.0), hours_on(day, TIMEZONE.key))
    return max(daylight, default=datetime.combine(day, time(), TIMEZONE)) - timedelta(minutes=30)


def _renewal_points(
    run: Run, points: set[WeatherPoint], earlier: Mapping[Run, Coverage], now: datetime
) -> set[WeatherPoint]:
    # Leave one full turn for ICON before the morning pause.
    if _in_update_window(now, MOST_SECONDS + most_seconds(Source.ICON)):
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


def next_run(
    now: datetime,
    *,
    without: Collection[int] = (),
    tries: Mapping[int, int] | None = None,
    past_only: bool = False,
) -> Run | None:
    """The newest run not on record; an old one that failed waits until all were tried."""
    points = set(_points())
    if not points:
        return None
    first = now.astimezone(UTC).date() - (HISTORY_DAYS - 1) * DAY
    on_record = {
        Run(Source(source), starts_at): in_time
        for source, starts_at, in_time in CentreRun.objects.filter(day__gte=first)
        .exclude(source__in=POINT_SOURCES)
        .annotate(in_time=CAME_IN_TIME)
        .values_list("source", "starts_at", "in_time")
    }
    in_time = {run for run, came in on_record.items() if came}
    point_rows, earlier = collected_points(now)
    evening, afternoon = later_runs(morning_of(now).date() + DAY)
    boxes = set(
        WeatherNextBox.objects.filter(
            starts_at__gte=datetime.combine(first - 2 * DAY, time(), UTC)
        ).values_list("starts_at", flat=True)
    )

    def wanted(run: Run) -> bool:
        if run == bid_run(run.day):
            if run not in point_rows:
                return True
            return (
                run.starts_at in boxes
                and _wants_today(run, now)
                and bool(_renewal_points(run, points & point_rows[run].public_bid, earlier, now))
            )
        if run in (evening, afternoon) or (
            not past_only and run.starts_at in boxes and _wants_today(run, now)
        ):
            if _renewal_points(run, points, earlier, now):
                return True
            if run == afternoon:
                return False
        if run.source in POINT_SOURCES:
            if _past(run, now):
                return False
            cover = point_rows.get(run, Coverage())
            return not cover.archive_gap and bool(points - cover.points - cover.gaps)
        return run not in on_record

    live = [run for run in _wanted(now, in_time) if wanted(run)]
    history = [run for run, _points in past_work(now, points, point_rows, boxes=boxes)]
    absent = [
        run
        for run in (*live, *history)
        if run.job not in without and (not past_only or _past(run, now))
    ]
    tried = tries or {}
    absent.sort(
        key=lambda run: (
            _past(run, now),
            tried.get(run.job, 0),
            -run.day.toordinal() if _past(run, now) else 0,
        )
    )
    return next((run for run in absent if _seconds_for(run, now)), None)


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
    with limited_transaction(QUERY_LIMIT), connection.cursor() as cursor:
        cursor.execute("SELECT pg_try_advisory_xact_lock(%s)", [_READING_LOCK])
        if not cursor.fetchone()[0]:
            return 0
        run = next_run(now, without=_deferred.active(now), tries=_tries)
    if run is None or queue_full(actor, logger):
        return 0
    if _old(run, now) or (run.source == Source.WEATHERNEXT and _past(run, now)):
        _tries[run.job] += 1
        _deferred.defer(run.job, now, until=now + RETRY_OLD_AFTER)
    elif not _waited_for(run, now):
        _deferred.defer(run.job, now + timedelta(seconds=most_seconds(run.source)))
    actor.send(run.job)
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
            _deliver_renewal(run, now)
            return
        if not batch or not _past(run, now) or _wants_today(run, now):
            _deliver(run, paid_meter)
            _deliver_renewal(run, timezone.now())
            return
        while until - monotonic() >= LEAST_SECONDS:
            if not _deliver(run, paid_meter, until=until):
                break
            now = timezone.now()
            if until - monotonic() < LEAST_SECONDS or _in_update_window(now, LEAST_SECONDS):
                break
            with limited_transaction(QUERY_LIMIT):
                following = next_run(now, past_only=True)
            if following is None:
                break
            run = following


def _deliver(run: Run, paid_meter: PaidMeter, *, until: float | None = None) -> bool:
    point_run = run.source in POINT_SOURCES and run != bid_run(run.day)
    if not point_run and _held(run):
        return False
    points = _points(run)
    now = timezone.now()
    past = _past(run, now)
    if run.source == Source.WEATHERNEXT and run.day < FIRST_WEATHERNEXT_DAY:
        return False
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
            return False
        held = point_coverage(now, day=run.day)
        cover = held.get(run, Coverage())
        part = cover.last_part + 1
        if past:
            work = dict(work_on_day(run.day, set(points), points_in_box(points), held, boxes=boxes))
            if run not in work:
                return False
            points = sorted(work[run])
        else:
            points = sorted(set(points) - cover.points - cover.gaps)
            if not points or cover.archive_gap:
                return False
    now = timezone.now()
    seconds = _seconds_for(run, now)
    started = monotonic()
    if until is not None:
        seconds = min(seconds, until - started)
    if seconds < LEAST_SECONDS:
        return False
    box_stored = False
    if run.source == Source.WEATHERNEXT:
        results, box_stored = _read_weathernext(
            run, points, now, seconds, paid_meter, boxes.get(run.starts_at), past=past
        )
    elif run.source == Source.CLOUD_LAYERS:
        results = _read_clouds(run, part, points, now, seconds, paid_meter)
    else:
        row = _read(run, points, now, seconds)
        results = [row] if row is not None else []
    if results and not _keep(run, results, part, started, asked=len(points)):
        return box_stored
    return bool(results) or box_stored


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


# Keep two days of attempts in this worker. Only an exhausted point leaves a durable gap.
@lru_cache(maxsize=8)
def _refusals(run: Run) -> Counter[WeatherPoint]:
    return Counter()


def _deliver_renewal(run: Run, now: datetime) -> None:
    day = run.day - DAY
    if _wants_today(run, now):
        if not WeatherNextBox.objects.filter(pk=run.starts_at).exists():
            return
    elif run not in later_runs(morning_of(now).date() + DAY):
        return
    if not _seconds_for(run, now):
        return
    _, earlier = collected_points(now, day=day)
    wanted = set(_points(run))
    if run == bid_run(run.day):
        wanted &= point_coverage(now, day=run.day).get(run, Coverage()).public_bid
    points = sorted(_renewal_points(run, wanted, earlier, now))
    if not points:
        return
    part = earlier.get(run, Coverage()).last_part + 1
    started = monotonic()
    try:
        answer = read_apart(run, Road.GOOGLE, points, seconds=most_seconds(run.source), day=day)
    except OpenMeteoError as error:
        _log_not_read(run, Road.GOOGLE, error)
        if error.code not in (WRITTEN_LATE, "invalid_provider_schema"):
            return
        answer = None
    if rows := _point_rows(run, points, Road.GOOGLE, answer, day=day):
        _keep(run, rows, part, started, asked=len(points))


def _held(run: Run) -> bool:
    return CentreRun.objects.filter(
        source=run.source, starts_at=run.starts_at, day=run.day
    ).exists()


def _points(run: Run | None = None) -> Points:
    if run is not None and run.source not in (*POINT_SOURCES, Source.ICON):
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


def _read(run: Run, points: Points, now: datetime, seconds: float) -> CentreRun | None:
    """The run over the first road that has it, or its gap once no road will have it."""
    if run.source == Source.ICON and now >= last_look(run.day):
        # Nothing reads it any more, so its files are left alone.
        return _gap(run, Gap.MISSING)
    waiting = _waited_for(run, now)
    roads = _roads(run, waiting=waiting)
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
            _log_not_read(run, road, error)
            if error.code in _FAILURES:
                gaps.append(_FAILURES[error.code])
            continue
        return _row(run, road, answer)
    if len(gaps) < len(ROADS[run.source]) or now < run.starts_at + GAP_AFTER:
        return None
    return _gap(run, next(gap for gap in Gap if gap in gaps))


def _point_rows(
    run: Run, points: Points, road: Road, answer: ReadRun | None, *, day: date | None = None
) -> list[CentreRun]:
    rows = []
    missing = set(points)
    if answer is not None:
        rows.append(_row(run, road, answer, day=day))
        missing.difference_update(point_pairs(answer.layout["points"]))
    if day is not None:
        failures = _refusals(run)
        failures.update(missing)
        missing = {p for p in missing if failures[p] >= 3}
    if missing:
        gap = Gap.UNREADABLE if day is not None and answer is None else Gap.MISSING
        rows.append(_gap(run, gap, sorted(missing), day=day))
    return rows


def _read_clouds(
    run: Run, part: int, points: Points, now: datetime, seconds: float, paid_meter: PaidMeter
) -> list[CentreRun]:
    until = monotonic() + seconds
    purpose = f"cloud:{run.job}:{part}"
    if gap := _sent_cloud_gap(run, purpose):
        return [gap]
    try:
        answer = read_apart(run, Road.AWS, points, seconds=seconds)
    except OpenMeteoError as error:
        _log_not_read(run, Road.AWS, error)
        if not _old(run, now):
            return []
        if error.code == NOT_READY and until - monotonic() >= PROVIDER_REQUEST.total_seconds():
            return _buy_clouds(run, points, purpose, paid_meter)
        if error.code == "invalid_provider_schema":
            return [_gap(run, Gap.UNREADABLE, points)]
        return []
    return _point_rows(run, points, Road.AWS, answer)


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


def _buy_clouds(run: Run, points: Points, purpose: str, paid_meter: PaidMeter) -> list[CentreRun]:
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
        _log_not_read(run, Road.PAID, error)
        if error.code in _RETRYABLE_CLOUD_OUTCOMES:
            return []
        if error.code == "provider_run_unavailable":
            return [_gap(run, Gap.MISSING)]
        if gap := _sent_cloud_gap(run, purpose, error.code):
            return [gap]
        return []
    return _point_rows(run, points, Road.PAID, answer)


def _read_weathernext(  # noqa: C901
    run: Run,
    points: Points,
    now: datetime,
    seconds: float,
    paid_meter: PaidMeter,
    box: WeatherNextBox | None,
    *,
    past: bool,
) -> tuple[list[CentreRun], bool]:
    stored = False
    bid = run == bid_run(run.day)
    if bid and now >= last_use(run):
        return [_gap(run, Gap.MISSING)], stored
    if box is None:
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
            _log_not_read(run, Road.GOOGLE, error)
            if past and error.code in (NOT_READY, WRITTEN_LATE, "invalid_provider_schema"):
                if error.code == NOT_READY and now.astimezone(UTC).date() < run.day:
                    return [], stored
                return [_gap(run, _FAILURES.get(error.code, Gap.MISSING))], stored
    rows: list[CentreRun] = []
    if box is not None:
        if past and box.published_at > datetime.combine(run.day, time(), UTC):
            return [_gap(run, Gap.MISSING)], stored
        cut = cut_box(box, points)
        if past:
            return _point_rows(run, points, Road.GOOGLE, cut), stored
        if cut:
            remaining = sorted(set(points) - set(point_pairs(cut.layout["points"])))
            if not remaining or (bid and cut.layout.get("refused_points") == len(remaining)):
                return _point_rows(run, points, Road.GOOGLE, cut), stored
            if not bid or cut.layout.get("refused_points"):
                rows.append(_row(run, Road.GOOGLE, cut))
                points = remaining
    now = timezone.now()
    if (
        past
        or not run.starts_at + _weathernext_roads(run)[Road.PAID] <= now < last_use(run)
        or _in_update_window(now, most_seconds(run.source))
    ):
        return rows, stored
    try:
        rows.extend(_from_the_paid_service(run, points, paid_meter))
    except RunReplacedError:
        if bid:
            return [_gap(run, Gap.MISSING)], stored
    except OpenMeteoError as error:
        _log_not_read(run, Road.PAID, error)
    return rows, stored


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
    return _point_rows(run, points, Road.PAID, answer)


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
