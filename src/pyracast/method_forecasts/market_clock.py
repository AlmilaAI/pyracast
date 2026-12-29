from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any, Literal, cast
from zoneinfo import ZoneInfo

from django.db.models import OuterRef, Subquery
from django.utils import timezone

from pyracast.accounts.authorization import WorkspaceAccess, authorize
from pyracast.db import read_snapshot
from pyracast.epias import TIMEZONE as MARKET_ZONE
from pyracast.errors import DomainError, ErrorCode
from pyracast.incidents.capacity_in_service import partial_outages
from pyracast.incidents.capacity_timeline import PartialOutage
from pyracast.incidents.evidence import IncidentEvidence, has_incident_revisions
from pyracast.local_time import local_day_bounds
from pyracast.method_forecasts.as_issued_reads import _first_shown_at
from pyracast.method_forecasts.other_figure import current_outage_figure
from pyracast.method_forecasts.part_out import DayWithoutLosses
from pyracast.method_forecasts.refresh import recorded as recorded_weather_runs
from pyracast.plants.capacity import Row, with_latest_capacity
from pyracast.plants.compared_hours import decimal_interval_values, rounded_mwh
from pyracast.plants.day_overlays import answered_outages, known_by_day
from pyracast.plants.display_units import DisplayUnits, plant_display_units
from pyracast.plants.forecasting import stored_instant
from pyracast.plants.history import FORECAST_DAYS
from pyracast.plants.incident_forecasts import (
    KnownOutages,
    counted_losses,
    known_outages,
    load_counted_losses,
)
from pyracast.plants.incident_policy import for_meter
from pyracast.plants.intervals import merge_spans, overlaps_any
from pyracast.plants.issue_choice import forward_issues_with_version
from pyracast.plants.issued_forecasts import (
    capacity_for_source,
    issue_at_current_basis,
    issue_at_current_location,
    issue_options,
    issues_by_id,
    versions_by_id,
)
from pyracast.plants.layout import method_cap_mw
from pyracast.plants.method_outlook import (
    issued_overlays,
    overlay_method_figure,
    past_method_issue,
    provisional_record_days,
    result_to_act_on,
)
from pyracast.plants.models import (
    MeasurementBasis,
    MethodIssue,
    MethodIssueOrigin,
    MethodIssueStatus,
    MethodIssueVersion,
    Plant,
    PlantConfiguration,
    plant_is_update_eligible,
)
from pyracast.plants.plan_source import MarketGate, gate_window
from pyracast.plants.present_version import of_the_morning
from pyracast.plants.production import native_production_days
from pyracast.plants.regime import with_latest_regime
from pyracast.regions.delivery import forecasts_off_since, last_shown_day
from pyracast.regions.models import Region
from pyracast.solar import daylight_window
from pyracast.stored_data import decoding, stored_data

type MarketClockCause = Literal[
    "weather_update",
    "outage_edit",
    "export_limit",
    "both",
    "unchanged",
    "missing_morning",
]
type UnavailableReason = Literal[
    "configuration_unavailable",
    "forecast_unavailable",
    "forecasts_off",
]
type HourKey = tuple[datetime, datetime]
type OutageSignature = tuple[object, ...]
type GridLimitSignature = tuple[datetime, datetime, float]

MORNING_CUTOFF_CLOCK = time(9)
PLAN_UPDATE_LEAD = timedelta(minutes=30)
_HOUR = timedelta(hours=1)
_LAST_DELIVERY_HOUR = time(23)


@dataclass(frozen=True, slots=True)
class GateStatus:
    closes_at: datetime
    open: bool

    def as_dict(self) -> dict[str, object]:
        return {"closes_at": self.closes_at, "open": self.open}


@dataclass(frozen=True, slots=True)
class MarketGates:
    timezone: str
    standard_schedule: bool
    gop: GateStatus
    kgup: GateStatus
    last_plan_update: GateStatus

    def as_dict(self) -> dict[str, object]:
        return {
            "timezone": self.timezone,
            "standard_schedule": self.standard_schedule,
            "gop": self.gop.as_dict(),
            "kgup": self.kgup.as_dict(),
            "last_plan_update": self.last_plan_update.as_dict(),
        }


