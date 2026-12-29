"""Pure Decimal arithmetic for Evidence and CFO Trial Approval packs."""

from collections import Counter, defaultdict
from collections.abc import Sequence
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from pyracast.errors import DomainError, ErrorCode
from pyracast.outreach.pack_guardrails import MIN_DAY_COVERAGE_SHARE, count_qualified_paired_days
from pyracast.outreach.pack_types import (
    AnnualEnergySource,
    BreakevenSummary,
    CoverageSummary,
    DayRankingRow,
    HourRankingRow,
    PackHour,
    YieldBasis,
)

ZERO = Decimal(0)
HUNDRED = Decimal(100)
DAYS_IN_YEAR = Decimal(365)
TWO_DECIMALS = Decimal("0.01")
THREE_DECIMALS = Decimal("0.001")
CLEAR_SHARE = Decimal("0.10")
RANK_LIMIT = 3


def round_decimal(value: Decimal, quantum: Decimal) -> Decimal:
    rounded = value.quantize(quantum, rounding=ROUND_HALF_UP)
    return ZERO.quantize(quantum) if rounded == 0 else rounded


def validate_annual_price(price: Decimal) -> Decimal:
    if not isinstance(price, Decimal) or not price.is_finite() or price <= ZERO:
        raise DomainError(
            ErrorCode.INVALID_REQUEST,
            "Annual subscription price must be a finite positive number.",
            field="annual_price_tl",
        )
    exponent = price.as_tuple().exponent
    if isinstance(exponent, int) and exponent < -2:
        raise DomainError(
            ErrorCode.INVALID_REQUEST,
            "Annual subscription price accepts at most two decimal places.",
            field="annual_price_tl",
        )
    return price


def compute_coverage(hours: Sequence[PackHour], *, period_days: int) -> CoverageSummary:
    expected_hours = len(hours)
    paired_hours = sum(1 for hour in hours if hour.paired_with_plan)
    paired_days = count_qualified_paired_days(hours)
    declared_stop_hours = sum(1 for hour in hours if hour.declared_stop)
    left_out: Counter[str] = Counter()
    for hour in hours:
        if hour.left_out_reason is not None:
            left_out[hour.left_out_reason] += 1
    coverage_pct = (
        round_decimal(HUNDRED * Decimal(paired_hours) / Decimal(expected_hours), Decimal("0.1"))
        if expected_hours > 0
        else Decimal("0.0")
    )
    stop_pct = (
        round_decimal(
            HUNDRED * Decimal(declared_stop_hours) / Decimal(expected_hours), Decimal("0.1")
        )
        if expected_hours > 0
        else Decimal("0.0")
    )
    return CoverageSummary(
        period_days=period_days,
        expected_hours=expected_hours,
        paired_days=paired_days,
        paired_hours=paired_hours,
        coverage_percent=coverage_pct,
        declared_stop_hours=declared_stop_hours,
        declared_stop_percent=stop_pct,
        left_out_counts=dict(sorted(left_out.items())),
    )


def compute_paired_mae(hours: Sequence[PackHour]) -> tuple[Decimal, Decimal, Decimal]:
    """Return (forecast_mae_mwh, kgup_mae_mwh, lead_mwh) over paired hours, unrounded internally."""
    paired = [hour for hour in hours if hour.paired_with_plan]
    count = Decimal(len(paired))
    forecast_abs = sum(
        (
            abs(hour.forecast_mwh - hour.actual_mwh)
            for hour in paired
            if hour.forecast_mwh is not None and hour.actual_mwh is not None
        ),
        ZERO,
    )
    plan_abs = sum(
        (
            abs(hour.plan_mwh - hour.actual_mwh)
            for hour in paired
            if hour.plan_mwh is not None and hour.actual_mwh is not None
        ),
        ZERO,
    )
    forecast_mae = forecast_abs / count
    plan_mae = plan_abs / count
    return (
        round_decimal(forecast_mae, THREE_DECIMALS),
        round_decimal(plan_mae, THREE_DECIMALS),
        round_decimal(plan_mae - forecast_mae, THREE_DECIMALS),
    )


