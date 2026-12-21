from collections.abc import Callable, Collection, Mapping, Sequence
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
from pyracast.epias import TIMEZONE as MARKET_ZONE
from pyracast.errors import UNKNOWN_FORECAST_TIME
from pyracast.forecasts.faults import CALCULATION_FAULTS, log_fault, stored_data
from pyracast.forecasts.selection import ForecastOption, update_times
from pyracast.irradiance import local_day_bounds
from pyracast.plants.capacity import in_force, with_latest_capacity
from pyracast.plants.compared_hours import (
    ComparedHour,
    as_decimal,
    common_interval_minutes,
    compared_hours,
    display_compared_hour,
    hourly_accuracy,
    rounded_mean,
    rounded_mwh,
)
from pyracast.plants.comparison_figure import Figure, comparison_figure
from pyracast.plants.counted_forecasts import (
    CountedGateFigure,
    DayCountedGates,
    select_counted_gate_forecasts,
)
from pyracast.plants.day_reason import DayReason
from pyracast.plants.display_units import plant_display_units_and_configuration
from pyracast.plants.forecasting import require_resolution
from pyracast.plants.history import PendingCallsReader
from pyracast.plants.incident_forecasts import (
    IncidentEvidence,
    has_incident_revisions,
    overlay_records,
)
from pyracast.plants.intervals import DEFAULT_FORECAST_INTERVAL_MINUTES, plant_forecast_interval
from pyracast.plants.issue_choice import choose, scored_outage_day_inputs
from pyracast.plants.issued_forecasts import (
    comparison_issues_by_id,
    issue_options,
    versions_by_id,
)
from pyracast.plants.models import LicenceKind, Plant, PlantConfiguration
from pyracast.plants.plan_comparison import (
    AutomaticPick,
    AutomaticPlanForecasts,
    PlanComparisonSummary,
    PlanMode,
    PlanReplayVerifier,
    PlanSource,
    daily_head_to_head_eligible,
    head_to_head_summary,
    paired_verdict,
    plan_comparison,
)
from pyracast.plants.plan_source import OfficialPlanRead
from pyracast.plants.production import (
    NativeProductionDay,
    native_production_days,
    plant_today,
)
from pyracast.plants.regime import plant_regime, with_latest_regime
from pyracast.regions.models import Region

# Meter data usually arrives two days late.
DEFAULT_WINDOW_DAYS = 7


type BasisReader = Callable[[int, set[int]], dict[int, dict[str, object]]]
type BasisKeyReader = Callable[
    [int, Collection[tuple[int, int | None]]], dict[tuple[int, int | None], dict[str, object]]
]


