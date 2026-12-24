from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from pyracast.regions.zones import ISTANBUL_ZONE

ZONE = ZoneInfo(ISTANBUL_ZONE)
TIME_TO_STOP = timedelta(minutes=5)
WORKDAY_TIME = time(10, 0)
# The worker that sends these mails also makes the morning forecast.
MORNING_START, MORNING_END = time(8, 0), time(9, 45)
# Month and day; the religious holidays move each year and are not known here.
FIXED_HOLIDAYS = frozenset({(1, 1), (4, 23), (5, 1), (5, 19), (7, 15), (8, 30), (10, 29)})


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


def workday_after(day: date, count: int = 1) -> date:
    while count:
        day += timedelta(days=1)
        if day.weekday() < 5 and (day.month, day.day) not in FIXED_HOLIDAYS:
            count -= 1
    return day


def next_workday(now: datetime) -> datetime:
    return datetime.combine(workday_after(local(now).date()), WORKDAY_TIME, ZONE)


def day_start(moment: datetime) -> datetime:
    return local(moment).replace(hour=0, minute=0, second=0, microsecond=0)


def same_day(one: datetime, other: datetime) -> bool:
    return local(one).date() == local(other).date()
