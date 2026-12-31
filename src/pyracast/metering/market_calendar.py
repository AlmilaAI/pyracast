from calendar import monthrange
from datetime import date, datetime, time, timedelta

from pyracast.collection_window import nightly_window
from pyracast.epias import TIMEZONE
from pyracast.settlement_calendar import default_settled_month

INITIAL_SETTLEMENT_MONTHS = 12
HISTORY_DAYS = 366
HORIZON_DAYS = 90
ROLLING_DAYS = 7
ROLLING_MONTHS = 3
# The market publishes a day's output on the next day (docs/MARKET.md), so one late day is no fault.
SILENT_METER_DAYS = 3
# Some plants' last evening hours never come, so a day counts as given from half of its hours on.
GIVEN_DAY_HOURS = 12
# A slot whose repairs keep failing after a request is repaired on at most this many nights, so a
# deterministic failure ends visibly; each repair job ends after three requests.
REPAIR_NIGHTS = 3
REPAIRS_PER_NIGHT = 31
# No plant produces from this hour on. The market has a day's hour 23:00 about two hours after
# midnight, so the night's first answer usually lacks just that hour.
FIRST_DARK_HOUR = 21
LAST_HOUR_PUBLISHED = time(2)
# The next day's prices become final at 14:00; the first try follows shortly after.
PRICES_FINAL = time(14, 2)
# Prices wait until the plan and meter collection due at 09:00 has ended.
PRICE_HOURS = (time(9), time(20))
PRICE_ALARM = time(15)
# From 2027 the market may publish up to 1 h 45 min late (docs/MARKET.md).
PRICE_SLIP_END = time(15, 45)
PLAN_DEADLINE = time(15, 30)
MARKET_OPENED = date(2011, 12, 1)
BALANCING_OPENED = date(2010, 1, 1)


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


def newest_settled_month(today: date) -> date:
    return default_settled_month(today)[0]


def newest_priced_day(now: datetime, final_from: time = PRICES_FINAL) -> date:
    local = now.astimezone(TIMEZONE)
    return local.date() + timedelta(days=local.time() >= final_from)


def newest_balancing_day(now: datetime, from_time: time = PRICE_HOURS[0]) -> date:
    local = now.astimezone(TIMEZONE)
    return local.date() - timedelta(days=1 if local.time() >= from_time else 2)


def recent_balancing_start(now: datetime) -> date:
    return _completed_month(now.astimezone(TIMEZONE).date(), 1)[0]


def istanbul_nightly_window(now: datetime) -> tuple[datetime, datetime] | None:
    window = nightly_window(now.astimezone(TIMEZONE).date(), TIMEZONE.key)
    return window if window and window[0] <= now < window[1] else None


def newest_due_meter_day(now: datetime) -> date:
    """Yesterday, once the night that asks for it is over."""
    today = now.astimezone(TIMEZONE).date()
    return prior_day(today, 1 if istanbul_nightly_window(now) is None else 2)


def horizon(today: date, *, settlement: bool, first: date) -> tuple[tuple[date, date], ...]:
    """The newest first. The settled months reach back a year, or to that of the `first` day."""
    if settlement:
        since = 12 * (today.year - first.year) + today.month - first.month
        return completed_months(today, max(INITIAL_SETTLEMENT_MONTHS, since))
    return tuple((day, day) for day in recent_days(today, HORIZON_DAYS))


def settled_year(today: date) -> date:
    return _completed_month(today, INITIAL_SETTLEMENT_MONTHS)[0]


def entry_floor(today: date, *, settlement: bool, first: date) -> date:
    if settlement:
        return min(max(settled_year(today), prior_day(today, HISTORY_DAYS)), first)
    return prior_day(today, HORIZON_DAYS)
