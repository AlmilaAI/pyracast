from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal

from pyracast.epias import TIMEZONE
from pyracast.error_cost import (
    Direction,
    HourPrices,
    PriceProblem,
    deviation_cost,
    imbalance_cost,
)
from pyracast.market_rules.rates import (
    price_limits,
    resolve_deviation_terms,
    resolve_imbalance_terms,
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


class UnpricedError(ValueError):
    def __init__(self, reason: PriceProblem) -> None:
        self.reason = reason
        super().__init__(reason)


def example(rates: dict[str, Entry], prices: HourPrices, group: str) -> tuple[Decimal, Decimal]:
    if "balancing.quarterHour" in rates:
        raise ValueError("Quarter hours")
    if group == "kupst":
        if not price_limits(rates).accepts(prices):
            raise UnpricedError("price_out_of_range")
        cost = deviation_cost(Decimal(8), Decimal(10), prices, resolve_deviation_terms(rates))
        return cost, cost
    _, terms_by_direction, _ = resolve_imbalance_terms(rates, direction=prices.direction)
    terms_imbalance = terms_by_direction[prices.direction]
    short = imbalance_cost(Decimal(8), Decimal(10), prices, terms_imbalance)
    long = imbalance_cost(Decimal(12), Decimal(10), prices, terms_imbalance)
    if isinstance(short, str):
        raise UnpricedError(short)
    if isinstance(long, str):
        raise UnpricedError(long)
    return short, long


def preview(
    before: dict[str, Entry], after: dict[str, Entry], group: str, today: date
) -> Effect | PriceProblem | None:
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
    except UnpricedError as error:
        return error.reason
    except KeyError, ValueError:
        return None
    return Effect(month, len(prices), changed, old, new)
