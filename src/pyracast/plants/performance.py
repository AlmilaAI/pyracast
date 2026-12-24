from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from itertools import pairwise
from math import isfinite
from typing import Any
from zoneinfo import ZoneInfo

from django.core.exceptions import ValidationError
from django.utils import timezone
from django.utils.translation import gettext

from pyracast.accounts.authorization import WorkspaceAccess, authorize
from pyracast.db import read_snapshot
from pyracast.epias import TIMEZONE as MARKET_ZONE
from pyracast.errors import UNKNOWN_FORECAST_TIME
from pyracast.local_time import local_day_bounds
from pyracast.plants.capacity import with_latest_capacity
from pyracast.plants.compared_hours import (
    actual_interval_decimal,
    aggregate_decimal_intervals,
    as_decimal,
    common_interval_minutes,
    curtailed_hours,
    rounded_mwh,
)
from pyracast.plants.comparison_figure import Figure, comparison_figure
from pyracast.plants.day_overlays import Overlays, overlays_by_day
from pyracast.plants.day_reason import DayReason
from pyracast.plants.display_units import DisplayUnits, plant_display_units_and_configuration
from pyracast.plants.false_zeros import without_false_zeros
from pyracast.plants.forecast_selection import (
    ForecastOption,
    IntervalEnergies,
    IntervalKey,
    timed_selection,
    update_time,
    update_times,
)
from pyracast.plants.forecasting import require_resolution
from pyracast.plants.history import PendingCallsReader
from pyracast.plants.incident_forecasts import (
    FalseZeros,
    has_incident_revisions,
)
from pyracast.plants.intervals import DEFAULT_FORECAST_INTERVAL_MINUTES, plant_forecast_interval
from pyracast.plants.issue_choice import (
    day_ahead_options,
    day_selection_resolution,
    pick_past_day,
    scored_day_actuals,
)
from pyracast.plants.issued_forecasts import (
    comparison_issues_by_id,
    issue_options,
    record_start,
)
from pyracast.plants.method_outlook import display_changed
from pyracast.plants.models import MethodIssue, MethodIssueVersion, Plant, PlantConfiguration
from pyracast.plants.plan_comparison import (
    SHARE_QUANTUM,
    ComparisonSide,
    PlanComparisonState,
    PlanForecastMatch,
    error_share,
    load_official_plan_hours,
    lower_error_hour,
    lower_error_summary,
    match_plan_to_forecast,
    shown_difference,
)
from pyracast.plants.plan_source import (
    PLAN_GATE_DEADLINE,
    OfficialPlanRead,
    has_official_plan_link,
    is_plan_day,
    plan_submission_deadline,
)
from pyracast.plants.production import (
    NativeProductionDay,
    NativeSlot,
    ProvisionalProduction,
    native_production_days,
    plant_today,
)
from pyracast.plants.regime import plant_regime, with_latest_regime
from pyracast.regions.models import Region
from pyracast.stored_data import CALCULATION_FAULTS, log_fault, stored_data

# Meter data usually arrives two days late.
DEFAULT_WINDOW_DAYS = 7

# Of a plant's forecasts (issue and version), those that counted on less than the whole plant.
type ReducedStatesReader = Callable[
    [int, Mapping[int, int | None]], Mapping[int, Mapping[str, object]]
]


@dataclass(frozen=True, slots=True)
class _Actual:
    energy_mwh: Decimal | None
    provisional: bool
    outage: bool
    curtailed: bool

    @property
    def comparable(self) -> bool:
        return self.energy_mwh is not None and not (self.outage or self.curtailed)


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


@dataclass(frozen=True, slots=True)
class ComparedDay:
    date: date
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
    plan_error_total_mwh: Decimal | None
    plan_error_average_mwh: Decimal | None
    lower_error: ComparisonSide | None
    plan_matches_forecast: PlanForecastMatch | None
    hours: tuple[ComparedInterval, ...]