@dataclass(frozen=True, slots=True)
class ForecastSnapshot:
    issued_at: datetime
    updated_at: datetime | None
    provisional_record_days: int | None
    outage_adjusted: bool

    def as_dict(self) -> dict[str, object]:
        return {
            "issued_at": self.issued_at,
            "updated_at": self.updated_at,
            "provisional_record_days": self.provisional_record_days,
            "outage_adjusted": self.outage_adjusted,
        }


@dataclass(frozen=True, slots=True)
class MarketClockHour:
    start: datetime
    end: datetime
    morning_mwh: float | None
    latest_mwh: float | None
    delta_mwh: float | None
    cause: MarketClockCause | None
    plan_update_closes_at: datetime
    plan_update_open: bool

    def as_dict(self) -> dict[str, object]:
        return {
            "start": self.start,
            "end": self.end,
            "morning_mwh": self.morning_mwh,
            "latest_mwh": self.latest_mwh,
            "delta_mwh": self.delta_mwh,
            "cause": self.cause,
            "plan_update_closes_at": self.plan_update_closes_at,
            "plan_update_open": self.plan_update_open,
        }


@dataclass(frozen=True, slots=True)
class _ResolvedForecast:
    issue: MethodIssue
    version: MethodIssueVersion | None
    result: Mapping[str, Any]
    values: Mapping[HourKey, Decimal]
    stops: tuple[IncidentEvidence, ...]
    losses: tuple[PartialOutage, ...]
    capacity_row: Row
    whole_plant_mw: Mapping[HourKey, float]

    @property
    def source(self) -> MethodIssue | MethodIssueVersion:
        return self.version if self.version is not None else self.issue

    @property
    def inputs(self) -> Mapping[str, Any]:
        return cast(Mapping[str, Any], self.source.inputs)

    def snapshot(self) -> ForecastSnapshot:
        return ForecastSnapshot(
            issued_at=self.issue.issued_at,
            updated_at=self.version.committed_at if self.version is not None else None,
            provisional_record_days=provisional_record_days(self.issue, self.version),
            outage_adjusted=bool(self.stops or self.losses),
        )


def market_gates(delivery_day: date, now: datetime) -> MarketGates:
    gop_closes = gate_window(MarketGate.SALE, delivery_day).deadline
    kgup_closes = gate_window(MarketGate.PLAN, delivery_day).deadline
    last_hour_start = datetime.combine(delivery_day, _LAST_DELIVERY_HOUR, MARKET_ZONE).astimezone(
        UTC
    )
    last_plan_closes = last_hour_start - PLAN_UPDATE_LEAD
    return MarketGates(
        timezone=MARKET_ZONE.key,
        standard_schedule=True,
        gop=GateStatus(gop_closes, now < gop_closes),
        kgup=GateStatus(kgup_closes, now < kgup_closes),
        last_plan_update=GateStatus(last_plan_closes, now < last_plan_closes),
    )


def _morning_cutoff(delivery_day: date) -> datetime:
    return datetime.combine(
        delivery_day - timedelta(days=1), MORNING_CUTOFF_CLOCK, MARKET_ZONE
    ).astimezone(UTC)


def _select_morning_key(
    plant_id: int, delivery_day: date, known_by: datetime
) -> tuple[int | None, int | None]:
    prev_start, prev_end = local_day_bounds(delivery_day - timedelta(days=1), MARKET_ZONE.key)
    latest_version = (
        MethodIssueVersion.objects.filter(
            plant_id=plant_id,
            issue_id=OuterRef("pk"),
            committed_at__lte=known_by,
        )
        .order_by("-version_number")
        .values("pk")[:1]
    )
    candidates = list(
        MethodIssue.objects.customer_visible()
        .filter(
            issue_at_current_basis(),
            issue_at_current_location(),
            of_the_morning(),
            plant_id=plant_id,
            target_date=delivery_day,
            origin=MethodIssueOrigin.LIVE,
            status=MethodIssueStatus.ISSUED,
            mode="paid",
            reference_at__gte=prev_start,
            reference_at__lt=prev_end,
            issued_at__lte=known_by,
        )
        .annotate(morning_version_id=Subquery(latest_version))
        .only("pk", "plant_id", "reference_at", "slot_at", "target_date", "issued_at")
        .order_by("-reference_at", "-slot_at", "-issued_at", "-pk")
    )
    if not candidates:
        return None, None
    shown_at = _first_shown_at(plant_id, candidates)
    chosen = next((row for row in candidates if shown_at[row.pk] <= known_by), None)
    if chosen is None:
        return None, None
    return chosen.pk, getattr(chosen, "morning_version_id", None)