def plant_production_comparison(
    access: WorkspaceAccess,
    tenant_id: int,
    region_id: int,
    plant_id: int,
    *,
    verify_plan_replays: PlanReplayVerifier,
    forecast_basis_by_id: BasisReader | None = None,
    forecast_basis_by_key: BasisKeyReader | None = None,
    official_plan_read: OfficialPlanRead | None = None,
    pending_calls: PendingCallsReader | None = None,
    start_date: date | None = None,
    end_date: date | None = None,
    forecast_time: time | None = None,
    plan_mode: PlanMode = "live",
    plan_source: PlanSource | None = None,
    resolution_minutes: int | None = None,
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
            forecast_basis_by_key=forecast_basis_by_key,
            official_plan_read=official_plan_read,
            pending_calls=pending_calls,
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
    forecast_basis_by_key: BasisKeyReader | None = None,
    official_plan_read: OfficialPlanRead | None = None,
    pending_calls: PendingCallsReader | None = None,
    start_date: date | None = None,
    end_date: date | None = None,
    forecast_time: time | None = None,
    plan_mode: PlanMode = "live",
    plan_source: PlanSource | None = None,
    include_costs: bool = False,
    resolution_minutes: int | None = None,
) -> dict[str, Any]:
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
    production_totals = {row.date: row.total_mwh for row in production.days}
    zone_name = plant.region.timezone
    zone = ZoneInfo(zone_name)

    with stored_data("plant", plant.pk, first, "comparison"):
        lazy_pending = (
            (lambda: pending_calls(plant, now, target_dates=tuple(production_totals)))
            if pending_calls is not None and plant.forecast_updates_dirty_since is not None
            else ()
        )
        has_incidents: list[bool] = []
        has_live: list[bool] = []
        intervals_by_key: dict[tuple[int, int | None], list[dict[str, Any]]] = {}
        available = issue_options(
            plant.pk,
            tuple(production_totals),
            known_by=now,
            today=today,
            include_retrospective=True,
            extra_pending_calls=lazy_pending,
            has_incidents_expr=has_incident_revisions(plant.pk, now),
            has_incidents_out=has_incidents,
            has_live_out=has_live,
            out_intervals=intervals_by_key,
        )
        overlays_by_day: dict[date, tuple[IncidentEvidence, ...]] = {}
        if production.days and has_live and has_live[0] and has_incidents and has_incidents[0]:
            range_start, _ = local_day_bounds(production.days[0].date, zone_name)
            _, range_end = local_day_bounds(production.days[-1].date, zone_name)
            all_overlays = overlay_records(plant.pk, range_start, range_end, now)
            if all_overlays:
                for prod_day in production.days:
                    d_start, d_end = local_day_bounds(prod_day.date, zone_name)
                    day_overlays = tuple(
                        row
                        for row in all_overlays
                        if row.starts_at < d_end and (row.ends_at is None or row.ends_at > d_start)
                    )
                    if day_overlays:
                        overlays_by_day[prod_day.date] = day_overlays

    def pick_forecast(day: date, options: tuple[ForecastOption, ...]) -> ForecastOption | None:
        day_overlays = overlays_by_day.get(day)
        if forecast_time is None and day_overlays and len(options) > 1:
            spans = tuple((row.starts_at, row.ends_at) for row in day_overlays)
            scored_opts, scored_prod = scored_outage_day_inputs(
                plant,
                production_by_day[day],
                options,
                spans,
                preloaded_intervals=intervals_by_key,
            )
            picked_id = choose(
                scored_opts,
                day="past",
                mode="auto",
                forecast_id=None,
                production_mwh=scored_prod,
                at=None,
                zone=zone,
            ).forecast_id
        else:
            picked_id = choose(
                options,
                day="past",
                mode="auto",
                forecast_id=None,
                production_mwh=production_totals.get(day),
                at=forecast_time,
                zone=zone,
            ).forecast_id
        if picked_id is None:
            return None
        return next((opt for opt in options if opt.forecast_id == picked_id), None)

    figures, forecast_options = _forecast_figures(
        plant,
        tuple(production_totals),
        now,
        forecast_time,
        pick_forecast,
        available=available,
        overlays_by_day=overlays_by_day,
        resolution_minutes=requested,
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
        overlays_by_day = {first: overlays_by_day[first]} if first in overlays_by_day else {}
    times = update_times(
        (option for options in forecast_options.values() for option in options), zone
    )
    if forecast_time is not None and forecast_time not in times:
        raise ValidationError({"forecast_time": [UNKNOWN_FORECAST_TIME]})
    counted_gates: dict[date, DayCountedGates] = {}
    if plan_mode == "automatic" and zone_name == MARKET_ZONE.key and production.days:
        regime = plant_regime(plant)
        regime_rows = regime[1] if regime is not None else ()
        licensed_days = tuple(
            row.date
            for row in production.days
            if (reg := in_force(regime_rows, row.date)) is not None
            and reg.licence_kind == LicenceKind.LICENSED
        )
        if licensed_days:
            counted_gates = select_counted_gate_forecasts(
                plant,
                licensed_days,
                now,
                has_incidents=has_incidents[0] if has_incidents else None,
            )
    plan_summary, plan_days, raw_h2h_errors = plan_comparison(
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
                day: AutomaticPick(
                    figure.forecast_id,
                    figure.forecast_version_id,
                    figure.committed_at,
                )
                for day, figure in figures.items()
                if figure.forecast_id is not None and figure.committed_at is not None
            }
        )
        if plan_mode == "automatic"
        else None,
        counted_gates=counted_gates or None,
        overlays_by_day=overlays_by_day,
        quantum=summary_quantum,
        hourly_quantum=hourly_quantum,
    )
    if forecast_basis_by_key is not None:
        basis_keys: set[tuple[int, int | None]] = {
            (figure.forecast_id, figure.forecast_version_id)
            for figure in figures.values()
            if figure.forecast_id is not None
        }
        basis_keys.update(
            (pk, plan.get("forecast_version_id"))
            for plan in plan_days.values()
            if (pk := plan["forecast_id"]) is not None
        )
        basis_keys.update(
            (gate.issue_id, gate.version_id)
            for day_gates in counted_gates.values()
            for gate in (day_gates.sale, day_gates.plan)
            if gate.issue_id is not None
        )
        key_bases = forecast_basis_by_key(plant.pk, basis_keys)

        def lookup_basis(issue_id: int | None, version_id: int | None) -> dict[str, object] | None:
            return key_bases.get((issue_id, version_id)) if issue_id is not None else None
    else:
        ids = {figure.forecast_id for figure in figures.values() if figure.forecast_id is not None}
        ids.update(pk for plan in plan_days.values() if (pk := plan["forecast_id"]) is not None)
        ids.update(
            gate.issue_id
            for day_gates in counted_gates.values()
            for gate in (day_gates.sale, day_gates.plan)
            if gate.issue_id is not None
        )
        id_bases = forecast_basis_by_id(plant.pk, ids) if forecast_basis_by_id else {}

        def lookup_basis(issue_id: int | None, version_id: int | None) -> dict[str, object] | None:
            return id_bases.get(issue_id) if issue_id is not None else None

    for plan_day in plan_days.values():
        if (pk := plan_day["forecast_id"]) is not None:
            plan_day["forecast_basis"] = lookup_basis(pk, plan_day.get("forecast_version_id"))

    excluded_by_day = {
        day: tuple((row.starts_at, row.ends_at) for row in day_overlays)
        for day, day_overlays in overlays_by_day.items()
    }
    native_by_day = {
        row.date: _raw_forecast_hours(
            plant.pk,
            row,
            figures[row.date].intervals,
            resolution_minutes=figures[row.date].resolution_minutes
            or DEFAULT_FORECAST_INTERVAL_MINUTES,
            excluded_spans=excluded_by_day.get(row.date, ()),
            has_outage=figures[row.date].has_outage_overlay,
        )
        if figures[row.date].intervals
        else ()
        for row in production.days
    }
    comparison_interval_minutes = (
        15
        if requested == 15
        and production.days
        and all(
            _day_is_quarter(row, figures[row.date], native_by_day[row.date])
            for row in production.days
        )
        else DEFAULT_FORECAST_INTERVAL_MINUTES
    )
    days: list[dict[str, Any]] = []
    scoring_hours: list[ComparedHour] = []
    raw_daily_errors: list[Decimal | None] = []
    head_to_head_rows: list[tuple[Decimal | None, Decimal | None, Any]] = []
    for row in production.days:
        figure = figures[row.date]
        native_hours = native_by_day[row.date]
        raw_hours = (
            _raw_forecast_hours(
                plant.pk,
                row,
                figure.intervals,
                resolution_minutes=15,
                target_minutes=DEFAULT_FORECAST_INTERVAL_MINUTES,
                excluded_spans=excluded_by_day.get(row.date, ()),
                has_outage=figure.has_outage_overlay,
            )
            if comparison_interval_minutes == DEFAULT_FORECAST_INTERVAL_MINUTES
            and _day_is_quarter(row, figure, native_hours)
            else native_hours
        )
        day_report, raw_error = _day(
            row,
            figure,
            raw_hours,
            waiting,
            comparison_interval_minutes=comparison_interval_minutes,
            summary_quantum=summary_quantum,
            hourly_quantum=hourly_quantum,
        )
        scoring_hours.extend(raw_hours)
        raw_daily_errors.append(raw_error)
        plan = plan_days.get(row.date)
        raw_h2h_f, raw_h2h_p = raw_h2h_errors.get(row.date, (None, None))
        row_head_to_head = (raw_h2h_f, raw_h2h_p, plan)
        if daily_head_to_head_eligible(row_head_to_head, plan_mode=plan_mode):
            day_forecast_error, day_plan_error, day_plan = row_head_to_head
            day_plan["daily_verdict"] = paired_verdict(
                (abs(day_forecast_error),),
                (abs(day_plan_error),),
                quantum=summary_quantum,
                mean=False,
            )
        head_to_head_rows.append(row_head_to_head)
        day_gates = counted_gates.get(row.date)
        days.append(
            day_report
            | {
                "plan_comparison": plan,
                "counted_forecasts": (
                    {
                        "sale": _counted_gate_payload(
                            day_gates.sale,
                            summary_quantum=summary_quantum,
                            hourly_quantum=hourly_quantum,
                            basis=lookup_basis(day_gates.sale.issue_id, day_gates.sale.version_id),
                        ),
                        "plan": _counted_gate_payload(
                            day_gates.plan,
                            summary_quantum=summary_quantum,
                            hourly_quantum=hourly_quantum,
                            basis=lookup_basis(day_gates.plan.issue_id, day_gates.plan.version_id),
                        ),
                    }
                    if day_gates is not None
                    else None
                ),
                "forecast_basis": lookup_basis(figure.forecast_id, figure.forecast_version_id),
            }
        )
    summary: PlanComparisonSummary = {
        **plan_summary,
        # Only Automatic compares the plan with the forecast selected for the day.
        **head_to_head_summary(head_to_head_rows, plan_mode=plan_mode, quantum=summary_quantum),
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
        "comparison_interval_minutes": comparison_interval_minutes,
        "requested_days": len(days),
        **_accuracy(raw_daily_errors, scoring_hours, quantum=summary_quantum),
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
    forecast_time: time | None,
    pick_forecast: Callable[[date, tuple[ForecastOption, ...]], ForecastOption | None],
    *,
    available: dict[date, tuple[ForecastOption, ...]],
    overlays_by_day: Mapping[date, tuple[IncidentEvidence, ...]] | None = None,
    resolution_minutes: int = DEFAULT_FORECAST_INTERVAL_MINUTES,
) -> tuple[dict[date, Figure], dict[date, tuple[ForecastOption, ...]]]:
    day_overlays = overlays_by_day or {}
    selected: dict[date, ForecastOption] = {}
    for day, options in available.items():
        if (option := pick_forecast(day, options)) is not None:
            selected[day] = option
    issues = comparison_issues_by_id(
        plant.pk,
        {option.forecast_id for option in selected.values()},
        with_overlay_fields=bool(day_overlays),
    )
    ver_ids = {option.version_id for option in selected.values() if option.version_id is not None}
    versions = versions_by_id(plant.pk, ver_ids) if ver_ids else {}
    missing = (
        DayReason.FORECAST_NOT_AVAILABLE if forecast_time is None else DayReason.NO_FORECAST_AT_TIME
    )
    return (
        dict.fromkeys(dates, Figure(None, missing))
        | {
            day: comparison_figure(
                issues[option.forecast_id],
                context="performance",
                resolution_minutes=resolution_minutes,
                version=versions.get(option.version_id) if option.version_id is not None else None,
                plant=plant,
                now=now,
                overlays=day_overlays.get(day, ()),
            )
            for day, option in selected.items()
        },
        available,
    )


