"""On which days a plant would be called at a low price, whatever the prices of those days are.

The forecasts ask for it, so nothing here may need the register of market rules."""

from collections.abc import Collection, Mapping
from datetime import date, datetime
from math import isfinite

from pyracast.plants.models import Plant

from .price_stop_inputs import (
    Inputs,
    Payment,
    Prices,
    StaleSiteError,
    inputs,
    prices,
    reading_groups,
)
from .price_stop_rule import (
    LAG,
    STARTS_ON,
    Auto,
    Bounds,
    Decision,
    Evidence,
    History,
    Mode,
    Off,
    Pay,
    decide,
)

DEFAULT = Auto()


def term_on(data: Inputs, day: date) -> Payment | None:
    return next(
        (p for p in data.terms if p.effective <= day and (not p.until or day < p.until)), None
    )


def is_market_paid(term: Payment) -> bool:
    """By the plant's own record; the public support register can only speak against it."""
    return term.firm == Pay.MARKET and term.pay in (Pay.MARKET, Pay.UNKNOWN)


def decision_on(
    day: date, data: Inputs, term: Payment, evidence: Evidence, mode: Mode, bounds: Bounds | None
) -> Decision:
    starts = day >= STARTS_ON and is_market_paid(term)
    decision = decide(evidence, term.pay, mode, bounds, starts=starts)
    ac = data.ac(day)
    if decision.limit is not None and (not ac or not isfinite(ac) or ac <= 0):
        return Decision(None, "no panel-only capacity")
    return decision


def learned_before(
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


def days_with_limit(plant: Plant, days: Collection[date], *, as_of: datetime) -> frozenset[date]:
    """The days on which the plant would be called at a low price, whatever their prices are."""
    try:
        data = inputs(plant, as_of)
    except StaleSiteError:
        return frozenset()
    terms = {day: term for day in days if (term := term_on(data, day)) and is_market_paid(term)}
    if not terms:
        return frozenset()
    _, learned = learned_before(data, terms, as_of, DEFAULT)
    return frozenset(
        day
        for day, evidence in learned.items()
        if decision_on(day, data, terms[day], evidence, DEFAULT, None).limit is not None
    )