def _select_latest_key(
    plant: Plant, delivery_day: date, *, today: date, now: datetime
) -> tuple[int | None, int | None]:
    if delivery_day >= today:
        issue = (
            forward_issues_with_version(plant.pk, delivery_day, delivery_day, known_by=now)
            .select_related(None)
            .only("pk")
            .first()
        )
        if issue is None:
            return None, None
        return issue.pk, getattr(issue, "latest_version_id", None)
    found = issue_options(
        plant.pk,
        (delivery_day,),
        known_by=now,
        today=today,
        include_retrospective=False,
    )
    options = found.by_day.get(delivery_day, ())
    if not options:
        return None, None
    option_ids = [option.forecast_id for option in options]
    matching = set(
        MethodIssue.objects.filter(pk__in=option_ids)
        .filter(issue_at_current_location())
        .values_list("pk", flat=True)
    )
    chosen = next((option for option in options if option.forecast_id in matching), None)
    if chosen is None:
        return None, None
    return chosen.forecast_id, chosen.version_id


def _whole_plant_by_hour(
    source: MethodIssue | MethodIssueVersion,
    day: DayWithoutLosses | None,
) -> dict[HourKey, float]:
    if day is None:
        return {}
    return {
        (stored_instant(row["start"]), stored_instant(row["end"])): max(
            (hour.power_mw, *hour.uncapped_mw)
        )
        for row, hour in zip(cast(list[dict[str, Any]], source.steps), day.whole.hours, strict=True)
        if hour.power_mw is not None
    }


def _recorded_day_losses(
    plant_id: int,
    issue: MethodIssue,
    source: MethodIssue | MethodIssueVersion,
    basis: str,
) -> tuple[tuple[PartialOutage, ...], dict[HourKey, float]]:
    with decoding("method_issue", issue.pk):
        day = DayWithoutLosses.recorded(source.stages)
    whole_map = _whole_plant_by_hour(source, day)
    if day is not None:
        return for_meter(day.losses, basis), whole_map
    return for_meter(partial_outages(counted_losses(plant_id, source)), basis), whole_map


def _effective_stops(
    stops: Sequence[IncidentEvidence],
    result: Mapping[str, Any],
    scenario: Mapping[str, Any] | None,
) -> tuple[IncidentEvidence, ...]:
    if scenario is None or result is not scenario.get("result"):
        return ()
    return tuple(row for row in stops if row.stops_plant)


def _resolve_morning(
    plant: Plant,
    issue: MethodIssue,
    version: MethodIssueVersion | None,
    *,
    delivery_day: date,
    morning_known_by: datetime,
    basis: str,
) -> _ResolvedForecast:
    source = version if version is not None else issue
    losses, whole_map = _recorded_day_losses(plant.pk, issue, source, basis)
    if version is None:
        normal, _info, scenario = past_method_issue(
            issue, resolution_minutes=60, include_frozen_scenario=True
        )
        result = result_to_act_on(normal, scenario)
        stops = _effective_stops(issued_overlays(issue), result, scenario)
    else:
        day_start, day_end = local_day_bounds(delivery_day, plant.region.timezone)
        known = known_outages(plant.pk, day_start, day_end, morning_known_by)
        day_stops = tuple(row for row in known.stops if row.overlaps(day_start, day_end))
        normal, _info, scenario = overlay_method_figure(
            plant, issue, 60, morning_known_by, day_stops, version=version
        )
        result = result_to_act_on(normal, scenario)
        stops = _effective_stops(day_stops, result, scenario)
    values = decimal_interval_values(result["intervals"], resolution_minutes=60) or {}
    return _ResolvedForecast(
        issue=issue,
        version=version,
        result=result,
        values=values,
        stops=stops,
        losses=losses,
        capacity_row=capacity_for_source(issue, version),
        whole_plant_mw=whole_map,
    )


