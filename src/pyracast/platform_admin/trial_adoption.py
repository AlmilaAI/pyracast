from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any, Final, cast
from zoneinfo import ZoneInfo

from django.db import OperationalError
from django.utils import timezone
from django.utils.translation import gettext as _

from pyracast.accounts.authorization import Platform, is_platform_admin
from pyracast.accounts.support import has_live_support_visit
from pyracast.db import limited_savepoint, no_query_after, read_snapshot
from pyracast.epias import TIMEZONE as MARKET_ZONE
from pyracast.errors import DomainError, ErrorCode, ForbiddenError
from pyracast.incidents.evidence import (
    IncidentEvidence,
    every_false_zeros,
    producing_line,
    select_incidents,
)
from pyracast.local_time import local_day_bounds
from pyracast.metering.official_schedules import official_schedule_hours
from pyracast.method_forecasts.as_issued_reads import daylight_hours
from pyracast.method_forecasts.kgup_reads import KgupDay, kgup_forecast_days
from pyracast.outreach.models import LastMailDay, LastMailDayEnd
from pyracast.plants.capacity import Row as CapacityRow
from pyracast.plants.capacity import in_force, local_day, plant_capacity
from pyracast.plants.compared_hours import as_decimal, curtailed_hours
from pyracast.plants.false_zeros import false_zero_spans
from pyracast.plants.forecast_selection import IntervalKey
from pyracast.plants.intervals import Span, overlaps_any
from pyracast.plants.measurements import MeterHoursBySource, meter_hours_by_source
from pyracast.plants.meter_outages import MeterOutages
from pyracast.plants.models import (
    MeasurementBasis,
    Plant,
    PlantConfiguration,
    eligible_update_plant,
)
from pyracast.plants.plan_comparison import match_plan_to_forecast
from pyracast.plants.plan_source import (
    PLAN_GATE_DEADLINE,
    OfficialPlanHour,
    plan_submission_deadline,
)
from pyracast.plants.production import native_production_days
from pyracast.platform_admin.trial_adoption_scores import (
    WINDOWS,
    AdoptionDayInput,
    AdoptionHour,
    MeterSource,
    WindowAdoption,
    score_adoption_windows,
)

READ_LIMIT: Final[timedelta] = timedelta(seconds=15)
METHOD_VERSION: Final[int] = 2
_HOUR: Final[timedelta] = timedelta(hours=1)
_MAX_WINDOW_DAYS: Final[int] = max(days for days, _prior in WINDOWS)


@dataclass(frozen=True, slots=True)
class TrialAdoption:
    plant_id: int
    as_of: datetime
    timezone_name: str
    trial_started_at: datetime
    windows: Mapping[str, WindowAdoption]

    def as_dict(self) -> dict[str, Any]:
        return {
            "plant_id": self.plant_id,
            "as_of": self.as_of.astimezone(MARKET_ZONE).isoformat(),
            "timezone": self.timezone_name,
            "trial_started_at": self.trial_started_at.astimezone(MARKET_ZONE).isoformat(),
            "plan_source": "epias_first_kgup",
            "forecast_decision": f"{PLAN_GATE_DEADLINE:%H:%M}",
            "method_version": METHOD_VERSION,
            "windows": {key: window.as_dict() for key, window in self.windows.items()},
            "engagement": {
                "tracking": "not_recorded",
                "forecast_view_days": None,
                "forecast_export_days": None,
            },
        }


def _authorize_platform(access: Platform) -> None:
    if not isinstance(access, Platform) or not is_platform_admin(access.user):
        raise ForbiddenError(ErrorCode.PLATFORM_ADMIN_REQUIRED)
    if has_live_support_visit(access.user.pk):
        raise ForbiddenError(ErrorCode.SUPPORT_READ_ONLY)


