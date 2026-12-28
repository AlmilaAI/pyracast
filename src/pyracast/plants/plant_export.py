from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from django.core.exceptions import ValidationError
from django.utils import timezone
from django.utils.translation import gettext

from pyracast.accounts.authorization import WorkspaceAccess, authorize
from pyracast.db import read_snapshot
from pyracast.local_time import local_day_bounds
from pyracast.plants.capacity import (
    EARLIEST_PRODUCTION_START,
    Row,
    plant_capacity,
    with_latest_capacity,
)
from pyracast.plants.compared_hours import (
    actual_interval_decimal,
    as_decimal,
    curtailed_hours,
)
from pyracast.plants.comparison_figure import (
    Figure,
    comparison_figure,
    parse_figure_intervals,
)
from pyracast.plants.day_overlays import Overlays, known_by_day
from pyracast.plants.display_units import DisplayUnits, plant_display_units_and_configuration
from pyracast.plants.forecast_selection import IntervalKey
from pyracast.plants.history import PendingCallsReader
from pyracast.plants.incident_forecasts import KnownOutages, load_counted_losses
from pyracast.plants.intervals import (
    DEFAULT_FORECAST_INTERVAL_MINUTES,
    overlaps_any,
    plant_forecast_interval,
)
from pyracast.plants.issue_choice import (
    PlanDays,
    current_forward_days,
    past_days,
)
from pyracast.plants.issued_forecasts import (
    comparison_issues_by_id,
    issue_options,
    issued_date_bounds,
)
from pyracast.plants.measurements import production_date_bounds
from pyracast.plants.method_outlook import OutageReplay
from pyracast.plants.models import (
    MethodIssueVersion,
    MountKind,
    Plant,
    PlantCapacity,
    PlantConfiguration,
)
from pyracast.plants.parameters import declaration
from pyracast.plants.plan_source import OfficialPlanRead
from pyracast.plants.production import (
    NativeProductionDay,
    NativeSlot,
    native_production_days,
    plant_today,
)
from pyracast.plants.regime import plant_regime, with_latest_regime
from pyracast.regions.delivery import last_shown_day
from pyracast.regions.models import Region
from pyracast.stored_data import stored_data

# Explicit ranges cap at ten years; omitting both dates exports the plant's entire record.
MAX_EXPORT_DAYS = 3660
MAX_QUARTER_EXPORT_DAYS = 366
MAX_AHEAD_DAYS = 14
_ISSUE_BATCH = 180
_QUARTER = timedelta(minutes=15)


@dataclass(frozen=True, slots=True)
class ExportInterval:
    day: date
    start: datetime
    end: datetime
    actual_mwh: Decimal | None
    forecast_mwh: Decimal | None
    plan_mwh: Decimal | None
    outage: bool
    curtailed: bool
    provisional: bool
    calculated_afterwards: bool


@dataclass(frozen=True, slots=True)
class ExportDay:
    date: date
    production_mwh: Decimal | None
    forecast_mwh: Decimal | None
    plan_mwh: Decimal | None
    has_production: bool
    has_forecast: bool
    has_outage: bool
    has_unknown_outage: bool
    provisional: bool
    calculated_afterwards: bool
    is_past: bool
    is_today: bool
    intervals: tuple[ExportInterval, ...]
    quarter_intervals: tuple[ExportInterval, ...] = ()


@dataclass(frozen=True, slots=True)
class ExportOutage:
    title: str
    kind: str
    status: str
    starts_at: datetime
    ends_at: datetime | None
    effect: str
    stations_out: tuple[int, ...]
    available_dc_mw: float | None
    notes: str
    grid_limit_mw: float | None = None


@dataclass(frozen=True, slots=True)
class ExportCapacityStep:
    first_day: date
    dc_capacity_mw: float
    inverter_capacity_mw: float | None
    export_limit_mw: float | None
    inverter_station_count: int | None
    mounting: str | None


