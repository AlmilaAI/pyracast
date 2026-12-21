from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, localcontext
from math import fsum
from typing import TYPE_CHECKING, Literal, NamedTuple, TypedDict, TypeIs, get_args

from pyracast.energy import ENERGY_ROUNDING
from pyracast.epias import TIMEZONE as _MARKET_ZONE
from pyracast.forecasts.faults import CALCULATION_FAULTS, log_fault
from pyracast.irradiance import local_day_bounds
from pyracast.plants.compared_hours import (
    as_decimal,
    compared_hours,
    rounded_mean,
    rounded_mwh,
    rounded_sum,
)
from pyracast.plants.comparison_figure import Figure, comparison_figure, usable_hourly_figure
from pyracast.plants.counted_forecasts import CountedGateFigure, DayCountedGates
from pyracast.plants.incident_forecasts import IncidentEvidence
from pyracast.plants.issued_forecasts import (
    comparison_issues_by_id,
    official_plan_issue_ids,
    plans_with_issue_ids,
    versions_by_id,
)
from pyracast.plants.models import (
    MeasurementBasis,
    MethodIssue,
    MethodIssueOrigin,
    MethodIssueVersion,
    Plant,
    PlantProductionPlanHour,
)
from pyracast.plants.plan_financial_scenario import (
    PlanFinancialScenario,
    PlanScenarioHour,
    plan_financial_scenario,
    scenario_hour_cost,
)
from pyracast.plants.plan_source import (
    OfficialPlanHour,
    OfficialPlanHours,
    OfficialPlanRead,
    day_ahead_decision_cutoff,
)

if TYPE_CHECKING:
    from pyracast.plants.production import NativeProduction, NativeProductionDay

type PlanMode = Literal["live", "historical", "automatic"]
type PlanSource = Literal["epias_first_kgup", "company"]
type PlanAvailability = Literal["available", "missing_mapping", "missing_plan", "not_applicable"]
type PlanReplayVerifier = Callable[[int, set[int]], dict[int, bool]]
type ComparisonCloser = Literal["forecast", "plan", "equal"]
PLAN_MODES = ("live", "historical", "automatic")
PLAN_AVAILABILITIES: tuple[str, ...] = get_args(PlanAvailability.__value__)
COMPARISON_CLOSERS = ("forecast", "plan", "equal")
HOUR = timedelta(hours=1)


_DEFAULT_QUANTUM = Decimal("0.01")
_LARGE_DECIMAL = Decimal("1e15")


class ComparisonVerdict(TypedDict):
    closer: ComparisonCloser
    margin_mwh: float
    error_reduction_percent: int | None


def _large_aggregate(values: Sequence[float], *, mean: bool) -> float:
    try:
        return fsum(values) / len(values) if mean else fsum(values)
    except OverflowError:
        if not mean:
            raise
        largest = max(map(abs, values))
        return largest * (fsum(value / largest for value in values) / len(values))


def paired_verdict(
    forecast_errors: Sequence[Decimal],
    plan_errors: Sequence[Decimal],
    *,
    quantum: Decimal = _DEFAULT_QUANTUM,
    mean: bool = True,
) -> ComparisonVerdict | None:
    if not forecast_errors or len(forecast_errors) != len(plan_errors):
        return None
    if any(abs(value) >= _LARGE_DECIMAL for value in forecast_errors) or any(
        abs(value) >= _LARGE_DECIMAL for value in plan_errors
    ):
        try:
            f_val = _large_aggregate([float(value) for value in forecast_errors], mean=mean)
            p_val = _large_aggregate([float(value) for value in plan_errors], mean=mean)
        except OverflowError:
            return None
        diff_val = abs(p_val - f_val)
        margin_mwh = rounded_mwh(diff_val, quantum=quantum)
        if not margin_mwh:
            return {"closer": "equal", "margin_mwh": 0.0, "error_reduction_percent": None}
        closer: ComparisonCloser = "forecast" if f_val < p_val else "plan"
        larger_val = max(f_val, p_val)
        pct = int(
            Decimal(repr((diff_val / larger_val) * 100)).to_integral_value(rounding=ENERGY_ROUNDING)
        )
        return {"closer": closer, "margin_mwh": margin_mwh, "error_reduction_percent": pct}
    sum_f = sum(forecast_errors, Decimal(0))
    sum_p = sum(plan_errors, Decimal(0))
    diff = abs(sum_p - sum_f)
    larger = max(sum_f, sum_p)
    prec = max(28, (larger.adjusted() if larger else 0) + abs(quantum.adjusted()) + 12)
    with localcontext() as context:
        context.prec = prec
        context.rounding = ENERGY_ROUNDING
        raw_margin = diff / Decimal(len(forecast_errors)) if mean else diff
        margin = raw_margin.quantize(quantum)
        if not margin:
            return {"closer": "equal", "margin_mwh": 0.0, "error_reduction_percent": None}
        closer = "forecast" if sum_f < sum_p else "plan"
        pct = int(((diff * Decimal(100)) / larger).to_integral_value(rounding=ENERGY_ROUNDING))
        return {"closer": closer, "margin_mwh": float(margin), "error_reduction_percent": pct}


