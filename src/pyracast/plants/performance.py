from collections import Counter
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from itertools import groupby
from math import isfinite
from typing import Any, Literal
from zoneinfo import ZoneInfo

from django.core.exceptions import ValidationError
from django.utils import timezone
from django.utils.translation import gettext

from pyracast.accounts.authorization import WorkspaceAccess, authorize
from pyracast.db import read_snapshot
from pyracast.local_time import local_day_bounds
from pyracast.plants.capacity import (
    Row,
    in_force,
    plant_capacity,
    with_latest_capacity,
)
from pyracast.plants.compared_hours import (
    actual_interval_evidence,
    common_interval_minutes,
    curtailed_hours,
    rounded_mwh,
)
from pyracast.plants.comparison_figure import (
    Figure,
    parse_figure_intervals,
)
from pyracast.plants.day_reason import DayReason
from pyracast.plants.display_units import DisplayUnits, plant_display_units
from pyracast.plants.forecast_selection import (
    ForecastOption,
    IntervalKey,
)
from pyracast.plants.forecasting import physical_power_ceiling_mw
from pyracast.plants.history import FailedReplacements, PendingCallsReader, pending_for
from pyracast.plants.intervals import (
    DEFAULT_FORECAST_INTERVAL_MINUTES,
    merge_spans,
    overlaps_any,
    plant_forecast_interval,
)
from pyracast.plants.issue_choice import (
    Judged,
    PastDay,
    PlanDays,
    market_choices,
    past_days,
    past_figures,
)
from pyracast.plants.issued_forecasts import (
    call_updates,
    issue_options,
    record_start,
)
from pyracast.plants.method_outlook import OutageReplay, display_changed
from pyracast.plants.models import MethodIssue, MethodIssueVersion, Plant, PlantConfiguration
from pyracast.plants.offer import Sale, SalesReader
from pyracast.plants.plan_comparison import (
    SHARE_QUANTUM,
    Beside,
    ComparisonSide,
    ForecastName,
    PlanComparisonState,
    PlanForecastMatch,
    error_share,
    lower_error_hour,
    lower_error_summary,
    match_plan_to_forecast,
    rounded_decimal,
    shown_difference,
    shows_a_copy,
)
from pyracast.plants.plan_source import (
    OfficialPlanRead,
    plan_submission_deadline,
)
from pyracast.plants.production import (
    LinkedReader,
    NativeProductionDay,
    NativeSlot,
    ProvisionalProduction,
    native_production_days,
    plant_today,
)
from pyracast.plants.regime import with_latest_regime
from pyracast.plants.standing import STANDING_SHARE_OF_AC_CAPACITY
from pyracast.plants.standing_forecast import MarketChoice
from pyracast.regions.models import Region
from pyracast.stored_data import stored_data

# Meter data usually arrives two days late.
DEFAULT_WINDOW_DAYS = 7

# Of a plant's forecasts (issue and version), those that counted on less than the whole plant.
type ReducedStatesReader = Callable[
    [int, Mapping[int, int | None]], Mapping[int, Mapping[str, object]]
]
# Final day-ahead prices in TL/MWh by the UTC start of the hour.
type HourPrices = Mapping[datetime, Decimal]
type HourPricesReader = Callable[[Plant, date, date], HourPrices]
type LeftOutCause = Literal["curtailed", "missing"]
type UpdateState = Literal["updating", "failed"]


@dataclass(frozen=True, slots=True)
class _Actual:
    energy_mwh: Decimal | None
    provisional: bool
    settled: bool
    outage: bool
    price_stop: bool
    curtailed: bool

    @property
    def comparable(self) -> bool:
        return self.energy_mwh is not None and not self.curtailed


@dataclass(frozen=True, slots=True)
class ComparedInterval:
    start: datetime
    end: datetime
    actual_energy_mwh: Decimal | None
    forecast_energy_mwh: Decimal | None
    planned_energy_mwh: Decimal | None
    forecast_error_mwh: Decimal | None
    plan_error_mwh: Decimal | None
    lower_error: ComparisonSide | None
    provisional_production: bool
    outage: bool
    curtailed: bool
    scored: bool
    settled_production: bool = False
    # Low prices are the only recorded outage of the hour.
    price_stop: bool = False
    rejected_price: Decimal | None = None
    dispatch: bool = False
    forecast_slot_at: datetime | None = None

    @property
    def left_out_cause(self) -> LeftOutCause:
        return "curtailed" if self.curtailed else "missing"


@dataclass(frozen=True, slots=True)
class ComparedDay:
    date: date
    forecast_name: ForecastName
    reason: DayReason | None
    forecast_slot_at: datetime | None
    forecast_updated_at: datetime | None
    forecast_calculated_afterwards: bool
    assumed_state: Mapping[str, object] | None
    provisional_production: ProvisionalProduction
    production_sources: frozenset[str]
    provisional_record_days: int | None
    plan_state: PlanComparisonState
    daylight_intervals: int
    compared_intervals: int
    forecast_error_total_mwh: Decimal | None
    forecast_error_average_mwh: Decimal | None
    forecast_error_share: Decimal | None
    plan_error_share: Decimal | None
    plan_error_total_mwh: Decimal | None
    plan_error_average_mwh: Decimal | None
    lower_error: ComparisonSide | None
    score_intervals: int
    compared_production_mwh: Decimal | None
    exposure_mwh: Decimal
    positive_plan_hours: int
    plan_matches_forecast: PlanForecastMatch | None
    hours: tuple[ComparedInterval, ...]
    forecast_update_state: UpdateState | None = None

    @property
    def plan_is_compared_forecast(self) -> bool:
        return self.plan_matches_forecast is not None and (
            self.plan_matches_forecast.kind == "compared"
        )