@dataclass(frozen=True, slots=True)
class ExportRegimeStep:
    first_day: date
    licence_kind: str
    seller: str
    seller_other: str | None
    scheme: str | None
    scheme_ends_on: date | None


@dataclass(frozen=True, slots=True)
class ExportMarketCode:
    code: str
    registered_name: str


type OutagesReader = Callable[
    [int, datetime | None, datetime | None, datetime], tuple[ExportOutage, ...]
]
type MarketCodeReader = Callable[[Plant], ExportMarketCode | None]


@dataclass(frozen=True, slots=True)
class PlantExportData:
    tenant_id: int
    workspace_name: str
    region_id: int
    plant_id: int
    plant_name: str
    latitude: float
    longitude: float
    timezone: str
    measurement_basis: str | None
    production_start: date | None
    forecast_interval_minutes: int
    market_code: ExportMarketCode | None
    display_units: DisplayUnits
    evaluated_at: datetime
    start_date: date | None
    end_date: date | None
    is_all_data: bool
    has_plan: bool
    has_quarter_intervals: bool
    quarter_hours_omitted: bool
    days: tuple[ExportDay, ...]
    outages: tuple[ExportOutage, ...]
    capacity_steps: tuple[ExportCapacityStep, ...]
    regime_steps: tuple[ExportRegimeStep, ...]


def _validate_explicit_range(
    start_date: date | None, end_date: date | None, today: date
) -> tuple[date, date] | None:
    if start_date is None and end_date is None:
        return None
    if start_date is None or end_date is None:
        raise ValidationError(gettext("Enter both the start and the end date."))
    if end_date < start_date:
        raise ValidationError({"end_date": [gettext("End date must be on or after start date.")]})
    latest_allowed = today + timedelta(days=MAX_AHEAD_DAYS)
    if start_date < EARLIEST_PRODUCTION_START or end_date > latest_allowed:
        raise ValidationError({"start_date": [gettext("Choose dates within the plant's record.")]})
    if (end_date - start_date).days >= MAX_EXPORT_DAYS:
        raise ValidationError(
            {"start_date": [gettext("Choose a date range of up to ten years, or export all data.")]}
        )
    return start_date, end_date


def _all_data_bounds(
    plant: Plant,
    configuration: PlantConfiguration | None,
    plans: PlanDays,
    *,
    now: datetime,
    today: date,
    shown_through: date | None,
) -> tuple[date, date] | None:
    dates: list[date] = []
    if (prod_bounds := production_date_bounds(plant, configuration, now)) is not None:
        dates.extend(prod_bounds)
    if (
        configuration is not None
        and (issue_bounds := issued_date_bounds(plant.pk, now)) is not None
    ):
        first_issue, last_issue = issue_bounds
        if shown_through is not None:
            last_issue = min(last_issue, shown_through)
        if last_issue >= first_issue:
            dates.extend((first_issue, last_issue))
    for starts_on, ends_before in plans.spans:
        if starts_on <= today:
            last_span = (
                today if ends_before is None else min(today, ends_before - timedelta(days=1))
            )
            dates.extend((starts_on, max(starts_on, last_span)))
    if not dates:
        return None
    return min(dates), max(dates)


def _mounting_of(row: Row) -> str | None:
    if not row.arrays:
        return None
    if len(row.arrays) > 1:
        return "multiple_arrays"
    mount = row.arrays[0].mount
    return {
        MountKind.SINGLE_AXIS: "tracking",
        MountKind.FIXED: "fixed",
        MountKind.DUAL_AXIS: "dual_axis",
    }.get(MountKind(mount), "other")


def _sum_or_none(values: Sequence[Decimal | None]) -> Decimal | None:
    present = [value for value in values if value is not None]
    return sum(present, Decimal(0)) if present else None


def _has_quarter_slots(slots: Sequence[NativeSlot]) -> bool:
    return any(
        slot.effective is not None and slot.ends_at - slot.starts_at == _QUARTER for slot in slots
    )


