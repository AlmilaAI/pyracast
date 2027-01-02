import logging
from collections.abc import Collection, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import date, datetime
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from itertools import zip_longest
from typing import Any

from django.db import connection, transaction

from pyracast.background.failures import log_failure
from pyracast.db import read_snapshot
from pyracast.epias import TIMEZONE
from pyracast.market_rules.register import Entry, on_day, timeline
from pyracast.plants.models import Plant, SellerKind
from pyracast.plants.offer import TICK, HourlyOffer, Sale, SaleCurve
from pyracast.plants.plan_source import MarketGate, gate_window
from pyracast.plants.regime import paid_market_price, plant_regime, with_latest_regime
from pyracast.solar import daylight_window

from .price_stop_inputs import (
    DAY,
    HOUR,
    Inputs,
    Meter,
    Payment,
    Price,
    Prices,
    Register,
    inputs,
    is_market_paid,
    prices,
    prices_before_filing,
    reading_groups,
    with_past_fees,
)
from .price_stop_limits import (
    decision_on,
    expects_stops,
    learned_before,
    mode_at_filing,
    mode_on,
    term_on,
)
from .price_stop_rule import (
    LAG,
    OFFERS_FROM,
    Auto,
    Basis,
    Decision,
    Evidence,
    History,
    Limit,
    Mode,
    Off,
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
    # The first day after it on which the plant's pay and the firm's choice let no stop be expected.
    until: date | None


def stops_until(data: Inputs, day: date, as_of: datetime) -> date | None:
    """The first day, not before what held on this one, from which no stop is expected. A gap that
    is over by the day after `as_of` does not count: the plant is called again."""
    tomorrow = as_of.astimezone(TIMEZONE).date() + DAY
    entered = {row.entered_at.astimezone(TIMEZONE).date() + DAY for row in data.choices}
    starts = sorted({term.effective for term in data.terms} | entered)
    ends: date | None = None
    for start, following in zip_longest(starts, starts[1:]):
        if following is not None and following <= day:
            continue
        term = term_on(data, start)
        if not expects_stops(mode_on(data, start), term is not None and is_market_paid(term)):
            ends = ends or start
        elif ends is None or start <= tomorrow:
            ends = None
        else:
            break
    return ends


def _bounds(lines: dict[str, list[Entry]], day: date) -> tuple[Decimal, Decimal] | None:
    rates = on_day(lines, day)
    low, high = "market.priceFloor", "market.priceCeiling"
    if not all(k in rates and rates[k].decision.is_final for k in (low, high)):
        return None
    a, b = rates[low].values[low], rates[high].values[high]
    return (a, b) if isinstance(a, Decimal) and isinstance(b, Decimal) and a < b else None


def _lawful(ptf: Mapping[date, Prices], entries: list[Entry]) -> dict[date, Prices]:
    """No price of a day on which one lies outside what the market rules allow."""
    lines = timeline(entries)
    found = {}
    for day, known in ptf.items():
        bounds = _bounds(lines, day)
        allowed = bounds is None or all(
            bounds[0] <= price.value <= bounds[1] for price in known.hours
        )
        found[day] = known if allowed else Prices()
    return found


def _call(
    data: Inputs,
    term: Payment,
    evidence: Evidence,
    day: date,
    ptf: Prices,
    as_of: datetime,
    mode: Mode,
) -> Call:
    decision = decision_on(day, data, term, evidence, mode)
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
        stops_until(data, day, as_of),
    )


def _calls(
    data: Inputs, terms: Mapping[date, Payment], as_of: datetime, mode: Mode | None
) -> dict[date, Call]:
    modes = {day: mode or mode_on(data, day) for day in terms}
    known, learned = learned_before(data, terms, as_of, modes)
    ptf = _lawful({day: known[day] for day in terms}, data.register.entries)
    return {
        day: _call(data, terms[day], evidence, day, ptf[day], as_of, modes[day])
        for day, evidence in learned.items()
    }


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
    plant: Plant, days: Collection[date], *, as_of: datetime, mode: Mode | None = None
) -> dict[date, Call]:
    """The limit and the called hours of each day, as the records of `as_of` tell them, by the
    firm's own limit where it holds unless another `mode` is asked for.

    What the plant did counts through two days before each day. A day before the present meter,
    basis and location has no answer.
    """
    with _snapshot():
        data = inputs(plant, as_of)
        terms = {day: term for day in days if (term := term_on(data, day)) is not None}
        return _calls(data, terms, as_of, mode) if terms else {}


