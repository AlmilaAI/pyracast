from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any

from pyracast.epias import TIMEZONE as MARKET_ZONE
from pyracast.forecasts.faults import CALCULATION_FAULTS, log_fault
from pyracast.irradiance import local_day_bounds
from pyracast.plants.compared_hours import _aggregate_forecast, forecast_interval_values
from pyracast.plants.comparison_figure import comparison_figure
from pyracast.plants.day_reason import DayReason
from pyracast.plants.incident_forecasts import (
    IncidentEvidence,
    limits_hour_aligned,
    operating_limits,
    overlay_records_by_limits,
)
from pyracast.plants.issued_forecasts import (
    comparison_issues_by_id,
    counted_gate_candidates,
    versions_by_id,
)
from pyracast.plants.models import MethodIssue, MethodIssueVersion, Plant
from pyracast.plants.plan_source import (
    MARKET_GATES,
    MarketGate,
    gate_availability_limit,
    gate_deadline,
)

_HOUR = timedelta(hours=1)


@dataclass(frozen=True, slots=True)
class CountedGateFigure:
    gate: MarketGate
    gate_at: datetime
    availability_limit_at: datetime
    issue_id: int | None = None
    version_id: int | None = None
    forecast_slot_at: datetime | None = None
    forecast_issued_at: datetime | None = None
    committed_at: datetime | None = None
    overlay_revision_ids: tuple[int, ...] = ()
    energy_mwh: float | None = None
    hourly_mwh: Mapping[tuple[datetime, datetime], float] = field(default_factory=dict)
    display_hours: tuple[tuple[datetime, datetime, float | None], ...] = ()
    reason: DayReason | None = None
    has_unknown_outage: bool = False
    forecast_basis: dict[str, object] | None = None


@dataclass(frozen=True, slots=True)
class DayCountedGates:
    sale: CountedGateFigure
    plan: CountedGateFigure


@dataclass(frozen=True, slots=True)
class _ComputedGateSeries:
    energy_mwh: float | None
    hourly_mwh: dict[tuple[datetime, datetime], float]
    display_hours: tuple[tuple[datetime, datetime, float | None], ...]
    committed_at: datetime | None
    reason: DayReason | None
    has_unknown_outage: bool
    valid: bool


def _expected_day_hours(start: datetime, end: datetime) -> tuple[tuple[datetime, datetime], ...]:
    start_utc = start.astimezone(UTC)
    end_utc = end.astimezone(UTC)
    count = (end_utc - start_utc) // _HOUR
    return tuple(
        (start_utc + index * _HOUR, start_utc + (index + 1) * _HOUR) for index in range(count)
    )


def _needs_quarter_overlay(
    plant: Plant,
    issue: MethodIssue,
    version: MethodIssueVersion | None,
    overlays: tuple[IncidentEvidence, ...],
    start: datetime,
    end: datetime,
) -> bool:
    if plant.forecast_interval_minutes != 15 or not overlays:
        return False
    payloads: Any = version.payloads if version is not None else issue.payloads
    if not isinstance(payloads, Mapping) or payloads.get("15") is None:
        return False
    return not limits_hour_aligned(operating_limits(overlays), start, end)


