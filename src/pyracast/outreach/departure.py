from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from pyracast.regions.zones import ISTANBUL_ZONE
from pyracast.settlement_calendar import (
    FIXED_HOLIDAYS,
    holidays_entered,
    is_settlement_workday,
)

ZONE = ZoneInfo(ISTANBUL_ZONE)
TIME_TO_STOP = timedelta(minutes=5)
WORKDAY_TIME = time(10, 0)
# The worker that sends these mails also makes the morning forecast.
MORNING_START, MORNING_END = time(8, 0), time(9, 45)


def local(moment: datetime) -> datetime:
    return moment.astimezone(ZONE)


def after_the_morning(moment: datetime) -> datetime:
    clock = local(moment)
    if MORNING_START <= clock.time() < MORNING_END:
        return clock.replace(
            hour=MORNING_END.hour, minute=MORNING_END.minute, second=0, microsecond=0
        )
    return clock


def in_the_morning(moment: datetime) -> bool:
    return MORNING_START <= local(moment).time() < MORNING_END


def soon(now: datetime) -> datetime:
    return after_the_morning(now + TIME_TO_STOP)


def is_workday(day: date) -> bool:
    if holidays_entered(day.year):
        return is_settlement_workday(day)
    # An offer that ends in such a year must not stop the console, which asks for the year.
    return day.weekday() < 5 and (day.month, day.day) not in FIXED_HOLIDAYS


def _workday(day: date, count: int, step: timedelta) -> date:
    while count:
        day += step
        if is_workday(day):
            count -= 1
    return day


def workday_after(day: date, count: int = 1) -> date:
    return _workday(day, count, timedelta(days=1))


def workday_before(day: date, count: int = 1) -> date:
    return _workday(day, count, timedelta(days=-1))


def may_be_last(day: date) -> bool:
    """Somebody must be here on the day of a last forecast email and on the two after it."""
    return all(is_workday(day + timedelta(days=n)) for n in range(3))


def last_day_from(day: date) -> date:
    while not may_be_last(day):
        day += timedelta(days=1)
    return day


def year_without_holidays(today: date) -> int | None:
    """This year or the next, which offers reach, if its religious holidays are not entered."""
    years = (today.year, today.year + 1)
    return next((year for year in years if not holidays_entered(year)), None)


def next_workday(now: datetime) -> datetime:
    return datetime.combine(workday_after(local(now).date()), WORKDAY_TIME, ZONE)


def day_start(moment: datetime) -> datetime:
    return local(moment).replace(hour=0, minute=0, second=0, microsecond=0)


def same_day(one: datetime, other: datetime) -> bool:
    return local(one).date() == local(other).date()