def _latest_known_outages(
    plant: Plant,
    delivery_day: date,
    *,
    today: date,
    now: datetime,
    has_incidents: bool,
) -> tuple[tuple[IncidentEvidence, ...], KnownOutages]:
    if not has_incidents:
        return (), KnownOutages()
    if delivery_day >= today:
        overlays, known = known_by_day(plant, (delivery_day,), now, {})
        return overlays.get(delivery_day, ()), known
    day_start, day_end = local_day_bounds(delivery_day, plant.region.timezone)
    known = known_outages(plant.pk, day_start, day_end, now)
    if any(row.planned for row in known.stops):
        read = native_production_days(plant, delivery_day, delivery_day, now)
        production = {row.date: row for row in read.days}
        known = answered_outages(plant, known, now, production)
    stops = tuple(row for row in known.stops if row.overlaps(day_start, day_end))
    return stops, known


def _resolve_latest(
    plant: Plant,
    issue: MethodIssue,
    version: MethodIssueVersion | None,
    *,
    delivery_day: date,
    today: date,
    now: datetime,
    basis: str,
    has_incidents: bool,
) -> _ResolvedForecast:
    source = version if version is not None else issue
    recorded_losses, whole_map = _recorded_day_losses(plant.pk, issue, source, basis)
    day_stops, known = _latest_known_outages(
        plant, delivery_day, today=today, now=now, has_incidents=has_incidents
    )
    normal, _info, scenario = overlay_method_figure(
        plant,
        issue,
        60,
        now,
        day_stops,
        version=version,
        replay=current_outage_figure,
        losses=known.losses,
    )
    result = result_to_act_on(normal, scenario)
    stops = _effective_stops(day_stops, result, scenario)
    losses = (
        for_meter(partial_outages(known.losses), basis)
        if known.losses is not None
        else recorded_losses
    )
    values = decimal_interval_values(result["intervals"], resolution_minutes=60) or {}
    return _ResolvedForecast(
        issue=issue,
        version=version,
        result=result,
        values=values,
        stops=stops,
        losses=losses,
        capacity_row=capacity_for_source(issue, version),
        whole_plant_mw=whole_map,
    )


def _daylight_hours(
    delivery_day: date, configuration: PlantConfiguration, result: Mapping[str, Any]
) -> tuple[HourKey, ...]:
    zone = configuration.timezone
    day_start, day_end = local_day_bounds(delivery_day, zone)
    cursor = day_start.astimezone(UTC)
    end_utc = day_end.astimezone(UTC)
    daylight_block = result.get("daylight")
    if isinstance(daylight_block, Mapping) and "windows" in daylight_block:
        raw_windows = daylight_block["windows"]
        windows = tuple(
            (stored_instant(row["start"]), stored_instant(row["end"])) for row in raw_windows
        )
    else:
        windows = tuple(
            (start.astimezone(UTC), end.astimezone(UTC))
            for start, end in daylight_window(
                delivery_day, zone, configuration.latitude, configuration.longitude
            ).windows
        )
    merged = merge_spans(windows)
    hours: list[HourKey] = []
    while cursor < end_utc:
        next_hour = cursor + _HOUR
        if overlaps_any(merged, cursor, next_hour):
            hours.append((cursor, next_hour))
        cursor = next_hour
    return tuple(hours)


def _is_corrected(inputs: Mapping[str, Any]) -> bool:
    calculation = inputs.get("calculation")
    return bool(calculation.get("corrected", True)) if isinstance(calculation, Mapping) else True


def _meter_inputs_changed(
    morning_inputs: Mapping[str, Any], latest_inputs: Mapping[str, Any]
) -> bool:
    for key in ("meter_sha256", "age_hours_sha256"):
        if morning_inputs.get(key) != latest_inputs.get(key):
            return True
    if (
        "meter_sha256" not in morning_inputs
        and "meter_sha256" not in latest_inputs
        and morning_inputs.get("meter_snapshot_ids") != latest_inputs.get("meter_snapshot_ids")
    ):
        return True
    return bool(morning_inputs.get("provisional_clock") != latest_inputs.get("provisional_clock"))


def _non_export_limit_capacity_changed(morning_row: Row, latest_row: Row) -> bool:
    return (
        morning_row.dc_capacity_mw != latest_row.dc_capacity_mw
        or morning_row.inverter_capacity_mw != latest_row.inverter_capacity_mw
        or morning_row.inverter_station_count != latest_row.inverter_station_count
        or morning_row.arrays != latest_row.arrays
        or morning_row.stations != latest_row.stations
    )