@dataclass(frozen=True, slots=True)
class PeriodScore:
    start_date: date
    end_date: date
    requested_days: int
    daylight_intervals: int
    compared_intervals: int
    counted_days: tuple[ComparedDay, ...]
    forecast_name: ForecastName
    plan_state: PlanComparisonState
    forecast_error_total_mwh: Decimal | None
    forecast_error_average_mwh: Decimal | None
    forecast_error_share: Decimal | None
    plan_error_total_mwh: Decimal | None
    plan_error_average_mwh: Decimal | None
    plan_error_share: Decimal | None
    lower_error: ComparisonSide | None

    @property
    def compared_days(self) -> int:
        return len(self.counted_days)

    @property
    def compared_production_mwh(self) -> Decimal | None:
        return _production_total(self.counted_days) if self.counted_days else None


@dataclass(frozen=True, slots=True)
class ComparisonResult(PeriodScore):
    tenant_id: int
    workspace_name: str
    region_id: int
    plant_id: int
    plant_name: str
    configuration_id: int | None
    timezone: str
    first_forecast_date: date | None
    first_daily_forecast_date: date | None
    evaluated_at: datetime
    gate: MarketChoice | None
    gates: tuple[MarketChoice, ...]
    beside: Beside | None
    comparison_interval_minutes: int
    all_provisional: bool
    display_units: DisplayUnits
    days: tuple[ComparedDay, ...]
    months: tuple[PeriodScore, ...] = ()
    prices: HourPrices = field(default_factory=dict)

    def price_of(self, interval: ComparedInterval) -> Decimal | None:
        return self.prices.get(interval.start)

    @property
    def copied_plan_days(self) -> int:
        """Counted days on which the plan and the compared forecast are one."""
        return sum(day.plan_is_compared_forecast for day in self.counted_days)

    def left_out_intervals(self) -> Counter[LeftOutCause]:
        """The daylight intervals outside the compared ones, each under one cause."""
        counted = {day.date for day in self.counted_days}
        causes: Counter[LeftOutCause] = Counter()
        for day in self.days:
            causes["missing"] += day.daylight_intervals - len(day.hours)
            causes.update(
                hour.left_out_cause
                for hour in day.hours
                if not ((hour.scored or hour.plan_error_mwh is not None) and day.date in counted)
            )
        return causes


def _production_total(days: Sequence[ComparedDay]) -> Decimal:
    return sum((day.compared_production_mwh or Decimal(0) for day in days), Decimal(0))


def _counted_days(days: Sequence[ComparedDay]) -> tuple[ComparedDay, ...]:
    paired = tuple(day for day in days if day.plan_state == "paired")
    if paired:
        return paired
    forecasts = tuple(day for day in days if day.compared_intervals)
    return forecasts or tuple(day for day in days if day.score_intervals)


def _shares(
    forecast: Decimal | None,
    plan: Decimal | None,
    production: Decimal,
    exposure: Decimal,
    quantum: Decimal,
) -> tuple[Decimal | None, Decimal | None]:
    floor = max(quantum / 2, exposure)
    return error_share(forecast, production, floor=floor), error_share(
        plan, production, floor=floor
    )


def _period_score(days: Sequence[ComparedDay], quantum: Decimal) -> PeriodScore:
    counted = _counted_days(days)
    intervals = sum(day.score_intervals for day in counted)
    state: PlanComparisonState = next(
        (day.plan_state for day in days if day.plan_state != "none"), "none"
    )
    if counted and counted[0].plan_state == "paired":
        state = "paired"
    forecast, forecast_avg = _error_of([day.forecast_error_total_mwh for day in counted], intervals)
    plan, plan_avg = _error_of([day.plan_error_total_mwh for day in counted], intervals)
    forecast_share, plan_share = _shares(
        forecast,
        plan,
        _production_total(counted),
        sum((day.exposure_mwh for day in counted), Decimal(0)),
        quantum,
    )
    names = {day.forecast_name for day in counted or days}
    return PeriodScore(
        start_date=days[0].date,
        end_date=days[-1].date,
        requested_days=len(days),
        daylight_intervals=sum(day.daylight_intervals for day in days),
        compared_intervals=intervals,
        counted_days=counted,
        forecast_name=names.pop() if len(names) == 1 else "forecast",
        plan_state=state,
        forecast_error_total_mwh=forecast,
        forecast_error_average_mwh=forecast_avg,
        forecast_error_share=forecast_share,
        plan_error_total_mwh=plan,
        plan_error_average_mwh=plan_avg,
        plan_error_share=plan_share,
        lower_error=_range_lower_error(counted, quantum=quantum) if state == "paired" else None,
    )


@dataclass(frozen=True, slots=True)
class ScoreEvidence:
    provisional: ProvisionalProduction
    calculated_afterwards_days: int
    gap_mwh: Decimal | None
    per_interval: bool


def _shown_gap(score: ComparedDay | PeriodScore, quantum: Decimal) -> tuple[Decimal | None, bool]:
    if score.plan_state != "paired" or score.compared_intervals <= 0:
        return None, False
    for per_interval, forecast, plan in (
        (False, score.forecast_error_total_mwh, score.plan_error_total_mwh),
        (True, score.forecast_error_average_mwh, score.plan_error_average_mwh),
    ):
        if forecast is None or plan is None or not isfinite(forecast) or not isfinite(plan):
            return None, False
        delta = rounded_decimal(forecast, quantum=quantum) - rounded_decimal(plan, quantum=quantum)
        if delta:
            if score.lower_error == ("forecast" if delta < 0 else "plan"):
                return abs(delta), per_interval
            return None, False
    return (None if score.lower_error else Decimal(0)), False


