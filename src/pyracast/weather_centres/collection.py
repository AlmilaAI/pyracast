"""Collects the runs of the weather centres in the background, one at a time.

No forecast waits for it: a failure leaves a line in the log and the run is asked for again.
"""

import logging
from collections import Counter
from collections.abc import Collection, Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime, time, timedelta
from time import monotonic
from typing import Protocol

from django.db import close_old_connections, connection
from django.db.models import Max
from django.utils import timezone
from dramatiq import Actor

from pyracast.background.failures import Deferrals, queue_full
from pyracast.db import limited_transaction
from pyracast.hosted_weather.models import WeatherFeed, WeatherReceipt
from pyracast.openmeteo.access import Access, Mode, configured_access
from pyracast.openmeteo.client import ExchangeMeter, OpenMeteoError
from pyracast.openmeteo.public_store.child import NOT_READY
from pyracast.stored_data import DamagedStoredDataError, decoding
from pyracast.update_clock import update_windows

from .boxes import cut_box
from .models import CentreRun, Gap, WeatherNextBox
from .point_history import (
    POINT_SOURCES,
    Coverage,
    WeatherPoint,
    past_work,
    point_coverage,
    point_pairs,
    work_on_day,
)
from .reading.child import MOST_SECONDS, ReadRun, most_seconds, read_apart
from .reading.paid_clouds import read_paid_clouds
from .reading.weathernext import RunReplacedError, read_weathernext
from .reading.weathernext_files import WRITTEN_LATE
from .reads import CAME_IN_TIME, same_at_every_shared_point
from .runs import (
    DAY,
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
    morning_run,
    weathernext_runs,
)
from .values import digest