@dataclass(frozen=True, slots=True)
class ComparisonResult:
    tenant_id: int
    workspace_name: str
    region_id: int
    plant_id: int
    plant_name: str
    configuration_id: int | None
    timezone: str
    start_date: date
    end_date: date
    first_forecast_date: date | None
    first_daily_forecast_date: date | None
    evaluated_at: datetime
    forecast_times: tuple[str, ...]
    forecast_time: str | None
    comparison_interval_minutes: int
    requested_days: int
    compared_days: int
    daylight_intervals: int
    compared_intervals: int
    plan_state: PlanComparisonState
    all_provisional: bool
    forecast_error_total_mwh: Decimal | None
    forecast_error_average_mwh: Decimal | None
    forecast_error_share: Decimal | None
    plan_error_total_mwh: Decimal | None
    plan_error_average_mwh: Decimal | None
    lower_error: ComparisonSide | None
    display_units: DisplayUnits
    days: tuple[ComparedDay, ...]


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
        "start_date": result.start_date,
        "end_date": result.end_date,
        "first_forecast_date": result.first_forecast_date,
        "first_daily_forecast_date": result.first_daily_forecast_date,
        "evaluated_at": result.evaluated_at,
        "forecast_times": list(result.forecast_times),
        "forecast_time": result.forecast_time,
        "comparison_interval_minutes": result.comparison_interval_minutes,
        "requested_days": result.requested_days,
        "compared_days": result.compared_days,
        "daylight_intervals": result.daylight_intervals,
        "compared_intervals": result.compared_intervals,
        "plan_state": result.plan_state,
        "all_provisional": result.all_provisional,
        "forecast_error_total_mwh": rounded_mwh(
            result.forecast_error_total_mwh, quantum=summary_quantum
        ),
        "forecast_error_average_mwh": rounded_mwh(
            result.forecast_error_average_mwh, quantum=summary_quantum
        ),
        "forecast_error_share": rounded_mwh(result.forecast_error_share, quantum=SHARE_QUANTUM),
        "plan_error_total_mwh": rounded_mwh(result.plan_error_total_mwh, quantum=summary_quantum),
        "plan_error_average_mwh": rounded_mwh(
            result.plan_error_average_mwh, quantum=summary_quantum
        ),
        "lower_error": result.lower_error,
        "display_units": result.display_units.as_dict(),
        "days": [
            {
                "date": day.date,
                "reason": day.reason,
                "forecast_slot_at": day.forecast_slot_at,
                "forecast_updated_at": day.forecast_updated_at,
                "forecast_calculated_afterwards": day.forecast_calculated_afterwards,
                "assumed_state": day.assumed_state,
                "provisional_production": day.provisional_production,
                "provisional_record_days": day.provisional_record_days,
                "plan_state": day.plan_state,
                "compared_intervals": day.compared_intervals,
                "forecast_error_total_mwh": rounded_mwh(
                    day.forecast_error_total_mwh, quantum=summary_quantum
                ),
                "forecast_error_average_mwh": rounded_mwh(
                    day.forecast_error_average_mwh, quantum=summary_quantum
                ),
                "forecast_error_share": rounded_mwh(
                    day.forecast_error_share, quantum=SHARE_QUANTUM
                ),
                "plan_error_total_mwh": rounded_mwh(
                    day.plan_error_total_mwh, quantum=summary_quantum
                ),
                "plan_error_average_mwh": rounded_mwh(
                    day.plan_error_average_mwh, quantum=summary_quantum
                ),
                "lower_error": day.lower_error,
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
                        "curtailed": hour.curtailed,
                        "scored": hour.scored,
                    }
                    for hour in day.hours
                ],
            }
            for day in result.days
        ],
    }


def plant_production_comparison(
    access: WorkspaceAccess,
    tenant_id: int,
    region_id: int,
    plant_id: int,
    *,
    official_plan_read: OfficialPlanRead | None = None,
    pending_calls: PendingCallsReader | None = None,
    reduced_states: ReducedStatesReader | None = None,
    start_date: date | None = None,
    end_date: date | None = None,
    forecast_time: time | None = None,
    resolution_minutes: int | None = None,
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
            official_plan_read=official_plan_read,
            pending_calls=pending_calls,
            reduced_states=reduced_states,
            start_date=start_date,
            end_date=end_date,
            forecast_time=forecast_time,
            resolution_minutes=resolution_minutes,
            tenant_id=region.tenant_id,
            workspace_name=region.tenant.name,
            region_id=region.pk,
        )