def score_evidence(score: ComparedDay | PeriodScore, quantum: Decimal) -> ScoreEvidence:
    days = (score,) if isinstance(score, ComparedDay) else score.counted_days
    flags = {
        hour.provisional_production
        for day in days
        for hour in day.hours
        if hour.scored or hour.plan_error_mwh is not None
    }
    gap, per_interval = _shown_gap(score, quantum)
    if gap == 0 and any(day.plan_is_compared_forecast for day in days):
        gap = None
    return ScoreEvidence(
        provisional="some" if len(flags) > 1 else "all" if True in flags else "none",
        calculated_afterwards_days=sum(
            day.forecast_calculated_afterwards for day in days if day.compared_intervals
        ),
        gap_mwh=gap,
        per_interval=per_interval,
    )


@dataclass(frozen=True, slots=True)
class WorstInterval:
    index: int
    start: datetime
    difference: Decimal
    ties: int


def worst_interval(day: ComparedDay, side: ComparisonSide) -> WorstInterval | None:
    best: WorstInterval | None = None
    largest_wh = 0
    for index, hour in enumerate(day.hours):
        if hour.curtailed or hour.actual_energy_mwh is None:
            continue
        if side == "forecast":
            if not hour.scored or hour.forecast_energy_mwh is None:
                continue
            difference = hour.forecast_error_mwh
        else:
            if hour.planned_energy_mwh is None:
                continue
            difference = hour.plan_error_mwh
        if difference is None or not difference.is_finite():
            continue
        wh = int(abs(difference).scaleb(6).to_integral_value(rounding=ROUND_HALF_UP))
        if wh > largest_wh:
            best = WorstInterval(index, hour.start, difference, 0)
            largest_wh = wh
        elif best is not None and wh == largest_wh:
            best = replace(best, ties=best.ties + 1)
    return best


def _score_payload(score: ComparedDay | PeriodScore) -> dict[str, Any]:
    return {
        "forecast_name": score.forecast_name,
        "forecast_error_share": rounded_mwh(score.forecast_error_share, quantum=SHARE_QUANTUM),
        "plan_error_share": rounded_mwh(score.plan_error_share, quantum=SHARE_QUANTUM),
        "lower_error": score.lower_error,
        "plan_state": score.plan_state,
        "compared_intervals": score.compared_intervals,
    }


def _period_payload(score: PeriodScore) -> dict[str, Any]:
    return {
        **_score_payload(score),
        "start_date": score.start_date,
        "end_date": score.end_date,
        "requested_days": score.requested_days,
        "compared_days": score.compared_days,
        "daylight_intervals": score.daylight_intervals,
    }


def comparison_payload(result: ComparisonResult) -> dict[str, Any]:
    """Serialize a full-precision ComparisonResult to API display-rounded floats."""
    summary_quantum = result.display_units.summary_quantum_mwh
    hourly_quantum = result.display_units.hourly_quantum_mwh
    return {
        "tenant_id": result.tenant_id,
        "workspace_name": result.workspace_name,
        "region_id": result.region_id,
        "plant_id": result.plant_id,
        "configuration_id": result.configuration_id,
        "timezone": result.timezone,
        **_period_payload(result),
        "evidence": score_evidence(result, summary_quantum),
        "months": [_period_payload(month) for month in result.months],
        "first_forecast_date": result.first_forecast_date,
        "first_daily_forecast_date": result.first_daily_forecast_date,
        "evaluated_at": result.evaluated_at,
        "gate": result.gate,
        "gates": list(result.gates),
        "beside": result.beside,
        "comparison_interval_minutes": result.comparison_interval_minutes,
        "all_provisional": result.all_provisional,
        "forecast_error_total_mwh": rounded_mwh(
            result.forecast_error_total_mwh, quantum=summary_quantum
        ),
        "forecast_error_average_mwh": rounded_mwh(
            result.forecast_error_average_mwh, quantum=summary_quantum
        ),
        "plan_error_total_mwh": rounded_mwh(result.plan_error_total_mwh, quantum=summary_quantum),
        "plan_error_average_mwh": rounded_mwh(
            result.plan_error_average_mwh, quantum=summary_quantum
        ),
        "display_units": result.display_units.as_dict(),
        "days": [
            {
                "date": day.date,
                "reason": day.reason,
                **(
                    {"forecast_update_state": day.forecast_update_state}
                    if day.forecast_update_state
                    else {}
                ),
                "forecast_slot_at": day.forecast_slot_at,
                "forecast_updated_at": day.forecast_updated_at,
                "forecast_calculated_afterwards": day.forecast_calculated_afterwards,
                "assumed_state": day.assumed_state,
                "provisional_production": day.provisional_production,
                "provisional_record_days": day.provisional_record_days,
                **_score_payload(day),
                "evidence": score_evidence(day, summary_quantum),
                "worst_forecast": worst_interval(day, "forecast"),
                "worst_plan": worst_interval(day, "plan"),
                "score_intervals": day.score_intervals,
                "forecast_error_total_mwh": rounded_mwh(
                    day.forecast_error_total_mwh, quantum=summary_quantum
                ),
                "forecast_error_average_mwh": rounded_mwh(
                    day.forecast_error_average_mwh, quantum=summary_quantum
                ),
                "plan_error_total_mwh": rounded_mwh(
                    day.plan_error_total_mwh, quantum=summary_quantum
                ),
                "plan_error_average_mwh": rounded_mwh(
                    day.plan_error_average_mwh, quantum=summary_quantum
                ),
                "plan_matches_forecast": (
                    {
                        "kind": day.plan_matches_forecast.kind,
                        "forecast_time": day.plan_matches_forecast.forecast_time,
                    }
                    if day.plan_matches_forecast is not None
                    else None
                ),
                "hours": [
                    {
                        "start": hour.start,
                        "end": hour.end,
                        "actual_energy_mwh": rounded_mwh(
                            hour.actual_energy_mwh, quantum=hourly_quantum
                        ),
                        "forecast_energy_mwh": rounded_mwh(
                            hour.forecast_energy_mwh, quantum=hourly_quantum
                        ),
                        "planned_energy_mwh": rounded_mwh(
                            hour.planned_energy_mwh, quantum=hourly_quantum
                        ),
                        "forecast_error_mwh": rounded_mwh(
                            hour.forecast_error_mwh, quantum=hourly_quantum
                        ),
                        "plan_error_mwh": rounded_mwh(hour.plan_error_mwh, quantum=hourly_quantum),
                        "lower_error": hour.lower_error,
                        "provisional_production": hour.provisional_production,
                        "outage": hour.outage,
                        **({"price_stop": True} if hour.price_stop else {}),
                        **(
                            {"rejected_price": float(hour.rejected_price)}
                            if hour.rejected_price is not None
                            else {}
                        ),
                        **({"zero_price": True} if _is_free(result.price_of(hour)) else {}),
                        "curtailed": hour.curtailed,
                        "scored": hour.scored,
                    }
                    for hour in day.hours
                ],
            }
            for day in result.days
        ],
    }


