"""Collects the runs of the weather centres in the background, one at a time.

No forecast waits for it: a failure leaves a line in the log and the run is asked for again.
"""

import logging
from collections import Counter
from collections.abc import Callable, Collection, Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from time import monotonic

from django.db import close_old_connections, connection
from django.utils import timezone
from dramatiq import Actor

from pyracast.background.failures import Deferrals, queue_full
from pyracast.db import limited_transaction
from pyracast.hosted_weather.models import WeatherFeed
from pyracast.openmeteo.access import Access, Mode, configured_access
from pyracast.openmeteo.client import ExchangeMeter, OpenMeteoError
from pyracast.openmeteo.public_store.child import NOT_READY
from pyracast.stored_data import DamagedStoredDataError, decoding
from pyracast.update_clock import update_windows

from .models import CentreRun, Gap
from .reading.child import MOST_SECONDS, ReadRun, most_seconds, read_apart
from .reading.weathernext import RunReplacedError, read_weathernext
from .reads import same_at_every_shared_point
from .runs import (
    DAY,
    ROADS,
    Road,
    Run,
    Source,
    cloud_run,
    ensemble_run,
    evening_run,
    icon_run,
    last_look,
    morning_run,
    weathernext_runs,
)
from .values import digest

logger = logging.getLogger(__name__)
# What a forecast reads back: similar hours of a whole year, so also those of a plant's first day.
HISTORY_DAYS = 365
# The clouds, the German run and WeatherNext are only read for the day ahead.
POINT_HISTORY_DAYS = 1
# From a run's start until its files have been there, as measured in December 2026.
USUAL_DELAY = {
    Source.ENSEMBLE: timedelta(hours=6, minutes=45),
    Source.MET_OFFICE: timedelta(hours=5, minutes=45),
    Source.CLOUD_LAYERS: timedelta(hours=8, minutes=30),
    Source.ICON: timedelta(hours=3, minutes=5),
    Source.WEATHERNEXT: timedelta(hours=9, minutes=15),
}
# From 05:46 until the last look, the only reading of the morning.
MORNING_WAIT = timedelta(minutes=4)
LEAST_SECONDS = 20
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

type PaidMeter = Callable[[Access], ExchangeMeter]
type Points = list[tuple[float, float]]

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


def _in_update_window(now: datetime, seconds: float) -> bool:
    return bool(update_windows(now, timedelta(seconds=seconds)))


def _seconds_for(run: Run, now: datetime) -> float:
    """How long a reading may take that starts now; 0 when it may not start."""
    most = most_seconds(run.source)
    if _waited_for(run, now):
        left = min((last_look(run.day) - now).total_seconds(), most)
        return left if left >= LEAST_SECONDS else 0
    if now < run.starts_at + USUAL_DELAY[run.source] or _in_update_window(now, most):
        return 0
    return most


def _none_may_start(now: datetime) -> bool:
    """Whether every run has to wait, whatever is stored."""
    awaited = morning_run(now.astimezone(UTC).date() + DAY)
    return _in_update_window(now, MOST_SECONDS) and not _seconds_for(awaited, now)


def _old(run: Run, now: datetime) -> bool:
    return run.starts_at < now - GAP_AFTER


def _wanted(now: datetime, gaps: Mapping[Run, str]) -> Iterator[Run]:
    """The runs that a forecast could read, newest day first."""
    newest = now.astimezone(UTC).date() + 2 * DAY
    for back in range(HISTORY_DAYS + 2):
        day = newest - back * DAY
        morning = morning_run(day)
        yield morning
        yield ensemble_run(day)
        # The run of the evening stands in until the later one is kept.
        if now < last_look(day) or gaps.get(morning) != "":
            yield evening_run(day)
        if back <= POINT_HISTORY_DAYS + 1:
            yield cloud_run(day)
            yield icon_run(day)
            yield from weathernext_runs(day)


def next_run(
    now: datetime, *, without: Collection[int] = (), tries: Mapping[int, int] | None = None
) -> Run | None:
    """The newest run not on record; an old one that failed waits until all were tried."""
    if not WeatherFeed.objects.filter(mode=Mode.PAID).exists():
        return None
    tried = tries or {}
    # Every run on record with its gap, which is empty for one that is kept.
    gaps = {
        Run(Source(source), starts_at): gap
        for source, starts_at, gap in CentreRun.objects.values_list("source", "starts_at", "gap")
    }
    absent = [run for run in _wanted(now, gaps) if run not in gaps and run.job not in without]
    absent.sort(key=lambda run: 1 + tried.get(run.job, 0) if _old(run, now) else 0)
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
    if _old(run, now):
        _tries[run.job] += 1
        _deferred.defer(run.job, now, until=now + RETRY_OLD_AFTER)
    elif not _waited_for(run, now):
        _deferred.defer(run.job, now + timedelta(seconds=most_seconds(run.source)))
    actor.send(run.job)
    return 1