def _trial_started_at(plant_id: int) -> datetime | None:
    rows = list(
        LastMailDay.objects.filter(plant_id=plant_id, trial=True)
        .only("pk", "set_at", "closed_as", "closed_at")
        .order_by("-set_at", "-pk")
    )
    open_index = next((idx for idx, row in enumerate(rows) if row.closed_as == ""), None)
    if open_index is None:
        return None
    current = rows[open_index]
    # Walk strictly to the immediate predecessor; stop at any non-MOVED or broken chain boundary.
    for candidate in rows[open_index + 1 :]:
        if candidate.closed_as == LastMailDayEnd.MOVED and candidate.closed_at == current.set_at:
            current = candidate
        else:
            break
    return current.set_at


@dataclass(frozen=True, slots=True)
class _DayPlan:
    hours: Mapping[datetime, Decimal] | None
    error: str | None


def _plans_by_day(
    plant: Plant,
    configuration: PlantConfiguration,
    start: datetime,
    end: datetime,
    now: datetime,
) -> dict[date, _DayPlan]:
    basis = configuration.measurement_basis
    zone = configuration.timezone
    grouped: defaultdict[date, list[OfficialPlanHour]] = defaultdict(list)
    for hour in official_schedule_hours(plant, start, end, known_by=now):
        grouped[hour.interval_start.astimezone(MARKET_ZONE).date()].append(hour)

    plans: dict[date, _DayPlan] = {}
    for day, items in grouped.items():
        if not all(item.matches_plant(basis, zone) for item in items):
            plans[day] = _DayPlan(None, "incompatible_plan")
            continue
        hourly: dict[datetime, Decimal] = {}
        ambiguous = False
        for item in items:
            key = item.interval_start.astimezone(UTC)
            if key in hourly:
                ambiguous = True
                break
            hourly[key] = item.planned_mwh
        plans[day] = _DayPlan(None, "ambiguous_plan") if ambiguous else _DayPlan(hourly, None)
    return plans


def _day_capacity(
    rows: Sequence[CapacityRow], day: date, basis: str
) -> tuple[Decimal | None, bool]:
    current = in_force(rows, day)
    if current is None:
        return None, False
    ac_bounds: list[float] = []
    if current.inverter_capacity_mw is not None and current.inverter_capacity_mw > 0:
        ac_bounds.append(current.inverter_capacity_mw)
    if (
        basis == MeasurementBasis.NET_EXPORT
        and current.export_limit_mw is not None
        and current.export_limit_mw > 0
    ):
        ac_bounds.append(current.export_limit_mw)
    if ac_bounds:
        return min(as_decimal(bound) for bound in ac_bounds), False
    if current.dc_capacity_mw > 0:
        return as_decimal(current.dc_capacity_mw), True
    return None, False


def _meter_and_exclusion_state(
    plant: Plant,
    configuration: PlantConfiguration,
    capacity_rows: Sequence[CapacityRow],
    first_day: date,
    last_day: date,
    start: datetime,
    end: datetime,
    now: datetime,
) -> tuple[
    MeterHoursBySource,
    dict[MeterSource, tuple[IncidentEvidence, ...]],
    tuple[Span, ...],
    dict[MeterSource, tuple[Span, ...]],
]:
    zone = configuration.timezone
    meters = meter_hours_by_source(plant, start, end, now)
    incidents = select_incidents(plant.pk, start, end, now)
    line = producing_line(capacity_rows, incidents, zone)
    outages = MeterOutages(tuple(incidents), line, ZoneInfo(zone))
    outages_by_source: dict[MeterSource, tuple[IncidentEvidence, ...]] = {
        "settlement": outages.answered_by(
            (hour, hour + _HOUR, energy) for hour, energy in meters.settlement.items()
        ),
        "provisional": outages.answered_by(
            (hour, hour + _HOUR, energy) for hour, energy in meters.provisional.items()
        ),
        "unmetered": outages.answered_by(()),
    }
    curtailed = tuple(
        span
        for day_data in native_production_days(
            plant, first_day, last_day, now, configuration=configuration
        ).days
        for span in curtailed_hours(day_data.slots, local_day_bounds(day_data.date, zone)[0])
    )
    false_zero_runs = every_false_zeros(plant.pk, now)
    false_zeros_by_source: dict[MeterSource, tuple[Span, ...]] = {
        "settlement": (
            tuple(false_zero_spans(false_zero_runs, line, meters.settlement))
            if false_zero_runs
            else ()
        ),
        "provisional": (
            tuple(false_zero_spans(false_zero_runs, line, meters.provisional))
            if false_zero_runs
            else ()
        ),
        "unmetered": (),
    }
    return meters, outages_by_source, curtailed, false_zeros_by_source