def compute_trial_mae(
    hours: Sequence[PackHour],
) -> tuple[Decimal | None, int, Decimal | None, Decimal | None]:
    """Return (all_forecast_mae, paired_plan_hours, paired_forecast_mae, kgup_mae)."""
    forecast_paired = [hour for hour in hours if hour.paired_forecast_only]
    if not forecast_paired:
        return None, 0, None, None
    forecast_abs = sum(
        (
            abs(hour.forecast_mwh - hour.actual_mwh)
            for hour in forecast_paired
            if hour.forecast_mwh is not None and hour.actual_mwh is not None
        ),
        ZERO,
    )
    forecast_mae = round_decimal(forecast_abs / Decimal(len(forecast_paired)), THREE_DECIMALS)

    plan_paired = [hour for hour in forecast_paired if hour.plan_mwh is not None]
    if not plan_paired:
        return forecast_mae, 0, None, None
    paired_fc_abs = sum(
        (
            abs(hour.forecast_mwh - hour.actual_mwh)
            for hour in plan_paired
            if hour.forecast_mwh is not None and hour.actual_mwh is not None
        ),
        ZERO,
    )
    plan_abs = sum(
        (
            abs(hour.plan_mwh - hour.actual_mwh)
            for hour in plan_paired
            if hour.plan_mwh is not None and hour.actual_mwh is not None
        ),
        ZERO,
    )
    count = Decimal(len(plan_paired))
    return (
        forecast_mae,
        len(plan_paired),
        round_decimal(paired_fc_abs / count, THREE_DECIMALS),
        round_decimal(plan_abs / count, THREE_DECIMALS),
    )


def _daily_rows(hours: Sequence[PackHour], *, require_plan: bool) -> list[DayRankingRow]:
    expected_by_day: dict[date, int] = defaultdict(int)
    matched_by_day: dict[date, list[PackHour]] = defaultdict(list)
    for hour in hours:
        expected_by_day[hour.day] += 1
        if (require_plan and hour.paired_with_plan) or (
            not require_plan and hour.paired_forecast_only
        ):
            matched_by_day[hour.day].append(hour)

    rows: list[DayRankingRow] = []
    for day in sorted(expected_by_day):
        day_hours = matched_by_day.get(day, [])
        if not day_hours:
            continue
        if Decimal(len(day_hours)) < MIN_DAY_COVERAGE_SHARE * Decimal(expected_by_day[day]):
            continue
        count = Decimal(len(day_hours))
        actual_sum = sum(
            (hour.actual_mwh for hour in day_hours if hour.actual_mwh is not None), ZERO
        )
        fc_err_sum = sum(
            (
                abs(hour.forecast_mwh - hour.actual_mwh)
                for hour in day_hours
                if hour.forecast_mwh is not None and hour.actual_mwh is not None
            ),
            ZERO,
        )
        plan_hours = [hour for hour in day_hours if hour.plan_mwh is not None]
        if plan_hours:
            plan_sum = sum(
                (
                    abs(hour.plan_mwh - hour.actual_mwh)
                    for hour in plan_hours
                    if hour.plan_mwh is not None and hour.actual_mwh is not None
                ),
                ZERO,
            )
            plan_err_sum: Decimal | None = plan_sum
            plan_mae: Decimal | None = plan_sum / Decimal(len(plan_hours))
            lead_mwh: Decimal | None = (
                plan_sum - fc_err_sum if len(plan_hours) == len(day_hours) else None
            )
        else:
            plan_err_sum = None
            plan_mae = None
            lead_mwh = None
        fc_mae = fc_err_sum / count
        rows.append(
            DayRankingRow(
                day=day,
                hours=len(day_hours),
                actual_mwh=actual_sum,
                plan_total_error_mwh=plan_err_sum,
                forecast_total_error_mwh=fc_err_sum,
                lead_mwh=lead_mwh,
                plan_mae_mwh=plan_mae,
                forecast_mae_mwh=fc_mae,
            )
        )
    return rows