@dataclass(frozen=True, slots=True)
class AutomaticPick:
    forecast_id: int
    version_id: int | None
    committed_at: datetime


@dataclass(frozen=True, slots=True)
class AutomaticPlanForecasts:
    picks: Mapping[date, AutomaticPick]

    def select(
        self,
        day: date,
        live: Sequence[int],
        historical: Sequence[int],
        cutoff: datetime,
    ) -> tuple[int | None, int | None, Sequence[int]]:
        pick = self.picks.get(day)
        if pick is None:
            return None, None, ()
        if pick.forecast_id in live:
            if pick.committed_at <= cutoff:
                return pick.forecast_id, pick.version_id, ()
            return None, None, ()
        return None, None, (pick.forecast_id,) if pick.forecast_id in historical else ()


class PlanComparisonHour(TypedDict):
    start: datetime
    end: datetime
    planned_energy_mwh: float
    forecast_energy_mwh: float | None
    actual_energy_mwh: float | None
    plan_error_mwh: float | None
    forecast_error_mwh: float | None
    closer: ComparisonCloser | None
    deviation_reduction_mwh: float | None
    provisional_production: bool
    scored: bool
    plan_cost: Decimal | None
    pyracast_cost: Decimal | None
    savings: Decimal | None
    currency: str | None


class PlanComparisonDay(TypedDict):
    forecast_id: int | None
    forecast_version_id: int | None
    forecast_basis: dict[str, object] | None
    source: PlanSource
    measurement_basis: str | None
    measurement_basis_matches: bool
    decision_at: datetime | None
    comparison_cutoff_at: datetime
    forecast_slot_at: datetime | None
    forecast_issued_at: datetime | None
    forecast_calculated_at: datetime | None
    forecast_configuration_assumed: bool | None
    planned_hours: int
    matched_hours: int
    planned_energy_mwh: float | None
    forecast_energy_mwh: float | None
    plan_error_mwh: float | None
    forecast_error_mwh: float | None
    plan_hourly_mae_mwh: float | None
    forecast_hourly_mae_mwh: float | None
    hourly_verdict: ComparisonVerdict | None
    daily_verdict: ComparisonVerdict | None
    hours: tuple[PlanComparisonHour, ...]


class _PlanErrors(TypedDict):
    plan_hourly_mae_mwh: float | None
    forecast_hourly_mae_mwh: float | None


class _PlanErrorSums(TypedDict):
    plan_hourly_error_sum_mwh: float | None
    forecast_hourly_error_sum_mwh: float | None


class _PlanSummary(_PlanErrors, _PlanErrorSums):
    mode: PlanMode
    source: PlanSource
    availability: PlanAvailability
    live_forecast_days: int
    historical_forecast_days: int
    historical_assumed_days: int
    incompatible_plan_days: int
    matched_hours: int
    planned_hours: int
    provisional_hours: int
    hourly_verdict: ComparisonVerdict | None
    hourly_total_verdict: ComparisonVerdict | None
    financial_scenario: PlanFinancialScenario | None


class _HeadToHeadSummary(TypedDict):
    compared_hour_days: int
    forecast_closer_days: int
    plan_closer_days: int
    equal_days: int
    compared_plan_days: int
    plan_daily_mae_mwh: float | None
    forecast_daily_mae_mwh: float | None
    daily_verdict: ComparisonVerdict | None


class PlanComparisonSummary(_PlanSummary, _HeadToHeadSummary):
    pass


