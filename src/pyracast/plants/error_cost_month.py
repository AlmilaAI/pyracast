from calendar import monthrange
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Literal, cast

from django.core.exceptions import ValidationError
from django.http import Http404
from django.utils import timezone
from django.utils.translation import gettext

from pyracast.accounts.authorization import WorkspaceAccess, authorize
from pyracast.db import read_snapshot
from pyracast.epias import TIMEZONE as MARKET_ZONE
from pyracast.error_cost import (
    DeviationTerms,
    Direction,
    HourPrices,
    ImbalanceTerms,
    NoSupportPrice,
    SupportTerms,
    deviation_cost,
    imbalance_cost,
    imbalance_open,
)
from pyracast.plants.capacity import Row as CapacityRow
from pyracast.plants.capacity import in_force, plant_capacity, with_latest_capacity
from pyracast.plants.compared_hours import rounded_mwh
from pyracast.plants.display_units import DisplayUnits
from pyracast.plants.history import PendingCallsReader
from pyracast.plants.method_outlook import OutageReplay
from pyracast.plants.models import (
    LicenceKind,
    Plant,
    SellerKind,
)
from pyracast.plants.performance import ComparedDay, ComparedInterval, production_comparison
from pyracast.plants.plan_source import OfficialPlanRead
from pyracast.plants.production import plant_today
from pyracast.plants.regime import FIXED_PRICE_SCHEMES, RegimeRow, plant_regime, with_latest_regime
from pyracast.plants.support_loss import (
    FIRST_CUT,
    LAW_START,
    SupportLoss,
    SupportPrices,
    hour_support,
    total_support,
    unpriced,
)
from pyracast.regions.models import Region

ZERO = Decimal(0)
KURUS = Decimal("0.01")
MIN_MONTH_YEAR = 2020
UNPUBLISHED_PLAN_YEAR = 2027

type ErrorCostGroup = Literal["compared", "no_forecast", "not_calculated"]
type NotCalculatedReason = Literal[
    "quarter_hour",
    "rate_missing",
    "curtailed",
    "grid_outage",
    "missing_output",
    "missing_plan",
    "missing_price",
    "price_out_of_range",
]
type PlanMode = Literal["paired", "no_plan", "unpublished_2027"]
type ProductionBasis = Literal["settled", "provisional", "none"]
type BillingSeller = Literal["self", "aggregator", "other"]

NOT_CALCULATED_REASONS: tuple[NotCalculatedReason, ...] = (
    "quarter_hour",
    "rate_missing",
    "curtailed",
    "grid_outage",
    "missing_output",
    "missing_plan",
    "missing_price",
    "price_out_of_range",
)


def quantize_kurus(value: Decimal) -> Decimal:
    rounded = value.quantize(KURUS, rounding=ROUND_HALF_UP)
    return ZERO if rounded == 0 else rounded


def format_kurus(value: Decimal | None) -> str | None:
    if value is None:
        return None
    return f"{quantize_kurus(value):.2f}"


@dataclass(frozen=True, slots=True)
class MarketHourPrice:
    day_ahead: Decimal | None
    balancing: Decimal | None
    direction: Direction | None

    def as_prices(self) -> HourPrices | None:
        # Business rule: only the published direction counts. Equal prices do not tell it, and a
        # guess could settle the hour at the wrong rate.
        if self.day_ahead is None or self.balancing is None or self.direction is None:
            return None
        return HourPrices(self.day_ahead, self.balancing, self.direction)


type MarketPricesReader = Callable[[datetime, datetime], Mapping[datetime, MarketHourPrice]]


@dataclass(frozen=True, slots=True)
class UsedRule:
    code: str
    title: str
    unit: str
    value: Decimal | str
    first_day: date
    decision_id: int
    decision_title: str
    article: str
    gazette_url: str
    is_final: bool


@dataclass(frozen=True, slots=True)
class ErrorCostDayRates:
    quarter_hour: bool
    formula: Literal["plain", "stepped"] | None
    imbalance_terms: Mapping[Direction, ImbalanceTerms] | None
    deviation_terms: DeviationTerms | None
    many_faults_threshold: int | None
    many_faults_coefficient: Decimal | None
    used_rules: tuple[UsedRule, ...]
    support_terms: SupportTerms | None = None

    @property
    def prices_some_hours(self) -> bool:
        """Weaker than DayRates.complete: one system direction is enough for its own hours."""
        return (
            not self.quarter_hour
            and self.formula is not None
            and bool(self.imbalance_terms)
            and self.deviation_terms is not None
        )


type SupportPricesReader = Callable[[Plant, date, date], SupportPrices]
type DayRatesLookup = Callable[[date], ErrorCostDayRates]
type DayRatesReader = Callable[[], DayRatesLookup]


@dataclass(frozen=True, slots=True)
class PlanPublicationEvidence:
    any_published_hours: bool
    unpublished_days: frozenset[date]


type PlanPublicationReader = Callable[[Plant, date, date, datetime], PlanPublicationEvidence]


@dataclass(frozen=True, slots=True)
class DeviationPlans:
    # None selects the historical first-plan scenario for the entire month.
    final_mwh: Mapping[datetime, Decimal] | None = None
    pooled_days: frozenset[date] = frozenset()


type FinalPlanReader = Callable[[Plant, date, date], DeviationPlans]


@dataclass(frozen=True, slots=True)
class CostPair:
    imbalance_tl: Decimal | None
    kupst_tl: Decimal | None
    imbalance_hours: int = 1
    kupst_hours: int = 1
    kupst_lower_bound: bool = False