def production_comparison(
    plant: Plant,
    *,
    configuration: PlantConfiguration | None = None,
    official_plan_read: OfficialPlanRead | None = None,
    pending_calls: PendingCallsReader | None = None,
    reduced_states: ReducedStatesReader | None = None,
    start_date: date | None = None,
    end_date: date | None = None,
    forecast_time: time | None = None,
    resolution_minutes: int | None = None,
    tenant_id: int | None = None,
    workspace_name: str = "",
    region_id: int | None = None,
) -> ComparisonResult:
    if resolution_minutes is not None:
        require_resolution(resolution_minutes)
    requested = plant_forecast_interval(plant, resolution_minutes)
    now = timezone.now()
    today = plant_today(plant, now)
    units, configuration = plant_display_units_and_configuration(
        plant, today=today, configuration=configuration
    )
    summary_quantum = units.summary_quantum_mwh
    hourly_quantum = units.hourly_quantum_mwh
    first, last = _validated_range(start_date, end_date, today)
    yesterday = today - timedelta(days=1)
    read_last = yesterday if last >= today - timedelta(days=DEFAULT_WINDOW_DAYS) else last
    with stored_data("plant", plant.pk, first, "production"):
        production = native_production_days(
            plant,
            first,
            read_last,
            now,
            configuration=configuration,
        )
    waiting = _waiting_days(production.days, yesterday)
    production = replace(production, days=tuple(row for row in production.days if row.date <= last))
    production_by_day = {row.date: row for row in production.days}
    all_dates = tuple(production_by_day)
    zone_name = plant.region.timezone
    zone = ZoneInfo(zone_name)
    is_late_request = forecast_time is not None and forecast_time >= PLAN_GATE_DEADLINE

    spans: tuple[tuple[date, date | None], ...] = (
        tuple(official_plan_read.spans(plant, known_by=now))
        if official_plan_read is not None and zone_name == MARKET_ZONE.key
        else ()
    )
    loaded_regime = plant_regime(plant) if zone_name == MARKET_ZONE.key else None
    regime_rows = () if loaded_regime is None else loaded_regime[1]
    linked_days = {
        day
        for day in all_dates
        if zone_name == MARKET_ZONE.key and has_official_plan_link(spans, day)
    }
    plan_days = {day for day in all_dates if is_plan_day(zone_name, regime_rows, spans, day)}
    plan_hours_by_day: dict[date, dict[IntervalKey, Decimal]] = (
        load_official_plan_hours(
            plant,
            min(linked_days),
            max(linked_days),
            now,
            official_read=official_plan_read,
            zone_name=production.timezone,
            configuration=configuration,
        )
        if linked_days and not is_late_request
        else {}
    )

    with stored_data("plant", plant.pk, first, "comparison"):
        lazy_pending = (
            (lambda: pending_calls(plant, now, target_dates=all_dates))
            if pending_calls is not None and plant.forecast_updates_dirty_since is not None
            else ()
        )
        has_incidents: list[bool] = []
        false_zeros: list[FalseZeros] = []
        pre_deadline: dict[date, tuple[ForecastOption, ...]] = {}
        replaced: dict[date, tuple[ForecastOption, ...]] = {}
        quarter_intervals: dict[tuple[int, int | None], IntervalEnergies] = {}
        versions: dict[int, MethodIssueVersion] = {}
        available = issue_options(
            plant.pk,
            all_dates,
            known_by=now,
            today=today,
            include_retrospective=True,
            include_quarter_intervals=requested == 15,
            plan_day_limits={day: plan_submission_deadline(day) for day in plan_days},
            pre_deadline_out=pre_deadline,
            replaced_out=replaced,
            quarter_intervals_out=quarter_intervals if requested == 15 else None,
            extra_pending_calls=lazy_pending,
            has_incidents_expr=has_incident_revisions(plant.pk, now),
            has_incidents_out=has_incidents,
            false_zeros_out=false_zeros,
            versions_out=versions,
        )
        overlays: dict[date, Overlays] = {}
        if production.days and has_incidents and has_incidents[0]:
            overlays = overlays_by_day(plant, all_dates, now, production_by_day)
        scored_days = without_false_zeros(plant, production_by_day, false_zeros, overlays)
        production = replace(production, days=tuple(scored_days.values()))

    selected_options: dict[date, ForecastOption] = {}
    selected_resolutions: dict[date, int] = {}
    pools_by_day: dict[date, tuple[ForecastOption, ...]] = {}
    for prod_day in production.days:
        day = prod_day.date
        all_opts = available.get(day, ())
        plan_day = day in plan_days
        linked_day = day in linked_days
        raw_pool = pre_deadline.get(day, ()) if (plan_day and not is_late_request) else all_opts
        pool = (
            day_ahead_options(raw_pool)
            if forecast_time is None
            else tuple(opt for opt in raw_pool if update_time(opt, zone) == forecast_time)
        )
        pools_by_day[day] = pool
        if forecast_time is None:
            pick = pick_past_day(
                pool,
                prod_day,
                zone_name=zone_name,
                plant_interval_minutes=requested,
                quarter_intervals=quarter_intervals,
                excluded_spans=tuple((row.starts_at, row.ends_at) for row in overlays.get(day, ())),
                plan_day=plan_day,
                compatible_plan_intervals=plan_hours_by_day.get(day) if linked_day else None,
            )
            selected_resolutions[day] = pick.resolution_minutes
            picked_id = pick.selection.forecast_id
        else:
            selected_resolutions[day] = day_selection_resolution(
                requested, prod_day, pool, quarter_intervals, plan_day=plan_day
            )
            picked_id = timed_selection(pool, forecast_time, zone).forecast_id
        if picked_id is not None:
            selected_options[day] = next(opt for opt in pool if opt.forecast_id == picked_id)

    issues = comparison_issues_by_id(
        plant.pk,
        {opt.forecast_id for opt in selected_options.values()},
        with_overlay_fields=bool(overlays),
    )
    figures: dict[date, Figure] = {
        day: comparison_figure(
            issues[opt.forecast_id],
            context="performance",
            resolution_minutes=DEFAULT_FORECAST_INTERVAL_MINUTES if day in plan_days else requested,
            version=versions.get(opt.version_id) if opt.version_id is not None else None,
            plant=plant,
            now=now,
            overlays=overlays.get(day, ()),
        )
        for day, opt in selected_options.items()
    }

    native_days = {
        prod_day.date: _build_compared_day(
            plant.pk,
            prod_day,
            figure=figures.get(prod_day.date),
            picked_option=selected_options.get(prod_day.date),
            all_opts=available.get(prod_day.date, ()),
            pool=pools_by_day[prod_day.date],
            plan_day_forecasts=(
                *pre_deadline.get(prod_day.date, ()),
                *replaced.get(prod_day.date, ()),
            ),
            day_overlays=overlays.get(prod_day.date, ()),
            plan_day=prod_day.date in plan_days,
            linked_day=prod_day.date in linked_days,
            compatible_plan_hours=plan_hours_by_day.get(prod_day.date),
            comparison_interval_minutes=selected_resolutions[prod_day.date],
            is_late_request=is_late_request,
            forecast_time=forecast_time,
            waiting=waiting,
            zone_name=zone_name,
            zone=zone,
            summary_quantum=summary_quantum,
            hourly_quantum=hourly_quantum,
        )
        for prod_day in production.days
    }

    final_prod_days: tuple[NativeProductionDay, ...]
    final_days: tuple[ComparedDay, ...]
    if start_date is None:
        selected_prod = next(
            (
                day
                for day in reversed(production.days)
                if native_days[day.date].compared_intervals > 0
            ),
            production.days[-1],
        )
        first = last = selected_prod.date
        final_prod_days = (selected_prod,)
        comparison_interval_minutes = selected_resolutions[selected_prod.date]
        final_days = (native_days[selected_prod.date],)
    else:
        final_prod_days = production.days
        all_quarter = (
            requested == 15
            and bool(final_prod_days)
            and not any(row.date in plan_days for row in final_prod_days)
            and all(
                _day_is_quarter(row, figures.get(row.date), native_days[row.date])
                for row in final_prod_days
            )
        )
        comparison_interval_minutes = 15 if all_quarter else DEFAULT_FORECAST_INTERVAL_MINUTES
        built: list[ComparedDay] = []
        for row in final_prod_days:
            if (
                comparison_interval_minutes == DEFAULT_FORECAST_INTERVAL_MINUTES
                and selected_resolutions[row.date] == 15
            ):
                built.append(
                    _build_compared_day(
                        plant.pk,
                        row,
                        figure=figures.get(row.date),
                        picked_option=selected_options.get(row.date),
                        all_opts=available.get(row.date, ()),
                        pool=pools_by_day[row.date],
                        plan_day_forecasts=(
                            *pre_deadline.get(row.date, ()),
                            *replaced.get(row.date, ()),
                        ),
                        day_overlays=overlays.get(row.date, ()),
                        plan_day=row.date in plan_days,
                        linked_day=row.date in linked_days,
                        compatible_plan_hours=plan_hours_by_day.get(row.date),
                        comparison_interval_minutes=DEFAULT_FORECAST_INTERVAL_MINUTES,
                        is_late_request=is_late_request,
                        forecast_time=forecast_time,
                        waiting=waiting,
                        zone_name=zone_name,
                        zone=zone,
                        summary_quantum=summary_quantum,
                        hourly_quantum=hourly_quantum,
                    )
                )
            else:
                built.append(native_days[row.date])
        final_days = tuple(built)

    final_days = _with_forecast_notes(
        plant,
        final_days,
        figures,
        issues,
        versions,
        units=units,
        reduced_states=reduced_states if has_incidents and has_incidents[0] else None,
    )

    times = update_times(
        (
            opt
            for row in final_prod_days
            for opt in (*available.get(row.date, ()), *pre_deadline.get(row.date, ()))
        ),
        zone,
    )
    if forecast_time is not None and forecast_time not in times:
        raise ValidationError({"forecast_time": [UNKNOWN_FORECAST_TIME]})

    has_link = any(day.plan_state != "none" for day in final_days)
    if not has_link:
        range_plan_state: PlanComparisonState = "none"
    elif is_late_request:
        range_plan_state = "late"
    elif any(day.plan_state == "paired" for day in final_days):
        range_plan_state = "paired"
    else:
        range_plan_state = "missing"

    counted_days = (
        tuple(day for day in final_days if day.plan_state == "paired")
        if range_plan_state == "paired"
        else tuple(day for day in final_days if day.compared_intervals > 0)
    )
    compared_days = len(counted_days)
    compared_intervals = sum(day.compared_intervals for day in counted_days)
    forecast_total = (
        sum(
            (
                day.forecast_error_total_mwh
                for day in counted_days
                if day.forecast_error_total_mwh is not None
            ),
            Decimal(0),
        )
        if compared_intervals > 0
        else None
    )
    forecast_average = (
        forecast_total / Decimal(compared_intervals) if forecast_total is not None else None
    )
    if range_plan_state == "none":
        range_actual_total = sum(
            (
                hour.actual_energy_mwh
                for day in counted_days
                for hour in day.hours
                if hour.scored and hour.actual_energy_mwh is not None
            ),
            Decimal(0),
        )
        range_error_share = error_share(forecast_total, range_actual_total)
    else:
        range_error_share = None
    if range_plan_state == "paired" and compared_intervals > 0:
        paired_plan_total = sum(
            (
                day.plan_error_total_mwh
                for day in counted_days
                if day.plan_error_total_mwh is not None
            ),
            Decimal(0),
        )
        plan_total: Decimal | None = paired_plan_total
        plan_average: Decimal | None = paired_plan_total / Decimal(compared_intervals)
        range_lower = (
            final_days[0].lower_error
            if len(final_days) == 1
            else lower_error_summary(
                forecast_total,
                forecast_average,
                plan_total,
                plan_average,
                quantum=summary_quantum,
            )
        )
    else:
        plan_total = None
        plan_average = None
        range_lower = None
    all_provisional = bool(counted_days) and all(
        day.provisional_production == "all" for day in counted_days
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
        forecast_times=tuple(clock.isoformat(timespec="minutes") for clock in times),
        forecast_time=forecast_time.isoformat(timespec="minutes")
        if forecast_time is not None
        else None,
        comparison_interval_minutes=comparison_interval_minutes,
        requested_days=len(final_days),
        compared_days=compared_days,
        daylight_intervals=sum(day.daylight_intervals for day in final_days),
        compared_intervals=compared_intervals,
        plan_state=range_plan_state,
        all_provisional=all_provisional,
        forecast_error_total_mwh=forecast_total,
        forecast_error_average_mwh=forecast_average,
        forecast_error_share=range_error_share,
        plan_error_total_mwh=plan_total,
        plan_error_average_mwh=plan_average,
        lower_error=range_lower,
        display_units=units,
        days=final_days,
    )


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
            {issue_id: figure.forecast_version_id for issue_id, figure in judged.values()},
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


