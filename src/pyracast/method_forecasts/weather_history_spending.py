from datetime import UTC, date, datetime, timedelta

from pyracast.hosted_weather.models import WeatherHistoryAllowance, WeatherHistoryHold

# Final admission under the allowance lock sets the charge month; the guard allows for clock skew.
MONTH_END_GUARD = timedelta(seconds=60)


def month_start(now: datetime) -> date:
    return now.astimezone(UTC).date().replace(day=1)


def next_month_start(now: datetime) -> datetime:
    month = month_start(now)
    year, index = divmod(month.year * 12 + month.month, 12)
    return datetime(year, index + 1, 1, tzinfo=UTC)


def in_month_end_guard(now: datetime) -> bool:
    return next_month_start(now) - now <= MONTH_END_GUARD


def allowance_used(now: datetime) -> int:
    return (
        WeatherHistoryAllowance.objects.filter(month=month_start(now))
        .values_list("calls", flat=True)
        .first()
        or 0
    )


def history_hold() -> WeatherHistoryHold:
    return WeatherHistoryHold.objects.get(pk=1)


def hold_blocks(hold: WeatherHistoryHold, now: datetime) -> bool:
    return hold.access_refused or (hold.until is not None and hold.until > now)