def rank_days_and_hours(
    hours: Sequence[PackHour],
) -> tuple[tuple[DayRankingRow, ...], tuple[DayRankingRow, ...], tuple[HourRankingRow, ...]]:
    """Return (strongest_3_days, worst_3_days, worst_3_hours) using unrounded Decimal values."""
    daily = _daily_rows(hours, require_plan=True)
    strongest = tuple(
        sorted(
            daily,
            key=lambda row: (-(row.lead_mwh if row.lead_mwh is not None else ZERO), row.day),
        )[:RANK_LIMIT]
    )
    worst_days = tuple(sorted(daily, key=lambda row: (-row.forecast_mae_mwh, row.day))[:RANK_LIMIT])
    hour_rows = [
        HourRankingRow(
            day=hour.day,
            start=hour.start,
            actual_mwh=hour.actual_mwh,
            plan_mwh=hour.plan_mwh,
            forecast_mwh=hour.forecast_mwh,
            plan_error_mwh=abs(hour.plan_mwh - hour.actual_mwh),
            forecast_error_mwh=abs(hour.forecast_mwh - hour.actual_mwh),
        )
        for hour in hours
        if hour.paired_with_plan
        and hour.actual_mwh is not None
        and hour.plan_mwh is not None
        and hour.forecast_mwh is not None
    ]
    worst_hours = tuple(
        sorted(hour_rows, key=lambda row: (-row.forecast_error_mwh, row.start))[:RANK_LIMIT]
    )
    return strongest, worst_days, worst_hours


def worst_trial_day(hours: Sequence[PackHour]) -> DayRankingRow | None:
    daily = _daily_rows(hours, require_plan=False)
    if not daily:
        return None
    return min(daily, key=lambda row: (-row.forecast_mae_mwh, row.day))


def evidence_verdict(hours: Sequence[PackHour]) -> str:
    """Honest verdict over the exact same paired_with_plan hour set as overall MAE."""
    by_day_lead: dict[date, Decimal] = defaultdict(lambda: ZERO)
    plan_total = ZERO
    ours_total = ZERO
    for hour in hours:
        if (
            hour.paired_with_plan
            and hour.actual_mwh is not None
            and hour.plan_mwh is not None
            and hour.forecast_mwh is not None
        ):
            p_err = abs(hour.plan_mwh - hour.actual_mwh)
            f_err = abs(hour.forecast_mwh - hour.actual_mwh)
            plan_total += p_err
            ours_total += f_err
            by_day_lead[hour.day] += p_err - f_err
    lead = plan_total - ours_total
    if ours_total > ZERO and -lead >= CLEAR_SHARE * ours_total:
        return "plan_closer"
    if plan_total <= ZERO or lead < CLEAR_SHARE * plan_total:
        return "no_clear_difference"
    ranked = sorted(by_day_lead.values(), reverse=True)
    without_best = sum(ranked[RANK_LIMIT:], ZERO)
    if without_best <= ZERO:
        return "few_days"
    return "closer"