def _meter_source_for(hour: datetime, meters: MeterHoursBySource) -> MeterSource:
    if hour in meters.settlement:
        return "settlement"
    if hour in meters.provisional:
        return "provisional"
    return "unmetered"


def _is_hour_excluded(
    hour: datetime,
    source: MeterSource,
    outages_by_source: Mapping[MeterSource, tuple[IncidentEvidence, ...]],
    curtailed: Sequence[Span],
    false_zeros_by_source: Mapping[MeterSource, tuple[Span, ...]],
) -> bool:
    hour_end = hour + _HOUR
    if any(incident.overlaps(hour, hour_end) for incident in outages_by_source[source]):
        return True
    if overlaps_any(curtailed, hour, hour_end):
        return True
    return overlaps_any(false_zeros_by_source[source], hour, hour_end)


def _build_day_input(
    *,
    configuration: PlantConfiguration,
    day: date,
    trial_started_at: datetime,
    plans: Mapping[date, _DayPlan],
    forecast: KgupDay,
    capacity_rows: Sequence[CapacityRow],
    meters: MeterHoursBySource,
    outages_by_source: Mapping[MeterSource, tuple[IncidentEvidence, ...]],
    curtailed: Sequence[Span],
    false_zeros_by_source: Mapping[MeterSource, tuple[Span, ...]],
) -> AdoptionDayInput:
    total_daylight = daylight_hours(day, configuration)
    capacity_mwh, capacity_is_dc_fallback = _day_capacity(
        capacity_rows, day, configuration.measurement_basis
    )
    if trial_started_at >= plan_submission_deadline(day):
        return AdoptionDayInput(
            day=day,
            capacity_mwh=capacity_mwh,
            capacity_is_dc_fallback=capacity_is_dc_fallback,
            total_daylight_hours=len(total_daylight),
            hours=(),
            excluded_reason="before_trial",
        )

    plan_day = plans.get(day)
    if plan_day is None:
        return AdoptionDayInput(
            day=day,
            capacity_mwh=capacity_mwh,
            capacity_is_dc_fallback=capacity_is_dc_fallback,
            total_daylight_hours=len(total_daylight),
            hours=(),
            excluded_reason="missing_plan",
        )
    if plan_day.hours is None:
        return AdoptionDayInput(
            day=day,
            capacity_mwh=capacity_mwh,
            capacity_is_dc_fallback=capacity_is_dc_fallback,
            total_daylight_hours=len(total_daylight),
            hours=(),
            excluded_reason=plan_day.error,
        )

    selected = forecast.selected
    if selected is None or selected.intervals is None:
        return AdoptionDayInput(
            day=day,
            capacity_mwh=capacity_mwh,
            capacity_is_dc_fallback=capacity_is_dc_fallback,
            total_daylight_hours=len(total_daylight),
            hours=(),
            excluded_reason="no_live_forecast"
            if forecast.status in ("live_late", "missing")
            else forecast.status,
        )

    paired: list[AdoptionHour] = []
    compared_plan: dict[IntervalKey, Decimal] = {}
    compared_forecast: dict[IntervalKey, Decimal] = {}
    for hour in total_daylight:
        key = (hour, hour + _HOUR)
        planned_mwh = plan_day.hours.get(hour)
        forecast_mwh = selected.intervals.get(key)
        if planned_mwh is None or forecast_mwh is None:
            continue
        source = _meter_source_for(hour, meters)
        if _is_hour_excluded(hour, source, outages_by_source, curtailed, false_zeros_by_source):
            continue
        paired.append(
            AdoptionHour(
                start=hour,
                plan_mwh=planned_mwh,
                forecast_mwh=forecast_mwh,
                meter_source=source,
            )
        )
        compared_plan[key] = planned_mwh
        compared_forecast[key] = forecast_mwh

    exact_kgup_forecast_match = False
    exact_other_prefiling_match = False
    if compared_plan:
        options = forecast.alternatives
        match = match_plan_to_forecast(compared_plan, compared_forecast, options, MARKET_ZONE)
        if match is not None:
            exact_kgup_forecast_match = match.kind == "compared"
            exact_other_prefiling_match = match.kind == "other"

    return AdoptionDayInput(
        day=day,
        capacity_mwh=capacity_mwh,
        capacity_is_dc_fallback=capacity_is_dc_fallback,
        total_daylight_hours=len(total_daylight),
        hours=tuple(paired),
        exact_kgup_forecast_match=exact_kgup_forecast_match,
        exact_other_prefiling_match=exact_other_prefiling_match,
    )