@dataclass(frozen=True, slots=True)
class _PlanAmount:
    starts_at: datetime
    energy_mwh: Decimal
    shortfall_cost_per_mwh: Decimal | None = None
    surplus_cost_per_mwh: Decimal | None = None
    currency: str | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class _Plan:
    target_date: date
    source: PlanSource
    basis: str | None
    basis_matches: bool
    cutoff: datetime
    decision: datetime | None = None
    live_issue_id: int | None
    live_version_id: int | None = None
    counted_plan: CountedGateFigure | None = None
    historical_issue_ids: Sequence[int]
    amounts: Sequence[_PlanAmount]

    @property
    def supports_cost(self) -> bool:
        return self.source == "company" and self.basis == MeasurementBasis.NET_EXPORT


@dataclass(frozen=True, slots=True)
class _PlanHour:
    start: datetime
    end: datetime
    planned: Decimal
    forecast: float | None
    actual: float | None
    provisional: bool
    shortfall_cost: Decimal | None
    surplus_cost: Decimal | None
    currency: str | None
    scored: bool = True

    def scenario_hour(self) -> PlanScenarioHour | None:
        if not self.scored or self.actual is None or self.forecast is None:
            return None
        return PlanScenarioHour(
            actual_mwh=Decimal(str(self.actual)),
            plan_mwh=self.planned,
            forecast_mwh=Decimal(str(self.forecast)),
            shortfall_cost_per_mwh=self.shortfall_cost,
            surplus_cost_per_mwh=self.surplus_cost,
            currency=self.currency,
        )

    def report(
        self,
        *,
        priced_basis: bool,
        basis_matches: bool,
        quantum: Decimal = _DEFAULT_QUANTUM,
    ) -> PlanComparisonHour:
        scenario_hour = self.scenario_hour() if priced_basis else None
        costs = scenario_hour_cost(scenario_hour) if scenario_hour is not None else None
        plan_cost, pyracast_cost, savings = costs or (None, None, None)
        raw_plan_err = (
            None
            if not self.scored or not basis_matches or self.actual is None
            else self.planned - as_decimal(self.actual)
        )
        raw_forecast_err = (
            None
            if not self.scored or self.forecast is None or self.actual is None
            else as_decimal(self.forecast) - as_decimal(self.actual)
        )
        raw_reduction = (
            None
            if raw_plan_err is None or raw_forecast_err is None
            else abs(raw_plan_err) - abs(raw_forecast_err)
        )
        verdict = (
            None
            if raw_plan_err is None or raw_forecast_err is None
            else paired_verdict(
                (abs(raw_forecast_err),),
                (abs(raw_plan_err),),
                quantum=quantum,
                mean=False,
            )
        )
        return {
            "start": self.start,
            "end": self.end,
            "planned_energy_mwh": rounded_mwh(self.planned, quantum=quantum),
            "forecast_energy_mwh": rounded_mwh(self.forecast, quantum=quantum),
            "actual_energy_mwh": rounded_mwh(self.actual, quantum=quantum),
            "plan_error_mwh": rounded_mwh(raw_plan_err, quantum=quantum),
            "forecast_error_mwh": rounded_mwh(raw_forecast_err, quantum=quantum),
            "closer": verdict["closer"] if verdict is not None else None,
            "deviation_reduction_mwh": rounded_mwh(raw_reduction, quantum=quantum),
            "provisional_production": self.provisional,
            "scored": self.scored,
            "plan_cost": plan_cost,
            "pyracast_cost": pyracast_cost,
            "savings": savings,
            "currency": self.currency if costs else None,
        }


@dataclass(frozen=True, slots=True)
class _MatchedHour:
    planned: Decimal
    forecast: float
    actual: float
    provisional: bool


class _HourlyErrors(NamedTuple):
    plan: list[Decimal]
    forecast: list[Decimal]


def _hours(
    rows: Sequence[_PlanAmount],
    production: NativeProductionDay,
    forecast: dict[tuple[datetime, datetime], float],
    *,
    include_actual: bool,
    daylight_only: bool,
    excluded_spans: Sequence[tuple[datetime, datetime | None]] = (),
) -> tuple[_PlanHour, ...]:
    by_start = {row.starts_at.astimezone(UTC): row for row in rows}
    starts = [{"start": start.isoformat(), "end": (start + HOUR).isoformat()} for start in by_start]
    return tuple(
        _PlanHour(
            start=hour.start,
            end=hour.end,
            planned=by_start[hour.start].energy_mwh,
            forecast=forecast.get((hour.start, hour.end)),
            actual=hour.measured_energy_mwh if include_actual else None,
            provisional=include_actual and hour.provisional_production,
            shortfall_cost=by_start[hour.start].shortfall_cost_per_mwh,
            surplus_cost=by_start[hour.start].surplus_cost_per_mwh,
            currency=by_start[hour.start].currency,
            scored=hour.scored,
        )
        for hour in compared_hours(
            starts, production, daylight_only=daylight_only, excluded_spans=excluded_spans
        )
    )