def _day_is_quarter(
    production: NativeProductionDay,
    figure: Figure,
    raw_hours: tuple[ComparedHour, ...],
) -> bool:
    return (
        figure.resolution_minutes == 15
        and common_interval_minutes(15, production.slots) == 15
        and bool(raw_hours)
        and all(hour.end - hour.start == timedelta(minutes=15) for hour in raw_hours)
    )


def _raw_forecast_hours(
    plant_id: int,
    production: NativeProductionDay,
    intervals: tuple[dict[str, Any], ...],
    *,
    resolution_minutes: int = DEFAULT_FORECAST_INTERVAL_MINUTES,
    target_minutes: int | None = None,
    excluded_spans: Sequence[tuple[datetime, datetime | None]] = (),
    has_outage: bool = False,
) -> tuple[ComparedHour, ...]:
    try:
        hours = compared_hours(
            intervals,
            production,
            resolution_minutes=resolution_minutes,
            target_minutes=target_minutes,
            excluded_spans=excluded_spans,
        )
    except CALCULATION_FAULTS as error:
        log_fault("plant", plant_id, production.date, "performance", error)
        return ()
    if not has_outage and not any(hour.predicted_energy_mwh is not None for hour in hours):
        return ()
    return hours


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
    production: NativeProductionDay,
    figure: Figure,
    raw_hours: tuple[ComparedHour, ...],
    waiting: set[date],
    *,
    comparison_interval_minutes: int,
    summary_quantum: Decimal,
    hourly_quantum: Decimal,
) -> tuple[dict[str, Any], Decimal | None]:
    interval_accuracy = hourly_accuracy(raw_hours, quantum=summary_quantum)
    unscored_stop_day = (
        figure.has_outage_overlay
        and not figure.has_unknown_outage
        and interval_accuracy["matched_intervals"] == 0
    )
    raw_error = (
        None
        if production.total_mwh is None or figure.energy_mwh is None or unscored_stop_day
        else as_decimal(figure.energy_mwh) - as_decimal(production.total_mwh)
    )
    measured = rounded_mwh(production.total_mwh, quantum=summary_quantum)
    predicted = rounded_mwh(figure.energy_mwh, quantum=summary_quantum)
    error = rounded_mwh(raw_error, quantum=summary_quantum)
    reason = figure.reason
    if measured is None:
        reason = (
            DayReason.PRODUCTION_NOT_IN_YET
            if production.date in waiting
            else DayReason.INCOMPLETE_OR_INVALID_DAY
        )
    display_hours = tuple(display_compared_hour(hour, quantum=hourly_quantum) for hour in raw_hours)
    return (
        {
            "date": production.date,
            "status": "missing" if error is None else "matched",
            "reason": reason,
            "issue": figure.issue,
            "forecast_slot_at": figure.forecast_slot_at,
            "forecast_id": figure.forecast_id,
            "forecast_version_id": figure.forecast_version_id,
            "resolution_minutes": figure.resolution_minutes,
            "comparison_interval_minutes": comparison_interval_minutes,
            "measured_energy_mwh": measured,
            "predicted_energy_mwh": predicted,
            "error_mwh": error,
            "provisional_production": production.provisional_production,
            "hours": display_hours,
            **interval_accuracy,
        },
        raw_error,
    )