def _is_free(price: Decimal | None) -> bool:
    return price is not None and price <= 0


def plant_production_comparison(
    access: WorkspaceAccess,
    tenant_id: int,
    region_id: int,
    plant_id: int,
    *,
    linked_reader: LinkedReader | None = None,
    official_plan_read: OfficialPlanRead | None = None,
    replay: OutageReplay | None = None,
    pending_calls: PendingCallsReader | None = None,
    failed_replacements: FailedReplacements | None = None,
    reduced_states: ReducedStatesReader | None = None,
    prices: HourPricesReader | None = None,
    sales: SalesReader | None = None,
    start_date: date | None = None,
    end_date: date | None = None,
    gate: MarketChoice = "plan",
) -> ComparisonResult:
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
        return production_comparison(
            plant,
            configuration=plant.current_configuration,
            linked_reader=linked_reader,
            official_plan_read=official_plan_read,
            pending_calls=pending_calls,
            failed_replacements=failed_replacements,
            replay=replay,
            reduced_states=reduced_states,
            prices=prices,
            sales=sales,
            start_date=start_date,
            end_date=end_date,
            gate=gate,
            tenant_id=region.tenant_id,
            workspace_name=region.tenant.name,
            region_id=region.pk,
        )


def production_comparison(
    plant: Plant,
    *,
    configuration: PlantConfiguration | None = None,
    linked_reader: LinkedReader | None = None,
    official_plan_read: OfficialPlanRead | None = None,
    replay: OutageReplay | None = None,
    pending_calls: PendingCallsReader | None = None,
    failed_replacements: FailedReplacements | None = None,
    reduced_states: ReducedStatesReader | None = None,
    prices: HourPricesReader | None = None,
    sales: SalesReader | None = None,
    start_date: date | None = None,
    end_date: date | None = None,
    gate: MarketChoice = "plan",
    tenant_id: int | None = None,
    workspace_name: str = "",
    region_id: int | None = None,
) -> ComparisonResult:
    interval = plant_forecast_interval(plant)
    now = timezone.now()
    today = plant_today(plant, now)
    if not (hasattr(plant, "capacity_version") and hasattr(plant, "regime_version")):
        loaded = with_latest_regime(
            with_latest_capacity(Plant.objects.select_related("current_configuration"))
        ).get(pk=plant.pk)
        loaded.region = plant.region
        plant = loaded
        configuration = configuration or loaded.current_configuration
    units = plant_display_units(plant, today=today)
    capacities = plant_capacity(plant)[1] if getattr(plant, "capacity_version", None) else ()
    first, last = _validated_range(start_date, end_date, today)
    yesterday = today - timedelta(days=1)
    read_last = yesterday if last >= today - timedelta(days=DEFAULT_WINDOW_DAYS) else last
    with stored_data("plant", plant.pk, first, "production"):
        linked = (
            linked_reader(
                configuration,
                local_day_bounds(first, configuration.timezone)[0],
                local_day_bounds(read_last, configuration.timezone)[1],
                now,
            )
            if configuration and linked_reader
            else []
        )
        production = native_production_days(
            plant,
            first,
            read_last,
            now,
            linked=linked,
            configuration=configuration,
        )
    waiting = _waiting_days(production.days, yesterday)
    production_by_day = {row.date: row for row in production.days if row.date <= last}
    all_dates = tuple(production_by_day)
    zone = ZoneInfo(plant.region.timezone)
    plans = PlanDays(plant, now, official_plan_read)

    with stored_data("plant", plant.pk, first, "comparison"):
        lazy_pending = pending_for(plant, now, all_dates, pending_calls)
        found = issue_options(
            plant.pk,
            all_dates,
            known_by=now,
            today=today,
            include_retrospective=True,
            whole_versions=True,
            include_empty_evidence=True,
            through_the_day=gate == "intraday",
            # A plan is copied from what stood when it was due.
            plan_deadline=plans.deadline,
        )
        simulated = {
            day for day, rounds in found.rounds.items() if not rounds.live and rounds.estimate
        }
        offers = sales(plant, found.rounds.keys(), now, simulated) if sales else {}
        offered = market_choices(all_dates, found, plans, offers)
        if gate not in offered:
            gate = "plan"
        past = past_days(
            plant,
            all_dates,
            found,
            plans,
            production=production_by_day,
            choice=gate,
        )

    # Keep later price stops on the measured hours, out of the offered quantity.
    figure_days = past.copy()
    if gate == "sale":
        for day in offers:
            row = past[day]
            figure_days[day] = replace(
                row, overlays=tuple(stop for stop in row.overlays if not stop.called)
            )
    figures, beside, issues = past_figures(
        plant,
        figure_days,
        found.versions,
        context="performance",
        minutes_of=lambda row: DEFAULT_FORECAST_INTERVAL_MINUTES if row.plan_day else interval,
        now=now,
        replay=replay,
    )

    estimates = {pk for f in figures.values() if f.calculated_afterwards for pk in f.awaiting}
    failed = (
        failed_replacements(plant, now, estimates) if estimates and failed_replacements else set()
    )

    live = [
        issues[pk] for f in figures.values() if not f.calculated_afterwards for pk in f.awaiting
    ]
    if live:
        updates = call_updates(plant, live, lazy_pending())
        failed.update(pk for pk, update in updates.items() if update.failed)

    def compared(day: date, resolution_minutes: int) -> ComparedDay:
        return _build_compared_day(
            plant.pk,
            past[day],
            figures.get(day),
            beside.get(day),
            choice=gate,
            sale=offers.get(day) if gate == "sale" else None,
            capacity=in_force(capacities, day) or (capacities[0] if capacities else None),
            failed=failed,
            resolution_minutes=resolution_minutes,
            plan_day_forecasts=(
                *(
                    option
                    for option in found.before_deadline.get(day, ())
                    if option.committed_at is not None
                    and option.committed_at < plan_submission_deadline(day)
                ),
                *found.replaced.get(day, ()),
            ),
            waiting=day in waiting,
            zone=zone,
            units=units,
        )

    resolutions = {day: _compared_minutes(row, figures.get(day)) for day, row in past.items()}
    native_days = {day: compared(day, minutes) for day, minutes in resolutions.items()}
    if start_date is None:
        first = last = next(
            (day for day in reversed(all_dates) if native_days[day].score_intervals > 0),
            all_dates[-1],
        )
        comparison_interval_minutes = resolutions[first]
    else:
        comparison_interval_minutes = (
            15
            if all(_is_by_quarter(row, figures.get(row.date)) for row in native_days.values())
            else DEFAULT_FORECAST_INTERVAL_MINUTES
        )
    shown = {day: row for day, row in past.items() if first <= day <= last}
    final_days = tuple(
        native_days[day]
        if resolutions[day] == comparison_interval_minutes
        else compared(day, comparison_interval_minutes)
        for day in shown
    )

    final_days = _with_forecast_notes(
        plant,
        final_days,
        figures,
        issues,
        found.versions,
        units=units,
        reduced_states=reduced_states if found.has_incidents else None,
    )

    shown_choices = market_choices(shown, found, plans, offers)
    if gate != "plan" and gate not in shown_choices:
        shown_choices = offered

    quantum = units.summary_quantum_mwh
    total = _period_score(final_days, quantum)
    months = (
        tuple(
            _period_score(tuple(group), quantum)
            for _, group in groupby(final_days, key=lambda day: (day.date.year, day.date.month))
        )
        if (first.year, first.month) != (last.year, last.month)
        else ()
    )
    record = record_start(plant.pk, today, known_by=now)
    return ComparisonResult(
        tenant_id=plant.region.tenant_id if tenant_id is None else tenant_id,
        workspace_name=workspace_name,
        region_id=plant.region_id if region_id is None else region_id,
        plant_id=plant.pk,
        plant_name=plant.name,
        configuration_id=plant.current_configuration_id,
        timezone=production.timezone,
        start_date=first,
        end_date=last,
        first_forecast_date=record.first_day,
        first_daily_forecast_date=record.first_daily_day,
        evaluated_at=now,
        gate=gate if shown_choices else None,
        gates=shown_choices,
        beside=_beside(gate, total),
        comparison_interval_minutes=comparison_interval_minutes,
        requested_days=total.requested_days,
        counted_days=total.counted_days,
        daylight_intervals=total.daylight_intervals,
        compared_intervals=total.compared_intervals,
        forecast_name=total.forecast_name,
        plan_state=total.plan_state,
        all_provisional=bool(total.counted_days)
        and all(day.provisional_production == "all" for day in total.counted_days),
        forecast_error_total_mwh=total.forecast_error_total_mwh,
        forecast_error_average_mwh=total.forecast_error_average_mwh,
        forecast_error_share=total.forecast_error_share,
        plan_error_total_mwh=total.plan_error_total_mwh,
        plan_error_average_mwh=total.plan_error_average_mwh,
        plan_error_share=total.plan_error_share,
        lower_error=total.lower_error,
        months=months,
        display_units=units,
        days=final_days,
        prices=prices(plant, first, last) if prices is not None else {},
    )