def _paired_plan_figure(
    issue: MethodIssue,
    *,
    version: MethodIssueVersion | None,
    plant: Plant,
    now: datetime,
    overlays: tuple[IncidentEvidence, ...],
) -> tuple[Figure, dict[tuple[datetime, datetime], float]]:
    figure = comparison_figure(
        issue,
        context="plan_comparison",
        resolution_minutes=60,
        version=version,
        plant=plant,
        now=now,
        overlays=overlays,
    )
    try:
        hourly = usable_hourly_figure(figure.intervals) if figure.intervals else {}
    except CALCULATION_FAULTS as error:
        log_fault("plant", issue.plant_id, issue.target_date, "plan_comparison", error)
        return figure, {}
    return figure, hourly


def _day_report(
    plan: _Plan,
    issue: MethodIssue | None,
    hours: tuple[PlanComparisonHour, ...],
    matched: Sequence[_MatchedHour],
    production: NativeProductionDay,
    timezone: str,
    *,
    configuration_assumed: bool | None,
    version_id: int | None = None,
    paired_energy_mwh: float | None = None,
    has_outage: bool = False,
    quantum: Decimal = _DEFAULT_QUANTUM,
) -> tuple[PlanComparisonDay, tuple[Decimal | None, Decimal | None]]:
    start, end = local_day_bounds(plan.target_date, timezone)
    plan_starts = sorted(amount.starts_at.astimezone(UTC) for amount in plan.amounts)
    complete = len(plan_starts) * HOUR == end - start and all(
        moment == start + index * HOUR for index, moment in enumerate(plan_starts)
    )
    raw_total = (
        sum((amount.energy_mwh for amount in plan.amounts), Decimal(0)) if complete else None
    )
    if has_outage:
        raw_plan_error = None
        raw_forecast_error = None
        if matched:
            raw_h2h: tuple[Decimal | None, Decimal | None] = (
                sum(
                    (as_decimal(hour.forecast) - as_decimal(hour.actual) for hour in matched),
                    Decimal(0),
                ),
                sum(
                    (hour.planned - as_decimal(hour.actual) for hour in matched),
                    Decimal(0),
                ),
            )
        else:
            raw_h2h = (None, None)
    else:
        raw_plan_error = (
            None
            if raw_total is None or not plan.basis_matches or production.total_mwh is None
            else raw_total - as_decimal(production.total_mwh)
        )
        raw_forecast_error = (
            None
            if paired_energy_mwh is None or production.total_mwh is None
            else as_decimal(paired_energy_mwh) - as_decimal(production.total_mwh)
        )
        raw_h2h = (raw_forecast_error, raw_plan_error)
    day_errors = _absolute_errors(matched)
    counted_plan = plan.counted_plan
    if counted_plan is not None:
        forecast_id = counted_plan.issue_id
        forecast_version_id = counted_plan.version_id if forecast_id is not None else None
        forecast_slot_at = counted_plan.forecast_slot_at if forecast_id is not None else None
        forecast_issued_at = counted_plan.forecast_issued_at if forecast_id is not None else None
        forecast_calculated_at = None
        forecast_configuration_assumed = None
    else:
        live = issue is not None and issue.origin == MethodIssueOrigin.LIVE
        forecast_id = issue.pk if issue else None
        forecast_version_id = version_id if issue and live else None
        forecast_slot_at = issue.slot_at if issue else None
        forecast_issued_at = issue.issued_at if issue and live else None
        forecast_calculated_at = issue.issued_at if issue and not live else None
        forecast_configuration_assumed = configuration_assumed
    return (
        {
            "source": plan.source,
            "measurement_basis": plan.basis,
            "measurement_basis_matches": plan.basis_matches,
            "decision_at": plan.decision,
            "comparison_cutoff_at": plan.cutoff,
            "forecast_id": forecast_id,
            "forecast_version_id": forecast_version_id,
            "forecast_basis": None,
            "forecast_slot_at": forecast_slot_at,
            "forecast_issued_at": forecast_issued_at,
            "forecast_calculated_at": forecast_calculated_at,
            "forecast_configuration_assumed": forecast_configuration_assumed,
            "planned_hours": len(hours),
            "matched_hours": len(matched),
            "planned_energy_mwh": rounded_mwh(raw_total, quantum=quantum),
            "forecast_energy_mwh": rounded_mwh(paired_energy_mwh, quantum=quantum),
            "plan_error_mwh": rounded_mwh(raw_plan_error, quantum=quantum),
            "forecast_error_mwh": rounded_mwh(raw_forecast_error, quantum=quantum),
            **_errors(day_errors, quantum=quantum),
            "hourly_verdict": paired_verdict(
                day_errors.forecast, day_errors.plan, quantum=quantum, mean=True
            ),
            "daily_verdict": None,
            "hours": hours,
        },
        raw_h2h,
    )


