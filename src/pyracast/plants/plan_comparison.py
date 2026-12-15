from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Literal, NamedTuple, TypedDict, get_args

from pyracast.epias import TIMEZONE as _MARKET_ZONE
from pyracast.irradiance import local_day_bounds
from pyracast.plants.compared_hours import (
    compared_hours,
    energy_difference,
    known_energy_difference,
    rounded_mean,
    rounded_mwh,
    rounded_sum,
)
from pyracast.plants.comparison_figure import issued_hourly_forecast
from pyracast.plants.issued_forecasts import (
    comparison_issues_by_id,
    official_plan_issue_ids,
    plans_with_issue_ids,
)
from pyracast.plants.models import (
    MeasurementBasis,
    MethodIssue,
    MethodIssueOrigin,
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
PLAN_MODES = ("live", "historical", "automatic")
PLAN_AVAILABILITIES: tuple[str, ...] = get_args(PlanAvailability.__value__)
HOUR = timedelta(hours=1)


_DEFAULT_QUANTUM = Decimal("0.01")


@dataclass(frozen=True, slots=True)
class AutomaticPlanForecasts:
    picks: Mapping[date, int]

    def select(
        self, day: date, live: Sequence[int], historical: Sequence[int]
    ) -> tuple[int | None, Sequence[int]]:
        pick = self.picks.get(day)
        if pick is None:
            return None, ()
        if pick in live:
            return pick, ()
        return None, (pick,) if pick in historical else ()


class PlanComparisonHour(TypedDict):
    start: datetime
    end: datetime
    planned_energy_mwh: float
    forecast_energy_mwh: float | None
    actual_energy_mwh: float | None
    provisional_production: bool
    plan_cost: Decimal | None
    pyracast_cost: Decimal | None
    savings: Decimal | None
    currency: str | None


class PlanComparisonDay(TypedDict):
    forecast_id: int | None
    forecast_basis: dict[str, object] | None
    source: PlanSource
    source_version: str
    measurement_basis: str | None
    measurement_basis_matches: bool
    decision_at: datetime | None
    comparison_cutoff_at: datetime
    retrieved_at: datetime | None
    forecast_slot_at: datetime | None
    forecast_issued_at: datetime | None
    forecast_calculated_at: datetime | None
    forecast_configuration_assumed: bool | None
    planned_hours: int
    matched_hours: int
    planned_energy_mwh: float | None
    plan_error_mwh: float | None
    plan_hourly_mae_mwh: float | None
    forecast_hourly_mae_mwh: float | None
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
    financial_scenario: PlanFinancialScenario | None


class _HeadToHeadSummary(TypedDict):
    compared_hour_days: int
    forecast_closer_days: int
    plan_closer_days: int
    equal_days: int
    compared_plan_days: int
    plan_daily_mae_mwh: float | None
    forecast_daily_mae_mwh: float | None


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
    source_version: str
    basis: str | None
    basis_matches: bool
    cutoff: datetime
    decision: datetime | None = None
    retrieved_at: datetime | None = None
    live_issue_id: int | None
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

    def scenario_hour(self) -> PlanScenarioHour | None:
        if self.actual is None or self.forecast is None:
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
        self, *, priced_basis: bool, quantum: Decimal = _DEFAULT_QUANTUM
    ) -> PlanComparisonHour:
        scenario_hour = self.scenario_hour() if priced_basis else None
        costs = scenario_hour_cost(scenario_hour) if scenario_hour is not None else None
        plan_cost, pyracast_cost, savings = costs or (None, None, None)
        return {
            "start": self.start,
            "end": self.end,
            "planned_energy_mwh": rounded_mwh(self.planned, quantum=quantum),
            "forecast_energy_mwh": rounded_mwh(self.forecast, quantum=quantum),
            "actual_energy_mwh": rounded_mwh(self.actual, quantum=quantum),
            "provisional_production": self.provisional,
            "plan_cost": plan_cost,
            "pyracast_cost": pyracast_cost,
            "savings": savings,
            "currency": self.currency if costs else None,
        }


@dataclass(frozen=True, slots=True)
class _MatchedHour:
    planned: float
    forecast: float
    actual: float
    provisional: bool


class _HourlyErrors(NamedTuple):
    plan: list[float]
    forecast: list[float]


