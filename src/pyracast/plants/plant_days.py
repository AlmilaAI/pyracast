from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any, Literal, cast
from zoneinfo import ZoneInfo

from django.utils import timezone

from pyracast.accounts.authorization import WorkspaceAccess, authorize
from pyracast.db import read_snapshot
from pyracast.errors import DomainError, ErrorCode
from pyracast.local_time import local_day_bounds
from pyracast.plants.capacity import with_latest_capacity
from pyracast.plants.day_overlays import Overlays, known_by_day
from pyracast.plants.display_units import DisplayUnits, DisplayUnitsPayload, plant_display_units
from pyracast.plants.forecast_selection import ForecastSelection, SelectionRule
from pyracast.plants.forecasting import require_resolution, stored_figure
from pyracast.plants.history import PendingCallsReader, day_outlook
from pyracast.plants.incident_forecasts import UNKNOWN_IMPACT_FLAG, KnownOutages
from pyracast.plants.intervals import DEFAULT_FORECAST_INTERVAL_MINUTES, plant_forecast_interval
from pyracast.plants.issue_choice import Chosen, chosen_days
from pyracast.plants.method_outlook import (
    DayOutagesReader,
    Issue,
    OtherFigureReader,
    display_changed,
    result_to_act_on,
)
from pyracast.plants.models import MethodIssueOrigin, Plant
from pyracast.plants.plan_source import OfficialPlanRead
from pyracast.plants.production import (
    NativeProduction,
    NativeProductionDay,
    NativeSlot,
    native_production_days,
    production_timezone,
)
from pyracast.plants.regime import with_latest_regime
from pyracast.regions.delivery import last_shown_day
from pyracast.regions.models import Region
from pyracast.stored_data import DamagedStoredDataError, log_fault, stored_data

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
    status: Literal["outage_over", "outage_goes_on", "no_outage", "unknown_impact"]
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
    provisional_record_days: int | None = None
    resolution_minutes: int | None = None
    updated_at: datetime | None = None
    calculated_afterwards: bool = False
    outage_unknown: bool = False
    full_stop: bool = False
    day_outages: tuple[dict[str, object], ...] = ()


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
    day_outages: DayOutagesReader | None = None,
    other_figure: OtherFigureReader | None = None,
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
        if (shown_through := last_shown_day(region, now)) is not None:
            last = min(last, shown_through)
        production, native_by_day = _production_days(plant, today, now)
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
            extra_pending_calls=lazy_pending,
            has_incidents_out=has_incidents,
            include_retrospective=True,
        )
        overlays: dict[date, Overlays] = {}
        all_known = KnownOutages()
        if has_incidents and has_incidents[0]:
            with stored_data("plant", plant.pk, today, "days"):
                overlays, all_known = known_by_day(plant, selections, now, native_by_day)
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
                    other_figure=other_figure,
                    day_outages=day_outages,
                    resolution_minutes=requested,
                    units=units,
                    overlays=overlays.get(day, ()),
                    known=_day_known(day, today, now, region.timezone, overlays, all_known),
                )
                for day, chosen in selections.items()
            ),
            production=production,
        )


def _day_known(
    day: date,
    today: date,
    now: datetime,
    zone: str,
    overlays: dict[date, Overlays],
    all_known: KnownOutages,
) -> KnownOutages:
    if day < today:
        return KnownOutages(overlays.get(day, ()))
    start, end = local_day_bounds(day, zone)
    window_start = min(now, start) if now < start else start
    stops = tuple(row for row in all_known.stops if row.overlaps(window_start, end))
    losses = (
        None
        if all_known.losses is None
        else tuple(row for row in all_known.losses if row.overlaps(window_start, end))
    )
    return KnownOutages(stops, losses)