def compute_breakeven(
    *,
    annual_price_tl: Decimal,
    vat_included: bool,
    capacity_ac_mw: Decimal | None,
    capacity_dc_mw: Decimal | None,
    capacity_source: str,
    last_12_settled_mwh: Decimal | None,
    last_12_period_label: str | None,
    measured_period_mwh: Decimal | None,
    measured_days: int | None,
    measured_period_label: str | None,
    allow_annualized_period: bool,
    annualization_eligible: bool = True,
    capacity_changed_in_period: bool,
    annual_yield_mwh_per_mw: Decimal | None,
    annual_yield_basis: YieldBasis | None,
    annual_yield_source: str | None,
) -> BreakevenSummary:
    price = validate_annual_price(annual_price_tl)

    if last_12_settled_mwh is not None and last_12_settled_mwh > ZERO:
        breakeven = round_decimal(price / last_12_settled_mwh, TWO_DECIMALS)
        return BreakevenSummary(
            annual_price_tl=price,
            vat_included=vat_included,
            capacity_ac_mw=capacity_ac_mw,
            capacity_dc_mw=capacity_dc_mw,
            capacity_source=capacity_source,
            energy_source=AnnualEnergySource.LAST_12_SETTLED_MONTHS,
            annual_energy_mwh=round_decimal(last_12_settled_mwh, THREE_DECIMALS),
            breakeven_tl_per_mwh=breakeven,
            energy_period_label=last_12_period_label,
            measured_days=None,
            yield_mwh_per_mw=None,
            yield_basis=None,
            yield_source=None,
        )

    if (
        allow_annualized_period
        and annualization_eligible
        and not capacity_changed_in_period
        and measured_period_mwh is not None
        and measured_period_mwh > ZERO
        and measured_days is not None
        and measured_days > 0
    ):
        annual_energy = measured_period_mwh * DAYS_IN_YEAR / Decimal(measured_days)
        breakeven = round_decimal(price / annual_energy, TWO_DECIMALS)
        return BreakevenSummary(
            annual_price_tl=price,
            vat_included=vat_included,
            capacity_ac_mw=capacity_ac_mw,
            capacity_dc_mw=capacity_dc_mw,
            capacity_source=capacity_source,
            energy_source=AnnualEnergySource.ANNUALIZED_MEASURED_PERIOD,
            annual_energy_mwh=round_decimal(annual_energy, THREE_DECIMALS),
            breakeven_tl_per_mwh=breakeven,
            energy_period_label=measured_period_label,
            measured_days=measured_days,
            yield_mwh_per_mw=None,
            yield_basis=None,
            yield_source=None,
        )

    if annual_yield_mwh_per_mw is not None:
        if not annual_yield_mwh_per_mw.is_finite() or annual_yield_mwh_per_mw <= ZERO:
            raise DomainError(
                ErrorCode.INVALID_REQUEST,
                "Annual yield must be a finite positive number.",
                field="annual_yield_mwh_per_mw",
            )
        if annual_yield_basis not in ("ac", "dc"):
            raise DomainError(
                ErrorCode.INVALID_REQUEST,
                "Specify whether annual yield applies to AC (MWe) or DC (MWp) capacity.",
                field="annual_yield_basis",
            )
        if not annual_yield_source or not annual_yield_source.strip():
            raise DomainError(
                ErrorCode.INVALID_REQUEST,
                "Provide the source of the annual yield assumption.",
                field="annual_yield_source",
            )
        base_mw = capacity_ac_mw if annual_yield_basis == "ac" else capacity_dc_mw
        if base_mw is None or base_mw <= ZERO:
            raise DomainError(
                ErrorCode.INVALID_REQUEST,
                "Matching AC or DC capacity is required for the selected yield basis.",
                field="annual_yield_basis",
            )
        annual_energy = base_mw * annual_yield_mwh_per_mw
        breakeven = round_decimal(price / annual_energy, TWO_DECIMALS)
        return BreakevenSummary(
            annual_price_tl=price,
            vat_included=vat_included,
            capacity_ac_mw=capacity_ac_mw,
            capacity_dc_mw=capacity_dc_mw,
            capacity_source=capacity_source,
            energy_source=AnnualEnergySource.CAPACITY_YIELD,
            annual_energy_mwh=round_decimal(annual_energy, THREE_DECIMALS),
            breakeven_tl_per_mwh=breakeven,
            energy_period_label=None,
            measured_days=None,
            yield_mwh_per_mw=annual_yield_mwh_per_mw,
            yield_basis=annual_yield_basis,
            yield_source=annual_yield_source.strip(),
        )

    return BreakevenSummary(
        annual_price_tl=price,
        vat_included=vat_included,
        capacity_ac_mw=capacity_ac_mw,
        capacity_dc_mw=capacity_dc_mw,
        capacity_source=capacity_source,
        energy_source=AnnualEnergySource.ANNUAL_ENERGY_UNKNOWN,
        annual_energy_mwh=None,
        breakeven_tl_per_mwh=None,
        energy_period_label=None,
        measured_days=None,
        yield_mwh_per_mw=None,
        yield_basis=None,
        yield_source=None,
    )
