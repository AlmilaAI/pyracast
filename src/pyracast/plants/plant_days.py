from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any, Literal, cast
from zoneinfo import ZoneInfo

from django.utils import timezone

from pyracast.accounts.authorization import WorkspaceAccess, authorize
from pyracast.db import read_snapshot
from pyracast.errors import DomainError, ErrorCode
from pyracast.forecasts.faults import DamagedStoredDataError, log_fault, stored_data
from pyracast.forecasts.selection import ForecastSelection, SelectionRule
from pyracast.irradiance import local_day_bounds
from pyracast.plants.capacity import with_latest_capacity
from pyracast.plants.display_units import DisplayUnits, DisplayUnitsPayload, plant_display_units
from pyracast.plants.forecasting import require_resolution, stored_figure
from pyracast.plants.history import PendingCallsReader, day_outlook
from pyracast.plants.incident_forecasts import IncidentEvidence, overlay_records
from pyracast.plants.intervals import DEFAULT_FORECAST_INTERVAL_MINUTES, plant_forecast_interval
from pyracast.plants.issue_choice import Chosen, chosen_days
from pyracast.plants.method_outlook import Issue, display_changed
from pyracast.plants.models import Plant
from pyracast.plants.plan_source import OfficialPlanRead
from pyracast.plants.production import (
    NativeProduction,
    NativeProductionDay,
    NativeSlot,
    native_production_days,
    production_timezone,
)
from pyracast.plants.regime import plant_regime, with_latest_regime
from pyracast.regions.models import Region

FORECAST_DAYS_BEFORE = 7
FORECAST_DAYS_AFTER = 2
PRODUCTION_DAYS_BEFORE = 30
RESOLUTION_MINUTES = DEFAULT_FORECAST_INTERVAL_MINUTES


@dataclass(frozen=True)
class ForecastRow:
    start: datetime
    end: datetime
    mwh: float | None
    affected_mwh: float | None


@dataclass(frozen=True)
class Affected:
    status: Literal["estimated", "unknown_impact"]
    total_mwh: float | None
    partial: bool


@dataclass(frozen=True)
class DaylightWindow:
    starts_at: datetime
    ends_at: datetime


@dataclass(frozen=True)
class ForecastDay:
    date: date
    timezone: str
    daylight_windows: tuple[DaylightWindow, ...] | None
    freshness: str
    stale_reason: str | None
    unavailable_reason: str | None
    total_mwh: float | None
    partial: bool
    affected: Affected | None
    rows: tuple[ForecastRow, ...]
    issue: Issue | None = None
    rule: SelectionRule | None = None
    forecast_basis: dict[str, object] | None = None
    assumed_state: dict[str, object] | None = None
    resolution_minutes: int | None = None
    updated_at: datetime | None = None


@dataclass(frozen=True)
class ProductionRow:
    start: datetime
    end: datetime
    mwh: float | None
    quality: str | None
    source: str | None
    provisional: bool | None


@dataclass(frozen=True)
class ProductionDay:
    date: date
    timezone: str
    daylight_windows: tuple[DaylightWindow, ...] | None
    total_mwh: float | None
    complete: bool
    rows: tuple[ProductionRow, ...]


@dataclass(frozen=True)
class PlantDays:
    tenant_id: int
    workspace_name: str
    region_id: int
    plant_id: int
    name: str
    today: date
    timezone: str
    display_units: DisplayUnitsPayload
    forecast: tuple[ForecastDay, ...]
    production: tuple[ProductionDay, ...]


type Explanation = Callable[[Chosen], dict[str, object] | None]