def trial_adoption(
    access: Platform,
    tenant_id: int,
    plant_id: int,
    *,
    now: datetime | None = None,
) -> TrialAdoption:
    _authorize_platform(access)
    read_at = timezone.now() if now is None else now
    try:
        with read_snapshot(), limited_savepoint(READ_LIMIT), no_query_after(READ_LIMIT):
            plant = (
                Plant.objects.filter(
                    eligible_update_plant(),
                    pk=plant_id,
                    region__tenant_id=tenant_id,
                    region__tenant__is_internal=False,
                    region__delivery_ends_at__isnull=True,
                )
                .select_related("region", "current_configuration")
                .first()
            )
            if plant is None:
                raise DomainError(ErrorCode.NOT_FOUND, status=404)

            trial_started = _trial_started_at(plant.pk)
            if trial_started is None:
                raise DomainError(ErrorCode.NOT_FOUND, status=404)

            configuration = cast(PlantConfiguration, plant.current_configuration)
            last_day = local_day(read_at, MARKET_ZONE.key) - timedelta(days=1)
            first_day = last_day - timedelta(days=_MAX_WINDOW_DAYS - 1)
            start, _first_end = local_day_bounds(first_day, MARKET_ZONE.key)
            _last_start, end = local_day_bounds(last_day, MARKET_ZONE.key)

            _rev, capacity_rows = plant_capacity(plant)
            plans = _plans_by_day(plant, configuration, start, end, read_at)
            forecasts = kgup_forecast_days(plant, first_day, last_day, read_at, check_copies=True)
            meters, outages_by_source, curtailed, false_zeros_by_source = (
                _meter_and_exclusion_state(
                    plant,
                    configuration,
                    capacity_rows,
                    first_day,
                    last_day,
                    start,
                    end,
                    read_at,
                )
            )
    except OperationalError as error:
        raise DomainError(
            ErrorCode.INVALID_REQUEST,
            _("Reading this plant took too long. Try again."),
            status=503,
        ) from error

    day_inputs = tuple(
        _build_day_input(
            configuration=configuration,
            day=day,
            trial_started_at=trial_started,
            plans=plans,
            forecast=forecast,
            capacity_rows=capacity_rows,
            meters=meters,
            outages_by_source=outages_by_source,
            curtailed=curtailed,
            false_zeros_by_source=false_zeros_by_source,
        )
        for day, forecast in forecasts.items()
    )
    windows = score_adoption_windows(day_inputs, last_day=last_day)
    return TrialAdoption(
        plant_id=plant.pk,
        as_of=read_at,
        timezone_name=MARKET_ZONE.key,
        trial_started_at=trial_started,
        windows=windows,
    )
