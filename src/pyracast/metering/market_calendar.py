from calendar import monthrange
from datetime import date, timedelta

INITIAL_SETTLEMENT_MONTHS = 12
HISTORY_DAYS = 366
HORIZON_DAYS = 90
ROLLING_DAYS = 7
ROLLING_MONTHS = 3
# A slot whose repairs keep failing after a request is repaired on at most this many nights, so a
# deterministic failure ends visibly; each repair job ends after three requests.
REPAIR_NIGHTS = 3
REPAIRS_PER_NIGHT = 31


def prior_day(today: date, offset: int) -> date:
    return today - timedelta(days=offset)


def recent_days(today: date, count: int) -> tuple[date, ...]:
    return tuple(prior_day(today, offset) for offset in range(1, count + 1))


def calendar_month(day: date) -> tuple[date, date]:
    return day.replace(day=1), day.replace(day=monthrange(day.year, day.month)[1])


def _completed_month(today: date, offset: int) -> tuple[date, date]:
    year, month_index = divmod(today.year * 12 + today.month - 1 - offset, 12)
    return calendar_month(date(year, month_index + 1, 1))


def completed_months(today: date, count: int) -> tuple[tuple[date, date], ...]:
    return tuple(_completed_month(today, offset) for offset in range(1, count + 1))
