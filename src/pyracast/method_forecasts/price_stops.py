from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from itertools import batched
from math import isfinite

from django.db import connection

from pyracast.db import read_snapshot
from pyracast.plants.models import Plant
from pyracast.solar import daylight_window

from .price_stop_inputs import HOUR, Inputs, Meter, Payment, Prices, histories, inputs, prices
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


def _term(data: Inputs, day: Delivery) -> Payment:
    term = next(
        (p for p in data.terms if p.effective <= day.day and (not p.until or day.day < p.until)),
        None,
    )
    if not term or day.configuration_id not in {c.pk for c in data.configurations}:
        raise ValueError("Stale forecast site, meter or basis")
    return term


def _preview(
    data: Inputs,
    term: Payment,
    history: History,
    day: Delivery,
    ptf: Prices,
    as_of: datetime,
    mode: Mode,
) -> Preview:
    evidence = history.through(day.day - LAG, term.start)
    decision = decide(evidence, term.pay, mode, ptf.bounds)
    ac = data.ac(day.day)
    if not ptf.hours and decision.limit is not None:
        decision = Decision(None, "no complete final price day")
    if decision.limit is not None and not ac:
        decision = Decision(None, "no panel-only inverter capacity")
    changes = []
    result: list[Interval] = []
    if decision.limit is not None and ac:
        site = data.configurations[-1]
        light = (
            daylight_window(day.day, site.timezone, site.latitude, site.longitude).windows
            if isinstance(mode, Limit)
            else ()
        )
        for hour, (rows, price) in enumerate(
            zip(
                batched(day.intervals, len(day.intervals) // 24, strict=True),
                ptf.hours,
                strict=True,
            )
        ):
            updated, change = adjust(
                rows,
                hour,
                price.value,
                data.sun(price.start),
                ac,
                mode,
                decision,
                daylight=any(
                    start < price.start + HOUR and end > price.start for start, end in light
                ),
            )
            result.extend(updated)
            if change:
                changes.append(change)
        if not changes:
            decision = Decision(decision.limit, "no eligible forecast hour")
    return Preview(
        day,
        as_of,
        mode,
        data.meter,
        ac,
        term,
        evidence,
        ptf,
        decision,
        tuple(changes),
        tuple(result) if changes else day.intervals,
    )


DEFAULT = Auto()


def price_stop_forecasts(
    plant: Plant, days: Sequence[Delivery], *, as_of: datetime, mode: Mode = DEFAULT
) -> tuple[Preview, ...]:
    """Preview original post-outage figures in input order. As-of is not a filing receipt."""
    if as_of.utcoffset() is None or any(d.plant_id != plant.pk for d in days):
        raise ValueError("Expected an aware cutoff and one scoped plant")
    if not days:
        return ()
    if not connection.in_atomic_block:
        with read_snapshot():
            return price_stop_forecasts(plant, days, as_of=as_of, mode=mode)
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT current_setting('transaction_isolation'), "
            "current_setting('transaction_read_only')"
        )
        if cursor.fetchone() != ("repeatable read", "on"):
            raise ValueError("Price previews require a read snapshot")
    data = inputs(plant, as_of)
    terms = {d.day: _term(data, d) for d in days}
    active = {
        day: term.start
        for day, term in terms.items()
        if not isinstance(mode, Off) and term.pay in (Pay.MARKET, Pay.UNKNOWN)
    }
    first = min(active.values(), default=min(terms))
    ptf = prices(min(first, min(terms)), set(terms), as_of)
    streams = histories(data, ptf, first, {d - LAG for d in active}, as_of) if active else {}
    result = {
        i: _preview(
            data, terms[d.day], streams.get(d.day - LAG) or History(()), d, ptf[d.day], as_of, mode
        )
        for i, d in sorted(enumerate(days), key=lambda item: item[1].day)
    }
    return tuple(result[i] for i in range(len(days)))
