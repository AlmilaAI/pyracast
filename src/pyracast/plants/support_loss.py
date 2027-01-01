from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Protocol

from pyracast.error_cost import HourPrices, NoSupportPrice, SupportTerms, support_loss

LAW_START = date(2026, 10, 19)
# First observed national cut. Move this if settlement is revised.
FIRST_CUT = date(2026, 11, 13)


class SupportPrices(Protocol):
    def on(self, day: date) -> Decimal | NoSupportPrice:
        """TL per MWh paid for what is delivered on that day."""


@dataclass(frozen=True, slots=True)
class SupportLoss:
    hours: int = 0
    plan_tl: Decimal | None = None
    forecast_tl: Decimal | None = None
    plan_only_hours: int = 0
    plan_only_tl: Decimal | None = None
    plan_mwh: Decimal | None = None
    candidate_mwh: Decimal | None = None
    lower_bound: bool = False
    provisional: bool = False
    not_calculated_by_reason: Mapping[str, int] = field(default_factory=dict)

    @property
    def priced_hours(self) -> int:
        return self.hours + self.plan_only_hours

    @property
    def total_tl(self) -> Decimal | None:
        if not self.priced_hours:
            return None
        return (self.plan_tl or Decimal(0)) + (self.plan_only_tl or Decimal(0))

    @property
    def difference_tl(self) -> Decimal | None:
        if self.plan_tl is None or self.forecast_tl is None:
            return None
        return self.forecast_tl - self.plan_tl


def unpriced(reason: str, count: int = 1) -> SupportLoss:
    return SupportLoss(not_calculated_by_reason={reason: count})


def hour_support(
    *,
    output: Decimal | None,
    final: Decimal | None,
    forecast: Decimal | None,
    prices: HourPrices | None,
    missing_direction: bool,
    support_price: Decimal | NoSupportPrice,
    terms: SupportTerms | None,
    blocked: str | None,
    pooled: bool,
    provisional: bool,
) -> SupportLoss:
    if blocked:
        return unpriced(blocked)
    if output is None:
        return unpriced("missing_output")
    if final is None:
        return unpriced("missing_final")
    if prices is None:
        return unpriced("missing_direction" if missing_direction else "missing_price")
    if terms is None:
        return unpriced("rate_missing")
    if not terms.limits.accepts(prices):
        return unpriced("price_out_of_range")
    if support_price == NoSupportPrice.RATE_NOT_THERE:
        return unpriced("missing_exchange_rate")

    price = support_price if isinstance(support_price, Decimal) else None
    excess, plan = support_loss(output, final, prices, price, terms.threshold, terms.solar_j)
    if plan is None:
        return SupportLoss(
            candidate_mwh=excess,
            lower_bound=pooled,
            provisional=provisional,
            not_calculated_by_reason={"missing_support_price": 1},
        )
    if forecast is None:
        return SupportLoss(
            plan_only_hours=1,
            plan_only_tl=plan,
            plan_mwh=excess,
            lower_bound=pooled,
            provisional=provisional,
        )
    predicted = None
    if not pooled:
        _, predicted = support_loss(output, forecast, prices, price, terms.threshold, terms.solar_j)
    return SupportLoss(
        hours=1,
        plan_mwh=excess,
        plan_tl=plan,
        forecast_tl=predicted,
        lower_bound=pooled,
        provisional=provisional,
    )


def total_support(losses: Iterable[SupportLoss | None]) -> SupportLoss | None:
    rows = [row for row in losses if row is not None]
    if not rows:
        return None

    def total(get: Callable[[SupportLoss], Decimal | None]) -> Decimal | None:
        values = [value for row in rows if (value := get(row)) is not None]
        return sum(values, Decimal(0)) if values else None

    reasons: Counter[str] = Counter()
    for row in rows:
        reasons.update(row.not_calculated_by_reason)
    pooled = any(row.lower_bound for row in rows)
    return SupportLoss(
        hours=sum(row.hours for row in rows),
        plan_tl=total(lambda row: row.plan_tl),
        forecast_tl=None if pooled else total(lambda row: row.forecast_tl),
        plan_only_hours=sum(row.plan_only_hours for row in rows),
        plan_only_tl=total(lambda row: row.plan_only_tl),
        plan_mwh=total(lambda row: row.plan_mwh),
        candidate_mwh=total(lambda row: row.candidate_mwh),
        lower_bound=pooled,
        provisional=any(row.provisional for row in rows),
        not_calculated_by_reason=dict(reasons),
    )
