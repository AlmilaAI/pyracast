from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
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
from pyracast.incidents.evidence import IncidentEvidence, every_false_zeros, select_incidents
from pyracast.local_time import local_day_bounds
from pyracast.metering.official_schedules import official_schedule_hours
from pyracast.method_forecasts.as_issued_reads import (
    SpanCandidates,
    daylight_hours,
    span_candidates,
)
from pyracast.outreach.models import LastMailDay, LastMailDayEnd
from pyracast.plants.capacity import Row as CapacityRow
from pyracast.plants.capacity import in_force, local_day, plant_capacity
from pyracast.plants.compared_hours import as_decimal, curtailed_hours
from pyracast.plants.comparison_figure import comparison_figure, parse_figure_intervals
from pyracast.plants.false_zeros import false_zero_spans
from pyracast.plants.forecast_selection import ForecastOption, IntervalKey, is_day_ahead
from pyracast.plants.intervals import Span, overlaps_any
from pyracast.plants.issued_forecasts import LiveIssue
from pyracast.plants.measurements import MeterHoursBySource, meter_hours_by_source
from pyracast.plants.meter_outages import MeterOutages
from pyracast.plants.method_outlook import provisional_record_days
from pyracast.plants.models import (
    MeasurementBasis,
    MethodIssueVersion,
    Plant,
    PlantConfiguration,
    eligible_update_plant,
)
from pyracast.plants.plan_comparison import match_plan_to_forecast
from pyracast.plants.plan_source import PLAN_GATE_DEADLINE, OfficialPlanHour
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
MORNING_DECISION: Final[time] = time(9)
METHOD_VERSION: Final[int] = 1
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
            "forecast_decision": f"{MORNING_DECISION:%H:%M}",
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


def _hourly_decimal_map(
    plant_id: int,
    day: date,
    row: LiveIssue,
    version: MethodIssueVersion | None,
) -> dict[IntervalKey, Decimal]:
    figure = comparison_figure(
        row.issue, context="trial_adoption", resolution_minutes=60, version=version
    )
    if figure.reason is not None:
        return {}
    parsed = parse_figure_intervals(
        plant_id, day, figure, target_minutes=60, context="trial_adoption"
    )
    return {key: value for key, value in parsed.items() if value is not None}


