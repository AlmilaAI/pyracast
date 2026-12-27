from calendar import monthrange
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Literal, Protocol, cast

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
    deviation_cost,
    imbalance_cost,
)
from pyracast.plants.capacity import Row as CapacityRow
from pyracast.plants.capacity import in_force, plant_capacity, with_latest_capacity
from pyracast.plants.compared_hours import rounded_mwh
from pyracast.plants.display_units import DisplayUnits
from pyracast.plants.history import PendingCallsReader
from pyracast.plants.issued_forecasts import counted_outage_ids
from pyracast.plants.models import (
    LicenceKind,
    MethodIssue,
    MethodIssueVersion,
    Plant,
    SellerKind,
)
from pyracast.plants.performance import ComparedDay, ComparedInterval, production_comparison
from pyracast.plants.plan_source import OfficialPlanRead
from pyracast.plants.production import plant_today
from pyracast.plants.regime import FIXED_PRICE_SCHEMES, RegimeRow, plant_regime, with_latest_regime
from pyracast.regions.models import Region

ZERO = Decimal(0)
KURUS = Decimal("0.01")
MIN_MONTH_YEAR = 2020
OUTAGE_GATE_CLOCK = time(9, 0)
UNPUBLISHED_PLAN_YEAR = 2027

type ErrorCostGroup = Literal["compared", "outage", "no_forecast", "not_calculated"]
type NotCalculatedReason = Literal[
    "quarter_hour",
    "rate_missing",
    "curtailed",
    "grid_outage",
    "missing_output",
    "missing_plan",
    "missing_price",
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

    @property
    def complete(self) -> bool:
        return (
            not self.quarter_hour
            and self.formula is not None
            and bool(self.imbalance_terms)
            and self.deviation_terms is not None
        )


type DayRatesLookup = Callable[[date], ErrorCostDayRates]
type DayRatesReader = Callable[[], DayRatesLookup]


@dataclass(frozen=True, slots=True)
class PlanPublicationEvidence:
    any_published_hours: bool
    unpublished_days: frozenset[date]


type PlanPublicationReader = Callable[[Plant, date, date, datetime], PlanPublicationEvidence]


@dataclass(frozen=True, slots=True)
class OutageRecord:
    kind: str
    effect: str
    stations_out: tuple[int, ...]
    available_dc_mw: float | None


class OutageHistory(Protocol):
    def active_in(
        self, start: datetime, end: datetime, known_at: datetime
    ) -> tuple[OutageRecord, ...]: ...

    def pinned_in(
        self, start: datetime, end: datetime, revision_ids: Sequence[int]
    ) -> tuple[OutageRecord, ...]: ...


type OutageHistoryReader = Callable[[int, datetime], OutageHistory]


@dataclass(frozen=True, slots=True)
class CostPair:
    imbalance_tl: Decimal
    kupst_tl: Decimal


@dataclass(frozen=True, slots=True)
class HourErrorCost:
    start: datetime
    end: datetime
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
    settled_production: bool = False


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
    outage_plan: CostPair | None
    no_forecast_plan: CostPair | None
    forecast_slot_at: datetime | None
    forecast_calculated_afterwards: bool
    provisional_production: bool
    hours: tuple[HourErrorCost, ...]
    all_settled_production: bool = False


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
    outage_plan: CostPair | None
    no_forecast_hours: int
    no_forecast_plan: CostPair | None
    not_calculated_hours: int
    not_calculated_by_reason: Mapping[NotCalculatedReason, int]
    billing_segments: tuple[BillingSegment, ...]
    has_fixed_support: bool
    imbalance_not_final_year: int | None
    any_rate_not_final: bool
    fault_surcharge_segments: tuple[FaultSurchargeSegment, ...]
    rates_used: tuple[MonthRateNote, ...]
    days: tuple[DayErrorCost, ...]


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


def _outage_signature(
    records: Sequence[OutageRecord],
) -> Counter[tuple[str, tuple[int, ...], float | None]]:
    return Counter((row.effect, row.stations_out, row.available_dc_mw) for row in records)


def _outage_gate_cutoff(market_day: date) -> datetime:
    return datetime.combine(
        market_day - timedelta(days=1), OUTAGE_GATE_CLOCK, MARKET_ZONE
    ).astimezone(UTC)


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
    rates_by_day: Mapping[date, ErrorCostDayRates], days: Sequence[date]
) -> tuple[MonthRateNote, ...]:
    spans: dict[tuple[str, int], MonthRateNote] = {}
    order: list[tuple[str, int]] = []
    for day in days:
        day_rate = rates_by_day[day]
        for rule in day_rate.used_rules:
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
    return CostPair(
        sum((pair.imbalance_tl for pair in present), ZERO),
        sum((pair.kupst_tl for pair in present), ZERO),
    )


