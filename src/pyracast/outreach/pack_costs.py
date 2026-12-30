"""MONEY1 error-cost scenario integration for paired sales-pack hours."""

from collections import Counter
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import cast

from pyracast.epias import TIMEZONE as MARKET_ZONE
from pyracast.error_cost import (
    Direction,
    HourPrices,
    deviation_cost,
    imbalance_cost,
    imbalance_open,
)
from pyracast.market_rules.error_cost_reads import read_day_rates, read_market_prices
from pyracast.outreach.pack_metrics import TWO_DECIMALS, ZERO, round_decimal
from pyracast.outreach.pack_types import CostScenarioTotals, CostSummary, PackHour
from pyracast.plants.capacity import Row as CapacityRow
from pyracast.plants.capacity import in_force
from pyracast.plants.error_cost_month import DayRatesLookup, ErrorCostDayRates, MarketHourPrice
from pyracast.plants.models import LicenceKind
from pyracast.plants.regime import FIXED_PRICE_SCHEMES, RegimeRow


def _day_eligible(
    timezone_name: str,
    regime_rows: Sequence[RegimeRow],
    capacity_rows: Sequence[CapacityRow],
    day: date,
) -> bool:
    if timezone_name != MARKET_ZONE.key:
        return False
    active_regime = in_force(regime_rows, day)
    if active_regime is not None and active_regime.licence_kind != LicenceKind.LICENSED:
        return False
    active_capacity = in_force(capacity_rows, day)
    return active_capacity is None or active_capacity.storage.present is not True


def _has_fixed_support(regime_rows: Sequence[RegimeRow], days: Sequence[date]) -> bool:
    for day in days:
        row = in_force(regime_rows, day)
        if (
            row is not None
            and row.scheme in FIXED_PRICE_SCHEMES
            and (row.scheme_ends_on is None or day <= row.scheme_ends_on)
        ):
            return True
    return False


def _hour_prices(price: MarketHourPrice | None) -> tuple[HourPrices | None, str | None]:
    if price is None or price.day_ahead is None or price.balancing is None:
        return None, "missing_price"
    if price.direction is None:
        return None, "missing_direction"
    return HourPrices(price.day_ahead, price.balancing, price.direction), None


