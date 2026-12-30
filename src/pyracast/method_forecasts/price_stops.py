from collections.abc import Collection, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime
from itertools import batched
from math import isfinite

from django.db import connection

from pyracast.db import read_snapshot
from pyracast.plants.models import Plant
from pyracast.solar import daylight_window

from .price_stop_inputs import (
    HOUR,
    Inputs,
    Meter,
    Payment,
    Price,
    Prices,
    histories,
    inputs,
    midnight,
    prices,
)
from .price_stop_rule import (
    LAG,
    Auto,
    Change,
    Decision,
    Evidence,
    Figure,
    History,
    Interval,
    Limit,
    Mode,
    Off,
    Pay,
    adjust,
    decide,
    is_called,
    total,
)


@dataclass(frozen=True, slots=True)
class Delivery:
    """One Istanbul day in start order from midnight, including missing intervals."""

    day: date
    plant_id: int
    configuration_id: int
    issue_id: int
    version_id: int | None
    intervals: Figure

    def __post_init__(self) -> None:
        if len(self.intervals) not in (24, 96) or any(
            row.mwh is not None and (not isfinite(row.mwh) or row.mwh < 0) for row in self.intervals
        ):
            raise ValueError("Expected a complete grid of nonnegative or missing MWh")


@dataclass(frozen=True, slots=True)
class Preview:
    delivery: Delivery
    as_of: datetime
    mode: Mode
    meter: Meter
    ac_mw: float | None
    payment: Payment
    evidence: Evidence
    prices: Prices
    decision: Decision
    changes: tuple[Change, ...]
    effective: Figure

    @property
    def original(self) -> Figure:
        return self.delivery.intervals

    @property
    def total_mwh(self) -> float | None:
        return total(self.effective)


@dataclass(frozen=True, slots=True)
class Call:
    """The hours of one Istanbul day in which the plant is expected to stand for the price,
    whatever its forecast says."""

    day: date
    as_of: datetime
    meter: Meter
    ac_mw: float | None
    payment: Payment
    evidence: Evidence
    prices: Prices
    decision: Decision
    hours: tuple[Price, ...]


def _term(data: Inputs, day: date) -> Payment | None:
    return next(
        (p for p in data.terms if p.effective <= day and (not p.until or day < p.until)), None
    )


def _call(
    data: Inputs,
    term: Payment,
    history: History,
    day: date,
    ptf: Prices,
    as_of: datetime,
    mode: Mode,
) -> Call:
    evidence = history.through(day - LAG, term.start)
    decision = decide(evidence, term.pay, mode, ptf.bounds)
    ac = data.ac(day)
    if not ptf.hours and decision.limit is not None:
        decision = Decision(None, "no complete final price day")
    if decision.limit is not None and (not ac or not isfinite(ac) or ac <= 0):
        decision = Decision(None, "no panel-only inverter capacity")
    site = data.configurations[-1]
    light = (
        daylight_window(day, site.timezone, site.latitude, site.longitude).windows
        if isinstance(mode, Limit) and decision.limit is not None
        else ()
    )
    return Call(
        day,
        as_of,
        data.meter,
        ac,
        term,
        evidence,
        ptf,
        decision,
        tuple(
            price
            for price in ptf.hours
            if decision.limit is not None
            and is_called(
                price.value,
                data.sun(price.start),
                mode,
                decision,
                daylight=any(
                    start < price.start + HOUR and end > price.start for start, end in light
                ),
            )
        ),
    )


def _calls(
    data: Inputs, terms: Mapping[date, Payment], as_of: datetime, mode: Mode
) -> dict[date, Call]:
    active = {
        day: term.start
        for day, term in terms.items()
        if not isinstance(mode, Off) and term.pay in (Pay.MARKET, Pay.UNKNOWN)
    }
    first = min(active.values(), default=min(terms))
    ptf = prices(min(first, min(terms)), set(terms), as_of)
    streams = histories(data, ptf, first, {d - LAG for d in active}, as_of) if active else {}
    return {
        day: _call(
            data, terms[day], streams.get(day - LAG) or History(()), day, ptf[day], as_of, mode
        )
        for day in sorted(terms)
    }


def _preview(call: Call, day: Delivery, mode: Mode) -> Preview:
    called = {price.start: price for price in call.hours}
    changes = []
    result: list[Interval] = []
    rows_an_hour = batched(day.intervals, len(day.intervals) // 24, strict=True)
    for hour, rows in enumerate(rows_an_hour):
        price = called.get(midnight(day.day) + hour * HOUR)
        updated, change = (
            (rows, None)
            if price is None or call.ac_mw is None
            else adjust(rows, hour, price.value, call.ac_mw, mode)
        )
        result.extend(updated)
        if change:
            changes.append(change)
    decision = call.decision
    if decision.limit is not None and not changes:
        decision = Decision(decision.limit, "no eligible forecast hour")
    return Preview(
        day,
        call.as_of,
        mode,
        call.meter,
        call.ac_mw,
        call.payment,
        call.evidence,
        call.prices,
        decision,
        tuple(changes),
        tuple(result) if changes else day.intervals,
    )


DEFAULT = Auto()


@contextmanager
def _snapshot(as_of: datetime) -> Iterator[None]:
    if as_of.utcoffset() is None:
        raise ValueError("Expected an aware cutoff")
    if not connection.in_atomic_block:
        with read_snapshot():
            yield
        return
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT current_setting('transaction_isolation'), "
            "current_setting('transaction_read_only')"
        )
        if cursor.fetchone() != ("repeatable read", "on"):
            raise ValueError("Price stops require a read snapshot")
    yield


def price_stop_calls(plant: Plant, days: Collection[date], *, as_of: datetime) -> dict[date, Call]:
    """The learned limit and the called hours of each day, as the records of `as_of` tell them.

    What the plant did counts through two days before each day. A day before the present meter,
    basis and location has no answer.
    """
    with _snapshot(as_of):
        data = inputs(plant, as_of)
        terms = {day: term for day in days if (term := _term(data, day)) is not None}
        return _calls(data, terms, as_of, DEFAULT) if terms else {}


def price_stop_forecasts(
    plant: Plant, days: Sequence[Delivery], *, as_of: datetime, mode: Mode = DEFAULT
) -> tuple[Preview, ...]:
    """Preview original post-outage figures in input order. As-of is not a filing receipt."""
    if as_of.utcoffset() is None or any(d.plant_id != plant.pk for d in days):
        raise ValueError("Expected an aware cutoff and one scoped plant")
    if not days:
        return ()
    with _snapshot(as_of):
        data = inputs(plant, as_of)
        known = {c.pk for c in data.configurations}
        terms = {}
        for row in days:
            term = _term(data, row.day)
            if term is None or row.configuration_id not in known:
                raise ValueError("Stale forecast site, meter or basis")
            terms[row.day] = term
        calls = _calls(data, terms, as_of, mode)
    return tuple(_preview(calls[row.day], row, mode) for row in days)
