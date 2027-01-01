from collections.abc import Collection, Mapping
from datetime import date, datetime
from math import isfinite

from pyracast.market_rules.grid_fees import fee_at
from pyracast.plants.models import Plant
from pyracast.plants.plan_source import plan_submission_deadline

from .price_stop_inputs import (
    Choice,
    Inputs,
    Payment,
    Prices,
    StaleSiteError,
    inputs,
    is_market_paid,
    learning_cap,
    midnight,
    prices,
    reading_groups,
    with_past_fees,
)
from .price_stop_rule import (
    LAG,
    STARTS_ON,
    Auto,
    Decision,
    Evidence,
    History,
    Limit,
    Mode,
    Pay,
    decide,
)

DEFAULT = Auto()


def expects_stops(mode: Mode, paid_by_market: bool | None) -> bool:
    """Whether the system enters stops for the price at all."""
    return isinstance(mode, Limit) or (isinstance(mode, Auto) and paid_by_market is True)


def mode_on(data: Inputs, day: date) -> Mode:
    """By what the firm had chosen when the day began."""
    return _mode(data.choice_before(midnight(day)))


def mode_at_filing(data: Inputs, day: date) -> Mode:
    """By what the firm had chosen when the plan of the day could still be filed."""
    return _mode(data.choice_before(plan_submission_deadline(day)))


def _mode(choice: Choice | None) -> Mode:
    return DEFAULT if choice is None else choice.mode


def term_on(data: Inputs, day: date) -> Payment | None:
    return next(
        (p for p in data.terms if p.effective <= day and (not p.until or day < p.until)), None
    )


def decision_on(day: date, data: Inputs, term: Payment, evidence: Evidence, mode: Mode) -> Decision:
    fees = data.register.fees(day)
    starts = (day >= STARTS_ON or bool(fees)) and is_market_paid(term)
    decision = decide(
        evidence,
        term.pay,
        mode,
        starts=starts,
        fee=fee_at(fees, term.grid_level),
        cap=learning_cap(fees),
    )
    if isinstance(mode, Limit):
        return decision
    ac = data.ac(day)
    if decision.limit is not None and (not ac or not isfinite(ac) or ac <= 0):
        return Decision(None, "no panel-only capacity")
    return decision


def learned_before(
    data: Inputs, terms: Mapping[date, Payment], as_of: datetime, modes: Mapping[date, Mode]
) -> tuple[Mapping[date, Prices], dict[date, Evidence]]:
    """What the plant did through two days before each day where that decides, and the prices."""
    active = {
        day: term.start
        for day, term in terms.items()
        if isinstance(modes[day], Auto) and term.pay in (Pay.MARKET, Pay.UNKNOWN)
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
    modes = {day: mode_on(data, day) for day in days}
    stated = frozenset(day for day, mode in modes.items() if isinstance(mode, Limit))
    terms = {
        day: term
        for day, mode in modes.items()
        if isinstance(mode, Auto) and (term := term_on(data, day)) and is_market_paid(term)
    }
    if not terms:
        return stated
    data = with_past_fees(plant, data, terms, as_of)
    _, learned = learned_before(data, terms, as_of, dict.fromkeys(terms, DEFAULT))
    return stated | {
        day
        for day, evidence in learned.items()
        if decision_on(day, data, terms[day], evidence, DEFAULT).limit is not None
    }
