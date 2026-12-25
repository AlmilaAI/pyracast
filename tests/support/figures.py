from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from pyracast.outreach.figures import Hour, Month, Origin

HOURS_A_DAY = 10
type Change = Callable[[Hour], Hour]


def as_it_is(hour: Hour) -> Hour:
    return hour


def month(
    first: date,
    ours: str = "3",
    *,
    plan: str = "4",
    days: int = 30,
    origin: Origin = Origin.RECALCULATED,
    began_inside: bool = False,
    change: Change = as_it_is,
) -> Month:
    """Ten daylight hours a day; `ours` and `plan` are the errors of each hour in MWh."""
    hours = [
        change(
            Hour(
                day=day,
                start=datetime(day.year, day.month, day.day, 5 + index, tzinfo=UTC),
                production=Decimal(20),
                plan=Decimal(20) + Decimal(plan),
                forecast=Decimal(20) - Decimal(ours),
            )
        )
        for day in (first + timedelta(days=offset) for offset in range(days))
        for index in range(HOURS_A_DAY)
    ]
    return Month(first, origin, tuple(hours), began_inside=began_inside)
