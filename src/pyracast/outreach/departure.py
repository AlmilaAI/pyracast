from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from pyracast.regions.zones import ISTANBUL_ZONE

ZONE = ZoneInfo(ISTANBUL_ZONE)
TIME_TO_STOP = timedelta(minutes=5)
WORKDAY_TIME = time(10, 0)
# The worker that sends these mails also makes the morning forecast.
MORNING_START, MORNING_END = time(8, 0), time(9, 45)
# Month and day.
FIXED_HOLIDAYS = frozenset({(1, 1), (4, 23), (5, 1), (5, 19), (7, 15), (8, 30), (10, 29)})
# They move each year; a year is entered here by hand and the console asks for it in December.
RELIGIOUS_HOLIDAYS = {
    2027: frozenset({(3, 9), (3, 10), (3, 11), (5, 16), (5, 17), (5, 18), (5, 19)}),
}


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
    holidays = FIXED_HOLIDAYS | RELIGIOUS_HOLIDAYS.get(day.year, frozenset())
    return day.weekday() < 5 and (day.month, day.day) not in holidays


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
    """This year, or from 1 December the next one, if nobody has entered its religious holidays."""
    year = (today + timedelta(days=31)).year
    return None if year in RELIGIOUS_HOLIDAYS else year


def next_workday(now: datetime) -> datetime:
    return datetime.combine(workday_after(local(now).date()), WORKDAY_TIME, ZONE)


def day_start(moment: datetime) -> datetime:
    return local(moment).replace(hour=0, minute=0, second=0, microsecond=0)


def same_day(one: datetime, other: datetime) -> bool:
    return local(one).date() == local(other).date()