@dataclass(frozen=True, slots=True)
class HourErrorCost:
    start: datetime
    end: datetime
    outage: bool
    group: ErrorCostGroup
    reason: NotCalculatedReason | None
    actual_mwh: Decimal | None
    plan_mwh: Decimal | None
    forecast_mwh: Decimal | None
    ptf: Decimal | None
    smf: Decimal | None
    direction: Direction | None
    plan_imbalance_tl: Decimal | None
    plan_kupst_tl: Decimal | None
    forecast_imbalance_tl: Decimal | None
    forecast_kupst_tl: Decimal | None
    provisional_production: bool
    final_plan_mwh: Decimal | None = None
    settled_production: bool = False
    support_loss: SupportLoss | None = None
    plan_imbalance_open: bool = False
    forecast_imbalance_open: bool = False

    @property
    def imbalance_open(self) -> bool:
        return self.plan_imbalance_open or self.forecast_imbalance_open

    """The official texts leave an imbalance amount of the hour open."""


@dataclass(frozen=True, slots=True)
class DayErrorCost:
    date: date
    compared_hours: int
    outage_hours: int
    no_forecast_hours: int
    not_calculated_hours: int
    not_calculated_by_reason: Mapping[NotCalculatedReason, int]
    compared_plan: CostPair | None
    compared_forecast: CostPair | None
    no_forecast_plan: CostPair | None
    forecast_slot_at: datetime | None
    forecast_calculated_afterwards: bool
    provisional_production: bool
    hours: tuple[HourErrorCost, ...]
    all_settled_production: bool = False
    compared_plan_imbalance_open: bool = False
    compared_forecast_imbalance_open: bool = False
    no_forecast_imbalance_open: bool = False
    support_loss: SupportLoss | None = None
    support_pending: bool = False


@dataclass(frozen=True, slots=True)
class BillingSegment:
    seller: BillingSeller
    seller_other: str | None
    from_day: date
    to_day: date


@dataclass(frozen=True, slots=True)
class FaultSurchargeSegment:
    threshold: int
    increase_percent: int
    from_day: date
    to_day: date


@dataclass(frozen=True, slots=True)
class MonthRateNote:
    code: str
    title: str
    unit: str
    value: Decimal | str
    from_day: date
    to_day: date
    decision_first_day: date
    decision_title: str
    article: str
    gazette_url: str
    is_final: bool


@dataclass(frozen=True, slots=True)
class MonthErrorCost:
    tenant_id: int
    workspace_name: str
    region_id: int
    plant_id: int
    plant_name: str
    timezone: str
    month: str
    start_date: date
    end_date: date
    month_end: date
    is_partial_month: bool
    evaluated_at: datetime
    display_units: DisplayUnits
    quarter_hour_unsupported: bool
    rates_missing_all: bool
    plan_mode: PlanMode
    production_basis: ProductionBasis
    compared_hours: int
    compared_days: int
    calculated_afterwards_days: int
    compared_plan: CostPair | None
    compared_forecast: CostPair | None
    outage_hours: int
    no_forecast_hours: int
    no_forecast_plan: CostPair | None
    not_calculated_hours: int
    not_calculated_by_reason: Mapping[NotCalculatedReason, int]
    billing_segments: tuple[BillingSegment, ...]
    has_fixed_support: bool
    compared_plan_imbalance_open: bool
    compared_forecast_imbalance_open: bool
    no_forecast_imbalance_open: bool
    any_rate_not_final: bool
    fault_surcharge_segments: tuple[FaultSurchargeSegment, ...]
    rates_used: tuple[MonthRateNote, ...]
    days: tuple[DayErrorCost, ...]
    kupst_plan: Literal["first", "last"] = "first"
    support_loss: SupportLoss | None = None
    support_pending: bool = False


def parse_month(raw: str | None, today: date) -> tuple[date, date, date]:
    """Return (month_start, end_date, month_end) for YYYY-MM, or the latest month with past days."""
    yesterday = today - timedelta(days=1)
    if raw is None:
        start = yesterday.replace(day=1)
    else:
        parts = raw.split("-")
        if len(parts) != 2 or len(parts[0]) != 4 or len(parts[1]) != 2:
            raise ValidationError({"month": [gettext("Enter a month as YYYY-MM.")]})
        try:
            year, month = int(parts[0]), int(parts[1])
            start = date(year, month, 1)
        except ValueError as exc:
            raise ValidationError({"month": [gettext("Enter a valid month.")]}) from exc
        if year < MIN_MONTH_YEAR or start >= today:
            raise ValidationError({"month": [gettext("Choose a month with past days.")]})
    month_end = date(start.year, start.month, monthrange(start.year, start.month)[1])
    end_date = min(month_end, yesterday)
    return start, end_date, month_end