def _unexplained_input_change(morning: _ResolvedForecast, latest: _ResolvedForecast) -> bool:
    return (
        morning.issue.version != latest.issue.version
        or morning.issue.configuration_id != latest.issue.configuration_id
        or _is_corrected(morning.inputs) != _is_corrected(latest.inputs)
        or _meter_inputs_changed(morning.inputs, latest.inputs)
        or _non_export_limit_capacity_changed(morning.capacity_row, latest.capacity_row)
    )


def _weather_changed(morning: _ResolvedForecast, latest: _ResolvedForecast) -> bool:
    if morning.issue.pk == latest.issue.pk:
        return False
    return recorded_weather_runs(dict(morning.inputs)) != recorded_weather_runs(dict(latest.inputs))


def _permanent_export_limit_cap(morning_row: Row, latest_row: Row, basis: str) -> float | None:
    if (
        basis != MeasurementBasis.NET_EXPORT
        or morning_row.export_limit_mw == latest_row.export_limit_mw
    ):
        return None
    morning_cap = method_cap_mw(morning_row, basis)
    latest_cap = method_cap_mw(latest_row, basis)
    if morning_cap == latest_cap:
        return None
    return min(morning_cap, latest_cap)


def _hour_outage_signature(
    forecast: _ResolvedForecast, start: datetime, end: datetime
) -> tuple[OutageSignature, ...]:
    items: set[OutageSignature] = set()
    for stop in forecast.stops:
        if stop.overlaps(start, end):
            items.add(
                (
                    "plant_stopped",
                    max(start, stop.starts_at.astimezone(UTC)),
                    min(end, stop.ends_at.astimezone(UTC) if stop.ends_at is not None else end),
                )
            )
    for loss in forecast.losses:
        if loss.grid_limit_mw is not None:
            continue
        loss_start = loss.starts_at.astimezone(UTC)
        loss_end = loss.back_at.astimezone(UTC) if loss.back_at is not None else end
        if loss_start < end and loss_end > start:
            items.add(
                (
                    "stations_out" if loss.stations else "reduced_capacity",
                    max(start, loss_start),
                    min(end, loss_end),
                    tuple(sorted(loss.stations)),
                    loss.panels_mw,
                )
            )
    return tuple(sorted(items, key=str))


def _hour_grid_limit_signature(
    forecast: _ResolvedForecast, start: datetime, end: datetime
) -> tuple[GridLimitSignature, ...]:
    items: set[GridLimitSignature] = set()
    for loss in forecast.losses:
        if loss.grid_limit_mw is None:
            continue
        loss_start = loss.starts_at.astimezone(UTC)
        loss_end = loss.back_at.astimezone(UTC) if loss.back_at is not None else end
        if loss_start < end and loss_end > start:
            items.add((max(start, loss_start), min(end, loss_end), loss.grid_limit_mw))
    return tuple(sorted(items))


def _hour_max_power_mw(
    morning: _ResolvedForecast,
    latest: _ResolvedForecast,
    key: HourKey,
    morning_dec: Decimal,
    latest_dec: Decimal,
) -> float:
    candidates = [float(morning_dec), float(latest_dec)]
    for forecast in (morning, latest):
        if (whole := forecast.whole_plant_mw.get(key)) is not None:
            candidates.append(whole)
    return max(candidates)


def _hour_cause(
    morning: _ResolvedForecast | None,
    latest: _ResolvedForecast,
    key: HourKey,
    morning_dec: Decimal | None,
    latest_dec: Decimal | None,
    delta_mwh: float | None,
    *,
    weather_changed: bool,
    unexplained: bool,
    perm_limit_cap: float | None,
) -> MarketClockCause | None:
    if latest_dec is None:
        return None
    if morning is None or morning_dec is None:
        return "missing_morning"
    if delta_mwh == 0.0:
        return "unchanged"
    if unexplained:
        return None
    start, end = key
    tags: list[MarketClockCause] = []
    if weather_changed:
        tags.append("weather_update")
    if _hour_outage_signature(morning, start, end) != _hour_outage_signature(latest, start, end):
        tags.append("outage_edit")
    morning_limits = _hour_grid_limit_signature(morning, start, end)
    latest_limits = _hour_grid_limit_signature(latest, start, end)
    max_mw = _hour_max_power_mw(morning, latest, key, morning_dec, latest_dec)
    grid_limit_changed = morning_limits != latest_limits and (
        not weather_changed
        or any(
            limit <= max_mw
            for _, _, limit in set(morning_limits).symmetric_difference(latest_limits)
        )
    )
    perm_limit_active = perm_limit_cap is not None and (
        not weather_changed or max_mw >= perm_limit_cap
    )
    if grid_limit_changed or perm_limit_active:
        tags.append("export_limit")
    if not tags:
        return None
    if len(tags) == 1:
        return tags[0]
    return "both"