logger = logging.getLogger(__name__)
# From a run's start until its files have been there, as measured in December 2026.
USUAL_DELAY = {
    Source.ENSEMBLE: timedelta(hours=6, minutes=45),
    Source.MET_OFFICE: timedelta(hours=5, minutes=45),
    Source.CLOUD_LAYERS: timedelta(hours=8, minutes=30),
    Source.ICON: timedelta(hours=3, minutes=5),
    Source.WEATHERNEXT: timedelta(hours=7, minutes=10),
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

type Points = list[WeatherPoint]


class PaidMeter(Protocol):
    def __call__(
        self, access: Access, *, purpose: str = "centre_run", points: Points | None = None
    ) -> ExchangeMeter: ...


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


def next_run(
    now: datetime, *, without: Collection[int] = (), tries: Mapping[int, int] | None = None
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
    point_rows = point_coverage(now)
    boxes = set(
        WeatherNextBox.objects.filter(
            starts_at__gte=datetime.combine(first - 2 * DAY, time(), UTC)
        ).values_list("starts_at", flat=True)
    )

    def wanted(run: Run) -> bool:
        if run == bid_run(run.day):
            return run not in point_rows
        if run.source in POINT_SOURCES:
            cover = point_rows.get(run, Coverage())
            return not cover.archive_gap and bool(points - cover.points - cover.gaps)
        return run not in on_record

    live = [run for run in _wanted(now, in_time) if wanted(run)]
    history = [run for run, _points in past_work(now, points, point_rows, boxes=boxes)]
    absent = [run for run in (*live, *history) if run.job not in without]
    tried = tries or {}
    today = now.astimezone(UTC).date()
    absent.sort(
        key=lambda run: (
            run.day <= today,
            tried.get(run.job, 0),
            -run.day.toordinal() if run.day <= today else 0,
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
        if not free:
            return
        point_run = run.source in POINT_SOURCES and run != bid_run(run.day)
        if not point_run and _held(run):
            return
        previous = (
            CentreRun.objects.filter(source=run.source, starts_at=run.starts_at).aggregate(
                last=Max("part")
            )["last"]
            if point_run
            else None
        )
        part = 0 if previous is None else previous + 1
        points = _points(run)
        if point_run and not points:
            return
        now = timezone.now()
        past = run.day <= now.astimezone(UTC).date()
        boxes = (
            WeatherNextBox.objects.in_bulk(
                [wanted.starts_at for wanted in weathernext_runs(run.day)]
                if past and point_run
                else [run.starts_at]
            )
            if run.source == Source.WEATHERNEXT
            else {}
        )
        box = boxes.get(run.starts_at)
        if point_run:
            held = point_coverage(now, day=run.day)
            if past:
                work = dict(work_on_day(run.day, set(points), held, boxes=boxes))
                if run not in work:
                    return
                points = sorted(work[run])
            else:
                cover = held.get(run, Coverage())
                points = sorted(set(points) - cover.points - cover.gaps)
                if not points or cover.archive_gap:
                    return
        now = timezone.now()
        seconds = _seconds_for(run, now)
        if not seconds:
            return
        started = monotonic()
        if run.source == Source.WEATHERNEXT:
            results = _read_weathernext(run, points, now, seconds, paid_meter, box, past=past)
        elif run.source == Source.CLOUD_LAYERS:
            results = _read_clouds(run, part, points, now, seconds, paid_meter)
        else:
            row = _read(run, points, now, seconds)
            results = [row] if row is not None else []
        if not results:
            return
        for offset, row in enumerate(results):
            row.part = part + offset
            row.seconds = round(monotonic() - started, 1)
            row.read_at = timezone.now()
        CentreRun.objects.bulk_create(results, ignore_conflicts=True)
        for row in results:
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
                0 if row.gap else len(row.layout.get("points", ())),
            )


def _held(run: Run) -> bool:
    return CentreRun.objects.filter(source=run.source, starts_at=run.starts_at).exists()


def _points(run: Run | None = None) -> Points:
    if run is not None and run.source not in (*POINT_SOURCES, Source.ICON):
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
            _log_not_read(run, road, error.code)
            if error.code in _FAILURES:
                gaps.append(_FAILURES[error.code])
            continue
        return _row(run, road, answer)
    if len(gaps) < len(ROADS[run.source]) or now < run.starts_at + GAP_AFTER:
        return None
    return _gap(run, next(gap for gap in Gap if gap in gaps))


def _point_rows(run: Run, points: Points, road: Road, answer: ReadRun | None) -> list[CentreRun]:
    if answer is None:
        return [_gap(run, Gap.MISSING, points)] if points else []
    unfilled = set(points) - set(point_pairs(answer.layout["points"]))
    row = _row(run, road, answer)
    return [row, _gap(run, Gap.MISSING, sorted(unfilled))] if unfilled else [row]


def _read_clouds(
    run: Run, part: int, points: Points, now: datetime, seconds: float, paid_meter: PaidMeter
) -> list[CentreRun]:
    purpose = f"cloud:{run.job}:{part}"
    if sent := _sent_cloud_points(purpose):
        return [_gap(run, Gap.MISSING, sent)]
    try:
        answer = read_apart(run, Road.AWS, points, seconds=seconds)
    except OpenMeteoError as error:
        _log_not_read(run, Road.AWS, error.code)
        if not _old(run, now):
            return []
        if error.code == NOT_READY:
            return _buy_clouds(run, points, purpose, paid_meter)
        if error.code == "invalid_provider_schema":
            return [_gap(run, Gap.UNREADABLE, points)]
        return []
    return _point_rows(run, points, Road.AWS, answer)


def _sent_cloud_points(purpose: str) -> Points:
    points = (
        WeatherReceipt.objects.filter(
            purpose=purpose, possible_transmission=True, request_points__isnull=False
        )
        .values_list("request_points", flat=True)
        .first()
    )
    return list(point_pairs(points)) if points else []


def _buy_clouds(run: Run, points: Points, purpose: str, paid_meter: PaidMeter) -> list[CentreRun]:
    access = configured_access()
    if access.mode != Mode.PAID:
        return []
    try:
        answer = read_paid_clouds(
            run, points, access, paid_meter(access, purpose=purpose, points=points), timezone.now
        )
    except OpenMeteoError as error:
        _log_not_read(run, Road.PAID, error.code)
        if sent := _sent_cloud_points(purpose):
            return [_gap(run, _FAILURES.get(error.code, Gap.MISSING), sent)]
        return []
    return _point_rows(run, points, Road.PAID, answer)


def _read_weathernext(
    run: Run,
    points: Points,
    now: datetime,
    seconds: float,
    paid_meter: PaidMeter,
    box: WeatherNextBox | None,
    *,
    past: bool,
) -> list[CentreRun]:
    bid = run == bid_run(run.day)
    if bid and now >= last_use(run):
        return [_gap(run, Gap.MISSING)]
    if box is None:
        left = seconds
        if not past and now < last_use(run):
            left = min(left, (last_use(run) - now).total_seconds())
        try:
            answer = read_apart(run, Road.GOOGLE, [], seconds=left)
            box, _ = WeatherNextBox.objects.get_or_create(
                starts_at=run.starts_at,
                defaults={
                    "published_at": answer.published_at,
                    "first_seen_at": answer.first_seen_at,
                    "downloaded_bytes": answer.downloaded_bytes,
                    "content": answer.content,
                },
            )
        except OpenMeteoError as error:
            _log_not_read(run, Road.GOOGLE, error.code)
            if past and error.code in (NOT_READY, WRITTEN_LATE, "invalid_provider_schema"):
                return [_archive_gap(run, _FAILURES.get(error.code, Gap.MISSING))]
    if box is not None:
        if past and box.published_at > last_look(run.day):
            return [_archive_gap(run, Gap.MISSING)]
        cut = cut_box(box, points)
        if not bid or (cut and len(cut.layout["points"]) == len(points)):
            return _point_rows(run, points, Road.GOOGLE, cut)
    now = timezone.now()
    after = _weathernext_roads(run)[Road.PAID]
    if (
        past
        or not run.starts_at + after <= now < last_use(run)
        or _in_update_window(now, most_seconds(run.source))
    ):
        return []
    try:
        row = _from_the_paid_service(run, points, paid_meter)
    except RunReplacedError:
        return []
    except OpenMeteoError as error:
        _log_not_read(run, Road.PAID, error.code)
        return []
    missing = sorted(set(points) - set(point_pairs(row.layout["points"])))
    return [row, _gap(run, Gap.MISSING, missing)] if missing else [row]


def _from_the_paid_service(run: Run, points: Points, paid_meter: PaidMeter) -> CentreRun:
    access = configured_access()
    answer = read_weathernext(run, points, access, paid_meter(access), timezone.now)
    row = _row(run, Road.PAID, answer)
    if run == bid_run(run.day) and len(row.layout["points"]) < len(points):
        # Google's files, which have every point, are asked again within minutes.
        raise OpenMeteoError(NOT_READY, retryable=True)
    # A server that lags behind the note still answers with the run before, also when a point
    # has come or fallen out since.
    kept = CentreRun.objects.filter(source=run.source, day=run.day, gap="").exclude(
        starts_at=run.starts_at
    )
    if any(_repeats(row, before) for before in kept):
        raise OpenMeteoError(NOT_READY, retryable=True)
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


def _gap(run: Run, gap: Gap, points: Points | None = None) -> CentreRun:
    return CentreRun(
        source=run.source,
        starts_at=run.starts_at,
        day=run.day,
        gap=gap,
        layout={"points": points} if points is not None else {},
    )


def _archive_gap(run: Run, gap: Gap) -> CentreRun:
    row = _gap(run, gap)
    row.layout = {"archive_gap": True}
    return row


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
