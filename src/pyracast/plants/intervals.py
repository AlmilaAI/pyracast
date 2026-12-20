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
EDITABLE_INTERVAL_MINUTES = (30, 60)
FORECAST_INTERVAL_MINUTES = (15, 60)
DEFAULT_FORECAST_INTERVAL_MINUTES = 60


def require_forecast_interval(resolution_minutes: int) -> int:
    if isinstance(resolution_minutes, bool) or resolution_minutes not in FORECAST_INTERVAL_MINUTES:
        raise ValueError("Resolution must be 15 or 60 minutes")
    return resolution_minutes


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


def aligned(start: datetime, end: datetime, zone: ZoneInfo, allowed: tuple[int, ...]) -> bool:
    return end - start in {timedelta(minutes=n) for n in allowed} and all(
        stamp.astimezone(zone).minute % min(allowed) == 0
        and not (stamp.second or stamp.microsecond)
        for stamp in (start, end)
    )


def validate_interval_bounds(
    start: datetime,
    end: datetime,
    zone: ZoneInfo,
    *,
    allowed_minutes: tuple[int, ...] = EDITABLE_INTERVAL_MINUTES,
    now: datetime | None = None,
) -> tuple[datetime, datetime]:
    if start.utcoffset() is None or end.utcoffset() is None:
        raise ValidationError(UNEXPECTED)
    start, end = start.astimezone(UTC), end.astimezone(UTC)
    if end - start not in {timedelta(minutes=n) for n in allowed_minutes} or (now and end > now):
        raise ValidationError(
            gettext("Enter values only for half hours or hours that have already ended.")
        )
    if not aligned(start, end, zone, allowed_minutes):
        raise ValidationError(
            gettext("Start and end each value on the hour or half hour in plant time.")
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
    return total if isfinite(total) else None