def plant_days(
    access: WorkspaceAccess,
    tenant_id: int,
    region_id: int,
    plant_id: int,
    *,
    resolution_minutes: int | None = None,
    assumed_state: Explanation | None = None,
    forecast_basis: Explanation | None = None,
    pending_calls: PendingCallsReader | None = None,
    official_plan_read: OfficialPlanRead | None = None,
) -> PlantDays:
    with read_snapshot():
        authorize(access, tenant_id)
        region = (
            Region.objects.active().select_related("tenant").get(pk=region_id, tenant_id=tenant_id)
        )
        plant = with_latest_regime(
            with_latest_capacity(Plant.objects.select_related("current_configuration"))
        ).get(pk=plant_id, region=region)
        plant.region = region
        if resolution_minutes is not None:
            require_resolution(resolution_minutes)
        requested = plant_forecast_interval(plant, resolution_minutes)
        now = timezone.now()
        today = now.astimezone(ZoneInfo(region.timezone)).date()
        first = today - timedelta(days=FORECAST_DAYS_BEFORE)
        last = today + timedelta(days=FORECAST_DAYS_AFTER)
        production, native_by_day = _production_days(plant, today, now)
        loaded_regime = plant_regime(plant)
        regime_rows = () if loaded_regime is None else loaded_regime[1]
        days_range = tuple(
            first + timedelta(days=offset) for offset in range((last - first).days + 1)
        )
        with stored_data("plant", plant.pk, today, "days"):
            lazy_pending = (
                (lambda: pending_calls(plant, now, target_dates=days_range))
                if pending_calls is not None and plant.forecast_updates_dirty_since is not None
                else ()
            )
        has_incidents: list[bool] = []
        selections = chosen_days(
            plant,
            first,
            last,
            now=now,
            preloaded_production=native_by_day,
            official_plan_read=official_plan_read,
            regime_rows=regime_rows,
            extra_pending_calls=lazy_pending,
            has_incidents_out=has_incidents,
        )
        overlays_by_day: dict[date, tuple[IncidentEvidence, ...]] = {}
        if has_incidents and has_incidents[0]:
            range_start, _ = local_day_bounds(first, region.timezone)
            _, range_end = local_day_bounds(last, region.timezone)
            with stored_data("plant", plant.pk, today, "days"):
                all_overlays = overlay_records(plant.pk, range_start, range_end, now)
            if all_overlays:
                for day in selections:
                    d_start, d_end = local_day_bounds(day, region.timezone)
                    day_overlays = tuple(
                        row
                        for row in all_overlays
                        if row.starts_at < d_end and (row.ends_at is None or row.ends_at > d_start)
                    )
                    if day_overlays:
                        overlays_by_day[day] = day_overlays
        units = plant_display_units(plant, today=today)
        return PlantDays(
            tenant_id=tenant_id,
            workspace_name=region.tenant.name,
            region_id=region_id,
            plant_id=plant.pk,
            name=plant.name,
            today=today,
            timezone=region.timezone,
            display_units=units.as_dict(),
            forecast=tuple(
                _forecast_day(
                    plant,
                    day,
                    today,
                    now,
                    chosen,
                    assumed_state,
                    forecast_basis,
                    resolution_minutes=requested,
                    units=units,
                    overlays=overlays_by_day.get(day, ()),
                )
                for day, chosen in selections.items()
            ),
            production=production,
        )


def _forecast_day(
    plant: Plant,
    day: date,
    today: date,
    now: datetime,
    chosen: Chosen,
    assumed_state: Explanation | None,
    forecast_basis: Explanation | None,
    *,
    resolution_minutes: int = DEFAULT_FORECAST_INTERVAL_MINUTES,
    units: DisplayUnits | None = None,
    overlays: tuple[IncidentEvidence, ...] | None = None,
) -> ForecastDay:
    try:
        with stored_data("plant", plant.pk, day, "days"):
            outlook = day_outlook(
                plant,
                day,
                now,
                resolution_minutes=resolution_minutes,
                chosen=chosen,
                overlays=overlays,
            )
    except DomainError as refusal:
        if refusal.code != ErrorCode.CALCULATION_OUT_OF_RANGE:
            raise
        return _refused_day(plant, day)
    updated_at: datetime | None = None
    if (
        day >= today
        and chosen.issue is not None
        and chosen.version is not None
        and display_changed(
            plant,
            chosen.version,
            chosen.issue,
            resolution_minutes=resolution_minutes,
            today=today,
            units=units,
        )
    ):
        updated_at = chosen.version.committed_at
    return _projected(
        day,
        outlook,
        assumed_state(chosen) if assumed_state else None,
        forecast_basis(chosen) if forecast_basis else None,
        updated_at=updated_at,
    )


def _projected(
    day: date,
    outlook: dict[str, Any],
    assumed_state: dict[str, object] | None,
    forecast_basis: dict[str, object] | None,
    *,
    updated_at: datetime | None = None,
) -> ForecastDay:
    result: dict[str, Any] | None = outlook["result"]
    scenario: dict[str, Any] | None = outlook["outage_scenario"]
    issue: Issue | None = outlook.get("issue")
    selection: ForecastSelection | None = outlook.get("selection") if issue is not None else None
    total, partial = _energy(result)
    return ForecastDay(
        date=day,
        timezone=outlook["timezone"],
        daylight_windows=_forecast_windows(result),
        freshness=outlook["freshness"],
        stale_reason=outlook["stale_reason"],
        unavailable_reason=outlook["unavailable_reason"],
        total_mwh=total,
        partial=partial,
        affected=_affected(scenario),
        rows=_forecast_rows(result, scenario),
        issue=issue,
        assumed_state=assumed_state,
        forecast_basis=forecast_basis,
        rule=selection.rule if selection is not None else None,
        resolution_minutes=cast(int, result["resolution_minutes"]) if result is not None else None,
        updated_at=updated_at,
    )