def _build_intervals(
    plant_id: int,
    production: NativeProductionDay,
    figure: Figure | None,
    overlays: Overlays,
    plan_hours: Mapping[IntervalKey, Decimal],
    *,
    resolution_minutes: int,
    day_start: datetime,
    day_end: datetime,
    norm_slots: tuple[NativeSlot, ...],
    windows: tuple[tuple[datetime, datetime], ...],
    curtailed_spans: tuple[tuple[datetime, datetime], ...],
) -> tuple[tuple[ExportInterval, ...], int, int, bool]:
    forecast_map = parse_figure_intervals(
        plant_id,
        production.date,
        figure,
        target_minutes=resolution_minutes,
        context="plant_export",
    )
    step = timedelta(minutes=resolution_minutes)
    slots: list[tuple[IntervalKey, Decimal | None, bool, bool]] = []
    cursor = day_start.astimezone(UTC)
    end_utc = day_end.astimezone(UTC)
    first_producing: int | None = None
    last_producing: int | None = None
    while cursor < end_utc:
        next_step = cursor + step
        in_daylight = any(cursor < w_e and next_step > w_s for w_s, w_e in windows)
        actual, provisional = actual_interval_decimal(norm_slots, cursor, next_step)
        idx = len(slots)
        if actual is not None and actual > 0:
            if first_producing is None:
                first_producing = idx
            last_producing = idx
        slots.append(((cursor, next_step), actual, provisional, in_daylight))
        cursor = next_step

    calculated_afterwards = figure is not None and figure.calculated_afterwards
    rows: list[ExportInterval] = []
    has_any_value = False
    daylight_count = 0
    measured_daylight = 0
    has_outage = False
    for idx, (key, actual, provisional, in_daylight) in enumerate(slots):
        shown = in_daylight or (
            first_producing is not None
            and last_producing is not None
            and first_producing <= idx <= last_producing
        )
        if not shown:
            continue
        if in_daylight:
            daylight_count += 1
            if actual is not None:
                measured_daylight += 1
        forecast = forecast_map.get(key)
        planned = plan_hours.get(key)
        if actual is not None or forecast is not None or planned is not None:
            has_any_value = True
        outage = any(stop.overlaps(key[0], key[1]) for stop in overlays)
        has_outage |= outage
        rows.append(
            ExportInterval(
                day=production.date,
                start=key[0],
                end=key[1],
                actual_mwh=actual,
                forecast_mwh=forecast,
                plan_mwh=planned,
                outage=outage,
                curtailed=overlaps_any(curtailed_spans, key[0], key[1]),
                provisional=provisional,
                calculated_afterwards=calculated_afterwards and forecast is not None,
            )
        )
    return (
        (tuple(rows) if has_any_value or has_outage or curtailed_spans else ()),
        daylight_count,
        measured_daylight,
        has_outage,
    )


