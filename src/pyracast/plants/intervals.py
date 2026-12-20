from abc import abstractmethod
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from math import fsum, isfinite
from typing import Protocol
from zoneinfo import ZoneInfo

from django.core.exceptions import ValidationError
from django.utils.translation import gettext

from pyracast.errors import UNEXPECTED

SUPPORTED_INTERVAL_MINUTES = (15, 30, 60)
EDITABLE_INTERVAL_MINUTES = (15, 30, 60)


class Interval(Protocol):
    @property
    @abstractmethod
    def starts_at(self) -> datetime:
        """Inclusive start of the interval."""

    @property
    @abstractmethod
    def ends_at(self) -> datetime:
        """Exclusive end of the interval."""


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


def sum_tiled_energy(values: Iterable[float]) -> float | None:
    try:
        total = fsum(values)
    except OverflowError:
        return None
    if not isfinite(total):
        return None
    rounded = round(total, 6)
    return 0.0 if rounded == 0 else rounded