def _day_cause(
    morning: _ResolvedForecast | None,
    hours: Sequence[MarketClockHour],
) -> MarketClockCause | None:
    if morning is None:
        return "missing_morning" if any(row.latest_mwh is not None for row in hours) else None
    if not any(row.latest_mwh is not None for row in hours):
        return None
    changed = [row for row in hours if row.delta_mwh is not None and row.delta_mwh != 0.0]
    if changed:
        causes = {row.cause for row in changed}
        if None in causes:
            return None
        if "both" in causes or len(causes) > 1:
            return "both"
        return next(iter(causes))
    if any(row.morning_mwh is None and row.latest_mwh is not None for row in hours):
        return "missing_morning"
    if any(row.latest_mwh is None for row in hours):
        return None
    return "unchanged"


def _build_hours(
    daylight: Sequence[HourKey],
    morning: _ResolvedForecast | None,
    latest: _ResolvedForecast,
    *,
    units: DisplayUnits,
    now: datetime,
    basis: str,
) -> tuple[MarketClockHour, ...]:
    quantum = units.hourly_quantum_mwh
    weather_changed = _weather_changed(morning, latest) if morning is not None else False
    unexplained = _unexplained_input_change(morning, latest) if morning is not None else False
    perm_cap = (
        _permanent_export_limit_cap(morning.capacity_row, latest.capacity_row, basis)
        if morning is not None
        else None
    )
    rows: list[MarketClockHour] = []
    for key in daylight:
        start, end = key
        morning_dec = morning.values.get(key) if morning is not None else None
        latest_dec = latest.values.get(key)
        morning_mwh = rounded_mwh(morning_dec, quantum=quantum)
        latest_mwh = rounded_mwh(latest_dec, quantum=quantum)
        delta_mwh = (
            rounded_mwh(latest_dec - morning_dec, quantum=quantum)
            if morning_dec is not None and latest_dec is not None
            else None
        )
        closes_at = start - PLAN_UPDATE_LEAD
        rows.append(
            MarketClockHour(
                start=start,
                end=end,
                morning_mwh=morning_mwh,
                latest_mwh=latest_mwh,
                delta_mwh=delta_mwh,
                cause=_hour_cause(
                    morning,
                    latest,
                    key,
                    morning_dec,
                    latest_dec,
                    delta_mwh,
                    weather_changed=weather_changed,
                    unexplained=unexplained,
                    perm_limit_cap=perm_cap,
                ),
                plan_update_closes_at=closes_at,
                plan_update_open=now < closes_at,
            )
        )
    return tuple(rows)


def _envelope(
    plant: Plant,
    delivery_day: date,
    now: datetime,
    units: DisplayUnits,
    gates: MarketGates,
    *,
    unavailable_reason: UnavailableReason | None,
    forecasts_off_since_day: date | None = None,
    morning: ForecastSnapshot | None = None,
    latest: ForecastSnapshot | None = None,
    cause: MarketClockCause | None = None,
    hours: Sequence[MarketClockHour] = (),
) -> dict[str, object]:
    configuration = plant.current_configuration
    return {
        "plant_id": plant.pk,
        "date": delivery_day,
        "timezone": plant.region.timezone,
        "as_of": now,
        "measurement_basis": configuration.measurement_basis if configuration is not None else None,
        "display_units": units.as_dict(),
        "unavailable_reason": unavailable_reason,
        "forecasts_off_since": forecasts_off_since_day,
        "morning": morning.as_dict() if morning is not None else None,
        "latest": latest.as_dict() if latest is not None else None,
        "cause": cause,
        "gates": gates.as_dict(),
        "hours": [row.as_dict() for row in hours],
    }