def _overlaps_any(
    start: datetime, end: datetime, spans: Sequence[tuple[datetime, datetime | None]]
) -> bool:
    return any(s_start < end and (s_end is None or s_end > start) for s_start, s_end in spans)


def _parse_figure_intervals(
    plant_id: int,
    day: date,
    figure: Figure | None,
    *,
    target_minutes: int,
) -> dict[IntervalKey, Decimal | None]:
    if figure is None or not figure.intervals:
        return {}
    source_minutes = figure.resolution_minutes or DEFAULT_FORECAST_INTERVAL_MINUTES
    expected = timedelta(minutes=source_minutes)
    entries: list[tuple[datetime, datetime, Decimal | None]] = []
    try:
        for interval in figure.intervals:
            start = datetime.fromisoformat(interval["start"]).astimezone(UTC)
            end = datetime.fromisoformat(interval["end"]).astimezone(UTC)
            if end - start != expected:
                continue
            raw_energy = interval.get("energy_mwh")
            if raw_energy is None:
                energy: Decimal | None = None
            elif (
                isinstance(raw_energy, int | float)
                and not isinstance(raw_energy, bool)
                and isfinite(raw_energy)
                and raw_energy >= 0
            ):
                energy = as_decimal(raw_energy)
            else:
                raise ValueError("Compared forecast energy must be finite and nonnegative.")
            entries.append((start, end, energy))
        entries.sort(key=lambda entry: entry[0])
        for (_, previous_end, _), (start, _, _) in pairwise(entries):
            if start < previous_end:
                raise ValueError("Compared forecast intervals overlap.")
        parsed = {(start, end): energy for start, end, energy in entries}
        if source_minutes == 15 and target_minutes == DEFAULT_FORECAST_INTERVAL_MINUTES:
            return aggregate_decimal_intervals(parsed, 15, DEFAULT_FORECAST_INTERVAL_MINUTES)
        return parsed
    except CALCULATION_FAULTS as error:
        log_fault("plant", plant_id, day, "performance", error)
        return {}


