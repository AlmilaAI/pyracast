from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from math import isclose
from typing import Any, Literal, cast
from zoneinfo import ZoneInfo

from django.db.models import OuterRef, QuerySet, Subquery
from django.utils import timezone

from pyracast.accounts.authorization import WorkspaceAccess, authorize
from pyracast.db import read_snapshot
from pyracast.epias import TIMEZONE as MARKET_ZONE
from pyracast.errors import DomainError, ErrorCode
from pyracast.incidents.capacity_in_service import partial_outages
from pyracast.incidents.capacity_timeline import PartialOutage
from pyracast.incidents.evidence import IncidentEvidence, has_incident_revisions
from pyracast.local_time import local_day_bounds
from pyracast.method_forecasts.other_figure import (
    current_outage_figure,
    forecast_under_outages,
)
from pyracast.method_forecasts.part_out import DayWithoutLosses
from pyracast.method_forecasts.refresh import Run
from pyracast.method_forecasts.refresh import recorded as recorded_weather_runs
from pyracast.plants.capacity import Row, covering, with_latest_capacity
from pyracast.plants.compared_hours import decimal_interval_values, rounded_mwh
from pyracast.plants.day_overlays import answered_outages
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
    capacity_rows_for_source,
    issue_at_current_basis,
    issue_at_current_location,
    issues_by_id,
    versions_by_id,
)
from pyracast.plants.layout import method_cap_mw
from pyracast.plants.method_outlook import (
    overlay_method_figure,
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
type LeverImpact = Literal["yes", "no", "unknown"]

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
    unrestricted_values: Mapping[HourKey, Decimal] | None
    stops: tuple[IncidentEvidence, ...]
    raw_stops: tuple[IncidentEvidence, ...]
    losses: tuple[PartialOutage, ...]
    recorded_losses: tuple[PartialOutage, ...]
    capacity_rows: tuple[Row, ...]
    capacity_row: Row
    day_without_losses: DayWithoutLosses | None
    evaluated_at: datetime

    @property
    def source(self) -> MethodIssue | MethodIssueVersion:
        return self.version if self.version is not None else self.issue

    @property
    def inputs(self) -> Mapping[str, Any]:
        return cast(Mapping[str, Any], self.source.inputs)

    @property
    def equip_losses(self) -> tuple[PartialOutage, ...]:
        return tuple(loss for loss in self.losses if loss.grid_limit_mw is None)

    @property
    def grid_losses(self) -> tuple[PartialOutage, ...]:
        return tuple(loss for loss in self.losses if loss.grid_limit_mw is not None)

    def outage_adjusted_for(self, daylight: Sequence[HourKey]) -> bool:
        if self.unrestricted_values is not None:
            return any(
                self.values.get(key) != self.unrestricted_values.get(key) for key in daylight
            )
        return any(
            _hour_outage_signature(self.stops, self.losses, start, end)
            or _hour_grid_limit_signature(self.losses, start, end)
            for start, end in daylight
        )

    def snapshot(self, daylight: Sequence[HourKey]) -> ForecastSnapshot:
        return ForecastSnapshot(
            issued_at=self.issue.issued_at,
            updated_at=self.version.committed_at if self.version is not None else None,
            provisional_record_days=provisional_record_days(self.issue, self.version),
            outage_adjusted=self.outage_adjusted_for(daylight),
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


def morning_cutoff(delivery_day: date) -> datetime:
    return datetime.combine(
        delivery_day - timedelta(days=1), MORNING_CUTOFF_CLOCK, MARKET_ZONE
    ).astimezone(UTC)


def morning_issues(plant_id: int, delivery_day: date, known_by: datetime) -> QuerySet[MethodIssue]:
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
    return (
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
        .order_by("-reference_at", "-slot_at", "-issued_at", "-pk")
    )


def _select_morning_key(
    plant_id: int, delivery_day: date, known_by: datetime
) -> tuple[int | None, int | None]:
    chosen = morning_issues(plant_id, delivery_day, known_by).only("pk").first()
    if chosen is None:
        return None, None
    return chosen.pk, getattr(chosen, "morning_version_id", None)


def _select_latest_key(
    plant_id: int, delivery_day: date, *, now: datetime
) -> tuple[int | None, int | None]:
    # Chronological newest live issue for both forward and past days; avoids scoring hindsight.
    issue = (
        forward_issues_with_version(plant_id, delivery_day, delivery_day, known_by=now)
        .select_related(None)
        .only("pk")
        .first()
    )
    if issue is None:
        return None, None
    return issue.pk, getattr(issue, "latest_version_id", None)


def _clip_losses_to_day(
    losses: Sequence[PartialOutage], day_start: datetime, day_end: datetime
) -> tuple[PartialOutage, ...]:
    start_utc, end_utc = day_start.astimezone(UTC), day_end.astimezone(UTC)
    return tuple(
        loss
        for loss in losses
        if loss.starts_at.astimezone(UTC) < end_utc
        and (loss.back_at is None or loss.back_at.astimezone(UTC) > start_utc)
    )


def _recorded_day_losses(
    plant_id: int,
    issue: MethodIssue,
    source: MethodIssue | MethodIssueVersion,
    basis: str,
    day_start: datetime,
    day_end: datetime,
) -> tuple[tuple[PartialOutage, ...], DayWithoutLosses | None]:
    with decoding("method_issue", issue.pk):
        day = DayWithoutLosses.recorded(source.stages)
        if day is not None:
            raw_steps = source.steps
            if not isinstance(raw_steps, list) or len(raw_steps) != len(day.whole.hours):
                raise ValueError("Stored whole-plant hours do not match stored steps.")
    if day is not None:
        return _clip_losses_to_day(for_meter(day.losses, basis), day_start, day_end), day
    return (
        _clip_losses_to_day(
            for_meter(partial_outages(counted_losses(plant_id, source)), basis), day_start, day_end
        ),
        None,
    )


def _effective_stops(
    stops: Sequence[IncidentEvidence],
    result: Mapping[str, Any],
    scenario: Mapping[str, Any] | None,
) -> tuple[IncidentEvidence, ...]:
    if scenario is None or result is not scenario.get("result"):
        return ()
    return tuple(row for row in stops if row.stops_plant)


def _unrestricted_values(
    issue: MethodIssue,
    version: MethodIssueVersion | None,
    normal: Mapping[str, Any],
    *,
    recorded_losses: tuple[PartialOutage, ...],
    day_without_losses: DayWithoutLosses | None,
    at: datetime,
) -> Mapping[HourKey, Decimal] | None:
    if day_without_losses is not None:
        unrestricted = forecast_under_outages(
            issue,
            version,
            losses=(),
            stops=(),
            resolution_minutes=60,
            now=at,
            day=day_without_losses,
        )
        return decimal_interval_values(unrestricted["intervals"], resolution_minutes=60) or {}
    if not recorded_losses:
        return decimal_interval_values(normal["intervals"], resolution_minutes=60) or {}
    return None


def _resolve_morning(
    plant: Plant,
    issue: MethodIssue,
    version: MethodIssueVersion | None,
    *,
    delivery_day: date,
    morning_known_by: datetime,
    basis: str,
    has_incidents: bool,
) -> _ResolvedForecast:
    source = version if version is not None else issue
    day_start, day_end = local_day_bounds(delivery_day, plant.region.timezone)
    recorded_losses, day = _recorded_day_losses(plant.pk, issue, source, basis, day_start, day_end)
    day_stops: tuple[IncidentEvidence, ...] = ()
    replay_losses: tuple[IncidentEvidence, ...] | None = None
    effective_losses = recorded_losses
    if has_incidents:
        known = known_outages(plant.pk, day_start, day_end, morning_known_by)
        day_stops = tuple(row for row in known.stops if row.overlaps(day_start, day_end))
        known_partial = _clip_losses_to_day(
            for_meter(partial_outages(known.losses or ()), basis), day_start, day_end
        )
        if known_partial != recorded_losses:
            replay_losses = known.losses
            effective_losses = known_partial
    normal, _info, scenario = overlay_method_figure(
        plant,
        issue,
        60,
        morning_known_by,
        day_stops,
        version=version,
        replay=current_outage_figure if replay_losses is not None else None,
        losses=replay_losses,
    )
    result = result_to_act_on(normal, scenario)
    stops = _effective_stops(day_stops, result, scenario)
    values = decimal_interval_values(result["intervals"], resolution_minutes=60) or {}
    unrestricted = _unrestricted_values(
        issue,
        version,
        normal,
        recorded_losses=effective_losses,
        day_without_losses=day,
        at=morning_known_by,
    )
    rows = capacity_rows_for_source(issue, version)
    return _ResolvedForecast(
        issue=issue,
        version=version,
        result=result,
        values=values,
        unrestricted_values=unrestricted,
        stops=stops,
        raw_stops=stops,
        losses=effective_losses,
        recorded_losses=recorded_losses,
        capacity_rows=rows,
        capacity_row=covering(rows, delivery_day),
        day_without_losses=day,
        evaluated_at=morning_known_by,
    )


def _latest_known_outages(
    plant: Plant,
    delivery_day: date,
    *,
    today: date,
    now: datetime,
    has_incidents: bool,
) -> tuple[tuple[IncidentEvidence, ...], tuple[IncidentEvidence, ...], KnownOutages]:
    if not has_incidents:
        return (), (), KnownOutages()
    day_start, day_end = local_day_bounds(delivery_day, plant.region.timezone)
    raw_known = known_outages(plant.pk, day_start, day_end, now)
    raw_stops = tuple(row for row in raw_known.stops if row.overlaps(day_start, day_end))
    production = {}
    if delivery_day < today and any(row.planned for row in raw_known.stops):
        read = native_production_days(plant, delivery_day, delivery_day, now)
        production = {row.date: row for row in read.days}
    answered = answered_outages(plant, raw_known, now, production)
    stops = tuple(row for row in answered.stops if row.overlaps(day_start, day_end))
    return stops, raw_stops, answered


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
    day_start, day_end = local_day_bounds(delivery_day, plant.region.timezone)
    recorded_losses, day = _recorded_day_losses(plant.pk, issue, source, basis, day_start, day_end)
    day_stops, raw_day_stops, known = _latest_known_outages(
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
    raw_stops = tuple(row for row in raw_day_stops if row.stops_plant)
    losses = (
        _clip_losses_to_day(for_meter(partial_outages(known.losses), basis), day_start, day_end)
        if known.losses is not None
        else recorded_losses
    )
    values = decimal_interval_values(result["intervals"], resolution_minutes=60) or {}
    unrestricted = _unrestricted_values(
        issue,
        version,
        normal,
        recorded_losses=losses,
        day_without_losses=day,
        at=now,
    )
    rows = capacity_rows_for_source(issue, version)
    return _ResolvedForecast(
        issue=issue,
        version=version,
        result=result,
        values=values,
        unrestricted_values=unrestricted,
        stops=stops,
        raw_stops=raw_stops,
        losses=losses,
        recorded_losses=recorded_losses,
        capacity_rows=rows,
        capacity_row=covering(rows, delivery_day),
        day_without_losses=day,
        evaluated_at=now,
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


def _meter_or_model_inputs_changed(
    morning_inputs: Mapping[str, Any], latest_inputs: Mapping[str, Any]
) -> bool:
    for key in (
        "calculation",
        "meter_sha256",
        "age_hours_sha256",
        "facts_sha256",
        "layout_sha256",
        "provisional_clock",
    ):
        if morning_inputs.get(key) != latest_inputs.get(key):
            return True
    return (
        "meter_sha256" not in morning_inputs
        and "meter_sha256" not in latest_inputs
        and morning_inputs.get("meter_snapshot_ids") != latest_inputs.get("meter_snapshot_ids")
    )


def _non_export_limit_capacity_changed(
    morning_rows: tuple[Row, ...],
    latest_rows: tuple[Row, ...],
    morning_day_row: Row,
    latest_day_row: Row,
) -> bool:
    if len(morning_rows) != len(latest_rows):
        return True
    for morning_row, latest_row in zip(morning_rows, latest_rows, strict=True):
        if morning_row == morning_day_row and latest_row == latest_day_row:
            if (
                morning_row.first_day != latest_row.first_day
                or morning_row.dc_capacity_mw != latest_row.dc_capacity_mw
                or morning_row.inverter_capacity_mw != latest_row.inverter_capacity_mw
                or morning_row.inverter_station_count != latest_row.inverter_station_count
                or morning_row.arrays != latest_row.arrays
                or morning_row.stations != latest_row.stations
                or morning_row.storage != latest_row.storage
                or morning_row.other_generation != latest_row.other_generation
            ):
                return True
        elif morning_row != latest_row:
            return True
    return False


def _unexplained_input_change(morning: _ResolvedForecast, latest: _ResolvedForecast) -> bool:
    return (
        morning.issue.version != latest.issue.version
        or morning.result.get("model_version") != latest.result.get("model_version")
        or morning.issue.configuration_id != latest.issue.configuration_id
        or _meter_or_model_inputs_changed(morning.inputs, latest.inputs)
        or _non_export_limit_capacity_changed(
            morning.capacity_rows,
            latest.capacity_rows,
            morning.capacity_row,
            latest.capacity_row,
        )
    )


def _decoded_weather_runs(forecast: _ResolvedForecast) -> dict[str, Run]:
    with decoding("method_issue", forecast.issue.pk):
        return recorded_weather_runs(dict(forecast.inputs))


def _weather_changed(morning: _ResolvedForecast, latest: _ResolvedForecast) -> bool:
    if morning.issue.pk == latest.issue.pk:
        return False
    return _decoded_weather_runs(morning) != _decoded_weather_runs(latest)


def _permanent_export_limit_changed(
    morning_row: Row, latest_row: Row, basis: str
) -> tuple[float, float] | None:
    if (
        basis != MeasurementBasis.NET_EXPORT
        or morning_row.export_limit_mw == latest_row.export_limit_mw
    ):
        return None
    morning_cap = method_cap_mw(morning_row, basis)
    latest_cap = method_cap_mw(latest_row, basis)
    if isclose(morning_cap, latest_cap, abs_tol=1e-9):
        return None
    return morning_cap, latest_cap


def _stops_signature(
    stops: Sequence[IncidentEvidence], start: datetime, end: datetime
) -> tuple[tuple[datetime, datetime], ...]:
    items = {
        (
            max(start, stop.starts_at.astimezone(UTC)),
            min(end, stop.ends_at.astimezone(UTC) if stop.ends_at is not None else end),
        )
        for stop in stops
        if stop.overlaps(start, end)
    }
    return tuple(sorted(items))


def _hour_outage_signature(
    stops: Sequence[IncidentEvidence],
    losses: Sequence[PartialOutage],
    start: datetime,
    end: datetime,
) -> tuple[OutageSignature, ...]:
    items: set[OutageSignature] = {
        ("plant_stopped", s, e) for s, e in _stops_signature(stops, start, end)
    }
    for loss in losses:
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
    losses: Sequence[PartialOutage], start: datetime, end: datetime
) -> tuple[GridLimitSignature, ...]:
    items: set[GridLimitSignature] = set()
    for loss in losses:
        if loss.grid_limit_mw is None:
            continue
        loss_start = loss.starts_at.astimezone(UTC)
        loss_end = loss.back_at.astimezone(UTC) if loss.back_at is not None else end
        if loss_start < end and loss_end > start:
            items.add((max(start, loss_start), min(end, loss_end), loss.grid_limit_mw))
    return tuple(sorted(items))


def _counterfactual_values(
    forecast: _ResolvedForecast,
    *,
    losses: tuple[PartialOutage, ...],
    stops: tuple[IncidentEvidence, ...],
) -> Mapping[HourKey, Decimal] | None:
    if losses != forecast.recorded_losses and forecast.day_without_losses is None:
        return None
    computed = forecast_under_outages(
        forecast.issue,
        forecast.version,
        losses=losses,
        stops=stops,
        resolution_minutes=60,
        now=forecast.evaluated_at,
        day=forecast.day_without_losses,
    )
    return decimal_interval_values(computed["intervals"], resolution_minutes=60) or {}


def _permanent_cap_binds_hour(
    forecast: _ResolvedForecast,
    key: HourKey,
    old_cap: float,
    new_cap: float,
) -> LeverImpact:
    day = forecast.day_without_losses
    if day is None:
        return "unknown"
    low_cap = min(old_cap, new_cap)
    by_hour = {
        (stored_instant(row["start"]), stored_instant(row["end"])): hour
        for row, hour in zip(
            cast(list[dict[str, Any]], forecast.source.steps), day.whole.hours, strict=True
        )
    }
    hour = by_hour[key]
    samples = hour.uncapped_mw or ((hour.power_mw,) if hour.power_mw is not None else ())
    return "yes" if any(power > low_cap for power in samples) else "no"


@dataclass(slots=True)
class _CauseContext:
    morning: _ResolvedForecast
    latest: _ResolvedForecast
    weather_changed: bool
    unexplained: bool
    perm_caps: tuple[float, float] | None
    _cache: dict[str, Mapping[HourKey, Decimal] | None]

    def _cf(
        self,
        name: str,
        forecast: _ResolvedForecast,
        *,
        losses: tuple[PartialOutage, ...],
        stops: tuple[IncidentEvidence, ...],
    ) -> Mapping[HourKey, Decimal] | None:
        if name not in self._cache:
            self._cache[name] = _counterfactual_values(forecast, losses=losses, stops=stops)
        return self._cache[name]

    def weather_impact(self, key: HourKey, *, only_lever: bool) -> LeverImpact:
        if not self.weather_changed:
            return "no"
        if only_lever:
            return "yes"
        m_un = self.morning.unrestricted_values
        l_un = self.latest.unrestricted_values
        if m_un is None or l_un is None:
            return "unknown"
        return "yes" if m_un.get(key) != l_un.get(key) else "no"

    def grid_limit_impact(
        self,
        key: HourKey,
        morning_sig: tuple[GridLimitSignature, ...],
        latest_sig: tuple[GridLimitSignature, ...],
        *,
        only_lever: bool,
    ) -> LeverImpact:
        if morning_sig == latest_sig:
            return "no"
        if only_lever:
            return "yes"
        if not morning_sig:
            without = self._cf(
                "latest_no_grid",
                self.latest,
                losses=self.latest.equip_losses,
                stops=self.latest.raw_stops,
            )
            if without is not None:
                return "yes" if self.latest.values.get(key) != without.get(key) else "no"
            if (
                any(isclose(limit, 0.0, abs_tol=1e-9) for _, _, limit in latest_sig)
                and self.latest.values.get(key) == 0
            ):
                return "yes"
            return "unknown"
        if not latest_sig:
            without = self._cf(
                "morning_no_grid",
                self.morning,
                losses=self.morning.equip_losses,
                stops=self.morning.stops,
            )
            if without is not None:
                return "yes" if self.morning.values.get(key) != without.get(key) else "no"
            return "unknown"
        swapped = self._cf(
            "latest_morning_grid",
            self.latest,
            losses=self.latest.equip_losses + self.morning.grid_losses,
            stops=self.latest.raw_stops,
        )
        if swapped is not None:
            return "yes" if self.latest.values.get(key) != swapped.get(key) else "no"
        return "unknown"

    def outage_impact(
        self,
        key: HourKey,
        morning_sig: tuple[OutageSignature, ...],
        latest_sig: tuple[OutageSignature, ...],
        *,
        only_lever: bool,
    ) -> LeverImpact:
        if morning_sig == latest_sig:
            return "no"
        if only_lever:
            return "yes"
        if not morning_sig:
            without = self._cf(
                "latest_no_outage",
                self.latest,
                losses=self.latest.grid_losses,
                stops=(),
            )
            if without is not None:
                return "yes" if self.latest.values.get(key) != without.get(key) else "no"
            return "unknown"
        if not latest_sig:
            without = self._cf(
                "morning_no_outage",
                self.morning,
                losses=self.morning.grid_losses,
                stops=(),
            )
            if without is not None:
                return "yes" if self.morning.values.get(key) != without.get(key) else "no"
            return "unknown"
        swapped = self._cf(
            "latest_morning_outage",
            self.latest,
            losses=self.morning.equip_losses + self.latest.grid_losses,
            stops=self.morning.stops,
        )
        if swapped is not None:
            return "yes" if self.latest.values.get(key) != swapped.get(key) else "no"
        return "unknown"

    def permanent_limit_impact(self, key: HourKey, *, only_lever: bool) -> LeverImpact:
        if self.perm_caps is None:
            return "no"
        if only_lever:
            return "yes"
        old_cap, new_cap = self.perm_caps
        target = self.latest if new_cap < old_cap else self.morning
        return _permanent_cap_binds_hour(target, key, old_cap, new_cap)


def _hour_cause(
    context: _CauseContext | None,
    key: HourKey,
    latest_dec: Decimal | None,
    delta_mwh: float | None,
) -> MarketClockCause | None:
    if latest_dec is None:
        return None
    if context is None or delta_mwh is None:
        return "missing_morning"
    if isclose(delta_mwh, 0.0, abs_tol=1e-12):
        return "unchanged"
    start, end = key
    if context.unexplained or _stops_signature(
        context.latest.raw_stops, start, end
    ) != _stops_signature(context.latest.stops, start, end):
        return None
    morning_outage = _hour_outage_signature(
        context.morning.stops, context.morning.losses, start, end
    )
    latest_outage = _hour_outage_signature(
        context.latest.raw_stops, context.latest.losses, start, end
    )
    morning_grid = _hour_grid_limit_signature(context.morning.losses, start, end)
    latest_grid = _hour_grid_limit_signature(context.latest.losses, start, end)
    changed_count = (
        int(context.weather_changed)
        + int(morning_outage != latest_outage)
        + int(morning_grid != latest_grid)
        + int(context.perm_caps is not None)
    )
    only = changed_count == 1
    weather = context.weather_impact(key, only_lever=only)
    outage = context.outage_impact(key, morning_outage, latest_outage, only_lever=only)
    grid = context.grid_limit_impact(key, morning_grid, latest_grid, only_lever=only)
    perm = context.permanent_limit_impact(key, only_lever=only)
    if "unknown" in (weather, outage, grid, perm):
        return None
    tags: list[MarketClockCause] = []
    if weather == "yes":
        tags.append("weather_update")
    if outage == "yes":
        tags.append("outage_edit")
    if grid == "yes" or perm == "yes":
        tags.append("export_limit")
    if not tags:
        return None
    return tags[0] if len(tags) == 1 else "both"


def _day_cause(
    morning: _ResolvedForecast | None,
    hours: Sequence[MarketClockHour],
) -> MarketClockCause | None:
    if morning is None:
        return "missing_morning" if any(row.latest_mwh is not None for row in hours) else None
    if not any(row.latest_mwh is not None for row in hours):
        return None
    if any(row.latest_mwh is None for row in hours):
        return None
    has_missing_morning = any(row.morning_mwh is None for row in hours)
    changed = [
        row
        for row in hours
        if row.delta_mwh is not None and not isclose(row.delta_mwh, 0.0, abs_tol=1e-12)
    ]
    if has_missing_morning:
        return None if changed else "missing_morning"
    if not changed:
        return "unchanged"
    causes = {row.cause for row in changed}
    if None in causes:
        return None
    if "both" in causes or len(causes) > 1:
        return "both"
    return next(iter(causes))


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
    context = (
        _CauseContext(
            morning=morning,
            latest=latest,
            weather_changed=_weather_changed(morning, latest),
            unexplained=_unexplained_input_change(morning, latest),
            perm_caps=_permanent_export_limit_changed(
                morning.capacity_row, latest.capacity_row, basis
            ),
            _cache={},
        )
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
                cause=_hour_cause(context, key, latest_dec, delta_mwh),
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
    gates: MarketGates | None,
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
        "gates": gates.as_dict() if gates is not None else None,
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
        shown_through = last_shown_day(region, now)
        if shown_through is not None and delivery_day > shown_through:
            return _envelope(
                plant,
                delivery_day,
                now,
                units,
                None,
                unavailable_reason="forecasts_off",
                forecasts_off_since_day=forecasts_off_since(region, now),
            )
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
        with stored_data("plant", plant.pk, delivery_day, "market_clock"):
            morning_known_by = min(now, morning_cutoff(delivery_day))
            morning_issue_id, morning_version_id = _select_morning_key(
                plant.pk, delivery_day, morning_known_by
            )
            latest_issue_id, latest_version_id = _select_latest_key(plant.pk, delivery_day, now=now)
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
            has_incidents = bool(getattr(plant, "has_incidents", False))
            morning = (
                _resolve_morning(
                    plant,
                    morning_issue,
                    morning_version,
                    delivery_day=delivery_day,
                    morning_known_by=morning_known_by,
                    basis=basis,
                    has_incidents=has_incidents,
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
                has_incidents=has_incidents,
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
                morning=morning.snapshot(daylight) if morning is not None else None,
                latest=latest.snapshot(daylight),
                cause=_day_cause(morning, hours),
                hours=hours,
            )