def plant_market_clock(
    access: WorkspaceAccess,
    tenant_id: int,
    region_id: int,
    plant_id: int,
    *,
    target_date: date | None = None,
) -> dict[str, object]:
    with read_snapshot():
        authorize(access, tenant_id)
        region = (
            Region.objects.active().select_related("tenant").get(pk=region_id, tenant_id=tenant_id)
        )
        now = timezone.now()
        market_today = now.astimezone(MARKET_ZONE).date()
        delivery_day = market_today + timedelta(days=1) if target_date is None else target_date
        today = now.astimezone(ZoneInfo(region.timezone)).date()
        plant = with_latest_regime(
            with_latest_capacity(
                Plant.objects.filter(pk=plant_id, region=region)
                .select_related("current_configuration")
                .annotate(has_incidents=has_incident_revisions(plant_id, now))
            )
        ).get()
        plant.region = region
        if (delivery_day - today).days not in FORECAST_DAYS:
            raise DomainError(ErrorCode.DATE_OUT_OF_RANGE)
        units = plant_display_units(plant, today=today)
        gates = market_gates(delivery_day, now)
        if not plant_is_update_eligible(plant):
            return _envelope(
                plant,
                delivery_day,
                now,
                units,
                gates,
                unavailable_reason="configuration_unavailable",
            )
        shown_through = last_shown_day(region, now)
        if shown_through is not None and delivery_day > shown_through:
            return _envelope(
                plant,
                delivery_day,
                now,
                units,
                gates,
                unavailable_reason="forecasts_off",
                forecasts_off_since_day=forecasts_off_since(region, now),
            )
        with stored_data("plant", plant.pk, delivery_day, "market_clock"):
            morning_known_by = min(now, _morning_cutoff(delivery_day))
            morning_issue_id, morning_version_id = _select_morning_key(
                plant.pk, delivery_day, morning_known_by
            )
            latest_issue_id, latest_version_id = _select_latest_key(
                plant, delivery_day, today=today, now=now
            )
            if latest_issue_id is None:
                return _envelope(
                    plant,
                    delivery_day,
                    now,
                    units,
                    gates,
                    unavailable_reason="forecast_unavailable",
                )
            issues = issues_by_id(
                plant.pk,
                {pk for pk in (morning_issue_id, latest_issue_id) if pk is not None},
            )
            versions = versions_by_id(
                plant.pk,
                {pk for pk in (morning_version_id, latest_version_id) if pk is not None},
            )
            latest_issue = issues[latest_issue_id]
            latest_version = (
                versions.get(latest_version_id) if latest_version_id is not None else None
            )
            morning_issue = issues.get(morning_issue_id) if morning_issue_id is not None else None
            morning_version = (
                versions.get(morning_version_id)
                if morning_issue is not None and morning_version_id is not None
                else None
            )
            sources: list[MethodIssue | MethodIssueVersion] = [
                latest_version if latest_version is not None else latest_issue
            ]
            if morning_issue is not None:
                sources.append(morning_version if morning_version is not None else morning_issue)
            load_counted_losses(plant.pk, sources)
            basis = cast(PlantConfiguration, plant.current_configuration).measurement_basis
            morning = (
                _resolve_morning(
                    plant,
                    morning_issue,
                    morning_version,
                    delivery_day=delivery_day,
                    morning_known_by=morning_known_by,
                    basis=basis,
                )
                if morning_issue is not None
                else None
            )
            latest = _resolve_latest(
                plant,
                latest_issue,
                latest_version,
                delivery_day=delivery_day,
                today=today,
                now=now,
                basis=basis,
                has_incidents=bool(getattr(plant, "has_incidents", False)),
            )
            daylight = _daylight_hours(
                delivery_day, cast(PlantConfiguration, latest_issue.configuration), latest.result
            )
            hours = _build_hours(
                daylight,
                morning,
                latest,
                units=units,
                now=now,
                basis=basis,
            )
            return _envelope(
                plant,
                delivery_day,
                now,
                units,
                gates,
                unavailable_reason=None,
                morning=morning.snapshot() if morning is not None else None,
                latest=latest.snapshot(),
                cause=_day_cause(morning, hours),
                hours=hours,
            )
