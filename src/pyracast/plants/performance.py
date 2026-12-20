from collections.abc import Callable
from dataclasses import replace
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from django.core.exceptions import ValidationError
from django.utils import timezone
from django.utils.translation import gettext

from pyracast.accounts.authorization import WorkspaceAccess, authorize
from pyracast.db import read_snapshot
from pyracast.errors import UNKNOWN_FORECAST_TIME
from pyracast.forecasts.faults import CALCULATION_FAULTS, log_fault, stored_data
from pyracast.forecasts.selection import ForecastOption, update_times
from pyracast.plants.capacity import with_latest_capacity
from pyracast.plants.compared_hours import (
    ComparedHour,
    compared_hours,
    energy_difference,
    hourly_accuracy,
    rounded_mean,
    rounded_mwh,
)
from pyracast.plants.comparison_figure import Figure, comparison_figure
from pyracast.plants.day_reason import DayReason
from pyracast.plants.display_units import plant_display_units_and_configuration
from pyracast.plants.forecasting import require_resolution
from pyracast.plants.intervals import DEFAULT_FORECAST_INTERVAL_MINUTES
from pyracast.plants.issue_choice import choose
from pyracast.plants.issued_forecasts import (
    comparison_issues_by_id,
    issue_options,
)
from pyracast.plants.models import Plant, PlantConfiguration
from pyracast.plants.plan_comparison import (
    AutomaticPlanForecasts,
    PlanComparisonSummary,
    PlanMode,
    PlanReplayVerifier,
    PlanSource,
    head_to_head_summary,
    plan_comparison,
)
from pyracast.plants.plan_source import OfficialPlanRead
from pyracast.plants.production import (
    NativeProductionDay,
    native_production_days,
    plant_today,
)
from pyracast.plants.regime import with_latest_regime
from pyracast.regions.models import Region

# Meter data usually arrives two days late.
DEFAULT_WINDOW_DAYS = 7


type BasisReader = Callable[[int, set[int]], dict[int, dict[str, object]]]


def plant_production_comparison(
    access: WorkspaceAccess,
    tenant_id: int,
    region_id: int,
    plant_id: int,
    *,
    verify_plan_replays: PlanReplayVerifier,
    forecast_basis_by_id: BasisReader | None = None,
    official_plan_read: OfficialPlanRead | None = None,
    start_date: date | None = None,
    end_date: date | None = None,
    forecast_time: time | None = None,
    plan_mode: PlanMode = "live",
    plan_source: PlanSource | None = None,
    resolution_minutes: int = DEFAULT_FORECAST_INTERVAL_MINUTES,
) -> dict[str, Any]:
    with read_snapshot():
        include_costs = authorize(access, tenant_id).administrator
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
            verify_plan_replays=verify_plan_replays,
            forecast_basis_by_id=forecast_basis_by_id,
            official_plan_read=official_plan_read,
            start_date=start_date,
            end_date=end_date,
            forecast_time=forecast_time,
            plan_mode=plan_mode,
            plan_source=plan_source,
            include_costs=include_costs,
            resolution_minutes=resolution_minutes,
        ) | {
            "workspace_name": region.tenant.name,
            "tenant_id": region.tenant_id,
            "region_id": region.pk,
        }


