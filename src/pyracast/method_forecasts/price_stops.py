from collections.abc import Collection, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import date, datetime
from math import isfinite

from django.db import connection

from pyracast.db import read_snapshot
from pyracast.epias import TIMEZONE
from pyracast.plants.models import Plant
from pyracast.solar import daylight_window

from .price_stop_inputs import (
    DAY,
    HOUR,
    Inputs,
    Meter,
    Payment,
    Price,
    Prices,
    StaleSiteError,
    inputs,
    prices,
    prices_before_filing,
    reading_groups,
)
from .price_stop_rule import (
    LAG,
    Auto,
    Bounds,
    Decision,
    Evidence,
    History,
    Limit,
    Mode,
    Off,
    Pay,
    decide,
    is_called,
)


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
    # The first day after it on which the plant's pay lets no stop be expected.
    until: date | None


def _term(data: Inputs, day: date) -> Payment | None:
    return next(
        (p for p in data.terms if p.effective <= day and (not p.until or day < p.until)), None
    )


def is_market_paid(term: Payment) -> bool:
    """By the plant's own record; the public support register can only speak against it."""
    return term.firm == Pay.MARKET and term.pay in (Pay.MARKET, Pay.UNKNOWN)


def paid_until(terms: Sequence[Payment], day: date) -> date | None:
    """The first day, not before this one's term, that the market does not pay."""
    return next(
        (
            term.effective
            for term in terms
            if (term.until is None or term.until > day) and not is_market_paid(term)
        ),
        None,
    )


def _decision(
    data: Inputs, term: Payment, evidence: Evidence, day: date, mode: Mode, bounds: Bounds | None
) -> Decision:
    decision = decide(evidence, term.pay, mode, bounds)
    ac = data.ac(day)
    if decision.limit is not None and (not ac or not isfinite(ac) or ac <= 0):
        return Decision(None, "no panel-only capacity")
    return decision


def _call(
    data: Inputs,
    term: Payment,
    evidence: Evidence,
    day: date,
    ptf: Prices,
    as_of: datetime,
    mode: Mode,
) -> Call:
    decision = _decision(data, term, evidence, day, mode, ptf.bounds)
    if not ptf.hours and decision.limit is not None:
        decision = Decision(None, "no complete final price day")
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
        data.ac(day),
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
        paid_until(data.terms, day),
    )


def _learned(
    data: Inputs, terms: Mapping[date, Payment], as_of: datetime, mode: Mode
) -> tuple[Mapping[date, Prices], dict[date, Evidence]]:
    """What the plant did through two days before each day, and the prices."""
    active = {
        day: term.start
        for day, term in terms.items()
        if not isinstance(mode, Off) and term.pay in (Pay.MARKET, Pay.UNKNOWN)
    }
    first = min(active.values(), default=min(terms))
    ptf = prices(min(first, min(terms)), set(terms), as_of)
    dates = {d - LAG for d in active}
    streams = {
        day: stream
        for group, readings in (reading_groups(data, ptf, first, dates, as_of) if active else ())
        for stream in (History(readings),)
        for day in group
    }
    return ptf, {
        day: (streams.get(day - LAG) or History(())).through(day - LAG, term.start)
        for day, term in sorted(terms.items())
    }


def _calls(
    data: Inputs, terms: Mapping[date, Payment], as_of: datetime, mode: Mode
) -> dict[date, Call]:
    ptf, learned = _learned(data, terms, as_of, mode)
    return {
        day: _call(data, terms[day], evidence, day, ptf[day], as_of, mode)
        for day, evidence in learned.items()
    }


DEFAULT = Auto()


@contextmanager
def _snapshot() -> Iterator[None]:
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


def price_stop_calls(
    plant: Plant, days: Collection[date], *, as_of: datetime, mode: Mode = DEFAULT
) -> dict[date, Call]:
    """The learned limit and the called hours of each day, as the records of `as_of` tell them.

    What the plant did counts through two days before each day. A day before the present meter,
    basis and location has no answer.
    """
    with _snapshot():
        data = inputs(plant, as_of)
        terms = {day: term for day in days if (term := _term(data, day)) is not None}
        return _calls(data, terms, as_of, mode) if terms else {}


def days_with_limit(plant: Plant, days: Collection[date], *, as_of: datetime) -> frozenset[date]:
    """The days on which the plant would be called at a low price, whatever their prices are."""
    try:
        data = inputs(plant, as_of)
    except StaleSiteError:
        return frozenset()
    terms = {day: term for day in days if (term := _term(data, day)) and is_market_paid(term)}
    if not terms:
        return frozenset()
    _, learned = _learned(data, terms, as_of, DEFAULT)
    return frozenset(
        day
        for day, evidence in learned.items()
        if _decision(data, terms[day], evidence, day, DEFAULT, None).limit is not None
    )


@dataclass(frozen=True, slots=True)
class PastStops:
    """The stops for the price of past days by the rule: `told` with what was known the afternoon
    before, `seen` with the readings of the day too and only where the plant stood."""

    told: Mapping[date, Call]
    seen: Mapping[date, Call]
    terms: tuple[Payment, ...]


def past_price_stops(plant: Plant, last: date, *, as_of: datetime) -> PastStops:
    """The days through `last` on which the market paid the plant, from its present meter on."""
    with _snapshot():
        data = inputs(plant, as_of)
        first = data.terms[0].effective
        days = (first + offset * DAY for offset in range((last - first).days + 1))
        terms = {day: term for day in days if (term := _term(data, day)) and is_market_paid(term)}
        told: dict[date, Call] = {}
        seen: dict[date, Call] = {}
        if not terms:
            return PastStops(told, seen, data.terms)
        begun = min(term.start for term in terms.values())
        ptf = prices(begun, set(terms), as_of)
        in_time = prices_before_filing(ptf)
        dates = {date for day in terms for date in (day - LAG, day)}
        for group, readings in reading_groups(data, ptf, begun, dates, as_of):
            rows = list(readings)
            stood = {(row.day, row.hour) for row in rows if row.stood}
            before, through = History(rows), History(rows)
            for day in group:
                if term := terms.get(after := day + LAG):
                    evidence = before.through(day, term.start)
                    told[after] = _call(data, term, evidence, after, in_time[after], as_of, DEFAULT)
                if term := terms.get(day):
                    evidence = through.through(day, term.start)
                    call = _call(data, term, evidence, day, ptf[day], as_of, DEFAULT)
                    seen[day] = replace(
                        call,
                        hours=tuple(
                            price
                            for price in call.hours
                            if (day, price.start.astimezone(TIMEZONE).hour) in stood
                        ),
                    )
        return PastStops(told, seen, data.terms)
