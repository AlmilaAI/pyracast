from collections.abc import Collection, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime

from .models import CentreRun
from .reads import CAME_IN_TIME
from .runs import DAY, HISTORY_DAYS, Run, Source, cloud_run, weathernext_runs

type WeatherPoint = tuple[float, float]
POINT_SOURCES = (Source.CLOUD_LAYERS, Source.WEATHERNEXT)


def point_pairs(points: list[list[float]]) -> Iterator[WeatherPoint]:
    return ((latitude, longitude) for latitude, longitude in points)


@dataclass
class Coverage:
    points: set[WeatherPoint] = field(default_factory=set)
    in_time: set[WeatherPoint] = field(default_factory=set)
    gaps: set[WeatherPoint] = field(default_factory=set)
    archive_gap: bool = False


def point_coverage(now: datetime, *, day: date | None = None) -> dict[Run, Coverage]:
    first = now.astimezone(UTC).date() - (HISTORY_DAYS - 1) * DAY
    base = CentreRun.objects.filter(source__in=POINT_SOURCES)
    rows = (
        (base.filter(day=day) if day is not None else base.filter(day__gte=first))
        .annotate(in_time=CAME_IN_TIME)
        .values_list(
            "source", "starts_at", "gap", "layout__points", "layout__archive_gap", "in_time"
        )
    )
    held: dict[Run, Coverage] = {}
    for source, starts_at, gap, points, archive_gap, in_time in rows.iterator():
        cover = held.setdefault(Run(Source(source), starts_at), Coverage())
        if gap:
            cover.gaps.update(point_pairs(points or []))
            cover.archive_gap |= bool(archive_gap)
        else:
            cover.points.update(point_pairs(points or []))
            if in_time:
                cover.in_time.update(point_pairs(points or []))
    return held


def past_work(
    now: datetime,
    points: set[WeatherPoint],
    held: Mapping[Run, Coverage],
    *,
    boxes: Collection[datetime] | None = None,
) -> Iterator[tuple[Run, set[WeatherPoint]]]:
    today = now.astimezone(UTC).date()
    for back in range(HISTORY_DAYS):
        yield from work_on_day(today - back * DAY, points, held, boxes=boxes)


def work_on_day(
    day: date,
    points: set[WeatherPoint],
    held: Mapping[Run, Coverage],
    *,
    boxes: Collection[datetime] | None,
) -> Iterator[tuple[Run, set[WeatherPoint]]]:
    empty = Coverage()
    clouds = cloud_run(day)
    cover = held.get(clouds, empty)
    if missing := points - cover.points - cover.gaps:
        yield clouds, missing

    dawn, evening = weathernext_runs(day)
    cover = held.get(dawn, empty)
    missing = points - cover.in_time
    if not cover.archive_gap:
        download = boxes is not None and dawn.starts_at not in boxes
        uncovered = missing - cover.gaps
        if download or uncovered:
            yield dawn, missing if download else uncovered
        missing = missing & cover.gaps
        if download or not missing:
            return
    cover = held.get(evening, empty)
    if not cover.archive_gap:
        download = boxes is not None and evening.starts_at not in boxes
        uncovered = missing - cover.in_time - cover.gaps
        if download or uncovered:
            yield evening, uncovered


def missing_history_points(now: datetime, points: set[WeatherPoint]) -> set[WeatherPoint]:
    missing: set[WeatherPoint] = set()
    if points:
        for _run, uncovered in past_work(now, points, point_coverage(now)):
            missing.update(uncovered)
            if missing == points:
                break
    return missing