def _beside(gate: MarketChoice, total: PeriodScore) -> Beside | None:
    if gate == "intraday":
        return "plan_forecast"
    return None if total.plan_state == "none" else "plan"


def _error_of(
    errors: Sequence[Decimal | None], intervals: int
) -> tuple[Decimal | None, Decimal | None]:
    if not intervals:
        return None, None
    total = Decimal(0)
    for error in errors:
        if error is None:
            return None, None
        total += error
    return total, total / intervals


def _lower_error_of(days: Sequence[ComparedDay], *, quantum: Decimal) -> ComparisonSide | None:
    intervals = sum(day.compared_intervals for day in days)
    return lower_error_summary(
        *_error_of([day.forecast_error_total_mwh for day in days], intervals),
        *_error_of([day.plan_error_total_mwh for day in days], intervals),
        quantum=quantum,
    )


def _range_lower_error(days: Sequence[ComparedDay], *, quantum: Decimal) -> ComparisonSide | None:
    """Two copies of one forecast differ only by rounding, so copied days name no closer side."""
    shown = _lower_error_of(days, quantum=quantum)
    if not any(day.plan_is_compared_forecast for day in days):
        return shown
    # Beside copied days, a day too short to be recognised is most likely a copy too.
    telling = [
        day
        for day in days
        if not day.plan_is_compared_forecast and shows_a_copy(day.positive_plan_hours)
    ]
    return shown if shown == _lower_error_of(telling, quantum=quantum) else None


