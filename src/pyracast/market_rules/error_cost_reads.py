from datetime import UTC, date, datetime
from decimal import Decimal

from django.utils.translation import gettext

from pyracast.error_cost import Direction
from pyracast.market_rules.catalog import RULES
from pyracast.market_rules.rates import day_rates as resolve_day_rates
from pyracast.market_rules.register import history as market_rule_history
from pyracast.market_rules.register import timeline as market_rule_timeline
from pyracast.metering.market_price_models import MarketPrice, PriceSeries, SystemDirection
from pyracast.plants.error_cost_month import (
    DayRatesLookup,
    ErrorCostDayRates,
    MarketHourPrice,
    UsedRule,
)


def read_market_prices(start: datetime, end: datetime) -> dict[datetime, MarketHourPrice]:
    ptf_by_hour: dict[datetime, Decimal] = {}
    smf_by_hour: dict[datetime, Decimal] = {}
    for row in (
        MarketPrice.objects.filter(
            series__in=(PriceSeries.DAY_AHEAD, PriceSeries.SYSTEM_MARGINAL),
            starts_at__gte=start,
            starts_at__lt=end,
        )
        .order_by("series", "starts_at", "-publication")
        .distinct("series", "starts_at")
    ):
        hour = row.starts_at.astimezone(UTC)
        if row.series == PriceSeries.DAY_AHEAD:
            ptf_by_hour[hour] = row.price
        else:
            smf_by_hour[hour] = row.price
    directions = {
        row.starts_at.astimezone(UTC): Direction(row.direction)
        for row in SystemDirection.objects.filter(starts_at__gte=start, starts_at__lt=end)
        .order_by("starts_at", "-publication")
        .distinct("starts_at")
    }
    hours = set(ptf_by_hour) | set(smf_by_hour) | set(directions)
    return {
        hour: MarketHourPrice(
            day_ahead=ptf_by_hour.get(hour),
            balancing=smf_by_hour.get(hour),
            direction=directions.get(hour),
        )
        for hour in hours
    }


def read_day_rates() -> DayRatesLookup:
    lines = market_rule_timeline(market_rule_history())
    cache: dict[date, ErrorCostDayRates] = {}

    def lookup(day: date) -> ErrorCostDayRates:
        if day not in cache:
            resolved = resolve_day_rates(lines, day)
            used_rules = tuple(
                UsedRule(
                    code=code,
                    title=gettext(RULES[code].title),
                    unit=RULES[code].unit,
                    value=value,
                    first_day=entry.decision.first_day,
                    decision_id=entry.decision.pk,
                    decision_title=entry.decision.title,
                    article=entry.decision.article,
                    gazette_url=entry.decision.gazette_url,
                    is_final=entry.decision.is_final,
                )
                for code, entry in resolved.used_entries.items()
                if code in RULES and (value := entry.values.get(code)) is not None
            )
            cache[day] = ErrorCostDayRates(
                quarter_hour=resolved.quarter_hour,
                support_terms=resolved.support_terms,
                formula=resolved.formula,
                imbalance_terms=resolved.imbalance_terms,
                deviation_terms=resolved.deviation_terms,
                many_faults_threshold=resolved.many_faults_threshold,
                many_faults_coefficient=resolved.many_faults_coefficient,
                used_rules=used_rules,
            )
        return cache[day]

    return lookup
