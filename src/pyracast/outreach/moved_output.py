"""Whether a month's output stands an hour early or late beside the plan and our forecast."""

from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from decimal import Decimal

from pyracast.outreach.figures import Errors, Hour
from pyracast.plants.compared_hours import as_decimal

_HOUR = timedelta(hours=1)
# A clock that changed inside the month shows on the days of one side only. Fewer days or a smaller
# margin also come from passing clouds.
_DAYS_IN_A_ROW = 5
_CLEARLY_NEARER = Decimal("0.85")


@dataclass(frozen=True, slots=True)
class _Compared:
    """The errors over the same hours, of the output as read and of the output moved by an hour."""

    read: Errors
    moved: Errors

    def nearer_when_moved(self, share: Decimal = Decimal(1)) -> bool:
        return self.moved.plan < share * self.read.plan and self.moved.ours < share * self.read.ours


def stands_an_hour_off(hours: Sequence[Hour], output: Mapping[datetime, float]) -> bool:
    """Plan and forecast follow the sun: output nearer to both once moved has a wrong clock."""
    return any(_nearer_when_moved(hours, output, move) for move in (-_HOUR, _HOUR))


def _nearer_when_moved(
    hours: Iterable[Hour], output: Mapping[datetime, float], move: timedelta
) -> bool:
    by_day: defaultdict[date, list[_Compared]] = defaultdict(list)
    for hour in hours:
        if (beside := output.get(hour.start + move)) is None:
            continue
        read, moved = hour.errors, replace(hour, production=as_decimal(beside)).errors
        if read is not None and moved is not None:
            by_day[hour.day].append(_Compared(read, moved))
    days = [_total(compared) for compared in by_day.values()]
    return _total(days).nearer_when_moved() or any(
        _total(days[first : first + _DAYS_IN_A_ROW]).nearer_when_moved(_CLEARLY_NEARER)
        for first in range(len(days) - _DAYS_IN_A_ROW + 1)
    )


def _total(parts: Sequence[_Compared]) -> _Compared:
    return _Compared(
        sum((part.read for part in parts), Errors()), sum((part.moved for part in parts), Errors())
    )