def _absolute_errors(hours: Sequence[_MatchedHour]) -> _HourlyErrors:
    return _HourlyErrors(
        plan=[abs(hour.planned - as_decimal(hour.actual)) for hour in hours],
        forecast=[abs(as_decimal(hour.forecast) - as_decimal(hour.actual)) for hour in hours],
    )


def _errors(errors: _HourlyErrors, *, quantum: Decimal = _DEFAULT_QUANTUM) -> _PlanErrors:
    return {
        "plan_hourly_mae_mwh": rounded_mean(errors.plan, quantum=quantum),
        "forecast_hourly_mae_mwh": rounded_mean(errors.forecast, quantum=quantum),
    }


def _error_sums(errors: _HourlyErrors, *, quantum: Decimal = _DEFAULT_QUANTUM) -> _PlanErrorSums:
    plan_total = rounded_sum(errors.plan, quantum=quantum)
    forecast_total = rounded_sum(errors.forecast, quantum=quantum)
    if plan_total is None or forecast_total is None:
        plan_total = forecast_total = None
    return {
        "plan_hourly_error_sum_mwh": plan_total,
        "forecast_hourly_error_sum_mwh": forecast_total,
    }


def daily_head_to_head_eligible(
    row: tuple[Decimal | None, Decimal | None, PlanComparisonDay | None],
    *,
    plan_mode: PlanMode,
) -> TypeIs[tuple[Decimal, Decimal, PlanComparisonDay]]:
    raw_forecast_error, raw_plan_error, plan = row
    return (
        plan_mode == "automatic"
        and plan is not None
        and plan["measurement_basis_matches"]
        and plan["forecast_slot_at"] is not None
        and raw_forecast_error is not None
        and raw_plan_error is not None
    )


def head_to_head_summary(
    days: Iterable[tuple[Decimal | None, Decimal | None, PlanComparisonDay | None]],
    *,
    plan_mode: PlanMode,
    quantum: Decimal = _DEFAULT_QUANTUM,
) -> _HeadToHeadSummary:
    compared_hour_days = forecast_closer_days = plan_closer_days = equal_days = 0
    forecast_errors: list[Decimal] = []
    plan_errors: list[Decimal] = []
    for row in days:
        _, _, plan = row
        if (
            plan is None
            or not plan["measurement_basis_matches"]
            or plan["forecast_slot_at"] is None
        ):
            continue
        compared_hour_days += plan["matched_hours"] > 0
        verdict = plan["hourly_verdict"]
        if (
            verdict is not None
            and plan["planned_energy_mwh"] is not None
            and plan["matched_hours"] == plan["planned_hours"] > 0
        ):
            closer = verdict["closer"]
            forecast_closer_days += closer == "forecast"
            plan_closer_days += closer == "plan"
            equal_days += closer == "equal"
        if daily_head_to_head_eligible(row, plan_mode=plan_mode):
            raw_forecast_error, raw_plan_error, _ = row
            forecast_errors.append(abs(raw_forecast_error))
            plan_errors.append(abs(raw_plan_error))
    return {
        "compared_hour_days": compared_hour_days,
        "forecast_closer_days": forecast_closer_days,
        "plan_closer_days": plan_closer_days,
        "equal_days": equal_days,
        "compared_plan_days": len(plan_errors),
        "plan_daily_mae_mwh": rounded_mean(plan_errors, quantum=quantum),
        "forecast_daily_mae_mwh": rounded_mean(forecast_errors, quantum=quantum),
        "daily_verdict": paired_verdict(forecast_errors, plan_errors, quantum=quantum, mean=True),
    }