def _with_forecast_notes(
    plant: Plant,
    days: Sequence[ComparedDay],
    figures: Mapping[date, Figure],
    issues: Mapping[int, MethodIssue],
    versions: Mapping[int, MethodIssueVersion],
    *,
    units: DisplayUnits,
    reduced_states: ReducedStatesReader | None,
) -> tuple[ComparedDay, ...]:
    """The days with what else the reader needs to know about the forecast that is judged."""
    judged = {
        day.date: (figure.forecast_id, figure)
        for day in days
        if (figure := figures.get(day.date)) is not None and figure.forecast_id is not None
    }
    updates = {
        day: figure.committed_at
        for day, (issue_id, figure) in judged.items()
        if (version_id := figure.forecast_version_id) is not None
        and display_changed(
            plant,
            versions[version_id],
            issues[issue_id],
            resolution_minutes=figure.resolution_minutes,
            units=units,
        )
    }
    states = (
        reduced_states(
            plant.pk,
            {
                issue_id: figure.forecast_version_id
                for issue_id, figure in judged.values()
                if not figure.adjusted and not figure.updating
            },
        )
        if reduced_states is not None
        else {}
    )
    return tuple(
        replace(
            day,
            forecast_updated_at=updates.get(day.date),
            assumed_state=states.get(judged[day.date][0]) if day.date in judged else None,
        )
        for day in days
    )


def _validated_range(start: date | None, end: date | None, today: date) -> tuple[date, date]:
    if (start is None) != (end is None):
        raise ValidationError(gettext("Enter both the start and the end date."))
    if start is None or end is None:
        yesterday = today - timedelta(days=1)
        return today - timedelta(days=DEFAULT_WINDOW_DAYS), yesterday
    # The following year's anniversary is exclusive. With a February 29 start this includes
    # February 28 of the following year.
    years = end.year - start.year
    within_year = years == 0 or (years == 1 and (end.month, end.day) < (start.month, start.day))
    if not (start <= end < today and within_year):
        message = gettext("Choose a date range of up to one year ending before today.")
        raise ValidationError({"start_date": [message]})
    return start, end


def _day_has_usable_actual(row: NativeProductionDay) -> bool:
    if row.total_mwh is not None:
        return True
    windows = tuple((w_s.astimezone(UTC), w_e.astimezone(UTC)) for w_s, w_e in row.daylight_windows)
    if not windows:
        return False
    return any(
        slot.effective is not None
        and slot.effective["quality"] != "invalid"
        and slot.effective["energy_mwh"] is not None
        and any(
            slot.starts_at.astimezone(UTC) < w_e and slot.ends_at.astimezone(UTC) > w_s
            for w_s, w_e in windows
        )
        for slot in row.slots
    )


def _waiting_days(days: tuple[NativeProductionDay, ...], yesterday: date) -> set[date]:
    first_recent = yesterday - timedelta(days=DEFAULT_WINDOW_DAYS - 1)
    latest_arrived = next(
        (row.date for row in reversed(days) if _day_has_usable_actual(row)),
        None,
    )
    return {
        row.date
        for row in days
        if first_recent <= row.date <= yesterday
        and (latest_arrived is None or row.date > latest_arrived)
    }


def _compared_minutes(day: PastDay, figure: Figure | None) -> int:
    """Quarters where the production and the forecast have them; a plan day compares by the hour."""
    by_quarter = (
        not day.plan_day
        and figure is not None
        and figure.resolution_minutes == 15
        and common_interval_minutes(day.production.slots) == 15
    )
    return 15 if by_quarter else DEFAULT_FORECAST_INTERVAL_MINUTES


def _is_by_quarter(day: ComparedDay, figure: Figure | None) -> bool:
    return (
        figure is not None
        and figure.resolution_minutes == 15
        and bool(day.hours)
        and all(hour.end - hour.start == timedelta(minutes=15) for hour in day.hours)
    )