def _prefiling_options(
    plant_id: int,
    day: date,
    candidates: SpanCandidates,
    now: datetime,
) -> list[ForecastOption]:
    prefiling_limit = min(
        now,
        datetime.combine(day - timedelta(days=1), PLAN_GATE_DEADLINE, MARKET_ZONE)
        - datetime.resolution,
    )
    options: list[ForecastOption] = []
    for row in candidates.by_day.get(day, ()):
        if not is_day_ahead(row.issue.slot_at, day, MARKET_ZONE):
            continue
        if candidates.shown_at[row.issue.pk] > prefiling_limit:
            continue
        eligible_versions = [
            version for version in row.versions if version.committed_at <= prefiling_limit
        ]
        for version in eligible_versions:
            if provisional_record_days(row.issue, version) is not None:
                continue
            intervals = _hourly_decimal_map(plant_id, day, row, version)
            if not intervals:
                continue
            options.append(
                ForecastOption(
                    forecast_id=row.issue.pk,
                    fetched_at=row.issue.issued_at,
                    day_ahead=True,
                    intervals=intervals,
                    slot_at=row.issue.slot_at,
                    version_id=version.pk,
                    committed_at=version.committed_at,
                    of_the_morning=row.is_morning,
                )
            )
        if provisional_record_days(row.issue, None) is None:
            intervals = _hourly_decimal_map(plant_id, day, row, None)
            if intervals:
                options.append(
                    ForecastOption(
                        forecast_id=row.issue.pk,
                        fetched_at=row.issue.issued_at,
                        day_ahead=True,
                        intervals=intervals,
                        slot_at=row.issue.slot_at,
                        version_id=None,
                        committed_at=None,
                        of_the_morning=row.is_morning,
                    )
                )
    return options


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
    outages = MeterOutages(tuple(incidents), tuple(capacity_rows), ZoneInfo(zone))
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
            tuple(false_zero_spans(false_zero_runs, capacity_rows, zone, meters.settlement))
            if false_zero_runs
            else ()
        ),
        "provisional": (
            tuple(false_zero_spans(false_zero_runs, capacity_rows, zone, meters.provisional))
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
    plant: Plant,
    configuration: PlantConfiguration,
    day: date,
    trial_started_at: datetime,
    now: datetime,
    plans: Mapping[date, _DayPlan],
    candidates: SpanCandidates,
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
    morning_limit = datetime.combine(day - timedelta(days=1), MORNING_DECISION, MARKET_ZONE)
    if morning_limit < trial_started_at:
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

    decision_cutoff = min(now, morning_limit)
    shown = next(
        (
            row
            for row in candidates.by_day.get(day, ())
            if row.is_morning
            and is_day_ahead(row.issue.slot_at, day, MARKET_ZONE)
            and candidates.shown_at[row.issue.pk] <= decision_cutoff
        ),
        None,
    )
    if shown is None:
        reason = "recalculated" if day in candidates.recalculated else "no_live_forecast"
        return AdoptionDayInput(
            day=day,
            capacity_mwh=capacity_mwh,
            capacity_is_dc_fallback=capacity_is_dc_fallback,
            total_daylight_hours=len(total_daylight),
            hours=(),
            excluded_reason=reason,
        )

    version = next(
        (ver for ver in shown.versions if ver.committed_at <= decision_cutoff),
        None,
    )
    if provisional_record_days(shown.issue, version) is not None:
        return AdoptionDayInput(
            day=day,
            capacity_mwh=capacity_mwh,
            capacity_is_dc_fallback=capacity_is_dc_fallback,
            total_daylight_hours=len(total_daylight),
            hours=(),
            excluded_reason="provisional_forecast",
        )

    morning_intervals = _hourly_decimal_map(plant.pk, day, shown, version)
    if not morning_intervals:
        return AdoptionDayInput(
            day=day,
            capacity_mwh=capacity_mwh,
            capacity_is_dc_fallback=capacity_is_dc_fallback,
            total_daylight_hours=len(total_daylight),
            hours=(),
            excluded_reason="invalid_forecast",
        )

    paired: list[AdoptionHour] = []
    compared_plan: dict[IntervalKey, Decimal] = {}
    compared_forecast: dict[IntervalKey, Decimal] = {}
    for hour in total_daylight:
        key = (hour, hour + _HOUR)
        planned_mwh = plan_day.hours.get(hour)
        forecast_mwh = morning_intervals.get(key)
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

    exact_morning_match = False
    exact_other_prefiling_match = False
    if compared_plan:
        options = _prefiling_options(plant.pk, day, candidates, now)
        match = match_plan_to_forecast(compared_plan, compared_forecast, options, MARKET_ZONE)
        if match is not None:
            exact_morning_match = match.kind == "compared"
            exact_other_prefiling_match = match.kind == "other"

    return AdoptionDayInput(
        day=day,
        capacity_mwh=capacity_mwh,
        capacity_is_dc_fallback=capacity_is_dc_fallback,
        total_daylight_hours=len(total_daylight),
        hours=tuple(paired),
        exact_morning_match=exact_morning_match,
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
            candidates = span_candidates(plant.pk, first_day, last_day, read_at)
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
            plant=plant,
            configuration=configuration,
            day=first_day + timedelta(days=offset),
            trial_started_at=trial_started,
            now=read_at,
            plans=plans,
            candidates=candidates,
            capacity_rows=capacity_rows,
            meters=meters,
            outages_by_source=outages_by_source,
            curtailed=curtailed,
            false_zeros_by_source=false_zeros_by_source,
        )
        for offset in range(_MAX_WINDOW_DAYS)
    )
    windows = score_adoption_windows(day_inputs, last_day=last_day)
    return TrialAdoption(
        plant_id=plant.pk,
        as_of=read_at,
        timezone_name=MARKET_ZONE.key,
        trial_started_at=trial_started,
        windows=windows,
    )