def _eligible_on(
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


def _billing_seller(row: RegimeRow | None) -> tuple[BillingSeller, str | None]:
    if row is None or row.seller == SellerKind.SELF:
        return "self", None
    if row.seller == SellerKind.AGGREGATOR:
        return "aggregator", None
    return "other", row.seller_other


def _billing_segments(
    regime_rows: Sequence[RegimeRow], days: Sequence[date]
) -> tuple[BillingSegment, ...]:
    segments: list[BillingSegment] = []
    for day in days:
        seller, other = _billing_seller(in_force(regime_rows, day))
        if segments and segments[-1].seller == seller and segments[-1].seller_other == other:
            prev = segments[-1]
            segments[-1] = BillingSegment(seller, other, prev.from_day, day)
        else:
            segments.append(BillingSegment(seller, other, day, day))
    return tuple(segments)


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


def _month_rate_notes(
    rates_by_day: Mapping[date, ErrorCostDayRates], days: Sequence[date], support_days: set[date]
) -> tuple[MonthRateNote, ...]:
    spans: dict[tuple[str, int], MonthRateNote] = {}
    order: list[tuple[str, int]] = []
    for day in days:
        day_rate = rates_by_day[day]
        for rule in day_rate.used_rules:
            if rule.code == "yekdem.solarJ" and day not in support_days:
                continue
            key = (rule.code, rule.decision_id)
            if key not in spans:
                order.append(key)
                spans[key] = MonthRateNote(
                    code=rule.code,
                    title=rule.title,
                    unit=rule.unit,
                    value=rule.value,
                    from_day=day,
                    to_day=day,
                    decision_first_day=rule.first_day,
                    decision_title=rule.decision_title,
                    article=rule.article,
                    gazette_url=rule.gazette_url,
                    is_final=rule.is_final,
                )
            else:
                prev = spans[key]
                spans[key] = MonthRateNote(
                    code=prev.code,
                    title=prev.title,
                    unit=prev.unit,
                    value=prev.value,
                    from_day=prev.from_day,
                    to_day=day,
                    decision_first_day=prev.decision_first_day,
                    decision_title=prev.decision_title,
                    article=prev.article,
                    gazette_url=prev.gazette_url,
                    is_final=prev.is_final,
                )
    return tuple(spans[key] for key in order)


def _sum_pairs(pairs: Sequence[CostPair | None]) -> CostPair | None:
    present = [pair for pair in pairs if pair is not None]
    if not present:
        return None
    imbalance = [pair.imbalance_tl for pair in present if pair.imbalance_tl is not None]
    kupst = [pair.kupst_tl for pair in present if pair.kupst_tl is not None]
    return CostPair(
        sum(imbalance, ZERO) if imbalance else None,
        sum(kupst, ZERO) if kupst else None,
        sum(pair.imbalance_hours for pair in present),
        sum(pair.kupst_hours for pair in present),
        any(pair.kupst_lower_bound for pair in present),
    )


def _hour_costs(
    imbalance: Decimal | None, kupst: Decimal | None, pooled: bool = False
) -> CostPair | None:
    if imbalance is None and kupst is None:
        return None
    return CostPair(
        imbalance,
        kupst,
        int(imbalance is not None),
        int(kupst is not None),
        pooled and kupst is not None,
    )


def _classify_hour(
    interval: ComparedInterval,
    *,
    eligible: bool,
    day_rates: ErrorCostDayRates,
    market_price: MarketHourPrice | None,
    standalone_2027: bool,
    final_mwh: Mapping[datetime, Decimal] | None = None,
) -> HourErrorCost:
    start_utc = interval.start.astimezone(UTC)
    end_utc = interval.end.astimezone(UTC)
    ptf = market_price.day_ahead if market_price is not None else None
    smf = market_price.balancing if market_price is not None else None
    direction = market_price.direction if market_price is not None else None

    plan = interval.planned_energy_mwh
    final = final_mwh.get(start_utc) if final_mwh is not None else None
    deviation_plan = plan if final_mwh is None else final

    def not_calculated(reason: NotCalculatedReason) -> HourErrorCost:
        return HourErrorCost(
            start=start_utc,
            end=end_utc,
            outage=interval.outage,
            group="not_calculated",
            reason=reason,
            actual_mwh=interval.actual_energy_mwh,
            plan_mwh=plan,
            final_plan_mwh=final,
            forecast_mwh=interval.forecast_energy_mwh,
            ptf=ptf,
            smf=smf,
            direction=direction,
            plan_imbalance_tl=None,
            plan_kupst_tl=None,
            forecast_imbalance_tl=None,
            forecast_kupst_tl=None,
            provisional_production=interval.provisional_production,
            settled_production=interval.settled_production,
        )

    if day_rates.quarter_hour:
        return not_calculated("quarter_hour")
    imb_terms_map = day_rates.imbalance_terms
    dev_terms = day_rates.deviation_terms
    if interval.curtailed:
        return not_calculated("curtailed")
    # Unknown instructed MWh block all lines, even if only support has complete rates.
    if interval.dispatch:
        return not_calculated("grid_outage")
    if not eligible or not imb_terms_map or dev_terms is None:
        return not_calculated("rate_missing")
    if interval.actual_energy_mwh is None:
        return not_calculated("missing_output")
    if not standalone_2027 and plan is None and deviation_plan is None:
        return not_calculated("missing_plan")
    prices = market_price.as_prices() if market_price is not None else None
    if prices is None:
        return not_calculated("missing_price")

    imb_terms = imb_terms_map.get(prices.direction)
    if imb_terms is None:
        return not_calculated("rate_missing")
    if not imb_terms.limits.accepts(prices):
        return not_calculated("price_out_of_range")
    actual = interval.actual_energy_mwh
    forecast = interval.forecast_energy_mwh

    # Actual sales are private. Only the first plan stands for the sale.
    plan_imb = (
        cast(Decimal, imbalance_cost(actual, plan, prices, imb_terms)) if plan is not None else None
    )
    plan_kupst = (
        deviation_cost(actual, deviation_plan, prices, dev_terms)
        if deviation_plan is not None
        else None
    )
    forecast_imb = (
        cast(Decimal, imbalance_cost(actual, forecast, prices, imb_terms))
        if forecast is not None and (standalone_2027 or plan is not None)
        else None
    )
    forecast_kupst = (
        deviation_cost(actual, forecast, prices, dev_terms)
        if forecast is not None and (standalone_2027 or deviation_plan is not None)
        else None
    )
    return HourErrorCost(
        start=start_utc,
        end=end_utc,
        outage=interval.outage,
        group="no_forecast" if forecast is None else "compared",
        reason=None,
        actual_mwh=actual,
        plan_mwh=plan,
        final_plan_mwh=final,
        forecast_mwh=forecast,
        ptf=ptf,
        smf=smf,
        direction=direction,
        plan_imbalance_tl=plan_imb,
        plan_kupst_tl=plan_kupst,
        forecast_imbalance_tl=forecast_imb,
        forecast_kupst_tl=forecast_kupst,
        provisional_production=interval.provisional_production,
        settled_production=interval.settled_production,
        plan_imbalance_open=plan is not None
        and plan_imb is not None
        and imbalance_open(actual - plan, prices, imb_terms),
        forecast_imbalance_open=forecast_imb is not None
        and forecast is not None
        and imbalance_open(actual - forecast, prices, imb_terms),
    )


def _build_day(
    comp_day: ComparedDay,
    *,
    eligible: bool,
    rates_on: DayRatesLookup,
    prices: Mapping[datetime, MarketHourPrice],
    standalone_2027: bool,
    plans: DeviationPlans,
) -> DayErrorCost:
    day_rate = rates_on(comp_day.date)
    if not comp_day.hours:
        empty_reason: NotCalculatedReason = (
            "quarter_hour"
            if day_rate.quarter_hour
            else "rate_missing"
            if not eligible or not day_rate.prices_some_hours
            else "missing_output"
        )
        missing_count = comp_day.daylight_intervals
        reasons: dict[NotCalculatedReason, int] = (
            {empty_reason: missing_count} if missing_count > 0 else {}
        )
        return DayErrorCost(
            date=comp_day.date,
            compared_hours=0,
            outage_hours=0,
            no_forecast_hours=0,
            not_calculated_hours=missing_count,
            not_calculated_by_reason=reasons,
            compared_plan=None,
            compared_forecast=None,
            no_forecast_plan=None,
            forecast_slot_at=comp_day.forecast_slot_at,
            forecast_calculated_afterwards=comp_day.forecast_calculated_afterwards,
            provisional_production=False,
            hours=(),
            all_settled_production=True,
        )

    hours: list[HourErrorCost] = []
    plan_open = forecast_open = no_forecast_open = False
    reason_counts: Counter[NotCalculatedReason] = Counter()
    compared_hours = outage_hours = no_forecast_hours = not_calculated_hours = 0
    compared: list[CostPair | None] = []
    forecasts: list[CostPair | None] = []
    excluded: list[CostPair | None] = []
    pooled = comp_day.date in plans.pooled_days
    has_provisional = False
    all_settled = True

    for interval in comp_day.hours:
        start_utc = interval.start.astimezone(UTC)
        hour_market_day = start_utc.astimezone(MARKET_ZONE).date()
        hour_rate = day_rate if hour_market_day == comp_day.date else rates_on(hour_market_day)
        row = _classify_hour(
            interval,
            eligible=eligible,
            day_rates=hour_rate,
            market_price=prices.get(start_utc),
            final_mwh=plans.final_mwh,
            standalone_2027=standalone_2027,
        )
        hours.append(row)
        outage_hours += int(row.outage)
        if row.group == "not_calculated":
            not_calculated_hours += 1
            reason_counts[cast(NotCalculatedReason, row.reason)] += 1
            continue
        plan_costs = _hour_costs(row.plan_imbalance_tl, row.plan_kupst_tl, pooled)
        if row.group == "no_forecast":
            no_forecast_hours += 1
            if plan_costs is None:
                continue
            excluded.append(plan_costs)
            no_forecast_open |= row.plan_imbalance_open
        else:
            compared_hours += 1
            plan_open |= row.plan_imbalance_open
            forecast_open |= row.forecast_imbalance_open
            compared.append(plan_costs)
            forecasts.append(_hour_costs(row.forecast_imbalance_tl, row.forecast_kupst_tl))
        has_provisional |= row.provisional_production
        all_settled &= row.settled_production

    return DayErrorCost(
        date=comp_day.date,
        compared_hours=compared_hours,
        outage_hours=outage_hours,
        no_forecast_hours=no_forecast_hours,
        not_calculated_hours=not_calculated_hours,
        not_calculated_by_reason={
            reason: reason_counts[reason]
            for reason in NOT_CALCULATED_REASONS
            if reason_counts[reason] > 0
        },
        compared_plan=_sum_pairs(compared),
        compared_forecast=_sum_pairs(forecasts),
        no_forecast_plan=_sum_pairs(excluded),
        forecast_slot_at=comp_day.forecast_slot_at,
        forecast_calculated_afterwards=comp_day.forecast_calculated_afterwards,
        provisional_production=has_provisional,
        hours=tuple(hours),
        all_settled_production=all_settled,
        compared_plan_imbalance_open=plan_open,
        compared_forecast_imbalance_open=forecast_open,
        no_forecast_imbalance_open=no_forecast_open and not standalone_2027,
    )


def _fault_increase_percent(day_rates: ErrorCostDayRates) -> int | None:
    if (
        day_rates.deviation_terms is None
        or day_rates.many_faults_coefficient is None
        or day_rates.deviation_terms.coefficient <= 0
    ):
        return None
    ratio = (
        (day_rates.many_faults_coefficient - day_rates.deviation_terms.coefficient)
        / day_rates.deviation_terms.coefficient
        * Decimal(100)
    )
    return int(ratio.quantize(Decimal(1), rounding=ROUND_HALF_UP))


def _fault_surcharge_segments(
    rates_by_day: Mapping[date, ErrorCostDayRates], days: Sequence[date]
) -> tuple[FaultSurchargeSegment, ...]:
    segments: list[FaultSurchargeSegment] = []
    for day in days:
        rate = rates_by_day[day]
        threshold = rate.many_faults_threshold
        increase = _fault_increase_percent(rate)
        if threshold is None or increase is None:
            continue
        if (
            segments
            and segments[-1].threshold == threshold
            and segments[-1].increase_percent == increase
            and segments[-1].to_day + timedelta(days=1) == day
        ):
            prev = segments[-1]
            segments[-1] = FaultSurchargeSegment(threshold, increase, prev.from_day, day)
        else:
            segments.append(FaultSurchargeSegment(threshold, increase, day, day))
    return tuple(segments)


def _last_plan_ready(days: Sequence[DayErrorCost]) -> bool:
    compared = [day.compared_plan for day in days if day.compared_hours]
    if not compared:
        return any(
            day.no_forecast_plan is not None and day.no_forecast_plan.kupst_tl is not None
            for day in days
        )
    # Allow for the two late reads only if at least one compared day remains.
    required = compared[:-2] or compared
    return all(plan is not None and plan.kupst_tl is not None for plan in required)


def _with_support(
    day: DayErrorCost,
    price: Decimal | NoSupportPrice,
    terms: SupportTerms | None,
    plans: DeviationPlans,
) -> DayErrorCost:
    if price in (NoSupportPrice.NOT_SUPPORTED, NoSupportPrice.PAY_NOT_KNOWN):
        return day
    if day.date < FIRST_CUT:
        return replace(day, support_pending=True)
    if not day.hours:
        return replace(day, support_loss=unpriced("missing_output", day.not_calculated_hours))

    hours = []
    pooled = day.date in plans.pooled_days
    for hour in day.hours:
        # A month can still price KÜPST on the first plan while final reads arrive.
        final = plans.final_mwh.get(hour.start) if plans.final_mwh is not None else None
        prices = MarketHourPrice(hour.ptf, hour.smf, hour.direction)
        loss = hour_support(
            output=hour.actual_mwh,
            final=final,
            forecast=hour.forecast_mwh,
            prices=prices.as_prices(),
            missing_direction=hour.ptf is not None and hour.smf is not None,
            support_price=price,
            terms=terms,
            blocked=hour.reason if hour.reason in ("curtailed", "grid_outage") else None,
            pooled=pooled,
            provisional=hour.provisional_production or not hour.settled_production,
        )
        hours.append(replace(hour, final_plan_mwh=final, support_loss=loss))
    return replace(
        day, hours=tuple(hours), support_loss=total_support(h.support_loss for h in hours)
    )


def plant_month_error_cost(
    access: WorkspaceAccess,
    tenant_id: int,
    region_id: int,
    plant_id: int,
    *,
    month: str | None = None,
    official_plan_read: OfficialPlanRead,
    final_plan_read: FinalPlanReader,
    replay: OutageReplay | None = None,
    pending_calls: PendingCallsReader | None,
    market_prices_read: MarketPricesReader,
    day_rates_read: DayRatesReader,
    support_prices_read: SupportPricesReader,
    plan_publication_read: PlanPublicationReader | None = None,
) -> MonthErrorCost:
    with read_snapshot():
        authorize(access, tenant_id)
        region = (
            Region.objects.active().select_related("tenant").get(pk=region_id, tenant_id=tenant_id)
        )
        plants = with_latest_regime(
            with_latest_capacity(Plant.objects.select_related("current_configuration"))
        )
        plant = plants.get(pk=plant_id, region=region)
        plant.region = region
        return month_error_cost(
            plant,
            month=month,
            official_plan_read=official_plan_read,
            final_plan_read=final_plan_read,
            pending_calls=pending_calls,
            replay=replay,
            market_prices_read=market_prices_read,
            day_rates_read=day_rates_read,
            support_prices_read=support_prices_read,
            plan_publication_read=plan_publication_read,
            tenant_id=region.tenant_id,
            workspace_name=region.tenant.name,
            region_id=region.pk,
        )


def month_error_cost(
    plant: Plant,
    *,
    month: str | None = None,
    official_plan_read: OfficialPlanRead,
    final_plan_read: FinalPlanReader,
    replay: OutageReplay | None = None,
    pending_calls: PendingCallsReader | None,
    market_prices_read: MarketPricesReader,
    day_rates_read: DayRatesReader,
    support_prices_read: SupportPricesReader,
    plan_publication_read: PlanPublicationReader | None = None,
    tenant_id: int | None = None,
    workspace_name: str = "",
    region_id: int | None = None,
) -> MonthErrorCost:
    now = timezone.now()
    today = plant_today(plant, now)
    month_start, end_date, month_end = parse_month(month, today)
    span_days = [
        month_start + timedelta(days=offset) for offset in range((end_date - month_start).days + 1)
    ]

    loaded_regime = plant_regime(plant)
    regime_rows: tuple[RegimeRow, ...] = () if loaded_regime is None else loaded_regime[1]
    _, capacity_rows = plant_capacity(plant)
    eligible_by_day = {
        day: _eligible_on(plant.region.timezone, regime_rows, capacity_rows, day)
        for day in span_days
    }
    if not any(eligible_by_day.values()):
        raise Http404("Error cost is only available for licensed plants without storage.")

    comparison = production_comparison(
        plant,
        configuration=plant.current_configuration,
        official_plan_read=official_plan_read,
        pending_calls=pending_calls,
        replay=replay,
        reduced_states=None,
        start_date=month_start,
        end_date=end_date,
        tenant_id=tenant_id,
        workspace_name=workspace_name,
        region_id=region_id,
    )

    window_start = datetime.combine(month_start, time(), MARKET_ZONE).astimezone(UTC)
    window_end = datetime.combine(end_date + timedelta(days=1), time(), MARKET_ZONE).astimezone(UTC)
    prices = market_prices_read(window_start, window_end)
    rates_on = day_rates_read()

    rates_by_day = {day: rates_on(day) for day in span_days}
    quarter_hour_unsupported = all(rates_by_day[day].quarter_hour for day in span_days)
    rates_missing_all = not quarter_hour_unsupported and all(
        not rates_by_day[day].prices_some_hours for day in span_days
    )

    has_any_plan = any(
        interval.planned_energy_mwh is not None
        for comp_day in comparison.days
        for interval in comp_day.hours
    )
    standalone_2027 = False
    if (
        not has_any_plan
        and not quarter_hour_unsupported
        and not rates_missing_all
        and month_start.year >= UNPUBLISHED_PLAN_YEAR
        and plan_publication_read is not None
    ):
        publication = plan_publication_read(plant, month_start, end_date, now)
        output_days = {
            comp_day.date
            for comp_day in comparison.days
            if any(hour.actual_energy_mwh is not None for hour in comp_day.hours)
        }
        standalone_2027 = (
            not publication.any_published_hours
            and bool(output_days)
            and output_days <= publication.unpublished_days
        )

    def build_days(plans: DeviationPlans, standalone: bool = False) -> tuple[DayErrorCost, ...]:
        return tuple(
            _build_day(
                comp_day,
                eligible=eligible_by_day[comp_day.date],
                rates_on=rates_on,
                prices=prices,
                plans=plans,
                standalone_2027=standalone,
            )
            for comp_day in comparison.days
        )

    has_fixed_support = _has_fixed_support(regime_rows, span_days)
    final_plans = (
        DeviationPlans()
        if standalone_2027 and not has_fixed_support
        else final_plan_read(plant, month_start, end_date)
    )
    plans = DeviationPlans() if standalone_2027 else final_plans
    built_days = build_days(plans, standalone_2027)
    if plans.final_mwh is not None and not _last_plan_ready(built_days):
        plans = replace(plans, final_mwh=None)
        built_days = build_days(plans)

    if standalone_2027 and any(
        day.compared_hours or "price_out_of_range" in day.not_calculated_by_reason
        for day in built_days
    ):
        plan_mode: PlanMode = "unpublished_2027"
    elif has_any_plan or plans.final_mwh:
        plan_mode = "paired"
    else:
        plan_mode = "no_plan"
        if standalone_2027:
            # Re-run in paired mode so missing-plan hours count accurately.
            built_days = build_days(plans)

    if end_date >= LAW_START and not quarter_hour_unsupported:
        support = support_prices_read(plant, month_start, end_date)
        built_days = tuple(
            _with_support(
                day, support.on(day.date), rates_by_day[day.date].support_terms, final_plans
            )
            if day.date >= LAW_START
            and eligible_by_day[day.date]
            and not rates_by_day[day.date].quarter_hour
            else day
            for day in built_days
        )
    loss = total_support(day.support_loss for day in built_days)
    compared_hours = sum(day.compared_hours for day in built_days)
    compared_days = sum(1 for day in built_days if day.compared_hours > 0)
    calculated_afterwards_days = sum(
        1 for day in built_days if day.compared_hours > 0 and day.forecast_calculated_afterwards
    )
    outage_hours = sum(day.outage_hours for day in built_days)
    no_forecast_hours = sum(day.no_forecast_hours for day in built_days)
    not_calculated_hours = sum(day.not_calculated_hours for day in built_days)
    reason_totals: Counter[NotCalculatedReason] = Counter()
    for day in built_days:
        reason_totals.update(day.not_calculated_by_reason)
    not_calculated_by_reason = {
        reason: reason_totals[reason]
        for reason in NOT_CALCULATED_REASONS
        if reason_totals[reason] > 0
    }

    compared_plan = _sum_pairs([day.compared_plan for day in built_days])
    compared_forecast = _sum_pairs([day.compared_forecast for day in built_days])
    no_forecast_plan = _sum_pairs([day.no_forecast_plan for day in built_days])

    is_partial_month = end_date < month_end
    has_calculated = (compared_hours + no_forecast_hours) > 0
    if not has_calculated:
        production_basis: ProductionBasis = "none"
    elif not any(day.provisional_production for day in built_days) and all(
        day.all_settled_production for day in built_days
    ):
        production_basis = "settled"
    else:
        production_basis = "provisional"

    rates_used = _month_rate_notes(
        rates_by_day, span_days, {day.date for day in built_days if day.support_loss}
    )
    any_rate_not_final = any(not note.is_final for note in rates_used)

    return MonthErrorCost(
        tenant_id=comparison.tenant_id,
        workspace_name=comparison.workspace_name,
        region_id=comparison.region_id,
        plant_id=comparison.plant_id,
        plant_name=comparison.plant_name,
        timezone=comparison.timezone,
        month=f"{month_start.year:04d}-{month_start.month:02d}",
        start_date=month_start,
        end_date=end_date,
        month_end=month_end,
        is_partial_month=is_partial_month,
        evaluated_at=comparison.evaluated_at,
        display_units=comparison.display_units,
        quarter_hour_unsupported=quarter_hour_unsupported,
        rates_missing_all=rates_missing_all,
        plan_mode=plan_mode,
        kupst_plan="last" if plans.final_mwh is not None else "first",
        production_basis=production_basis,
        compared_hours=compared_hours,
        compared_days=compared_days,
        calculated_afterwards_days=calculated_afterwards_days,
        compared_plan=compared_plan,
        compared_forecast=compared_forecast,
        outage_hours=outage_hours,
        no_forecast_hours=no_forecast_hours,
        no_forecast_plan=no_forecast_plan,
        not_calculated_hours=not_calculated_hours,
        not_calculated_by_reason=not_calculated_by_reason,
        billing_segments=_billing_segments(regime_rows, span_days),
        has_fixed_support=has_fixed_support,
        support_loss=loss,
        support_pending=loss is None and any(day.support_pending for day in built_days),
        compared_plan_imbalance_open=any(day.compared_plan_imbalance_open for day in built_days),
        compared_forecast_imbalance_open=any(
            day.compared_forecast_imbalance_open for day in built_days
        ),
        no_forecast_imbalance_open=any(day.no_forecast_imbalance_open for day in built_days),
        any_rate_not_final=any_rate_not_final,
        fault_surcharge_segments=_fault_surcharge_segments(rates_by_day, span_days),
        rates_used=rates_used,
        days=built_days,
    )


def _amount(value: Decimal | None, whole_tl: bool) -> str | None:
    if value is None or not whole_tl:
        return format_kurus(value)
    return str(int(value.to_integral_value(rounding=ROUND_HALF_UP)))


def _pair_payload(pair: CostPair | None, whole_tl: bool) -> dict[str, str | None] | None:
    if pair is None:
        return None
    return {
        "imbalance_tl": _amount(pair.imbalance_tl, whole_tl),
        "kupst_tl": _amount(pair.kupst_tl, whole_tl),
    }


def _plan_payload(pair: CostPair | None, whole_tl: bool) -> dict[str, Any] | None:
    amounts = _pair_payload(pair, whole_tl)
    if pair is None or amounts is None:
        return None
    return {
        **amounts,
        "imbalance_hours": pair.imbalance_hours,
        "kupst_hours": pair.kupst_hours,
        "kupst_lower_bound": pair.kupst_lower_bound,
    }


def _diff_payload(
    plan: CostPair | None, forecast: CostPair | None, whole_tl: bool = False
) -> dict[str, str | None] | None:
    if plan is None or forecast is None:
        return None
    return {
        "imbalance_tl": _amount(
            forecast.imbalance_tl - plan.imbalance_tl
            if plan.imbalance_tl is not None and forecast.imbalance_tl is not None
            else None,
            whole_tl,
        ),
        "kupst_tl": _amount(
            forecast.kupst_tl - plan.kupst_tl
            if not plan.kupst_lower_bound
            and plan.kupst_tl is not None
            and forecast.kupst_tl is not None
            else None,
            whole_tl,
        ),
    }


def cost_basis(days: Sequence[DayErrorCost], group: ErrorCostGroup) -> ProductionBasis:
    basis: ProductionBasis = "none"
    for day in days:
        for hour in day.hours:
            if hour.group == group and (
                group != "no_forecast"
                or hour.plan_imbalance_tl is not None
                or hour.plan_kupst_tl is not None
            ):
                if hour.provisional_production or not hour.settled_production:
                    return "provisional"
                basis = "settled"
    return basis


def billed_for(
    data: MonthErrorCost, group: Literal["compared", "no_forecast", "support"]
) -> list[BillingSegment]:
    billed = [
        day.date
        for day in data.days
        if (
            day.support_loss and day.support_loss.priced_hours
            if group == "support"
            else day.compared_hours
            if group == "compared"
            else day.no_forecast_plan
        )
    ]
    result: list[BillingSegment] = []
    for segment in data.billing_segments:
        dates = [day for day in billed if segment.from_day <= day <= segment.to_day]
        if dates:
            result.append(replace(segment, from_day=dates[0], to_day=dates[-1]))
    return result


def _support_payload(
    loss: SupportLoss | None, whole_tl: bool, pending: bool = False
) -> dict[str, Any]:
    if loss is None:
        return {"support_pending": True} if pending else {}
    return {
        "support_loss": {
            "total_tl": _amount(loss.total_tl, whole_tl),
            "priced_hours": loss.priced_hours,
            "plan_tl": _amount(loss.plan_tl, whole_tl),
            "forecast_tl": _amount(loss.forecast_tl, whole_tl),
            "difference_tl": _amount(loss.difference_tl, whole_tl),
            "hours": loss.hours,
            "plan_only_hours": loss.plan_only_hours,
            "plan_only_tl": _amount(loss.plan_only_tl, whole_tl),
            "plan_mwh": loss.plan_mwh,
            "candidate_mwh": loss.candidate_mwh,
            "lower_bound": loss.lower_bound,
            "provisional": loss.provisional,
            "not_calculated_by_reason": loss.not_calculated_by_reason,
        }
    }


def error_cost_payload(result: MonthErrorCost, *, whole_tl: bool = False) -> dict[str, Any]:
    hourly_quantum = result.display_units.hourly_quantum_mwh
    return {
        "tenant_id": result.tenant_id,
        "workspace_name": result.workspace_name,
        "region_id": result.region_id,
        "plant_id": result.plant_id,
        "timezone": result.timezone,
        "month": result.month,
        "start_date": result.start_date,
        "end_date": result.end_date,
        "month_end": result.month_end,
        "is_partial_month": result.is_partial_month,
        "evaluated_at": result.evaluated_at,
        "display_units": result.display_units.as_dict(),
        "quarter_hour_unsupported": result.quarter_hour_unsupported,
        "rates_missing_all": result.rates_missing_all,
        "plan_mode": result.plan_mode,
        **({"kupst_plan": result.kupst_plan} if result.plan_mode == "paired" else {}),
        "production_basis": result.production_basis,
        "compared_basis": cost_basis(result.days, "compared"),
        "excluded_basis": cost_basis(result.days, "no_forecast"),
        "compared_billing": billed_for(result, "compared"),
        "excluded_billing": billed_for(result, "no_forecast"),
        "compared_hours": result.compared_hours,
        "compared_days": result.compared_days,
        "calculated_afterwards_days": result.calculated_afterwards_days,
        "compared_plan": _plan_payload(result.compared_plan, whole_tl),
        "compared_forecast": _pair_payload(result.compared_forecast, whole_tl),
        "compared_difference": _diff_payload(
            result.compared_plan, result.compared_forecast, whole_tl
        ),
        "outage_hours": result.outage_hours,
        "no_forecast_hours": result.no_forecast_hours,
        "no_forecast_plan": _plan_payload(result.no_forecast_plan, whole_tl),
        "not_calculated_hours": result.not_calculated_hours,
        "not_calculated_by_reason": dict(result.not_calculated_by_reason),
        "billing_segments": [
            {
                "seller": segment.seller,
                "seller_other": segment.seller_other,
                "from_day": segment.from_day,
                "to_day": segment.to_day,
            }
            for segment in result.billing_segments
        ],
        "has_fixed_support": result.has_fixed_support,
        **_support_payload(result.support_loss, whole_tl, result.support_pending),
        **({"support_billing": billed_for(result, "support")} if result.support_loss else {}),
        "compared_plan_imbalance_open": result.compared_plan_imbalance_open,
        "compared_forecast_imbalance_open": result.compared_forecast_imbalance_open,
        "no_forecast_imbalance_open": result.no_forecast_imbalance_open,
        "any_rate_not_final": result.any_rate_not_final,
        "fault_surcharge_segments": [
            {
                "threshold": segment.threshold,
                "increase_percent": segment.increase_percent,
                "from_day": segment.from_day,
                "to_day": segment.to_day,
            }
            for segment in result.fault_surcharge_segments
        ],
        "rates_used": [
            {
                "code": note.code,
                "title": note.title,
                "unit": note.unit,
                "value": str(note.value),
                "from_day": note.from_day,
                "to_day": note.to_day,
                "decision_first_day": note.decision_first_day,
                "decision_title": note.decision_title,
                "article": note.article,
                "gazette_url": note.gazette_url,
                "is_final": note.is_final,
            }
            for note in result.rates_used
        ],
        "days": [
            {
                "date": day_row.date,
                **_support_payload(day_row.support_loss, whole_tl, day_row.support_pending),
                "compared_basis": cost_basis((day_row,), "compared"),
                "excluded_basis": cost_basis((day_row,), "no_forecast"),
                "compared_hours": day_row.compared_hours,
                "outage_hours": day_row.outage_hours,
                "no_forecast_hours": day_row.no_forecast_hours,
                "not_calculated_hours": day_row.not_calculated_hours,
                "not_calculated_by_reason": dict(day_row.not_calculated_by_reason),
                "compared_plan": _plan_payload(day_row.compared_plan, whole_tl),
                "compared_forecast": _pair_payload(day_row.compared_forecast, whole_tl),
                "compared_difference": _diff_payload(
                    day_row.compared_plan, day_row.compared_forecast, whole_tl
                ),
                "no_forecast_plan": _plan_payload(day_row.no_forecast_plan, whole_tl),
                "compared_plan_imbalance_open": day_row.compared_plan_imbalance_open,
                "compared_forecast_imbalance_open": day_row.compared_forecast_imbalance_open,
                "no_forecast_imbalance_open": day_row.no_forecast_imbalance_open,
                "forecast_slot_at": day_row.forecast_slot_at,
                "forecast_calculated_afterwards": day_row.forecast_calculated_afterwards,
                "provisional_production": day_row.provisional_production,
                "hours": [
                    {
                        "start": hour.start,
                        **_support_payload(hour.support_loss, whole_tl),
                        "end": hour.end,
                        "outage": hour.outage,
                        "group": hour.group,
                        "reason": hour.reason,
                        "actual_energy_mwh": rounded_mwh(hour.actual_mwh, quantum=hourly_quantum),
                        "planned_energy_mwh": rounded_mwh(hour.plan_mwh, quantum=hourly_quantum),
                        **(
                            {
                                "final_plan_mwh": rounded_mwh(
                                    hour.final_plan_mwh, quantum=hourly_quantum
                                )
                            }
                            if result.plan_mode == "paired" or hour.support_loss
                            else {}
                        ),
                        "forecast_energy_mwh": rounded_mwh(
                            hour.forecast_mwh, quantum=hourly_quantum
                        ),
                        "ptf": format_kurus(hour.ptf),
                        "smf": format_kurus(hour.smf),
                        "direction": hour.direction.value if hour.direction is not None else None,
                        "plan_imbalance_tl": _amount(hour.plan_imbalance_tl, whole_tl),
                        "plan_kupst_tl": _amount(hour.plan_kupst_tl, whole_tl),
                        "forecast_imbalance_tl": _amount(hour.forecast_imbalance_tl, whole_tl),
                        "forecast_kupst_tl": _amount(hour.forecast_kupst_tl, whole_tl),
                        "provisional_production": hour.provisional_production,
                        "imbalance_open": hour.imbalance_open,
                    }
                    for hour in day_row.hours
                ],
            }
            for day_row in result.days
        ],
    }