@dataclass(frozen=True, slots=True)
class PastStops:
    """The stops for the price of past days by the rule: `told` with what was known the afternoon
    before, also of the firm's choice, `seen` with the readings of the day too and only where the
    plant stood."""

    told: Mapping[date, Call]
    seen: Mapping[date, Call]
    data: Inputs


def past_price_stops(plant: Plant, last: date, *, as_of: datetime) -> PastStops:
    """The days through `last` on which the market paid the plant or its firm's own limit held,
    from its present meter on."""
    with _snapshot():
        data = inputs(plant, as_of)
        first = data.terms[0].effective
        days = (first + offset * DAY for offset in range((last - first).days + 1))
        terms = {
            day: term
            for day in days
            if (term := term_on(data, day))
            and (is_market_paid(term) or isinstance(mode_on(data, day), Limit))
        }
        told: dict[date, Call] = {}
        seen: dict[date, Call] = {}
        if not terms:
            return PastStops(told, seen, data)
        data = with_past_fees(plant, data, terms, as_of)
        begun = min(term.start for term in terms.values())
        ptf = prices(begun, set(terms), as_of)
        entries = data.register.entries
        final = _lawful({day: ptf[day] for day in terms}, entries)
        in_time = _lawful(prices_before_filing({day: ptf[day] for day in terms}), entries)
        dates = {date for day in terms for date in (day - LAG, day)}
        for group, readings in reading_groups(data, ptf, begun, dates, as_of):
            rows = list(readings)
            stood = {(row.day, row.hour) for row in rows if row.stood}
            before, through = History(rows), History(rows)
            for day in group:
                if term := terms.get(after := day + LAG):
                    evidence = before.through(day, term.start)
                    # One choice on all but the days with a late change. What the firm took back
                    # before the day began was not told either.
                    modes = dict.fromkeys((mode_at_filing(data, after), mode_on(data, after)))
                    filed, *begins = (
                        _call(data, term, evidence, after, in_time[after], as_of, mode)
                        for mode in modes
                    )
                    for call in begins:
                        kept = tuple(price for price in filed.hours if price in call.hours)
                        filed = replace(filed, hours=kept)
                    told[after] = filed
                if term := terms.get(day):
                    evidence = through.through(day, term.start)
                    call = _call(data, term, evidence, day, final[day], as_of, mode_on(data, day))
                    seen[day] = replace(
                        call,
                        hours=tuple(
                            price
                            for price in call.hours
                            if (day, price.start.astimezone(TIMEZONE).hour) in stood
                        ),
                    )
        return PastStops(told, seen, data)


def sale_curve(decision: Decision, bounds: tuple[Decimal, Decimal] | None) -> SaleCurve | None:
    limit = decision.limit
    if limit is None or bounds is None:
        return None
    floor, ceiling = bounds
    # Only the fee permits running at equality. Adjacent ticks leave no cheaper
    # price where linear interpolation could sell even part of the hour.
    first = (
        limit.quantize(TICK, rounding=ROUND_CEILING)
        if decision.reason == Basis.FEE
        else limit.quantize(TICK, rounding=ROUND_FLOOR) + TICK
    )
    first = max(floor, first)
    levels = tuple(
        sorted(p for p in {floor, first - TICK, first, ceiling} if floor <= p <= ceiling)
    )
    return SaleCurve(first, levels)


