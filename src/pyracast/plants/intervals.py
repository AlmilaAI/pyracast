from abc import abstractmethod
from bisect import bisect_left
from collections.abc import Callable, Iterable, Iterator, Sequence
from datetime import UTC, datetime, timedelta
from math import fsum
from typing import Protocol
from zoneinfo import ZoneInfo

from django.core.exceptions import ValidationError
from django.utils.translation import gettext

from pyracast.errors import UNEXPECTED

SUPPORTED_INTERVAL_MINUTES = (15, 30, 60)
EDITABLE_INTERVAL_MINUTES = (15, 30, 60)
FORECAST_INTERVAL_MINUTES = (15, 60)
DEFAULT_FORECAST_INTERVAL_MINUTES = 60


class HasForecastInterval(Protocol):
    @property
    @abstractmethod
    def forecast_interval_minutes(self) -> int:
        """Forecast interval of the plant in minutes."""


def require_forecast_interval(resolution_minutes: int) -> int:
    if isinstance(resolution_minutes, bool) or resolution_minutes not in FORECAST_INTERVAL_MINUTES:
        raise ValueError("Resolution must be 15 or 60 minutes")
    return resolution_minutes


def plant_forecast_interval(
    plant: HasForecastInterval | None,
    resolution_minutes: int | None = None,
) -> int:
    if resolution_minutes is not None:
        return require_forecast_interval(resolution_minutes)
    if plant is not None:
        return require_forecast_interval(plant.forecast_interval_minutes)
    return DEFAULT_FORECAST_INTERVAL_MINUTES


def select_interval_payload(payloads: object, requested_minutes: int) -> tuple[int, object]:
    if not isinstance(payloads, dict):
        raise TypeError("Stored payloads are not an object.")
    if "60" not in payloads:
        raise KeyError("60")
    key = str(requested_minutes)
    if key in payloads:
        return requested_minutes, payloads[key]
    if requested_minutes == 15:
        return 60, payloads["60"]
    raise KeyError(key)


class Interval(Protocol):
    @property
    @abstractmethod
    def starts_at(self) -> datetime:
        """Inclusive start of the interval."""

    @property
    @abstractmethod
    def ends_at(self) -> datetime:
        """Exclusive end of the interval."""


type Span = tuple[datetime, datetime]


def merge_spans(spans: Iterable[Span]) -> list[Span]:
    merged: list[Span] = []
    for begin, finish in sorted(spans):
        if merged and begin <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], finish))
        else:
            merged.append((begin, finish))
    return merged


def overlaps_any(spans: Sequence[Span], start: datetime, end: datetime) -> bool:
    # `spans` are sorted and disjoint, so only the last one starting before `end` can overlap.
    index = bisect_left(spans, (end,))
    return index > 0 and spans[index - 1][1] > start


def aligned(start: datetime, end: datetime, zone: ZoneInfo, allowed: tuple[int, ...]) -> bool:
    duration = end - start
    if duration not in {timedelta(minutes=n) for n in allowed}:
        return False
    minutes = int(duration.total_seconds() // 60)
    return all(
        (local := stamp.astimezone(zone)).minute % minutes == 0
        and not (local.second or local.microsecond)
        for stamp in (start, end)
    )


def validate_interval_bounds(
    start: datetime,
    end: datetime,
    zone: ZoneInfo,
    *,
    allowed_minutes: tuple[int, ...] = EDITABLE_INTERVAL_MINUTES,
    now: datetime | None = None,
    check_alignment: bool = True,
) -> tuple[datetime, datetime]:
    if start.utcoffset() is None or end.utcoffset() is None:
        raise ValidationError(UNEXPECTED)
    start, end = start.astimezone(UTC), end.astimezone(UTC)
    if end - start not in {timedelta(minutes=n) for n in allowed_minutes}:
        raise ValidationError(
            gettext("Only whole 15-minute, half-hour or hourly intervals can be changed.")
        )
    if now is not None and end > now:
        raise ValidationError(gettext("Enter values only for intervals that have already ended."))
    if check_alignment and not aligned(start, end, zone, allowed_minutes):
        raise ValidationError(
            gettext(
                "Start and end each value on the hour, half hour or quarter hour "
                "that fits its length."
            )
        )
    day = start.astimezone(zone).date()
    midnight = datetime.combine(day + timedelta(days=1), datetime.min.time(), zone)
    if end > midnight.astimezone(UTC):
        raise ValidationError(gettext("A value cannot run past midnight in plant time."))
    return start, end


def tile_exact[T: Interval](rows: Iterable[T], start: datetime, end: datetime) -> list[T] | None:
    ordered = sorted(rows, key=lambda row: row.starts_at)
    cursor = start
    for row in ordered:
        if row.starts_at != cursor or row.ends_at <= cursor or row.ends_at > end:
            return None
        cursor = row.ends_at
    return ordered if cursor == end else None


def runs[T](rows: Iterable[T], continues: Callable[[T, T], bool]) -> Iterator[list[T]]:
    """Split ordered rows where a row does not continue the one before it."""
    run: list[T] = []
    for row in rows:
        if run and not continues(run[-1], row):
            yield run
            run = []
        run.append(row)
    if run:
        yield run


def sum_tiled_energy(values: Iterable[float]) -> float:
    rounded = round(fsum(values), 6)
    return 0.0 if rounded == 0 else rounded