def _classify_hour(
    interval: ComparedInterval,
    *,
    eligible: bool,
    day_rates: ErrorCostDayRates,
    market_price: MarketHourPrice | None,
    outage_history: OutageHistory,
    now: datetime,
    standalone_2027: bool,
    forecast_revision_ids: tuple[int, ...] | None = None,
) -> HourErrorCost:
    start_utc = interval.start.astimezone(UTC)
    end_utc = interval.end.astimezone(UTC)
    market_day = start_utc.astimezone(MARKET_ZONE).date()
    ptf = market_price.day_ahead if market_price is not None else None
    smf = market_price.balancing if market_price is not None else None
    direction = market_price.direction if market_price is not None else None

    def not_calculated(reason: NotCalculatedReason) -> HourErrorCost:
        return HourErrorCost(
            start=start_utc,
            end=end_utc,
            group="not_calculated",
            reason=reason,
            actual_mwh=interval.actual_energy_mwh,
            plan_mwh=interval.planned_energy_mwh,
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
    if not eligible or not imb_terms_map or dev_terms is None:
        return not_calculated("rate_missing")
    if interval.curtailed:
        return not_calculated("curtailed")
    now_incidents = outage_history.active_in(start_utc, end_utc, now)
    if any(inc.kind == "grid" for inc in now_incidents):
        return not_calculated("grid_outage")
    if interval.actual_energy_mwh is None:
        return not_calculated("missing_output")
    if not standalone_2027 and interval.planned_energy_mwh is None:
        return not_calculated("missing_plan")
    prices = market_price.as_prices() if market_price is not None else None
    if prices is None:
        return not_calculated("missing_price")

    imb_terms = imb_terms_map.get(prices.direction)
    if imb_terms is None:
        return not_calculated("rate_missing")
    actual = interval.actual_energy_mwh
    plan = interval.planned_energy_mwh
    forecast = interval.forecast_energy_mwh

    plan_imb = (
        imbalance_cost(actual, plan, prices, imb_terms)
        if plan is not None and not standalone_2027
        else None
    )
    plan_kupst = (
        deviation_cost(actual, plan, prices, dev_terms)
        if plan is not None and not standalone_2027
        else None
    )

    before_incidents = outage_history.active_in(start_utc, end_utc, _outage_gate_cutoff(market_day))
    before_sig = _outage_signature(before_incidents)
    forecast_differs = (
        forecast_revision_ids is not None
        and _outage_signature(outage_history.pinned_in(start_utc, end_utc, forecast_revision_ids))
        != before_sig
    )
    is_outage_group = (
        interval.outage or _outage_signature(now_incidents) != before_sig or forecast_differs
    )
    if is_outage_group:
        return HourErrorCost(
            start=start_utc,
            end=end_utc,
            group="outage",
            reason=None,
            actual_mwh=actual,
            plan_mwh=plan,
            forecast_mwh=forecast,
            ptf=ptf,
            smf=smf,
            direction=direction,
            plan_imbalance_tl=plan_imb,
            plan_kupst_tl=plan_kupst,
            forecast_imbalance_tl=None,
            forecast_kupst_tl=None,
            provisional_production=interval.provisional_production,
            settled_production=interval.settled_production,
        )

    if forecast is None:
        return HourErrorCost(
            start=start_utc,
            end=end_utc,
            group="no_forecast",
            reason=None,
            actual_mwh=actual,
            plan_mwh=plan,
            forecast_mwh=None,
            ptf=ptf,
            smf=smf,
            direction=direction,
            plan_imbalance_tl=plan_imb,
            plan_kupst_tl=plan_kupst,
            forecast_imbalance_tl=None,
            forecast_kupst_tl=None,
            provisional_production=interval.provisional_production,
            settled_production=interval.settled_production,
        )

    forecast_imb = imbalance_cost(actual, forecast, prices, imb_terms)
    forecast_kupst = deviation_cost(actual, forecast, prices, dev_terms)
    return HourErrorCost(
        start=start_utc,
        end=end_utc,
        group="compared",
        reason=None,
        actual_mwh=actual,
        plan_mwh=plan,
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
    )


def _build_day(
    comp_day: ComparedDay,
    *,
    eligible: bool,
    rates_on: DayRatesLookup,
    prices: Mapping[datetime, MarketHourPrice],
    outage_history: OutageHistory,
    now: datetime,
    standalone_2027: bool,
    forecast_revision_ids: tuple[int, ...] | None = None,
) -> DayErrorCost:
    day_rate = rates_on(comp_day.date)
    if not comp_day.hours:
        empty_reason: NotCalculatedReason = (
            "quarter_hour"
            if day_rate.quarter_hour
            else "rate_missing"
            if not eligible or not day_rate.complete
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
            outage_plan=None,
            no_forecast_plan=None,
            forecast_slot_at=comp_day.forecast_slot_at,
            forecast_calculated_afterwards=comp_day.forecast_calculated_afterwards,
            provisional_production=False,
            hours=(),
            all_settled_production=True,
        )

    hours: list[HourErrorCost] = []
    reason_counts: Counter[NotCalculatedReason] = Counter()
    compared_hours = outage_hours = no_forecast_hours = not_calculated_hours = 0
    cmp_plan_imb = cmp_plan_kupst = ZERO
    cmp_fc_imb = cmp_fc_kupst = ZERO
    out_plan_imb = out_plan_kupst = ZERO
    nofc_plan_imb = nofc_plan_kupst = ZERO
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
            outage_history=outage_history,
            now=now,
            standalone_2027=standalone_2027,
            forecast_revision_ids=forecast_revision_ids,
        )
        hours.append(row)
        if row.group == "not_calculated":
            not_calculated_hours += 1
            reason_counts[cast(NotCalculatedReason, row.reason)] += 1
        elif row.group == "outage":
            outage_hours += 1
            if row.plan_imbalance_tl is not None and row.plan_kupst_tl is not None:
                out_plan_imb += row.plan_imbalance_tl
                out_plan_kupst += row.plan_kupst_tl
                has_provisional |= row.provisional_production
                all_settled &= row.settled_production
        elif row.group == "no_forecast":
            no_forecast_hours += 1
            if row.plan_imbalance_tl is not None and row.plan_kupst_tl is not None:
                nofc_plan_imb += row.plan_imbalance_tl
                nofc_plan_kupst += row.plan_kupst_tl
                has_provisional |= row.provisional_production
                all_settled &= row.settled_production
        else:
            compared_hours += 1
            if row.plan_imbalance_tl is not None and row.plan_kupst_tl is not None:
                cmp_plan_imb += row.plan_imbalance_tl
                cmp_plan_kupst += row.plan_kupst_tl
            cmp_fc_imb += cast(Decimal, row.forecast_imbalance_tl)
            cmp_fc_kupst += cast(Decimal, row.forecast_kupst_tl)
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
        compared_plan=(
            CostPair(cmp_plan_imb, cmp_plan_kupst)
            if compared_hours > 0 and not standalone_2027
            else None
        ),
        compared_forecast=(CostPair(cmp_fc_imb, cmp_fc_kupst) if compared_hours > 0 else None),
        outage_plan=(
            CostPair(out_plan_imb, out_plan_kupst)
            if outage_hours > 0 and not standalone_2027
            else None
        ),
        no_forecast_plan=(
            CostPair(nofc_plan_imb, nofc_plan_kupst)
            if no_forecast_hours > 0 and not standalone_2027
            else None
        ),
        forecast_slot_at=comp_day.forecast_slot_at,
        forecast_calculated_afterwards=comp_day.forecast_calculated_afterwards,
        provisional_production=has_provisional,
        hours=tuple(hours),
        all_settled_production=all_settled,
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