def _compute_gate_series(
    plant: Plant,
    day: date,
    issue: MethodIssue,
    version: MethodIssueVersion | None,
    overlays: tuple[IncidentEvidence, ...],
    *,
    limit: datetime,
    resolution_minutes: int,
    expected_hours: tuple[tuple[datetime, datetime], ...],
) -> _ComputedGateSeries:
    figure = comparison_figure(
        issue,
        context="counted_forecasts",
        resolution_minutes=resolution_minutes,
        version=version,
        plant=plant,
        now=limit,
        overlays=overlays,
    )
    if not figure.intervals:
        return _ComputedGateSeries(
            None, {}, (), None, DayReason.INVALID_FORECAST_DATA, False, False
        )
    try:
        raw_values = forecast_interval_values(
            figure.intervals, resolution_minutes=resolution_minutes
        )
        aggregated = _aggregate_forecast(raw_values, resolution_minutes, 60)
    except CALCULATION_FAULTS as error:
        log_fault("plant", plant.pk, day, "counted_forecasts", error)
        return _ComputedGateSeries(
            None, {}, (), None, DayReason.INVALID_FORECAST_DATA, False, False
        )
    if any(value is not None and value < 0 for value in aggregated.values()):
        log_fault(
            "plant",
            plant.pk,
            day,
            "counted_forecasts",
            ValueError("Counted gate forecast energy must be nonnegative."),
        )
        return _ComputedGateSeries(
            None, {}, (), None, DayReason.INVALID_FORECAST_DATA, False, False
        )
    if not all(bounds in aggregated for bounds in expected_hours):
        log_fault(
            "plant",
            plant.pk,
            day,
            "counted_forecasts",
            ValueError("Counted gate forecast is missing hours."),
        )
        return _ComputedGateSeries(
            None, {}, (), None, DayReason.INVALID_FORECAST_DATA, False, False
        )
    if figure.has_unknown_outage:
        usable = {
            bounds: value for bounds in expected_hours if (value := aggregated[bounds]) is not None
        }
        display = tuple((bounds[0], bounds[1], aggregated[bounds]) for bounds in expected_hours)
        return _ComputedGateSeries(
            None,
            usable,
            display,
            figure.committed_at,
            DayReason.OUTAGE_IMPACT_UNKNOWN,
            True,
            True,
        )
    if figure.energy_mwh is None or any(aggregated[bounds] is None for bounds in expected_hours):
        log_fault(
            "plant",
            plant.pk,
            day,
            "counted_forecasts",
            ValueError("Counted gate forecast is incomplete."),
        )
        return _ComputedGateSeries(
            None, {}, (), None, DayReason.INVALID_FORECAST_DATA, False, False
        )
    usable = {
        bounds: value for bounds in expected_hours if (value := aggregated[bounds]) is not None
    }
    display = tuple((bounds[0], bounds[1], aggregated[bounds]) for bounds in expected_hours)
    return _ComputedGateSeries(
        figure.energy_mwh,
        usable,
        display,
        figure.committed_at,
        None,
        False,
        True,
    )