def deliver_centre_run(job: int, *, paid_meter: PaidMeter) -> None:
    run = Run.of_job(job)
    with _only_reading() as free:
        if not free or _held(run):
            return
        points = _points(run)
        # After the questions to the database, whose wait counts against the last look too.
        now = timezone.now()
        seconds = _seconds_for(run, now)
        if not seconds:
            return
        started = monotonic()
        if run.source == Source.WEATHERNEXT:
            row = _read_weathernext(run, points, now, paid_meter)
        else:
            row = _read(run, points, now, seconds)
        if row is None:
            return
        row.seconds = round(monotonic() - started, 1)
        row.read_at = timezone.now()
        # A run that two workers read keeps the values of the first.
        CentreRun.objects.bulk_create([row], ignore_conflicts=True)
    logger.info(
        "centre_run_kept source=%s run=%s road=%s gap=%s seconds=%s bytes=%s "
        "points_asked=%s points_kept=%s",
        run.source.name,
        run.starts_at.isoformat(),
        row.road,
        row.gap,
        row.seconds,
        row.downloaded_bytes,
        0 if row.gap else len(points),
        len(row.layout.get("points", ())),
    )


def _held(run: Run) -> bool:
    return CentreRun.objects.filter(source=run.source, starts_at=run.starts_at).exists()


def _points(run: Run) -> Points:
    if run.source not in (Source.CLOUD_LAYERS, Source.ICON, Source.WEATHERNEXT):
        return []
    feeds = WeatherFeed.objects.filter(mode=Mode.PAID).order_by("latitude", "longitude")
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
    published_at = None
    for left, road in zip(range(len(roads), 0, -1), roads, strict=True):
        try:
            answer = read_apart(
                run,
                road,
                points,
                by=last_look(run.day),
                seconds=(until - monotonic()) / left,
                wait=waiting,
            )
        except OpenMeteoError as error:
            _log_not_read(run, road, error.code)
            if error.code in _FAILURES:
                gaps.append(_FAILURES[error.code])
            continue
        if isinstance(answer, ReadRun):
            return _row(run, road, answer)
        gaps.append(Gap.LATE)
        published_at = published_at or answer.published_at
    if len(gaps) < len(ROADS[run.source]) or (
        set(gaps) != {Gap.LATE} and now < run.starts_at + GAP_AFTER
    ):
        return None
    gap = next(gap for gap in Gap if gap in gaps)
    return _gap(run, gap, published_at)


def _read_weathernext(
    run: Run, points: Points, now: datetime, paid_meter: PaidMeter
) -> CentreRun | None:
    """The service keeps no earlier run, so one that was missed is a gap at once."""
    if now >= last_look(run.day):
        return _gap(run, Gap.MISSING)
    try:
        access = configured_access()
        answer = read_weathernext(run, points, access, paid_meter(access), timezone.now)
        row = _row(run, Road.PAID, answer)
        # A server that lags behind the note still answers with the run before, also when a point
        # has come or fallen out since.
        kept = CentreRun.objects.filter(source=run.source, day=run.day, gap="")
        if any(_repeats(row, before) for before in kept):
            raise OpenMeteoError(NOT_READY, retryable=True)
    except RunReplacedError:
        return _gap(run, Gap.MISSING)
    except OpenMeteoError as error:
        _log_not_read(run, Road.PAID, error.code)
        return None
    return row


def _repeats(row: CentreRun, before: CentreRun) -> bool:
    """No for a damaged earlier run: else the new one is asked and paid for again and again."""
    try:
        with decoding("centre_run", before.pk):
            return same_at_every_shared_point(row, before)
    except DamagedStoredDataError as damage:
        logger.warning("centre_run_not_compared run=%s error=%s", damage.identity, damage.fault)
        return False


def _log_not_read(run: Run, road: Road, code: str) -> None:
    logger.warning(
        "centre_run_not_read source=%s run=%s road=%s code=%s",
        run.source.name,
        run.starts_at.isoformat(),
        road.value,
        code,
    )


def _gap(run: Run, gap: Gap, published_at: datetime | None = None) -> CentreRun:
    return CentreRun(
        source=run.source, starts_at=run.starts_at, day=run.day, gap=gap, published_at=published_at
    )


def _row(run: Run, road: Road, answer: ReadRun) -> CentreRun:
    return CentreRun(
        source=run.source,
        starts_at=run.starts_at,
        day=run.day,
        road=road.value,
        published_at=answer.published_at,
        first_seen_at=answer.first_seen_at,
        downloaded_bytes=answer.downloaded_bytes,
        layout=dict(answer.layout),
        sha256=digest(answer.content),
        content=answer.content,
    )
