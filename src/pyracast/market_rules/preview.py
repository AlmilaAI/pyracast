from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal

from pyracast.epias import TIMEZONE
from pyracast.error_cost import (
    DeviationTerms,
    Direction,
    HourPrices,
    ImbalanceTerms,
    PriceSteps,
    deviation_amount,
    imbalance_amount,
)
from pyracast.market_rules.register import Entry
from pyracast.metering.market_price_models import MarketPrice, PriceSeries, SystemDirection


@dataclass(frozen=True)
class Effect:
    month: date
    hours: int
    changed: int
    before: tuple[Decimal, Decimal]
    after: tuple[Decimal, Decimal]


def month_prices(month: date, until: date) -> list[HourPrices]:
    start = datetime.combine(month, time(), TIMEZONE)
    stop = datetime.combine(until, time(), TIMEZONE)
    prices = {
        (row.series, row.starts_at): row.price
        for row in MarketPrice.objects.filter(starts_at__gte=start, starts_at__lt=stop)
        .order_by("series", "starts_at", "-publication")
        .distinct("series", "starts_at")
    }
    directions = {
        row.starts_at: row.direction
        for row in SystemDirection.objects.filter(starts_at__gte=start, starts_at__lt=stop)
        .order_by("starts_at", "-publication")
        .distinct("starts_at")
    }
    result = []
    for offset in range((until - month).days * 24):
        hour = start + timedelta(hours=offset)
        ptf = prices.get((PriceSeries.DAY_AHEAD, hour))
        smf = prices.get((PriceSeries.SYSTEM_MARGINAL, hour))
        direction = directions.get(hour)
        if ptf is None or smf is None or direction is None:
            return []
        result.append(HourPrices(ptf, smf, Direction(direction)))
    return result


def example(rates: dict[str, Entry], prices: HourPrices, group: str) -> tuple[Decimal, Decimal]:
    def number(code: str) -> Decimal:
        value = rates[code].values[code]
        if not isinstance(value, Decimal):
            raise ValueError(code)
        return value

    if "balancing.quarterHour" in rates:
        raise ValueError("Quarter hours")
    if group == "kupst":
        terms = DeviationTerms(
            number("kupst.tolerance.licensed"),
            number("kupst.coefficient.licensed"),
            number("kupst.priceFloor"),
        )
        cost = -deviation_amount(Decimal(8), Decimal(10), prices, terms)
        return cost, cost
    formula = rates["imbalance.formula"].values["imbalance.formula"]
    steps = None
    if formula == "stepped":
        steps = PriceSteps(
            number("imbalance.lowPriceThreshold"),
            number("imbalance.lowPriceBase"),
            number("market.priceCeiling"),
            1 + number("imbalance.ceilingStep"),
        )
    elif formula != "plain":
        raise ValueError("Unknown formula")
    direction = "deficit" if prices.direction == "short" else prices.direction
    terms_imbalance = ImbalanceTerms(
        number(f"imbalance.k.{direction}"), number(f"imbalance.l.{direction}"), steps
    )

    def cost_for(q: Decimal) -> Decimal:
        return q * prices.day_ahead - imbalance_amount(q, prices, terms_imbalance)

    return cost_for(Decimal(-2)), cost_for(Decimal(2))


def preview(
    before: dict[str, Entry], after: dict[str, Entry], group: str, today: date
) -> Effect | None:
    until = today.replace(day=1)
    month = (until - timedelta(days=1)).replace(day=1)
    prices = month_prices(month, until)
    if not prices:
        return None
    changed = 0
    old = new = (Decimal(0), Decimal(0))
    try:
        for price in prices:
            a = example(before, price, group)
            b = example(after, price, group)
            changed += a != b
            old = (old[0] + a[0], old[1] + a[1])
            new = (new[0] + b[0], new[1] + b[1])
    except KeyError, ValueError:
        return None
    return Effect(month, len(prices), changed, old, new)