def _counted_gate_payload(
    gate: CountedGateFigure,
    *,
    summary_quantum: Decimal,
    hourly_quantum: Decimal,
    basis: dict[str, object] | None,
) -> dict[str, Any]:
    return {
        "gate": gate.gate,
        "gate_at": gate.gate_at,
        "availability_limit_at": gate.availability_limit_at,
        "forecast_slot_at": gate.forecast_slot_at,
        "energy_mwh": rounded_mwh(gate.energy_mwh, quantum=summary_quantum),
        "reason": gate.reason,
        "hours": tuple(
            {
                "start": start,
                "end": end,
                "energy_mwh": rounded_mwh(energy, quantum=hourly_quantum),
            }
            for start, end, energy in gate.display_hours
        ),
        "forecast_id": gate.issue_id,
        "forecast_version_id": gate.version_id,
        "forecast_basis": basis,
    }


def _accuracy(
    raw_daily_errors: Sequence[Decimal | None],
    scoring_hours: Sequence[ComparedHour],
    *,
    quantum: Decimal,
) -> dict[str, Any]:
    errors = [abs(error) for error in raw_daily_errors if error is not None]
    return {
        "matched_days": len(errors),
        "daily_mae_mwh": rounded_mean(errors, quantum=quantum),
        **hourly_accuracy(scoring_hours, quantum=quantum),
    }