def production_comparison(
    plant: Plant,
    *,
    configuration: PlantConfiguration | None = None,
    verify_plan_replays: PlanReplayVerifier,
    forecast_basis_by_id: BasisReader | None = None,
    official_plan_read: OfficialPlanRead | None = None,
    start_date: date | None = None,
    end_date: date | None = None,
    forecast_time: time | None = None,
    plan_mode: PlanMode = "live",
    plan_source: PlanSource | None = None,
    include_costs: bool = False,
    resolution_minutes: int = DEFAULT_FORECAST_INTERVAL_MINUTES,
) -> dict[str, Any]:
    require_resolution(resolution_minutes)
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
            preserve_quarters=resolution_minutes == 15,
        )
    waiting = _waiting_days(production.days, yesterday)
    production = replace(production, days=tuple(row for row in production.days if row.date <= last))
    production_totals = {row.date: row.total_mwh for row in production.days}
    zone = ZoneInfo(plant.region.timezone)

    def pick_forecast(day: date, options: tuple[ForecastOption, ...]) -> int | None:
        return choose(
            options,
            day="past",
            mode="auto",
            forecast_id=None,
            production_mwh=production_totals.get(day),
            at=forecast_time,
            zone=zone,
        ).forecast_id

    figures, forecast_options = _forecast_figures(
        plant,
        tuple(production_totals),
        now,
        today,
        forecast_time,
        pick_forecast,
        resolution_minutes=resolution_minutes,
    )
    if start_date is None:
        selected = next(
            (
                day
                for day in reversed(production.days)
                if day.total_mwh is not None and figures[day.date].energy_mwh is not None
            ),
            production.days[-1],
        )
        first = last = selected.date
        production = replace(production, days=(selected,))
        figures = {first: figures[first]}
        forecast_options = {first: forecast_options.get(first, ())}
    times = update_times(
        (option for options in forecast_options.values() for option in options), zone
    )
    if forecast_time is not None and forecast_time not in times:
        raise ValidationError({"forecast_time": [UNKNOWN_FORECAST_TIME]})
    plan_summary, plan_days = plan_comparison(
        plant,
        production,
        now,
        plan_mode,
        verify_plan_replays,
        source=plan_source,
        include_costs=include_costs,
        official_read=official_plan_read,
        automatic_forecasts=AutomaticPlanForecasts(
            {
                day: figure.forecast_id
                for day, figure in figures.items()
                if figure.forecast_id is not None
            }
        )
        if plan_mode == "automatic"
        else None,
        quantum=summary_quantum,
        hourly_quantum=hourly_quantum,
    )
    ids = {figure.forecast_id for figure in figures.values() if figure.forecast_id is not None}
    ids.update(pk for plan in plan_days.values() if (pk := plan["forecast_id"]) is not None)
    bases = forecast_basis_by_id(plant.pk, ids) if forecast_basis_by_id else {}
    for plan in plan_days.values():
        if (pk := plan["forecast_id"]) is not None:
            plan["forecast_basis"] = bases.get(pk)
    days: list[dict[str, Any]] = []
    scoring_hours: list[ComparedHour] = []
    for row in production.days:
        day_report, day_scoring = _day(
            plant.pk,
            row,
            figures[row.date],
            waiting,
            summary_quantum=summary_quantum,
            hourly_quantum=hourly_quantum,
        )
        scoring_hours.extend(day_scoring)
        days.append(
            day_report
            | {
                "plan_comparison": plan_days.get(row.date),
                "forecast_basis": bases.get(pk)
                if (pk := figures[row.date].forecast_id) is not None
                else None,
            }
        )
    summary: PlanComparisonSummary = {
        **plan_summary,
        # Only Automatic compares the plan with the forecast selected for the day.
        **head_to_head_summary(
            (
                (day["error_mwh"] if plan_mode == "automatic" else None, day["plan_comparison"])
                for day in days
            ),
            quantum=summary_quantum,
        ),
    }
    return {
        "plant_id": plant.pk,
        "plant_name": plant.name,
        "configuration_id": plant.current_configuration_id,
        "timezone": production.timezone,
        "start_date": first,
        "end_date": last,
        "evaluated_at": now,
        "forecast_time": forecast_time.isoformat(timespec="minutes")
        if forecast_time is not None
        else None,
        "forecast_times": [clock.isoformat(timespec="minutes") for clock in times],
        "requested_days": len(days),
        **_accuracy(days, scoring_hours, quantum=summary_quantum),
        "plan_comparison": summary,
        "display_units": units.as_dict(),
        "days": days,
    }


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


def _forecast_figures(
    plant: Plant,
    dates: tuple[date, ...],
    now: datetime,
    today: date,
    forecast_time: time | None,
    pick_forecast: Callable[[date, tuple[ForecastOption, ...]], int | None],
    *,
    resolution_minutes: int = DEFAULT_FORECAST_INTERVAL_MINUTES,
) -> tuple[dict[date, Figure], dict[date, tuple[ForecastOption, ...]]]:
    available = issue_options(
        plant.pk, dates, known_by=now, today=today, include_retrospective=True
    )
    selected: dict[date, int] = {}
    for day, options in available.items():
        if (forecast_id := pick_forecast(day, options)) is not None:
            selected[day] = forecast_id
    issues = comparison_issues_by_id(plant.pk, set(selected.values()))
    missing = (
        DayReason.FORECAST_NOT_AVAILABLE if forecast_time is None else DayReason.NO_FORECAST_AT_TIME
    )
    return (
        dict.fromkeys(dates, Figure(None, missing))
        | {
            day: comparison_figure(
                issues[pk], context="performance", resolution_minutes=resolution_minutes
            )
            for day, pk in selected.items()
        },
        available,
    )