def _forecast_outage_revisions(days: Sequence[ComparedDay]) -> dict[date, tuple[int, ...]]:
    """Outage revision IDs pinned on each day's selected forecast, if recorded."""
    version_days = {
        comp_day.forecast_version_id: comp_day.date
        for comp_day in days
        if comp_day.forecast_version_id is not None
    }
    issue_stubs = [
        MethodIssue(pk=comp_day.forecast_issue_id)
        for comp_day in days
        if comp_day.forecast_version_id is None and comp_day.forecast_issue_id is not None
    ]
    by_day: dict[date, tuple[int, ...]] = {}
    if issue_stubs:
        for target_day, ids in counted_outage_ids(issue_stubs).items():
            by_day[target_day] = tuple(int(pk) for pk in ids)
    if version_days:
        for version_id, ids in MethodIssueVersion.objects.filter(
            pk__in=list(version_days)
        ).values_list("pk", "incident_revision_ids"):
            by_day[version_days[version_id]] = tuple(int(pk) for pk in ids)
    return by_day


def plant_month_error_cost(
    access: WorkspaceAccess,
    tenant_id: int,
    region_id: int,
    plant_id: int,
    *,
    month: str | None = None,
    official_plan_read: OfficialPlanRead,
    pending_calls: PendingCallsReader | None,
    market_prices_read: MarketPricesReader,
    day_rates_read: DayRatesReader,
    outage_history_read: OutageHistoryReader,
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
            pending_calls=pending_calls,
            market_prices_read=market_prices_read,
            day_rates_read=day_rates_read,
            outage_history_read=outage_history_read,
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
    pending_calls: PendingCallsReader | None,
    market_prices_read: MarketPricesReader,
    day_rates_read: DayRatesReader,
    outage_history_read: OutageHistoryReader,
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
    outage_history = outage_history_read(plant.pk, now)
    forecast_revisions_by_day = _forecast_outage_revisions(comparison.days)

    rates_by_day = {day: rates_on(day) for day in span_days}
    quarter_hour_unsupported = all(rates_by_day[day].quarter_hour for day in span_days)
    rates_missing_all = not quarter_hour_unsupported and all(
        not rates_by_day[day].complete for day in span_days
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

    built_days = tuple(
        _build_day(
            comp_day,
            eligible=eligible_by_day[comp_day.date],
            rates_on=rates_on,
            prices=prices,
            outage_history=outage_history,
            now=now,
            standalone_2027=standalone_2027,
            forecast_revision_ids=forecast_revisions_by_day.get(comp_day.date),
        )
        for comp_day in comparison.days
    )

    if standalone_2027 and any(day.compared_hours > 0 for day in built_days):
        plan_mode: PlanMode = "unpublished_2027"
    elif has_any_plan:
        plan_mode = "paired"
    else:
        plan_mode = "no_plan"
        if standalone_2027:
            # Re-run in paired mode so missing-plan hours count accurately.
            built_days = tuple(
                _build_day(
                    comp_day,
                    eligible=eligible_by_day[comp_day.date],
                    rates_on=rates_on,
                    prices=prices,
                    outage_history=outage_history,
                    now=now,
                    standalone_2027=False,
                    forecast_revision_ids=forecast_revisions_by_day.get(comp_day.date),
                )
                for comp_day in comparison.days
            )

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
    outage_plan = _sum_pairs([day.outage_plan for day in built_days])
    no_forecast_plan = _sum_pairs([day.no_forecast_plan for day in built_days])

    is_partial_month = end_date < month_end
    has_calculated = (compared_hours + outage_hours + no_forecast_hours) > 0
    if not has_calculated:
        production_basis: ProductionBasis = "none"
    elif (
        not is_partial_month
        and not any(day.provisional_production for day in built_days)
        and all(day.all_settled_production for day in built_days)
        and reason_totals["missing_output"] == 0
    ):
        production_basis = "settled"
    else:
        production_basis = "provisional"

    rates_used = _month_rate_notes(rates_by_day, span_days)
    imbalance_not_final_year = next(
        (
            note.from_day.year
            for note in rates_used
            if note.code == "imbalance.formula" and not note.is_final
        ),
        None,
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
        production_basis=production_basis,
        compared_hours=compared_hours,
        compared_days=compared_days,
        calculated_afterwards_days=calculated_afterwards_days,
        compared_plan=compared_plan,
        compared_forecast=compared_forecast,
        outage_hours=outage_hours,
        outage_plan=outage_plan,
        no_forecast_hours=no_forecast_hours,
        no_forecast_plan=no_forecast_plan,
        not_calculated_hours=not_calculated_hours,
        not_calculated_by_reason=not_calculated_by_reason,
        billing_segments=_billing_segments(regime_rows, span_days),
        has_fixed_support=_has_fixed_support(regime_rows, span_days),
        imbalance_not_final_year=imbalance_not_final_year,
        any_rate_not_final=any_rate_not_final,
        fault_surcharge_segments=_fault_surcharge_segments(rates_by_day, span_days),
        rates_used=rates_used,
        days=built_days,
    )


def _pair_payload(pair: CostPair | None) -> dict[str, str] | None:
    if pair is None:
        return None
    return {
        "imbalance_tl": format_kurus(pair.imbalance_tl) or "0.00",
        "kupst_tl": format_kurus(pair.kupst_tl) or "0.00",
    }


def _diff_payload(plan: CostPair | None, forecast: CostPair | None) -> dict[str, str] | None:
    if plan is None or forecast is None:
        return None
    imb_diff = quantize_kurus(forecast.imbalance_tl - plan.imbalance_tl)
    kupst_diff = quantize_kurus(forecast.kupst_tl - plan.kupst_tl)
    return {
        "imbalance_tl": format_kurus(imb_diff) or "0.00",
        "kupst_tl": format_kurus(kupst_diff) or "0.00",
    }


def error_cost_payload(result: MonthErrorCost) -> dict[str, Any]:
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
        "production_basis": result.production_basis,
        "compared_hours": result.compared_hours,
        "compared_days": result.compared_days,
        "calculated_afterwards_days": result.calculated_afterwards_days,
        "compared_plan": _pair_payload(result.compared_plan),
        "compared_forecast": _pair_payload(result.compared_forecast),
        "compared_difference": _diff_payload(result.compared_plan, result.compared_forecast),
        "outage_hours": result.outage_hours,
        "outage_plan": _pair_payload(result.outage_plan),
        "no_forecast_hours": result.no_forecast_hours,
        "no_forecast_plan": _pair_payload(result.no_forecast_plan),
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
        "imbalance_not_final_year": result.imbalance_not_final_year,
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
                "compared_hours": day_row.compared_hours,
                "outage_hours": day_row.outage_hours,
                "no_forecast_hours": day_row.no_forecast_hours,
                "not_calculated_hours": day_row.not_calculated_hours,
                "not_calculated_by_reason": dict(day_row.not_calculated_by_reason),
                "compared_plan": _pair_payload(day_row.compared_plan),
                "compared_forecast": _pair_payload(day_row.compared_forecast),
                "compared_difference": _diff_payload(
                    day_row.compared_plan, day_row.compared_forecast
                ),
                "outage_plan": _pair_payload(day_row.outage_plan),
                "no_forecast_plan": _pair_payload(day_row.no_forecast_plan),
                "forecast_slot_at": day_row.forecast_slot_at,
                "forecast_calculated_afterwards": day_row.forecast_calculated_afterwards,
                "provisional_production": day_row.provisional_production,
                "hours": [
                    {
                        "start": hour.start,
                        "end": hour.end,
                        "group": hour.group,
                        "reason": hour.reason,
                        "actual_energy_mwh": rounded_mwh(hour.actual_mwh, quantum=hourly_quantum),
                        "planned_energy_mwh": rounded_mwh(hour.plan_mwh, quantum=hourly_quantum),
                        "forecast_energy_mwh": rounded_mwh(
                            hour.forecast_mwh, quantum=hourly_quantum
                        ),
                        "ptf": format_kurus(hour.ptf),
                        "smf": format_kurus(hour.smf),
                        "direction": hour.direction.value if hour.direction is not None else None,
                        "plan_imbalance_tl": format_kurus(hour.plan_imbalance_tl),
                        "plan_kupst_tl": format_kurus(hour.plan_kupst_tl),
                        "forecast_imbalance_tl": format_kurus(hour.forecast_imbalance_tl),
                        "forecast_kupst_tl": format_kurus(hour.forecast_kupst_tl),
                        "provisional_production": hour.provisional_production,
                    }
                    for hour in day_row.hours
                ],
            }
            for day_row in result.days
        ],
    }
