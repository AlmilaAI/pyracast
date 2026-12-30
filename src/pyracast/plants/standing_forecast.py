"""Which forecast stood when a market decision closed: by the clock alone, never by its result."""

from collections.abc import Callable, Iterable, Iterator, Mapping
from datetime import date, datetime, timedelta
from typing import Literal, Protocol, get_args

from pyracast.epias import TIMEZONE as MARKET_ZONE
from pyracast.plants.plan_source import MarketGate, gate_window

# From the start of a delivery hour to the moment after which its decision cannot change.
type Gate = Callable[[datetime], datetime]
# In the order in which they close.
type MarketChoice = Literal["sale", "plan", "intraday"]
MARKET_CHOICES: tuple[MarketChoice, ...] = get_args(MarketChoice.__value__)

INTRADAY_LEAD = timedelta(minutes=60)


class Round(Protocol):
    @property
    def target_date(self) -> date: ...

    @property
    def reference_at(self) -> datetime: ...

    @property
    def issued_at(self) -> datetime: ...


def _day_ahead(gate: MarketGate) -> Callable[[date], Gate]:
    def of_day(day: date) -> Gate:
        deadline = gate_window(gate, day).deadline
        return lambda _hour: deadline

    return of_day


GATES: Mapping[MarketChoice, Callable[[date], Gate]] = {
    "sale": _day_ahead(MarketGate.SALE),
    "plan": _day_ahead(MarketGate.PLAN),
    "intraday": lambda _day: lambda hour: hour - INTRADAY_LEAD,
}


def rounds_before[R: Round](newest_first: Iterable[R], closes: datetime) -> Iterator[R]:
    """What customers could already open when the gate closed; at the gate itself is too late. A
    round from before the day ahead of delivery never stands in for a missing one."""
    return (
        row
        for row in newest_first
        if row.issued_at < closes
        and row.reference_at.astimezone(MARKET_ZONE).date() >= row.target_date - timedelta(days=1)
    )