def _hours(
    rows: Sequence[_PlanAmount],
    production: NativeProductionDay,
    forecast: dict[tuple[datetime, datetime], float],
    *,
    include_actual: bool,
    daylight_only: bool,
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
        )
        for hour in compared_hours(starts, production, daylight_only=daylight_only)
    )


def _day_report(
    plan: _Plan,
    issue: MethodIssue | None,
    hours: tuple[PlanComparisonHour, ...],
    matched: Sequence[_MatchedHour],
    production: NativeProductionDay,
    timezone: str,
    *,
    configuration_assumed: bool | None,
    quantum: Decimal = _DEFAULT_QUANTUM,
) -> PlanComparisonDay:
    start, end = local_day_bounds(plan.target_date, timezone)
    plan_starts = sorted(amount.starts_at.astimezone(UTC) for amount in plan.amounts)
    complete = len(plan_starts) * HOUR == end - start and all(
        moment == start + index * HOUR for index, moment in enumerate(plan_starts)
    )
    total = (
        rounded_mwh(
            sum((amount.energy_mwh for amount in plan.amounts), Decimal(0)), quantum=quantum
        )
        if complete
        else None
    )
    measured = rounded_mwh(production.total_mwh, quantum=quantum) if plan.basis_matches else None
    live = issue is not None and issue.origin == MethodIssueOrigin.LIVE
    return {
        "source": plan.source,
        "source_version": plan.source_version,
        "measurement_basis": plan.basis,
        "measurement_basis_matches": plan.basis_matches,
        "decision_at": plan.decision,
        "comparison_cutoff_at": plan.cutoff,
        "retrieved_at": plan.retrieved_at,
        "forecast_id": issue.pk if issue else None,
        "forecast_basis": None,
        "forecast_slot_at": issue.slot_at if issue else None,
        "forecast_issued_at": issue.issued_at if issue and live else None,
        "forecast_calculated_at": issue.issued_at if issue and not live else None,
        "forecast_configuration_assumed": configuration_assumed,
        "planned_hours": len(hours),
        "matched_hours": len(matched),
        "planned_energy_mwh": total,
        "plan_error_mwh": energy_difference(total, measured),
        **_errors(_absolute_errors(matched), quantum=quantum),
        "hours": hours,
    }