def evaluate_paired_costs(
    hours: Sequence[PackHour],
    *,
    timezone_name: str,
    first_day: date,
    last_day: date,
    regime_rows: Sequence[RegimeRow],
    capacity_rows: Sequence[CapacityRow],
    prices: Mapping[datetime, MarketHourPrice] | None = None,
    rates_on: DayRatesLookup | None = None,
) -> CostSummary:
    """Evaluate imbalance + KÜPST scenarios over identical paired hours (never claiming savings)."""
    span_days = [
        first_day + timedelta(days=offset) for offset in range((last_day - first_day).days + 1)
    ]
    eligible_by_day = {
        day: _day_eligible(timezone_name, regime_rows, capacity_rows, day) for day in span_days
    }
    has_fixed_support = _has_fixed_support(regime_rows, span_days)
    paired = [hour for hour in hours if hour.paired_with_plan]
    if not any(eligible_by_day.values()):
        return CostSummary(
            eligible=False,
            priced_hours=0,
            total_paired_hours=len(paired),
            unpriced_by_reason={},
            forecast=None,
            plan=None,
            delta_tl=None,
            any_rate_not_final=False,
            quarter_hour_unsupported=False,
            has_fixed_support=has_fixed_support,
        )

    window_start = datetime.combine(first_day, time(), MARKET_ZONE).astimezone(UTC)
    window_end = datetime.combine(last_day + timedelta(days=1), time(), MARKET_ZONE).astimezone(UTC)
    market_prices = prices if prices is not None else read_market_prices(window_start, window_end)
    rate_lookup = rates_on if rates_on is not None else read_day_rates()
    rates_by_day = {day: rate_lookup(day) for day in span_days}
    quarter_hour_all = all(rates_by_day[day].quarter_hour for day in span_days)

    priced_hours = 0
    priced_days: set[date] = set()
    unpriced: Counter[str] = Counter()
    fc_imb = fc_kupst = plan_imb = plan_kupst = ZERO
    fc_open = plan_open = False

    for hour in paired:
        day_rate = rates_by_day[hour.day]
        if day_rate.quarter_hour:
            unpriced["quarter_hour"] += 1
            continue
        if (
            not eligible_by_day[hour.day]
            or not day_rate.imbalance_terms
            or day_rate.deviation_terms is None
        ):
            unpriced["rate_missing"] += 1
            continue
        if hour.curtailed:
            unpriced["curtailed"] += 1
            continue
        if hour.dispatch:
            unpriced["grid_outage"] += 1
            continue
        hour_price, price_reason = _hour_prices(market_prices.get(hour.start))
        if hour_price is None:
            unpriced[price_reason or "missing_price"] += 1
            continue
        imb_terms = day_rate.imbalance_terms.get(Direction(hour_price.direction))
        if imb_terms is None:
            unpriced["rate_missing"] += 1
            continue

        actual = hour.actual_mwh
        forecast = hour.forecast_mwh
        plan = hour.plan_mwh
        if actual is None or forecast is None or plan is None:
            continue  # pragma: no cover -- guaranteed by paired_with_plan.

        if not imb_terms.limits.accepts(hour_price):
            unpriced["price_out_of_range"] += 1
            continue
        # The limits accept the prices, so each result is an amount.
        forecast_cost = cast(Decimal, imbalance_cost(actual, forecast, hour_price, imb_terms))
        plan_cost = cast(Decimal, imbalance_cost(actual, plan, hour_price, imb_terms))
        priced_hours += 1
        priced_days.add(hour.day)
        fc_imb += forecast_cost
        fc_kupst += deviation_cost(actual, forecast, hour_price, day_rate.deviation_terms)
        plan_imb += plan_cost
        plan_kupst += deviation_cost(actual, plan, hour_price, day_rate.deviation_terms)
        fc_open |= imbalance_open(actual - forecast, hour_price, imb_terms)
        plan_open |= imbalance_open(actual - plan, hour_price, imb_terms)

    any_rate_not_final = _provisional(priced_days, rates_by_day)

    if priced_hours == 0:
        return CostSummary(
            eligible=True,
            priced_hours=0,
            total_paired_hours=len(paired),
            unpriced_by_reason=dict(sorted(unpriced.items())),
            forecast=None,
            plan=None,
            delta_tl=None,
            any_rate_not_final=False,
            quarter_hour_unsupported=quarter_hour_all,
            has_fixed_support=has_fixed_support,
        )

    forecast_totals = CostScenarioTotals(
        imbalance_tl=round_decimal(fc_imb, TWO_DECIMALS),
        kupst_tl=round_decimal(fc_kupst, TWO_DECIMALS),
        total_tl=round_decimal(fc_imb + fc_kupst, TWO_DECIMALS),
        imbalance_open=fc_open,
    )
    plan_totals = CostScenarioTotals(
        imbalance_tl=round_decimal(plan_imb, TWO_DECIMALS),
        kupst_tl=round_decimal(plan_kupst, TWO_DECIMALS),
        total_tl=round_decimal(plan_imb + plan_kupst, TWO_DECIMALS),
        imbalance_open=plan_open,
    )
    delta_tl = round_decimal(
        (fc_imb + fc_kupst) - (plan_imb + plan_kupst),
        TWO_DECIMALS,
    )
    return CostSummary(
        eligible=True,
        priced_hours=priced_hours,
        total_paired_hours=len(paired),
        unpriced_by_reason=dict(sorted(unpriced.items())),
        forecast=forecast_totals,
        plan=plan_totals,
        delta_tl=delta_tl,
        any_rate_not_final=any_rate_not_final,
        quarter_hour_unsupported=quarter_hour_all,
        has_fixed_support=has_fixed_support,
    )


def _provisional(priced_days: set[date], rates_by_day: Mapping[date, ErrorCostDayRates]) -> bool:
    # The formula's standing shows beside the amounts it leaves open.
    return any(
        not rule.is_final and rule.code != "imbalance.formula"
        for day in priced_days
        for rule in rates_by_day[day].used_rules
    )