def _refused_day(plant: Plant, day: date) -> ForecastDay:
    return ForecastDay(
        date=day,
        timezone=plant.region.timezone,
        daylight_windows=None,
        freshness="missing",
        stale_reason=None,
        unavailable_reason=ErrorCode.CALCULATION_OUT_OF_RANGE,
        total_mwh=None,
        partial=False,
        affected=None,
        rows=(),
    )


def _forecast_windows(result: dict[str, Any] | None) -> tuple[DaylightWindow, ...] | None:
    windows = ((result or {}).get("daylight") or {}).get("windows")
    if windows is None:
        return None
    return tuple(DaylightWindow(_instant(row["start"]), _instant(row["end"])) for row in windows)


def _energy(result: dict[str, Any] | None) -> tuple[float | None, bool]:
    if result is None:
        return None, False
    daylight: dict[str, Any] | None = result.get("daylight")
    summary = daylight if daylight is not None else result
    no_daylight = daylight is not None and daylight.get("status") == "polar_night"
    partial = summary.get("complete") is not True and not no_daylight
    if partial and summary.get("coverage_fraction") == 0:
        return None, partial
    return stored_figure(summary.get("partial_energy_mwh" if partial else "energy_mwh")), partial


def _instant(stamp: str) -> datetime:
    return datetime.fromisoformat(stamp).astimezone(UTC)


def _affected(scenario: dict[str, Any] | None) -> Affected | None:
    if scenario is None:
        return None
    total, partial = _energy(scenario["result"])
    return Affected(status=scenario["status"], total_mwh=total, partial=partial)


def _forecast_rows(
    result: dict[str, Any] | None, scenario: dict[str, Any] | None
) -> tuple[ForecastRow, ...]:
    if result is None:
        return ()
    affected = (
        {
            row["start"]: stored_figure(row.get("energy_mwh"))
            for row in scenario["result"]["intervals"]
        }
        if scenario is not None
        else {}
    )
    rows = tuple(
        ForecastRow(
            start=_instant(row["start"]),
            end=_instant(row["end"]),
            mwh=stored_figure(row.get("energy_mwh")),
            affected_mwh=affected.get(row["start"]),
        )
        for row in result["intervals"]
    )
    return rows if any(row.mwh is not None or row.affected_mwh is not None for row in rows) else ()


def _production_days(
    plant: Plant, today: date, now: datetime
) -> tuple[tuple[ProductionDay, ...], dict[date, NativeProductionDay]]:
    first, last = today - timedelta(days=PRODUCTION_DAYS_BEFORE), today - timedelta(days=1)
    try:
        native = native_production_days(plant, first, last, now)
        return _answered(native), {row.date: row for row in native.days}
    except DamagedStoredDataError:
        zone = production_timezone(plant)
        answered: list[ProductionDay] = []
        native_by_day: dict[date, NativeProductionDay] = {}
        for offset in range(PRODUCTION_DAYS_BEFORE, 0, -1):
            day = today - timedelta(days=offset)
            prod_day, native_day = _production_day(plant, day, now, zone)
            answered.append(prod_day)
            if native_day is not None:
                native_by_day[day] = native_day
        return tuple(answered), native_by_day


def _production_day(
    plant: Plant, day: date, now: datetime, zone: str
) -> tuple[ProductionDay, NativeProductionDay | None]:
    try:
        native = native_production_days(plant, day, day, now)
        [answered] = _answered(native)
    except DamagedStoredDataError as damage:
        log_fault("plant", plant.pk, day, "days", damage)
        return ProductionDay(day, zone, None, None, False, ()), None
    return answered, native.days[0]


def _answered(production: NativeProduction) -> tuple[ProductionDay, ...]:
    return tuple(
        ProductionDay(
            date=day.date,
            timezone=production.timezone,
            daylight_windows=tuple(
                DaylightWindow(start, end) for start, end in day.daylight_windows
            ),
            total_mwh=day.total_mwh,
            complete=day.complete,
            rows=_with_figures(tuple(_production_row(slot) for slot in day.slots)),
        )
        for day in production.days
    )


def _production_row(slot: NativeSlot) -> ProductionRow:
    value = slot.effective
    return ProductionRow(
        start=slot.starts_at,
        end=slot.ends_at,
        mwh=value["energy_mwh"] if value else None,
        quality=value["quality"] if value else None,
        source=value["source"] if value else None,
        provisional=value["provisional"] if value else None,
    )


def _with_figures(rows: tuple[ProductionRow, ...]) -> tuple[ProductionRow, ...]:
    return rows if any(row.mwh is not None for row in rows) else ()