def _company_plans(plant: Plant, first: date, last: date, now: datetime) -> tuple[_Plan, ...]:
    plans = plans_with_issue_ids(plant, first, last, known_by=now)
    amounts: defaultdict[int, list[_PlanAmount]] = defaultdict(list)
    for row in PlantProductionPlanHour.objects.filter(
        plan_id__in=[plan.pk for plan in plans]
    ).order_by("starts_at"):
        amounts[row.plan_id].append(
            _PlanAmount(
                row.starts_at,
                row.energy_mwh,
                row.shortfall_cost_per_mwh,
                row.surplus_cost_per_mwh,
                row.currency,
            )
        )
    return tuple(
        _Plan(
            target_date=plan.target_date,
            source="company",
            basis=plan.measurement_basis,
            basis_matches=plan.measurement_basis == plan.current_measurement_basis,
            decision=plan.decision_at,
            cutoff=plan.decision_at,
            live_issue_id=plan.live_issue_id,
            historical_issue_ids=plan.historical_issue_ids,
            amounts=amounts[plan.pk],
        )
        for plan in plans
    )


def load_official_plan_hours(
    plant: Plant,
    production: NativeProduction,
    now: datetime,
    read_hours: OfficialPlanHours,
) -> tuple[OfficialPlanHour, ...]:
    start, _ = local_day_bounds(production.days[0].date, _MARKET_ZONE.key)
    _, end = local_day_bounds(production.days[-1].date, _MARKET_ZONE.key)
    return tuple(read_hours(plant, start, end, known_by=now))


def _official_plans(
    plant: Plant,
    production: NativeProduction,
    now: datetime,
    read_hours: OfficialPlanHours,
    automatic: AutomaticPlanForecasts | None,
    *,
    official_hours: Sequence[OfficialPlanHour] | None = None,
    counted_gates: Mapping[date, DayCountedGates] | None = None,
) -> tuple[_Plan, ...]:
    loaded = (
        official_hours
        if official_hours is not None
        else load_official_plan_hours(plant, production, now, read_hours)
    )
    rows: defaultdict[date, list[OfficialPlanHour]] = defaultdict(list)
    for hour in loaded:
        rows[hour.interval_start.astimezone(_MARKET_ZONE).date()].append(hour)
    if not rows:
        return ()
    gates = counted_gates or {}
    cutoffs = {
        day: (
            gates[day].plan.availability_limit_at
            if automatic is not None and day in gates
            else day_ahead_decision_cutoff(day)
        )
        for day in rows
    }
    configuration = plant.current_configuration
    plant_basis = configuration.measurement_basis if configuration is not None else None
    non_counted_cutoffs = (
        {
            day: (cutoff, plant_basis)
            for day, cutoff in cutoffs.items()
            if automatic is None or day not in gates
        }
        if plant_basis is not None
        else {}
    )
    live, historical = (
        official_plan_issue_ids(plant.pk, non_counted_cutoffs, known_by=now)
        if non_counted_cutoffs
        else ({}, {})
    )
    plans = []
    for day, hours in rows.items():
        if automatic is not None and day in gates:
            plan_gate = gates[day].plan
            live_id = plan_gate.issue_id
            live_version_id = plan_gate.version_id
            historical_candidates: Sequence[int] = ()
            counted_plan: CountedGateFigure | None = plan_gate
        else:
            live_ids, historical_ids = live.get(day, []), historical.get(day, [])
            live_id, live_version_id, historical_candidates = (
                automatic.select(day, live_ids, historical_ids, cutoffs[day])
                if automatic is not None
                else (next(iter(live_ids), None), None, historical_ids)
            )
            counted_plan = None
        plans.append(
            _Plan(
                target_date=day,
                source="epias_first_kgup",
                basis=hours[0].measurement_basis,
                basis_matches=hours[0].matches_plant(plant_basis, production.timezone),
                cutoff=cutoffs[day],
                live_issue_id=live_id,
                live_version_id=live_version_id,
                counted_plan=counted_plan,
                historical_issue_ids=historical_candidates,
                amounts=tuple(_PlanAmount(hour.interval_start, hour.planned_mwh) for hour in hours),
            )
        )
    return tuple(plans)