def _build_export_day(
    plant_id: int,
    production: NativeProductionDay,
    figure: Figure | None,
    overlays: Overlays,
    plan_hours: Mapping[IntervalKey, Decimal],
    *,
    zone: ZoneInfo,
    is_past: bool,
    is_today: bool,
    include_quarter: bool,
) -> ExportDay:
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
    curtailed_spans = curtailed_hours(norm_slots, day_start)
    hourly_intervals, daylight_count, measured_daylight, has_outage = _build_intervals(
        plant_id,
        production,
        figure,
        overlays,
        plan_hours,
        resolution_minutes=DEFAULT_FORECAST_INTERVAL_MINUTES,
        day_start=day_start,
        day_end=day_end,
        norm_slots=norm_slots,
        windows=windows,
        curtailed_spans=curtailed_spans,
    )
    want_day_quarter = include_quarter and (
        (figure is not None and figure.resolution_minutes == 15) or _has_quarter_slots(norm_slots)
    )
    quarter_intervals: tuple[ExportInterval, ...] = ()
    if want_day_quarter:
        quarter_intervals, _, _, _ = _build_intervals(
            plant_id,
            production,
            figure,
            overlays,
            {},
            resolution_minutes=15,
            day_start=day_start,
            day_end=day_end,
            norm_slots=norm_slots,
            windows=windows,
            curtailed_spans=curtailed_spans,
        )

    has_production = any(item.actual_mwh is not None for item in hourly_intervals)
    has_forecast = any(item.forecast_mwh is not None for item in hourly_intervals)
    production_mwh = (
        _sum_or_none([item.actual_mwh for item in hourly_intervals])
        if production.total_mwh is not None and measured_daylight == daylight_count
        else None
    )
    has_unknown_outage = figure is not None and figure.has_unknown_outage
    forecast_mwh = (
        as_decimal(figure.energy_mwh)
        if figure is not None and figure.energy_mwh is not None
        else None
    )
    return ExportDay(
        date=production.date,
        production_mwh=production_mwh,
        forecast_mwh=forecast_mwh,
        plan_mwh=_sum_or_none([item.plan_mwh for item in hourly_intervals]),
        has_production=has_production,
        has_forecast=has_forecast,
        has_outage=has_outage,
        has_unknown_outage=has_unknown_outage,
        provisional=any(item.provisional for item in hourly_intervals),
        calculated_afterwards=any(item.calculated_afterwards for item in hourly_intervals),
        is_past=is_past,
        is_today=is_today,
        intervals=hourly_intervals,
        quarter_intervals=quarter_intervals,
    )


def plant_export_data(
    access: WorkspaceAccess,
    tenant_id: int,
    region_id: int,
    plant_id: int,
    *,
    official_plan_read: OfficialPlanRead | None = None,
    replay: OutageReplay | None = None,
    pending_calls: PendingCallsReader | None = None,
    outages_reader: OutagesReader | None = None,
    market_code_reader: MarketCodeReader | None = None,
    start_date: date | None = None,
    end_date: date | None = None,
) -> PlantExportData:
    with read_snapshot():
        authorize(access, tenant_id)
        region = (
            Region.objects.active().select_related("tenant").get(pk=region_id, tenant_id=tenant_id)
        )
        plant = with_latest_regime(
            with_latest_capacity(Plant.objects.select_related("current_configuration"))
        ).get(pk=plant_id, region=region)
        plant.region = region
        return build_plant_export(
            plant,
            configuration=plant.current_configuration,
            official_plan_read=official_plan_read,
            pending_calls=pending_calls,
            replay=replay,
            outages_reader=outages_reader,
            market_code_reader=market_code_reader,
            start_date=start_date,
            end_date=end_date,
            tenant_id=region.tenant_id,
            workspace_name=region.tenant.name,
            region_id=region.pk,
        )