def _forecast_day(
    plant: Plant,
    day: date,
    today: date,
    now: datetime,
    chosen: Chosen,
    assumed_state: Explanation | None,
    forecast_basis: Explanation | None,
    *,
    day_outages: DayOutagesReader | None = None,
    other_figure: OtherFigureReader | None = None,
    resolution_minutes: int = DEFAULT_FORECAST_INTERVAL_MINUTES,
    units: DisplayUnits | None = None,
    overlays: Overlays | None = None,
    known: KnownOutages | None = None,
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
    other: dict[str, Any] | None = None
    if other_figure is not None and chosen.issue is not None and outlook["result"] is not None:
        acted = result_to_act_on(
            cast(dict[str, Any], outlook["result"]),
            cast(dict[str, Any] | None, outlook["outage_scenario"]),
        )
        other = other_figure(chosen.issue, chosen.version, acted, known or KnownOutages(), now)
    return _projected(
        day,
        outlook,
        assumed_state(chosen) if assumed_state else None,
        forecast_basis(chosen) if forecast_basis else None,
        other=other,
        counted=tuple(
            day_outages(
                chosen.issue,
                chosen.version,
                known or KnownOutages(),
                *local_day_bounds(day, plant.region.timezone),
                scenario=cast(Mapping[str, Any] | None, outlook["outage_scenario"]),
            )
        )
        if day_outages and chosen.issue is not None and outlook["result"] is not None
        else (),
        updated_at=updated_at,
        calculated_afterwards=chosen.issue is not None
        and chosen.issue.origin == MethodIssueOrigin.RETROSPECTIVE,
    )


def _projected(
    day: date,
    outlook: dict[str, Any],
    assumed_state: dict[str, object] | None,
    forecast_basis: dict[str, object] | None,
    *,
    counted: tuple[dict[str, object], ...] = (),
    other: dict[str, Any] | None = None,
    updated_at: datetime | None = None,
    calculated_afterwards: bool = False,
) -> ForecastDay:
    result: dict[str, Any] | None = outlook["result"]
    scenario: dict[str, Any] | None = outlook["outage_scenario"]
    issue: Issue | None = outlook.get("issue")
    selection: ForecastSelection | None = outlook.get("selection") if issue is not None else None
    acted = result_to_act_on(result, scenario) if result is not None else None
    other_result: dict[str, Any] | None = other["result"] if other is not None else None
    total, partial = _energy(acted)
    outage_unknown = bool(
        scenario is not None
        and (
            scenario.get("status") == "unknown_impact"
            or UNKNOWN_IMPACT_FLAG in (scenario["result"].get("quality_flags") or ())
        )
    )
    full_stop = bool(
        scenario is not None
        and scenario.get("status") in {"estimated", "planned"}
        and acted is scenario["result"]
    )
    return ForecastDay(
        date=day,
        timezone=outlook["timezone"],
        daylight_windows=_forecast_windows(result),
        freshness=outlook["freshness"],
        stale_reason=outlook["stale_reason"],
        unavailable_reason=outlook["unavailable_reason"],
        total_mwh=total,
        partial=partial,
        affected=_affected(other, outage_unknown=outage_unknown),
        rows=_forecast_rows(acted, other_result),
        issue=issue,
        assumed_state=assumed_state,
        forecast_basis=forecast_basis,
        provisional_record_days=outlook["provisional_record_days"],
        rule=selection.rule if selection is not None else None,
        resolution_minutes=cast(int, result["resolution_minutes"]) if result is not None else None,
        updated_at=updated_at,
        calculated_afterwards=calculated_afterwards,
        outage_unknown=outage_unknown,
        full_stop=full_stop,
        day_outages=counted,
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


def _energy(result: Mapping[str, Any] | None) -> tuple[float | None, bool]:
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


def _affected(other: dict[str, Any] | None, *, outage_unknown: bool = False) -> Affected | None:
    if other is not None:
        total, partial = _energy(other["result"])
        return Affected(status=other["assumption"], total_mwh=total, partial=partial)
    if outage_unknown:
        return Affected(status="unknown_impact", total_mwh=None, partial=False)
    return None


def _forecast_rows(
    acted: Mapping[str, Any] | None, other_result: Mapping[str, Any] | None
) -> tuple[ForecastRow, ...]:
    if acted is None:
        return ()
    affected = (
        {row["start"]: stored_figure(row.get("energy_mwh")) for row in other_result["intervals"]}
        if other_result is not None
        else {}
    )
    rows = tuple(
        ForecastRow(
            start=_instant(row["start"]),
            end=_instant(row["end"]),
            mwh=stored_figure(row.get("energy_mwh")),
            affected_mwh=affected.get(row["start"]),
        )
        for row in acted["intervals"]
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