def _raw_forecast_hours(
    plant_id: int,
    production: NativeProductionDay,
    intervals: tuple[dict[str, Any], ...],
    *,
    resolution_minutes: int = DEFAULT_FORECAST_INTERVAL_MINUTES,
) -> tuple[ComparedHour, ...]:
    try:
        hours = compared_hours(intervals, production, resolution_minutes=resolution_minutes)
    except CALCULATION_FAULTS as error:
        log_fault("plant", plant_id, production.date, "performance", error)
        return ()
    if not any(hour.predicted_energy_mwh is not None for hour in hours):
        return ()
    return hours


def _round_hours(
    hours: tuple[ComparedHour, ...],
    *,
    quantum: Decimal,
) -> tuple[ComparedHour, ...]:
    return tuple(
        replace(
            hour,
            measured_energy_mwh=rounded_mwh(hour.measured_energy_mwh, quantum=quantum),
            predicted_energy_mwh=rounded_mwh(hour.predicted_energy_mwh, quantum=quantum),
        )
        for hour in hours
    )


def _waiting_days(days: tuple[NativeProductionDay, ...], yesterday: date) -> set[date]:
    first_recent = yesterday - timedelta(days=DEFAULT_WINDOW_DAYS - 1)
    complete = next(
        (row.date for row in reversed(days) if row.total_mwh is not None),
        None,
    )
    return {
        row.date
        for row in days
        if first_recent <= row.date <= yesterday and (complete is None or row.date > complete)
    }


def _day(
    plant_id: int,
    production: NativeProductionDay,
    figure: Figure,
    waiting: set[date],
    *,
    summary_quantum: Decimal,
    hourly_quantum: Decimal,
) -> tuple[dict[str, Any], tuple[ComparedHour, ...]]:
    measured = rounded_mwh(production.total_mwh, quantum=summary_quantum)
    predicted = rounded_mwh(figure.energy_mwh, quantum=summary_quantum)
    error = energy_difference(predicted, measured)
    reason = figure.reason
    if measured is None:
        reason = (
            DayReason.PRODUCTION_NOT_IN_YET
            if production.date in waiting
            else DayReason.INCOMPLETE_OR_INVALID_DAY
        )
    raw_hours = (
        _raw_forecast_hours(
            plant_id,
            production,
            figure.intervals,
            resolution_minutes=figure.resolution_minutes or DEFAULT_FORECAST_INTERVAL_MINUTES,
        )
        if figure.intervals
        else ()
    )
    scoring_hours = _round_hours(raw_hours, quantum=summary_quantum)
    display_hours = _round_hours(raw_hours, quantum=hourly_quantum)
    return (
        {
            "date": production.date,
            "status": "missing" if error is None else "matched",
            "reason": reason,
            "issue": figure.issue,
            "forecast_slot_at": figure.forecast_slot_at,
            "forecast_id": figure.forecast_id,
            "resolution_minutes": figure.resolution_minutes,
            "measured_energy_mwh": measured,
            "predicted_energy_mwh": predicted,
            "error_mwh": error,
            "provisional_production": production.provisional_production,
            "hours": display_hours,
            **hourly_accuracy(scoring_hours, quantum=summary_quantum),
        },
        scoring_hours,
    )


def _accuracy(
    days: list[dict[str, Any]],
    scoring_hours: list[ComparedHour],
    *,
    quantum: Decimal,
) -> dict[str, Any]:
    errors = [abs(day["error_mwh"]) for day in days if day["error_mwh"] is not None]
    return {
        "matched_days": len(errors),
        "daily_mae_mwh": rounded_mean(errors, quantum=quantum),
        **hourly_accuracy(scoring_hours, quantum=quantum),
    }