def _build_compared_day(
    plant_id: int,
    day: PastDay,
    figure: Figure | None,
    beside: Figure | None,
    *,
    choice: MarketChoice,
    sale: Sale | None,
    failed: set[int],
    capacity: Row | None,
    resolution_minutes: int,
    plan_day_forecasts: tuple[ForecastOption, ...],
    waiting: bool,
    zone: ZoneInfo,
    units: DisplayUnits,
) -> ComparedDay:
    production = day.production
    forecast_map: Mapping[IntervalKey, Decimal | None] = parse_figure_intervals(
        plant_id, production.date, figure, target_minutes=resolution_minutes
    )
    rejected: dict[datetime, Decimal] = {}
    if sale is not None:
        rejected = {
            start: price for start, price in sale.prices.items() if price < sale.curve.minimum
        }
        forecast_map = {
            key: sale.curve.matched(energy, price)
            if energy is not None and (price := sale.prices.get(key[0])) is not None
            else None
            for key, energy in forecast_map.items()
        }
    windows = tuple(
        (w_s.astimezone(UTC), w_e.astimezone(UTC)) for w_s, w_e in production.daylight_windows
    )
    norm_slots = tuple(
        replace(
            slot,
            starts_at=slot.starts_at.astimezone(UTC),
            ends_at=slot.ends_at.astimezone(UTC),
        )
        for slot in production.slots
    )
    day_start, day_end = local_day_bounds(production.date, zone.key)
    step = timedelta(minutes=resolution_minutes)
    daylight_keys: list[IntervalKey] = []
    curtailed_spans = curtailed_hours(norm_slots, day_start)
    actual_map: dict[IntervalKey, _Actual] = {}
    cursor = day_start.astimezone(UTC)
    end_utc = day_end.astimezone(UTC)
    while cursor < end_utc:
        next_step = cursor + step
        if any(cursor < w_e and next_step > w_s for w_s, w_e in windows):
            key = (cursor, next_step)
            daylight_keys.append(key)
            actual, provisional, settled = actual_interval_evidence(norm_slots, cursor, next_step)
            stops = [stop.kind for stop in day.marks if stop.overlaps(cursor, next_step)]
            actual_map[key] = _Actual(
                actual,
                provisional,
                settled,
                outage=bool(stops),
                price_stop=set(stops) == {"price"},
                curtailed=overlaps_any(curtailed_spans, cursor, next_step),
            )
        cursor = next_step

    beside_map: Mapping[IntervalKey, Decimal | None] = parse_figure_intervals(
        plant_id, production.date, beside, target_minutes=resolution_minutes
    )
    # Hours that wait for an update count for neither side until it is there.
    pending = {
        key
        for side, values in ((figure, forecast_map), (beside, beside_map))
        if side is not None and side.updating
        for key in daylight_keys
        if values.get(key) is None
    }
    full_stops = merge_spans(
        (stop.starts_at.astimezone(UTC), stop.ends_at.astimezone(UTC) if stop.ends_at else end_utc)
        for stop in day.overlays
        if stop.stops_plant
    )
    eligible = {
        key for key, actual in actual_map.items() if actual.comparable and key not in pending
    }
    lacking = _lacking_an_hour(day.judged, forecast_map, eligible)
    forecast_map = _without(lacking, day.judged, forecast_map)
    unusable = bool(lacking) and not forecast_map
    if unusable:
        figure = None
    own_beside = day.beside is not None
    plan_map: Mapping[IntervalKey, Decimal] = {}
    if day.beside is not None:
        beside_map = _without(
            _lacking_an_hour(day.beside, beside_map, eligible), day.beside, beside_map
        )
        plan_map = {key: energy for key, energy in beside_map.items() if energy is not None}
    elif day.linked:
        plan_map = day.plan_hours
    forecasts = {key for key in eligible if forecast_map.get(key) is not None}
    plans = eligible.intersection(plan_map)
    joint = forecasts & plans
    scored_keys = joint or forecasts or plans
    if not (day.linked or own_beside):
        plan_state: PlanComparisonState = "none"
    else:
        plan_state = "paired" if joint else "missing"

    plan_match = (
        match_plan_to_forecast(
            {key: plan_map[key] for key in joint},
            forecast_map,
            plan_day_forecasts,
            zone,
        )
        if plan_state == "paired" and not own_beside
        else None
    )
    same_as_compared = plan_match is not None and plan_match.kind == "compared"

    has_any_value = any(
        actual_map[k].energy_mwh is not None
        or actual_map[k].outage
        or actual_map[k].curtailed
        or forecast_map.get(k) is not None
        or k in plan_map
        for k in daylight_keys
    )
    hours: list[ComparedInterval] = []
    production_mwh = Decimal(0)
    exposed_intervals = 0
    forecast_misses: list[Decimal] = []
    plan_misses: list[Decimal] = []
    if has_any_value:
        for key in daylight_keys:
            measured = actual_map[key]
            actual = measured.energy_mwh
            forecast_val = forecast_map.get(key)
            planned_val = plan_map.get(key)
            scored = key in scored_keys and forecast_val is not None
            fc_err = pl_err = None
            if key in scored_keys and actual is not None:
                production_mwh += actual
                if actual or not any(
                    start <= key[0] and end >= key[1] for start, end in full_stops
                ):
                    exposed_intervals += 1
                if forecast_val is not None:
                    forecast_misses.append(abs(forecast_val - actual))
                    fc_err = shown_difference(
                        actual=actual, expected=forecast_val, quantum=units.hourly_quantum_mwh
                    )
                if planned_val is not None:
                    plan_misses.append(abs(planned_val - actual))
                    pl_err = shown_difference(
                        actual=actual, expected=planned_val, quantum=units.hourly_quantum_mwh
                    )
            hours.append(
                ComparedInterval(
                    start=key[0],
                    end=key[1],
                    actual_energy_mwh=actual,
                    forecast_energy_mwh=forecast_val,
                    planned_energy_mwh=planned_val,
                    forecast_error_mwh=fc_err,
                    plan_error_mwh=pl_err,
                    lower_error=(
                        lower_error_hour(fc_err, pl_err)
                        if plan_state == "paired" and not same_as_compared
                        else None
                    ),
                    provisional_production=measured.provisional,
                    outage=measured.outage,
                    price_stop=measured.price_stop,
                    rejected_price=rejected.get(key[0]) if forecast_val is not None else None,
                    dispatch=any(record.overlaps(*key) for record in day.known.orders),
                    curtailed=measured.curtailed,
                    scored=scored,
                    settled_production=measured.settled,
                    forecast_slot_at=(
                        option.slot_at
                        if (option := day.judged.option_of(key[0]))
                        and option.forecast_id not in lacking
                        else None
                    ),
                )
            )

    exposure = (
        Decimal(str(STANDING_SHARE_OF_AC_CAPACITY))
        * Decimal(str(physical_power_ceiling_mw(capacity)))
        * exposed_intervals
        * resolution_minutes
        / 60
        if capacity
        else Decimal(0)
    )
    fc_total, fc_avg = _error_of(forecast_misses, len(forecast_misses))
    pl_total, pl_avg = _error_of(plan_misses, len(plan_misses))
    fc_share, pl_share = _shares(
        fc_total, pl_total, production_mwh, exposure, units.summary_quantum_mwh
    )
    day_lower = (
        None
        if same_as_compared
        else lower_error_summary(
            fc_total, fc_avg, pl_total, pl_avg, quantum=units.summary_quantum_mwh
        )
    )
    update_state: UpdateState | None = None
    if figure is not None and figure.updating:
        update_state = "updating" if failed.isdisjoint(figure.awaiting) else "failed"

    return ComparedDay(
        date=production.date,
        forecast_name=_forecast_name(day, figure, choice),
        reason=None
        if forecast_misses
        else DayReason.MISSING_PRICE
        if sale is not None and not sale.prices
        else _uncompared_reason(
            actual_map,
            unusable=unusable or day.judged.damaged,
            update_state=update_state,
            waiting=waiting,
        ),
        forecast_slot_at=figure.forecast_slot_at if figure is not None else None,
        forecast_updated_at=None,
        forecast_update_state=update_state,
        forecast_calculated_afterwards=figure is not None and figure.calculated_afterwards,
        assumed_state=None,
        provisional_production=production.provisional_production,
        production_sources=_production_sources(
            norm_slots, [hour for hour in hours if (hour.start, hour.end) in scored_keys]
        ),
        provisional_record_days=figure.provisional_record_days if figure is not None else None,
        plan_state=plan_state,
        daylight_intervals=len(daylight_keys),
        compared_intervals=len(forecast_misses),
        score_intervals=len(scored_keys),
        compared_production_mwh=production_mwh if scored_keys else None,
        exposure_mwh=exposure,
        positive_plan_hours=sum(plan_map[key] > 0 for key in joint),
        plan_error_share=pl_share,
        forecast_error_total_mwh=fc_total,
        forecast_error_average_mwh=fc_avg,
        forecast_error_share=fc_share,
        plan_error_total_mwh=pl_total,
        plan_error_average_mwh=pl_avg,
        lower_error=day_lower,
        plan_matches_forecast=plan_match,
        hours=tuple(hours),
    )