def _day_is_quarter(
    production: NativeProductionDay,
    figure: Figure | None,
    day: ComparedDay,
) -> bool:
    return (
        figure is not None
        and figure.resolution_minutes == 15
        and common_interval_minutes(production.slots) == 15
        and bool(day.hours)
        and all(hour.end - hour.start == timedelta(minutes=15) for hour in day.hours)
    )


def _build_compared_day(
    plant_id: int,
    production: NativeProductionDay,
    *,
    figure: Figure | None,
    picked_option: ForecastOption | None,
    all_opts: tuple[ForecastOption, ...],
    pool: tuple[ForecastOption, ...],
    plan_day_forecasts: tuple[ForecastOption, ...],
    day_overlays: Overlays,
    plan_day: bool,
    linked_day: bool,
    compatible_plan_hours: Mapping[IntervalKey, Decimal] | None,
    comparison_interval_minutes: int,
    is_late_request: bool,
    forecast_time: time | None,
    waiting: set[date],
    zone_name: str,
    zone: ZoneInfo,
    summary_quantum: Decimal,
    hourly_quantum: Decimal,
) -> ComparedDay:
    forecast_map = _parse_figure_intervals(
        plant_id, production.date, figure, target_minutes=comparison_interval_minutes
    )
    windows = tuple(
        (w_s.astimezone(UTC), w_e.astimezone(UTC)) for w_s, w_e in production.daylight_windows
    )
    norm_spans = tuple(
        (row.starts_at.astimezone(UTC), row.ends_at.astimezone(UTC) if row.ends_at else None)
        for row in day_overlays
    )
    norm_slots = tuple(
        replace(
            slot,
            starts_at=slot.starts_at.astimezone(UTC),
            ends_at=slot.ends_at.astimezone(UTC),
        )
        for slot in production.slots
    )
    day_start, day_end = local_day_bounds(production.date, zone_name)
    step = timedelta(minutes=comparison_interval_minutes)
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
            actual, provisional = actual_interval_decimal(norm_slots, cursor, next_step)
            actual_map[key] = _Actual(
                actual,
                provisional,
                outage=_overlaps_any(cursor, next_step, norm_spans),
                curtailed=_overlaps_any(cursor, next_step, curtailed_spans),
            )
        cursor = next_step

    plan_map: Mapping[IntervalKey, Decimal] = (
        compatible_plan_hours
        if linked_day
        and not is_late_request
        and comparison_interval_minutes == DEFAULT_FORECAST_INTERVAL_MINUTES
        and compatible_plan_hours
        else {}
    )

    if not linked_day:
        plan_state: PlanComparisonState = "none"
    elif is_late_request:
        plan_state = "late"
    elif any(
        actual_map[k].comparable and forecast_map.get(k) is not None and k in plan_map
        for k in daylight_keys
    ):
        plan_state = "paired"
    else:
        plan_state = "missing"

    scored_keys = set(
        scored_day_actuals(
            production,
            norm_spans,
            zone_name=zone_name,
            resolution_minutes=comparison_interval_minutes,
            compatible_plan_intervals=plan_map.keys() if plan_state == "paired" else None,
        )
    )

    plan_match = (
        match_plan_to_forecast(
            {
                key: plan_map[key]
                for key in daylight_keys
                if key in scored_keys and forecast_map.get(key) is not None
            },
            forecast_map,
            plan_day_forecasts,
            zone,
        )
        if plan_state == "paired"
        else None
    )
    same_as_compared = plan_match is not None and plan_match.kind == "compared"

    has_any_value = any(
        actual_map[k].energy_mwh is not None
        or forecast_map.get(k) is not None
        or (plan_state in {"paired", "missing"} and k in plan_map)
        for k in daylight_keys
    )
    hours: list[ComparedInterval] = []
    forecast_misses: list[Decimal] = []
    plan_misses: list[Decimal] = []
    if has_any_value:
        for key in daylight_keys:
            measured = actual_map[key]
            actual = measured.energy_mwh
            forecast_val = forecast_map.get(key)
            planned_val = plan_map.get(key) if plan_state in {"paired", "missing"} else None
            scored = (key in scored_keys) and (forecast_val is not None)
            fc_err = pl_err = None
            if scored and actual is not None and forecast_val is not None:
                forecast_misses.append(abs(forecast_val - actual))
                fc_err = shown_difference(forecast_val, actual, quantum=hourly_quantum)
                if plan_state == "paired" and planned_val is not None:
                    plan_misses.append(abs(planned_val - actual))
                    pl_err = shown_difference(planned_val, actual, quantum=hourly_quantum)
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
                    curtailed=measured.curtailed,
                    scored=scored,
                )
            )

    scored_hours = [h for h in hours if h.scored]
    compared_intervals = len(scored_hours)
    if compared_intervals > 0:
        day_fc_total = sum(forecast_misses, Decimal(0))
        fc_total: Decimal | None = day_fc_total
        fc_avg: Decimal | None = day_fc_total / Decimal(compared_intervals)
        if plan_state == "none":
            day_actual_total = sum(
                (h.actual_energy_mwh for h in scored_hours if h.actual_energy_mwh is not None),
                Decimal(0),
            )
            fc_share = error_share(fc_total, day_actual_total)
        else:
            fc_share = None
        if plan_state == "paired":
            day_pl_total = sum(plan_misses, Decimal(0))
            pl_total: Decimal | None = day_pl_total
            pl_avg: Decimal | None = day_pl_total / Decimal(compared_intervals)
            day_lower = (
                None
                if same_as_compared
                else lower_error_summary(
                    fc_total, fc_avg, pl_total, pl_avg, quantum=summary_quantum
                )
            )
        else:
            pl_total = None
            pl_avg = None
            day_lower = None
        reason: DayReason | None = None
    else:
        fc_total = fc_avg = fc_share = pl_total = pl_avg = None
        day_lower = None
        reason = _uncompared_reason(
            production.date,
            daylight_keys=daylight_keys,
            actual_map=actual_map,
            day_overlays=day_overlays,
            waiting=waiting,
            plan_day=plan_day,
            is_late_request=is_late_request,
            forecast_time=forecast_time,
            all_opts=all_opts,
            pool=pool,
            picked_option=picked_option,
            zone=zone,
        )
        if (
            reason == DayReason.INVALID_FORECAST_DATA
            and picked_option is None
            and any(opt.intervals is None for opt in pool)
        ):
            log_fault(
                "plant",
                plant_id,
                production.date,
                "performance",
                ValueError("Compared forecast intervals are invalid or overlapping."),
            )

    return ComparedDay(
        date=production.date,
        reason=reason,
        forecast_slot_at=figure.forecast_slot_at if figure is not None else None,
        forecast_updated_at=None,
        forecast_calculated_afterwards=figure is not None and figure.calculated_afterwards,
        assumed_state=None,
        provisional_production=production.provisional_production,
        production_sources=_production_sources(norm_slots, scored_hours),
        provisional_record_days=figure.provisional_record_days if figure is not None else None,
        plan_state=plan_state,
        daylight_intervals=len(daylight_keys),
        compared_intervals=compared_intervals,
        forecast_error_total_mwh=fc_total,
        forecast_error_average_mwh=fc_avg,
        forecast_error_share=fc_share,
        plan_error_total_mwh=pl_total,
        plan_error_average_mwh=pl_avg,
        lower_error=day_lower,
        plan_matches_forecast=plan_match,
        hours=tuple(hours),
    )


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
    day: date,
    *,
    daylight_keys: Sequence[IntervalKey],
    actual_map: Mapping[IntervalKey, _Actual],
    day_overlays: Overlays,
    waiting: set[date],
    plan_day: bool,
    is_late_request: bool,
    forecast_time: time | None,
    all_opts: tuple[ForecastOption, ...],
    pool: tuple[ForecastOption, ...],
    picked_option: ForecastOption | None,
    zone: ZoneInfo,
) -> DayReason:
    usable_actual_keys = [k for k in daylight_keys if actual_map[k].energy_mwh is not None]
    if not usable_actual_keys:
        if day in waiting:
            return DayReason.PRODUCTION_NOT_IN_YET
        return DayReason.INCOMPLETE_OR_INVALID_DAY
    if not any(actual_map[k].comparable for k in usable_actual_keys):
        unknown_spans = tuple(
            (row.starts_at.astimezone(UTC), row.ends_at.astimezone(UTC) if row.ends_at else None)
            for row in day_overlays
            if row.effect_unknown
        )
        if any(_overlaps_any(k[0], k[1], unknown_spans) for k in usable_actual_keys):
            return DayReason.OUTAGE_IMPACT_UNKNOWN
        if all(actual_map[k].outage for k in usable_actual_keys):
            return DayReason.FULL_OUTAGE
        return DayReason.CURTAILED
    if forecast_time is not None:
        if picked_option is None:
            if (
                plan_day
                and not is_late_request
                and timed_selection(all_opts, forecast_time, zone).forecast_id is not None
            ):
                return DayReason.NO_FORECAST_BEFORE_1530
            return DayReason.NO_FORECAST_AT_TIME
        return DayReason.INVALID_FORECAST_DATA
    if not any(opt.day_ahead for opt in all_opts):
        return DayReason.FORECAST_NOT_AVAILABLE
    if plan_day and not pool:
        return DayReason.NO_FORECAST_BEFORE_1530
    return DayReason.INVALID_FORECAST_DATA