def _absolute_errors(hours: Sequence[_MatchedHour]) -> _HourlyErrors:
    return _HourlyErrors(
        plan=[abs(known_energy_difference(hour.planned, hour.actual)) for hour in hours],
        forecast=[abs(known_energy_difference(hour.forecast, hour.actual)) for hour in hours],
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


def head_to_head_summary(
    days: Iterable[tuple[float | None, PlanComparisonDay | None]],
    *,
    quantum: Decimal = _DEFAULT_QUANTUM,
) -> _HeadToHeadSummary:
    compared_hour_days = forecast_closer_days = plan_closer_days = equal_days = 0
    forecast_errors: list[float] = []
    plan_errors: list[float] = []
    for error, plan in days:
        if (
            plan is None
            or not plan["measurement_basis_matches"]
            or plan["forecast_slot_at"] is None
        ):
            continue
        compared_hour_days += plan["matched_hours"] > 0
        forecast_mae = plan["forecast_hourly_mae_mwh"]
        plan_mae = plan["plan_hourly_mae_mwh"]
        if (
            forecast_mae is not None
            and plan_mae is not None
            and plan["planned_energy_mwh"] is not None
            and plan["matched_hours"] == plan["planned_hours"] > 0
        ):
            forecast_closer_days += forecast_mae < plan_mae
            plan_closer_days += plan_mae < forecast_mae
            equal_days += forecast_mae == plan_mae
        if error is not None and plan["plan_error_mwh"] is not None:
            forecast_errors.append(abs(error))
            plan_errors.append(abs(plan["plan_error_mwh"]))
    return {
        "compared_hour_days": compared_hour_days,
        "forecast_closer_days": forecast_closer_days,
        "plan_closer_days": plan_closer_days,
        "equal_days": equal_days,
        "compared_plan_days": len(plan_errors),
        "plan_daily_mae_mwh": rounded_mean(plan_errors, quantum=quantum),
        "forecast_daily_mae_mwh": rounded_mean(forecast_errors, quantum=quantum),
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
            source_version=plan.source_version,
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


def _official_plans(
    plant: Plant,
    production: NativeProduction,
    now: datetime,
    read_hours: OfficialPlanHours,
    automatic: AutomaticPlanForecasts | None,
) -> tuple[_Plan, ...]:
    start, _ = local_day_bounds(production.days[0].date, _MARKET_ZONE.key)
    _, end = local_day_bounds(production.days[-1].date, _MARKET_ZONE.key)
    rows: defaultdict[date, list[OfficialPlanHour]] = defaultdict(list)
    for hour in read_hours(plant, start, end, known_by=now):
        rows[hour.interval_start.astimezone(_MARKET_ZONE).date()].append(hour)
    if not rows:
        return ()
    cutoffs = {day: day_ahead_decision_cutoff(day) for day in rows}
    configuration = plant.current_configuration
    plant_basis = configuration.measurement_basis if configuration is not None else None
    live, historical = official_plan_issue_ids(
        plant.pk,
        {day: (cutoff, plant_basis) for day, cutoff in cutoffs.items()}
        if plant_basis is not None
        else {},
        known_by=now,
    )
    plans = []
    for day, hours in rows.items():
        live_ids, historical_ids = live.get(day, []), historical.get(day, [])
        live_id, historical_candidates = (
            automatic.select(day, live_ids, historical_ids)
            if automatic is not None
            else (next(iter(live_ids), None), historical_ids)
        )
        plans.append(
            _Plan(
                target_date=day,
                source="epias_first_kgup",
                source_version="first",
                basis=hours[0].measurement_basis,
                basis_matches=hours[0].matches_plant(plant_basis, production.timezone),
                cutoff=cutoffs[day],
                retrieved_at=hours[0].retrieved_at,
                live_issue_id=live_id,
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
) -> tuple[PlanSource, PlanAvailability, tuple[_Plan, ...]]:
    if automatic is not None and plant.region.timezone != _MARKET_ZONE.key:
        return "epias_first_kgup", "not_applicable", ()
    availability: PlanAvailability = "missing_mapping"
    if source != "company" and official_read is not None and official_read.configured(plant):
        official = _official_plans(plant, production, now, official_read.hours, automatic)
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
    quantum: Decimal = _DEFAULT_QUANTUM,
) -> tuple[_PlanSummary, dict[date, PlanComparisonDay]]:
    if mode == "automatic":
        source = "epias_first_kgup"
    source, availability, plans = _selected_plans(
        plant, production, now, source, official_read, automatic_forecasts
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
    if mode == "automatic":
        selected_ids = historical | live
    else:
        selected_ids = live if mode == "live" else historical
    issues = comparison_issues_by_id(plant.pk, set(selected_ids.values()))
    production_by_day = {day.date: day for day in production.days}
    reports = {}
    all_matched: list[_MatchedHour] = []
    scenario_hours: list[PlanScenarioHour] = []
    provisional_hours = 0
    priced_basis = True
    for plan in plans:
        issue_id = selected_ids.get(plan.target_date)
        issue = issues.get(issue_id) if issue_id is not None else None
        day = production_by_day[plan.target_date]
        hours = _hours(
            plan.amounts,
            day,
            issued_hourly_forecast(issue, context="plan_comparison") if issue is not None else {},
            include_actual=plan.basis_matches or source == "epias_first_kgup",
            daylight_only=mode == "automatic",
        )
        reported_hours = tuple(
            hour.report(priced_basis=plan.supports_cost and include_costs, quantum=quantum)
            for hour in hours
        )
        matched: list[_MatchedHour] = []
        if plan.basis_matches:
            for hour in reported_hours:
                actual = hour["actual_energy_mwh"]
                if actual is None:
                    continue
                forecast = hour["forecast_energy_mwh"]
                if forecast is not None:
                    matched.append(
                        _MatchedHour(
                            hour["planned_energy_mwh"],
                            forecast,
                            actual,
                            hour["provisional_production"],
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
        reports[day.date] = _day_report(
            plan,
            issue,
            reported_hours,
            matched,
            day,
            _MARKET_ZONE.key if source == "epias_first_kgup" else production.timezone,
            configuration_assumed=assumed,
            quantum=quantum,
        )
    errors = _absolute_errors(all_matched)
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
            **_error_sums(errors, quantum=quantum),
            "financial_scenario": plan_financial_scenario(
                scenario_hours, supported_basis=priced_basis
            )
            if include_costs
            else None,
        },
        reports,
    )