def _selected_plans(
    plant: Plant,
    production: NativeProduction,
    now: datetime,
    source: PlanSource | None,
    official_read: OfficialPlanRead | None,
    automatic: AutomaticPlanForecasts | None,
    *,
    official_hours: Sequence[OfficialPlanHour] | None = None,
    counted_gates: Mapping[date, DayCountedGates] | None = None,
) -> tuple[PlanSource, PlanAvailability, tuple[_Plan, ...]]:
    if automatic is not None and plant.region.timezone != _MARKET_ZONE.key:
        return "epias_first_kgup", "not_applicable", ()
    availability: PlanAvailability = "missing_mapping"
    if (
        source != "company"
        and official_read is not None
        and (official_hours is not None or official_read.configured(plant, known_by=now))
    ):
        official = _official_plans(
            plant,
            production,
            now,
            official_read.hours,
            automatic,
            official_hours=official_hours,
            counted_gates=counted_gates,
        )
        if official:
            return "epias_first_kgup", "available", official
        availability = "missing_plan"
    if source != "epias_first_kgup":
        company = _company_plans(plant, production.days[0].date, production.days[-1].date, now)
        if company or source == "company":
            return "company", "available" if company else "missing_plan", company
    return "epias_first_kgup", availability, ()


def plan_comparison(
    plant: Plant,
    production: NativeProduction,
    now: datetime,
    mode: PlanMode,
    verify_plan_replays: PlanReplayVerifier,
    *,
    source: PlanSource | None,
    include_costs: bool,
    official_read: OfficialPlanRead | None,
    automatic_forecasts: AutomaticPlanForecasts | None,
    official_hours: Sequence[OfficialPlanHour] | None = None,
    counted_gates: Mapping[date, DayCountedGates] | None = None,
    overlays_by_day: Mapping[date, tuple[IncidentEvidence, ...]] | None = None,
    quantum: Decimal = _DEFAULT_QUANTUM,
    hourly_quantum: Decimal | None = None,
) -> tuple[
    _PlanSummary,
    dict[date, PlanComparisonDay],
    dict[date, tuple[Decimal | None, Decimal | None]],
]:
    day_overlays_map = overlays_by_day or {}
    display_quantum = hourly_quantum if hourly_quantum is not None else quantum
    if mode == "automatic":
        source = "epias_first_kgup"
    source, availability, plans = _selected_plans(
        plant,
        production,
        now,
        source,
        official_read,
        automatic_forecasts,
        official_hours=official_hours,
        counted_gates=counted_gates if mode == "automatic" else None,
    )
    verified = verify_plan_replays(
        plant.pk, {pk for plan in plans for pk in plan.historical_issue_ids}
    )
    historical = {
        plan.target_date: pk
        for plan in plans
        if (pk := next((pk for pk in plan.historical_issue_ids if pk in verified), None))
        is not None
    }
    live = {
        plan.target_date: plan.live_issue_id for plan in plans if plan.live_issue_id is not None
    }
    live_versions = {
        plan.target_date: plan.live_version_id
        for plan in plans
        if plan.live_issue_id is not None and plan.live_version_id is not None
    }
    if mode == "automatic":
        selected_ids = historical | live
    else:
        selected_ids = live if mode == "live" else historical
    counted_days = {plan.target_date for plan in plans if plan.counted_plan is not None}
    db_selected_ids = {
        day: issue_id for day, issue_id in selected_ids.items() if day not in counted_days
    }
    has_any_overlays = any(
        day_overlays_map.get(plan.target_date)
        for plan in plans
        if plan.target_date in db_selected_ids
    )
    issues = comparison_issues_by_id(
        plant.pk, set(db_selected_ids.values()), with_overlay_fields=has_any_overlays
    )
    selected_version_ids = {
        day: live_versions[day]
        for day, issue_id in db_selected_ids.items()
        if day in live_versions and live.get(day) == issue_id
    }
    versions = (
        versions_by_id(plant.pk, set(selected_version_ids.values())) if selected_version_ids else {}
    )
    production_by_day = {day.date: day for day in production.days}
    reports: dict[date, PlanComparisonDay] = {}
    raw_h2h_errors: dict[date, tuple[Decimal | None, Decimal | None]] = {}
    all_matched: list[_MatchedHour] = []
    scenario_hours: list[PlanScenarioHour] = []
    provisional_hours = 0
    priced_basis = True
    for plan in plans:
        day = production_by_day[plan.target_date]
        day_overlays = day_overlays_map.get(plan.target_date, ())
        excluded_spans = tuple((row.starts_at, row.ends_at) for row in day_overlays)
        if plan.counted_plan is not None:
            issue = None
            issue_id = plan.counted_plan.issue_id
            version_id = plan.counted_plan.version_id if issue_id is not None else None
            if issue_id is not None:
                paired_hourly = dict(plan.counted_plan.hourly_mwh)
                paired_energy_mwh = plan.counted_plan.energy_mwh
            else:
                paired_hourly = {}
                paired_energy_mwh = None
        else:
            issue_id = selected_ids.get(plan.target_date)
            issue = issues.get(issue_id) if issue_id is not None else None
            version_id = selected_version_ids.get(plan.target_date)
            version = versions.get(version_id) if version_id is not None else None
            if issue is not None:
                paired_figure, paired_hourly = _paired_plan_figure(
                    issue,
                    version=version,
                    plant=plant,
                    now=now,
                    overlays=day_overlays,
                )
                paired_energy_mwh = paired_figure.energy_mwh
            else:
                paired_hourly = {}
                paired_energy_mwh = None
        hours = _hours(
            plan.amounts,
            day,
            paired_hourly,
            include_actual=plan.basis_matches or source == "epias_first_kgup",
            daylight_only=mode == "automatic",
            excluded_spans=excluded_spans,
        )
        reported_hours = tuple(
            hour.report(
                priced_basis=plan.supports_cost and include_costs,
                basis_matches=plan.basis_matches,
                quantum=display_quantum,
            )
            for hour in hours
        )
        matched: list[_MatchedHour] = []
        if plan.basis_matches:
            for hour in hours:
                if not hour.scored or hour.actual is None or hour.forecast is None:
                    continue
                matched.append(
                    _MatchedHour(
                        hour.planned,
                        hour.forecast,
                        hour.actual,
                        hour.provisional,
                    )
                )
        all_matched.extend(matched)
        if matched:
            priced_basis &= plan.basis == MeasurementBasis.NET_EXPORT
        if include_costs and plan.basis_matches:
            scenario_hours.extend(
                match for hour in hours if (match := hour.scenario_hour()) is not None
            )
        provisional_hours += sum(hour.provisional for hour in matched)
        assumed = verified.get(issue_id, False) if issue_id is not None else None
        report, raw_h2h = _day_report(
            plan,
            issue,
            reported_hours,
            matched,
            day,
            _MARKET_ZONE.key if source == "epias_first_kgup" else production.timezone,
            configuration_assumed=assumed,
            version_id=version_id,
            paired_energy_mwh=paired_energy_mwh,
            has_outage=bool(day_overlays),
            quantum=quantum,
        )
        reports[day.date] = report
        raw_h2h_errors[day.date] = raw_h2h
    errors = _absolute_errors(all_matched)
    error_sums = _error_sums(errors, quantum=quantum)
    return (
        {
            "mode": mode,
            "source": source,
            "availability": availability,
            "live_forecast_days": len(live),
            "historical_forecast_days": len(historical),
            "historical_assumed_days": sum(verified[pk] for pk in historical.values()),
            "incompatible_plan_days": sum(
                not report["measurement_basis_matches"] for report in reports.values()
            ),
            "matched_hours": len(all_matched),
            "planned_hours": sum(report["planned_hours"] for report in reports.values()),
            "provisional_hours": provisional_hours,
            **_errors(errors, quantum=quantum),
            **error_sums,
            "hourly_verdict": paired_verdict(
                errors.forecast, errors.plan, quantum=quantum, mean=True
            ),
            "hourly_total_verdict": (
                paired_verdict(errors.forecast, errors.plan, quantum=quantum, mean=False)
                if error_sums["forecast_hourly_error_sum_mwh"] is not None
                and error_sums["plan_hourly_error_sum_mwh"] is not None
                else None
            ),
            "financial_scenario": plan_financial_scenario(
                scenario_hours, supported_basis=priced_basis
            )
            if include_costs
            else None,
        },
        reports,
        raw_h2h_errors,
    )