def build_plant_export(
    plant: Plant,
    *,
    configuration: PlantConfiguration | None = None,
    official_plan_read: OfficialPlanRead | None = None,
    replay: OutageReplay | None = None,
    pending_calls: PendingCallsReader | None = None,
    outages_reader: OutagesReader | None = None,
    market_code_reader: MarketCodeReader | None = None,
    start_date: date | None = None,
    end_date: date | None = None,
    tenant_id: int | None = None,
    workspace_name: str = "",
    region_id: int | None = None,
) -> PlantExportData:
    now = timezone.now()
    today = plant_today(plant, now)
    interval = plant_forecast_interval(plant)
    units, configuration = plant_display_units_and_configuration(
        plant, today=today, configuration=configuration
    )
    shown_through = last_shown_day(plant.region, now)
    explicit = _validate_explicit_range(start_date, end_date, today)
    plans = PlanDays(plant, now, official_plan_read)
    is_all_data = explicit is None
    bounds = (
        explicit
        if explicit is not None
        else _all_data_bounds(
            plant,
            configuration,
            plans,
            now=now,
            today=today,
            shown_through=shown_through,
        )
    )
    zone_name = configuration.timezone if configuration is not None else plant.region.timezone
    zone = ZoneInfo(zone_name)

    outage_start = (
        None if is_all_data or bounds is None else local_day_bounds(bounds[0], zone_name)[0]
    )
    outage_end = (
        None if is_all_data or bounds is None else local_day_bounds(bounds[1], zone_name)[1]
    )
    outages = (
        outages_reader(plant.pk, outage_start, outage_end, now)
        if outages_reader is not None
        else ()
    )

    days_out: list[ExportDay] = []
    quarter_hours_omitted = False
    if bounds is not None:
        first, last = bounds
        with stored_data("plant", plant.pk, first, "plant_export"):
            production = native_production_days(
                plant, first, last, now, configuration=configuration
            )
        production_by_day = {row.date: row for row in production.days}
        all_dates = tuple(production_by_day)
        include_quarter = len(all_dates) <= MAX_QUARTER_EXPORT_DAYS
        if not include_quarter:
            quarter_hours_omitted = interval == 15 or any(
                _has_quarter_slots(row.slots) for row in production_by_day.values()
            )
        figure_resolution = (
            15 if include_quarter and interval == 15 else DEFAULT_FORECAST_INTERVAL_MINUTES
        )
        past_dates = tuple(day for day in all_dates if day < today)
        forward_dates = tuple(
            day
            for day in all_dates
            if day >= today and (shown_through is None or day <= shown_through)
        )

        snapshot = None
        if forward_dates:
            with stored_data("plant", plant.pk, first, "plant_export"):
                snapshot = known_by_day(plant, all_dates, now, production_by_day)
        past_map = {}
        past_versions: Mapping[int, MethodIssueVersion] = {}
        if past_dates:
            with stored_data("plant", plant.pk, past_dates[0], "plant_export"):
                lazy_pending = (
                    (lambda: pending_calls(plant, now, target_dates=past_dates))
                    if pending_calls is not None and plant.forecast_updates_dirty_since is not None
                    else ()
                )
                found = issue_options(
                    plant.pk,
                    past_dates,
                    known_by=now,
                    today=today,
                    include_retrospective=True,
                    include_empty_evidence=True,
                    include_quarter_intervals=figure_resolution == 15,
                    whole_versions=True,
                    plan_deadline=plans.deadline,
                    extra_pending_calls=lazy_pending,
                )
                if not found.has_incidents and outages:
                    found = replace(found, has_incidents=True)
                past_map = past_days(
                    plant,
                    past_dates,
                    found,
                    plans,
                    production=production_by_day,
                    snapshot=snapshot,
                    replay=replay,
                    with_plan_hours=True,
                )
            past_versions = found.versions

        forward_chosen = {}
        forward_records = snapshot[1] if snapshot else KnownOutages()
        forward_plan_hours: dict[date, Mapping[IntervalKey, Decimal]] = {}
        if forward_dates:
            with stored_data("plant", plant.pk, forward_dates[0], "plant_export"):
                forward_chosen = current_forward_days(
                    plant.pk, forward_dates[0], forward_dates[-1], known_by=now
                )
                if replay and forward_records.losses is not None:
                    load_counted_losses(
                        plant.pk,
                        (
                            choice.version or choice.issue
                            for choice in forward_chosen.values()
                            if choice.issue is not None
                        ),
                    )
                forward_plan_hours = plans.hours(forward_dates)

        for batch_start in range(0, len(past_dates), _ISSUE_BATCH):
            batch_days = past_dates[batch_start : batch_start + _ISSUE_BATCH]
            batch_ids = {
                picked.forecast_id
                for day in batch_days
                if (picked := past_map[day].picked) is not None
                and picked.forecast_id not in past_map[day].sources
            }
            batch_issues = comparison_issues_by_id(plant.pk, batch_ids) if batch_ids else {}
            for day in batch_days:
                past_row = past_map[day]
                picked = past_row.picked
                figure = (
                    past_row.figures.get(picked.forecast_id)
                    if picked is not None
                    and picked.forecast_id in past_row.figures
                    and past_row.resolution_minutes == figure_resolution
                    else comparison_figure(
                        past_row.sources.get(picked.forecast_id)
                        or batch_issues.pop(picked.forecast_id),
                        context="plant_export",
                        resolution_minutes=figure_resolution,
                        version=past_versions.get(picked.version_id)
                        if picked.version_id is not None
                        else None,
                        plant=plant,
                        now=now,
                        overlays=past_row.overlays,
                        losses=past_row.known.losses,
                        replay=replay,
                    )
                    if picked is not None
                    else None
                )
                days_out.append(
                    _build_export_day(
                        plant.pk,
                        past_row.production,
                        figure,
                        past_row.marks,
                        past_row.plan_hours,
                        zone=zone,
                        is_past=True,
                        is_today=False,
                        include_quarter=include_quarter,
                    )
                )

        for day in all_dates:
            if day < today:
                continue
            measured = production_by_day[day]
            day_bounds = local_day_bounds(day, zone_name)
            known = forward_records.during(*day_bounds)
            day_plan = forward_plan_hours.get(day, {})
            chosen = forward_chosen.get(day)
            figure = (
                comparison_figure(
                    chosen.issue,
                    context="plant_export",
                    resolution_minutes=figure_resolution,
                    version=chosen.version,
                    plant=plant,
                    now=now,
                    overlays=known.stops,
                    losses=known.losses,
                    replay=replay,
                )
                if chosen is not None and chosen.issue is not None
                else None
            )
            days_out.append(
                _build_export_day(
                    plant.pk,
                    measured,
                    figure,
                    (*known.stops, *(known.losses or ()), *known.orders),
                    day_plan,
                    zone=zone,
                    is_past=False,
                    is_today=day == today,
                    include_quarter=include_quarter,
                )
            )

    try:
        _, cap_rows = plant_capacity(plant)
    except PlantCapacity.DoesNotExist:
        cap_rows = ()
    capacity_steps = tuple(
        ExportCapacityStep(
            first_day=row.first_day,
            dc_capacity_mw=row.dc_capacity_mw,
            inverter_capacity_mw=row.inverter_capacity_mw,
            export_limit_mw=row.export_limit_mw,
            inverter_station_count=row.inverter_station_count,
            mounting=_mounting_of(row),
        )
        for row in cap_rows
    )
    loaded_regime = plant_regime(plant)
    regime_steps = (
        tuple(
            ExportRegimeStep(
                first_day=row.first_day,
                licence_kind=row.licence_kind,
                seller=row.seller,
                seller_other=row.seller_other,
                scheme=row.scheme,
                scheme_ends_on=row.scheme_ends_on,
            )
            for row in loaded_regime[1]
        )
        if loaded_regime is not None
        else ()
    )
    record = declaration(plant)
    market_code = market_code_reader(plant) if market_code_reader is not None else None
    export_days = tuple(days_out)
    has_plan = any(day.plan_mwh is not None for day in export_days)
    has_quarter_intervals = any(day.quarter_intervals for day in export_days)
    return PlantExportData(
        tenant_id=plant.region.tenant_id if tenant_id is None else tenant_id,
        workspace_name=workspace_name,
        region_id=plant.region_id if region_id is None else region_id,
        plant_id=plant.pk,
        plant_name=plant.name,
        latitude=plant.region.latitude,
        longitude=plant.region.longitude,
        timezone=zone_name,
        measurement_basis=record.measurement_basis if record is not None else None,
        production_start=record.production_start if record is not None else None,
        forecast_interval_minutes=interval,
        market_code=market_code,
        display_units=units,
        evaluated_at=now,
        start_date=bounds[0] if bounds is not None else None,
        end_date=bounds[1] if bounds is not None else None,
        is_all_data=is_all_data,
        has_plan=has_plan,
        has_quarter_intervals=has_quarter_intervals,
        quarter_hours_omitted=quarter_hours_omitted,
        days=export_days,
        outages=outages,
        capacity_steps=capacity_steps,
        regime_steps=regime_steps,
    )