def select_counted_gate_forecasts(
    plant: Plant,
    days: Sequence[date],
    now: datetime,
    *,
    has_incidents: bool | None = None,
) -> dict[date, DayCountedGates]:
    if not days:
        return {}
    unique_days = tuple(dict.fromkeys(days))
    gate_times: dict[tuple[date, MarketGate], tuple[datetime, datetime, datetime]] = {}
    day_bounds: dict[date, tuple[datetime, datetime]] = {}
    for day in unique_days:
        day_bounds[day] = local_day_bounds(day, MARKET_ZONE.key)
        for gate in MARKET_GATES:
            deadline = gate_deadline(day, gate)
            avail_limit = gate_availability_limit(day, gate)
            gate_times[(day, gate)] = (deadline, avail_limit, min(avail_limit, now))

    max_limit = max(effective for _, _, effective in gate_times.values())
    candidates_by_day = counted_gate_candidates(plant.pk, unique_days, max_limit)

    selected_issue_id: dict[tuple[date, MarketGate], int] = {}
    for day in unique_days:
        day_candidates = candidates_by_day.get(day, ())
        for gate in MARKET_GATES:
            _, _, limit = gate_times[(day, gate)]
            winner = next(
                (row for row in day_candidates if row.slot_at <= limit and row.issued_at <= limit),
                None,
            )
            if winner is not None:
                selected_issue_id[(day, gate)] = winner.pk

    winning_issue_ids = set(selected_issue_id.values())
    versions_by_issue: defaultdict[int, list[MethodIssueVersion]] = defaultdict(list)
    if winning_issue_ids:
        for ver in (
            MethodIssueVersion.objects.filter(
                plant_id=plant.pk,
                issue_id__in=winning_issue_ids,
                committed_at__lte=max_limit,
            )
            .only("id", "issue_id", "version_number", "committed_at")
            .order_by("issue_id", "-version_number")
        ):
            versions_by_issue[ver.issue_id].append(ver)

    selected_version_id: dict[tuple[date, MarketGate], int | None] = {}
    for key, issue_id in selected_issue_id.items():
        _, _, limit = gate_times[key]
        chosen_version = next(
            (row for row in versions_by_issue.get(issue_id, ()) if row.committed_at <= limit),
            None,
        )
        selected_version_id[key] = chosen_version.pk if chosen_version is not None else None

    overlay_windows = {
        key: (day_bounds[key[0]][0], day_bounds[key[0]][1], gate_times[key][2])
        for key in selected_issue_id
    }
    overlays_by_key = (
        overlay_records_by_limits(plant.pk, overlay_windows)
        if has_incidents is not False and overlay_windows
        else {}
    )
    has_any_gate_overlays = any(overlays_by_key.values())
    issues = comparison_issues_by_id(
        plant.pk, winning_issue_ids, with_overlay_fields=has_any_gate_overlays
    )
    winning_version_ids = {ver_id for ver_id in selected_version_id.values() if ver_id is not None}
    versions = versions_by_id(plant.pk, winning_version_ids) if winning_version_ids else {}

    series_cache: dict[tuple[date, int, int | None, tuple[int, ...], int], _ComputedGateSeries] = {}
    result: dict[date, DayCountedGates] = {}
    for day in unique_days:
        d_start, d_end = day_bounds[day]
        expected_hours = _expected_day_hours(d_start, d_end)
        built: dict[MarketGate, CountedGateFigure] = {}
        for gate in MARKET_GATES:
            key = (day, gate)
            gate_at, avail_limit, limit = gate_times[key]
            winner_id = selected_issue_id.get(key)
            if winner_id is None or winner_id not in issues:
                built[gate] = CountedGateFigure(
                    gate=gate,
                    gate_at=gate_at,
                    availability_limit_at=avail_limit,
                    reason=DayReason.FORECAST_NOT_AVAILABLE,
                )
                continue
            issue = issues[winner_id]
            ver_id = selected_version_id.get(key)
            version = versions.get(ver_id) if ver_id is not None else None
            gate_overlays = overlays_by_key.get(key, ())
            resolution = (
                15
                if _needs_quarter_overlay(plant, issue, version, gate_overlays, d_start, d_end)
                else 60
            )
            overlay_ids = tuple(row.revision_id for row in gate_overlays)
            cache_key = (
                day,
                issue.pk,
                version.pk if version is not None else None,
                overlay_ids,
                resolution,
            )
            computed = series_cache.get(cache_key)
            if computed is None:
                computed = _compute_gate_series(
                    plant,
                    day,
                    issue,
                    version,
                    gate_overlays,
                    limit=limit,
                    resolution_minutes=resolution,
                    expected_hours=expected_hours,
                )
                series_cache[cache_key] = computed
            if not computed.valid:
                built[gate] = CountedGateFigure(
                    gate=gate,
                    gate_at=gate_at,
                    availability_limit_at=avail_limit,
                    reason=computed.reason,
                )
                continue
            built[gate] = CountedGateFigure(
                gate=gate,
                gate_at=gate_at,
                availability_limit_at=avail_limit,
                issue_id=issue.pk,
                version_id=version.pk if version is not None else None,
                forecast_slot_at=issue.slot_at,
                forecast_issued_at=issue.issued_at,
                committed_at=computed.committed_at,
                overlay_revision_ids=overlay_ids,
                energy_mwh=computed.energy_mwh,
                hourly_mwh=computed.hourly_mwh,
                display_hours=computed.display_hours,
                reason=computed.reason,
                has_unknown_outage=computed.has_unknown_outage,
            )
        result[day] = DayCountedGates(sale=built["sale"], plan=built["plan"])
    return result