def _offer_modes(data: Inputs, day: date, now: datetime, simulated: bool) -> tuple[Mode, ...]:
    if simulated:
        # As for past stops, keep only prices refused both at filing and at midnight.
        return tuple(dict.fromkeys((mode_at_filing(data, day), mode_on(data, day))))
    gate = gate_window(MarketGate.SALE, day).deadline
    choice = data.choice_before(min(now + datetime.resolution, gate))
    return (choice.mode if choice else Auto(),)


def _offer_dates(
    plant: Plant, days: Collection[date], simulated: Collection[date] = ()
) -> list[date]:
    regime = plant_regime(plant)
    dates = [day for day in days if day >= OFFERS_FROM or day in simulated]
    if not regime or not any(paid_market_price(regime[1], day) for day in dates):
        return []
    return dates


def day_ahead_sales(
    plant: Plant, days: Collection[date], now: datetime, simulated: Collection[date] = ()
) -> dict[date, Sale]:
    dates = _offer_dates(plant, days, simulated)
    if not dates:
        return {}
    with transaction.atomic():
        return _sales(plant, dates, now, simulated)


def _sales(
    plant: Plant, dates: Collection[date], now: datetime, simulated: Collection[date] = ()
) -> dict[date, Sale]:
    data = inputs(plant, now)
    terms: dict[date, Payment] = {}
    modes: dict[date, tuple[Mode, ...]] = {}
    for day in dates:
        term = term_on(data, day)
        if term is None or not is_market_paid(term):
            continue
        choices = _offer_modes(data, day, now, day in simulated)
        if not any(isinstance(mode, Off) for mode in choices):
            terms[day], modes[day] = term, choices
    if not terms:
        return {}
    data = replace(data, register=Register(now, simulated, sale=True))
    learning = {
        day: next((m for m in choices if isinstance(m, Auto)), choices[0])
        for day, choices in modes.items()
    }
    known, learned = learned_before(data, terms, now, learning)
    sales = {}
    for day, term in terms.items():
        bounds = _bounds(timeline(data.register.known_for(day)), day)
        curves = [
            sale_curve(decision_on(day, data, term, learned[day], mode), bounds)
            for mode in modes[day]
        ]
        if None in curves:
            continue
        curve = min((c for c in curves if c is not None), key=lambda c: c.minimum)
        final = known[day].hours
        valid = all(curve.levels[0] <= p.value <= curve.levels[-1] for p in final)
        sales[day] = Sale(
            curve,
            {p.start: p.value for p in final} if valid else {},
            term.seller == SellerKind.AGGREGATOR,
            not term.grid_level,
        )
    return sales


def _another_seller(plant: Plant, day: date) -> bool:
    others = (
        Plant.objects.active().filter(region__tenant_id=plant.region.tenant_id).exclude(pk=plant.pk)
    )
    return any(
        paid_market_price(regime[1], day)
        for other in with_latest_regime(others).only("pk")
        if (regime := plant_regime(other))
    )


@contextmanager
def _optional_offer(plant: Plant) -> Iterator[None]:
    try:
        yield
    except Exception as error:
        log_failure(logging.getLogger(__name__), "hourly_offer_failed", error, plant_id=plant.pk)


def comparison_sales(
    plant: Plant, days: Collection[date], now: datetime, simulated: Collection[date]
) -> dict[date, Sale]:
    sales: dict[date, Sale] = {}
    with _optional_offer(plant):
        sales = day_ahead_sales(plant, days, now, simulated)
    return sales


def safe_hourly_offer(
    plant: Plant, day: date, now: datetime, result: Mapping[str, Any], *, mail: bool = False
) -> HourlyOffer | None:
    window = gate_window(MarketGate.SALE, day)
    if not window.window_start <= now < window.deadline:
        return None
    with _optional_offer(plant):
        if not _offer_dates(plant, (day,)):
            return None
        with transaction.atomic():
            sale = _sales(plant, (day,), now).get(day)
            if sale:
                upload = not mail and not sale.aggregated and not _another_seller(plant, day)
                return sale.curve.offer(day, result, upload=upload, grid_unknown=sale.grid_unknown)
    return None