def _lacking_an_hour(
    judged: Judged, energies: Mapping[IntervalKey, Decimal | None], due: Collection[IntervalKey]
) -> set[int]:
    """The forecasts without an energy for an hour they are compared on. Such a forecast is not
    compared at all: its other hours alone would flatter it."""
    return {
        option.forecast_id
        for key in due
        if energies.get(key) is None and (option := judged.option_of(key[0])) is not None
    }


def _without(
    lacking: Collection[int], judged: Judged, energies: Mapping[IntervalKey, Decimal | None]
) -> Mapping[IntervalKey, Decimal | None]:
    if not lacking:
        return energies
    return {
        key: energy
        for key, energy in energies.items()
        if (option := judged.option_of(key[0])) is not None and option.forecast_id not in lacking
    }


def _forecast_name(day: PastDay, figure: Figure | None, choice: MarketChoice) -> ForecastName:
    if figure is not None and figure.calculated_afterwards:
        return "model"
    return choice if day.plan_day or choice != "plan" else "forecast"


def _production_sources(
    slots: Sequence[NativeSlot], scored: Sequence[ComparedInterval]
) -> frozenset[str]:
    sources: set[str] = set()
    for slot in slots:
        if (
            slot.effective is not None
            and slot.effective["source_kind"] not in sources
            and any(slot.starts_at < hour.end and slot.ends_at > hour.start for hour in scored)
        ):
            sources.add(slot.effective["source_kind"])
    return frozenset(sources)


def _uncompared_reason(
    actual_map: Mapping[IntervalKey, _Actual],
    *,
    unusable: bool,
    update_state: UpdateState | None,
    waiting: bool,
) -> DayReason:
    measured = [actual for actual in actual_map.values() if actual.energy_mwh is not None]
    if not measured:
        return DayReason.PRODUCTION_NOT_IN_YET if waiting else DayReason.INCOMPLETE_OR_INVALID_DAY
    if not any(actual.comparable for actual in measured):
        return DayReason.CURTAILED
    if update_state is not None:
        return (
            DayReason.FORECAST_UPDATE_FAILED
            if update_state == "failed"
            else DayReason.FORECAST_UPDATING
        )
    if unusable:
        return DayReason.INVALID_FORECAST_DATA
    return DayReason.FORECAST_NOT_AVAILABLE
