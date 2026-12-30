from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime, timedelta
from math import fsum
from typing import Any, cast

from django.db.models import F, OuterRef, Q, QuerySet, Subquery
from django.utils import timezone

from pyracast.accounts.authorization import WorkspaceAccess, authorize
from pyracast.accounts.feed_tokens import FeedAuthError, FeedGrant, feed_grant_is_active
from pyracast.accounts.models import Tenant
from pyracast.db import read_snapshot
from pyracast.epias import TIMEZONE as MARKET_ZONE
from pyracast.errors import DomainError, ErrorCode
from pyracast.incidents.evidence import (
    IncidentEvidence,
    select_incidents_from_revisions,
    select_pinned_incidents_from_revisions,
)
from pyracast.incidents.models import IncidentRevision
from pyracast.local_time import local_day_bounds
from pyracast.metering.code_state import is_operator_hold
from pyracast.metering.models import EpiasConnection
from pyracast.method_forecasts.forecast_update_scope import due_call_keys
from pyracast.method_forecasts.other_figure import (
    current_outage_figure,
    forecast_under_outages,
)
from pyracast.method_forecasts.part_out import WHOLE_PLANT, DayWithoutLosses
from pyracast.plants.capacity import capacity_rows_subquery, with_latest_capacity
from pyracast.plants.day_overlays import answered_outages
from pyracast.plants.forecasting import stored_figure, stored_instant
from pyracast.plants.history import FORECAST_DAYS
from pyracast.plants.incident_forecasts import KnownOutages
from pyracast.plants.issue_choice import chosen_days
from pyracast.plants.issued_forecasts import (
    call_key_tuple,
    issue_at_current_basis,
    issue_at_current_location,
    issue_is_stale,
)
from pyracast.plants.method_outlook import (
    issued_day,
    overlay_method_figure,
    provisional_record_days,
    result_to_act_on,
)
from pyracast.plants.models import (
    ForecastUpdateState,
    ForecastUpdateStatus,
    MeasurementBasis,
    MethodIssue,
    MethodIssueOrigin,
    MethodIssueStatus,
    MethodIssueVersion,
    Plant,
    PlantConfiguration,
    eligible_update_plant,
)
from pyracast.plants.portfolio_types import (
    PortfolioDay,
    PortfolioForecastStatus,
    PortfolioHourValue,
    PortfolioOutageDetail,
    PortfolioOutageStatus,
    PortfolioPlantForecast,
)
from pyracast.plants.regime import with_latest_regime
from pyracast.plants.report_identity import clean_label
from pyracast.regions.delivery import last_delivered_day
from pyracast.solar import daylight_window
from pyracast.stored_data import DamagedStoredDataError, decoding, log_fault

PORTFOLIO_SCHEMA_VERSION = "2"
_HOUR = timedelta(hours=1)
_ACTIVE_UPDATE_STATUSES = frozenset({ForecastUpdateStatus.PENDING, ForecastUpdateStatus.RUNNING})
_FAILED_UPDATE_STATUSES = frozenset(
    {
        ForecastUpdateStatus.FAILED,
        ForecastUpdateStatus.REFUSED,
        ForecastUpdateStatus.RETRY,
        "unassessable",
    }
)


def default_portfolio_date(now: datetime) -> date:
    return now.astimezone(MARKET_ZONE).date() + timedelta(days=1)


def _verified_eic(plant: Plant) -> str:
    try:
        connection = plant.epiasconnection
    except EpiasConnection.DoesNotExist:
        return ""
    if not connection.enabled and not is_operator_hold(connection):
        return ""
    return connection.eic


def _display_names(plants: Sequence[Plant]) -> dict[int, str]:
    base_labels = {
        plant.pk: clean_label(plant.name, fallback=f"Plant #{plant.region_id}") for plant in plants
    }
    counts: dict[str, int] = defaultdict(int)
    for label in base_labels.values():
        counts[label.casefold()] += 1
    candidates = {
        plant.pk: (
            f"{base_labels[plant.pk]} (#{plant.region_id})"
            if counts[base_labels[plant.pk].casefold()] > 1
            else base_labels[plant.pk]
        )
        for plant in plants
    }
    final_counts: dict[str, int] = defaultdict(int)
    for label in candidates.values():
        final_counts[label.casefold()] += 1
    resolved: dict[int, str] = {}
    used: set[str] = set()
    for plant in plants:
        label = candidates[plant.pk]
        if final_counts[label.casefold()] > 1 or label.casefold() in used:
            label = f"{base_labels[plant.pk]} (#{plant.pk})"
            if label.casefold() in used:
                label = f"{base_labels[plant.pk]} [#{plant.pk}]"
        used.add(label.casefold())
        resolved[plant.pk] = label
    return resolved


def _batch_issues(
    plant_ids: Sequence[int],
    target_date: date,
    now: datetime,
) -> dict[int, MethodIssue]:
    if not plant_ids:
        return {}
    queryset = (
        MethodIssue.objects.customer_visible()
        .filter(
            issue_at_current_basis(),
            issue_at_current_location(),
            plant_id__in=plant_ids,
            origin=MethodIssueOrigin.LIVE,
            status=MethodIssueStatus.ISSUED,
            mode="paid",
            issued_at__lte=now,
            target_date=target_date,
        )
        .select_related("configuration", "capacity")
        .annotate(pinned_rows=capacity_rows_subquery(OuterRef("capacity_id")))
    )
    ordered = queryset.order_by(
        "plant_id", "-reference_at", "-slot_at", "-issued_at", "-pk"
    ).distinct("plant_id")
    return {issue.plant_id: issue for issue in ordered}


def _batch_versions(issue_ids: Sequence[int], now: datetime) -> dict[int, MethodIssueVersion]:
    if not issue_ids:
        return {}
    rows = (
        MethodIssueVersion.objects.filter(issue_id__in=issue_ids, committed_at__lte=now)
        .annotate(pinned_rows=capacity_rows_subquery(OuterRef("capacity_id")))
        .order_by("issue_id", "-version_number")
        .distinct("issue_id")
    )
    return {row.issue_id: row for row in rows}


def _batch_revisions(
    plant_ids: Sequence[int], start: datetime, now: datetime
) -> dict[int, dict[int, tuple[IncidentRevision, ...]]]:
    if not plant_ids:
        return {}
    known = Q(created_at__lte=now)
    latest = (
        IncidentRevision.objects.filter(known, incident_id=OuterRef("incident_id"))
        .order_by("-revision")
        .values("pk")[:1]
    )
    retired = Q(revision=F("incident__revision")) & (
        Q(incident__cancelled_at__isnull=False) | Q(incident__ends_at__lte=start)
    )
    rows = (
        IncidentRevision.objects.filter(
            known,
            incident__plant_id__in=plant_ids,
            pk=Subquery(latest),
        )
        .exclude(retired)
        .select_related("incident")
        .order_by("incident__plant_id", "incident_id")
    )
    grouped: dict[int, dict[int, tuple[IncidentRevision, ...]]] = defaultdict(dict)
    for row in rows:
        grouped[row.incident.plant_id][row.incident_id] = (row,)
    return dict(grouped)


def _source_counted_ids(source: MethodIssue | MethodIssueVersion) -> list[int]:
    whole = source.stages.get("whole_plant") if isinstance(source.stages, dict) else None
    if whole is not None:
        return []
    if isinstance(source, MethodIssueVersion):
        raw: object = source.incident_revision_ids
    else:
        raw = (
            source.inputs.get("incident_revision_ids") if isinstance(source.inputs, dict) else None
        )
    return [key for key in raw if isinstance(key, int)] if isinstance(raw, list) else []


def _step_bounds(steps: object) -> tuple[datetime, datetime] | None:
    if not isinstance(steps, list) or not steps:
        return None
    try:
        start = stored_instant(steps[0]["start"])
        end = stored_instant(steps[-1]["end"])
    except LookupError, TypeError, ValueError, OverflowError:
        return None
    return (start, end) if start < end else None


def _batch_counted_losses(
    sources_by_plant: Sequence[tuple[int, MethodIssue | MethodIssueVersion]],
) -> None:
    held: list[tuple[int, MethodIssue | MethodIssueVersion, list[int]]] = []
    for plant_id, source in sources_by_plant:
        if hasattr(source, "counted_losses"):
            continue
        ids = _source_counted_ids(source)
        if not ids:
            vars(source)["counted_losses"] = ()
            continue
        held.append((plant_id, source, ids))
    if not held:
        return
    plant_ids = {plant_id for plant_id, _, _ in held}
    revision_ids = {rev_id for _, _, ids in held for rev_id in ids}
    revisions_by_plant: dict[int, dict[int, IncidentRevision]] = defaultdict(dict)
    for rev in IncidentRevision.objects.filter(
        incident__plant_id__in=plant_ids, pk__in=revision_ids
    ).select_related("incident"):
        revisions_by_plant[rev.incident.plant_id][rev.pk] = rev
    for plant_id, source, ids in held:
        bounds = _step_bounds(source.steps)
        vars(source)["counted_losses"] = (
            ()
            if bounds is None
            else select_pinned_incidents_from_revisions(
                revisions_by_plant.get(plant_id, {}), ids, bounds[0], bounds[1]
            )
        )


def _batch_update_states(
    issues_by_plant: Mapping[int, MethodIssue],
) -> dict[tuple[int, datetime, datetime, str], str]:
    if not issues_by_plant:
        return {}
    plant_ids = list(issues_by_plant)
    slot_ats = {issue.slot_at for issue in issues_by_plant.values()}
    rows = ForecastUpdateState.objects.filter(plant_id__in=plant_ids, slot_at__in=slot_ats).only(
        "plant_id", "reference_at", "slot_at", "call_scope", "status"
    )
    return {
        (row.plant_id, row.reference_at, row.slot_at, row.call_scope): row.status for row in rows
    }


def _daylight_hours_from_windows(
    day_start: datetime,
    day_end: datetime,
    windows: Sequence[Mapping[str, Any]],
) -> tuple[datetime, ...]:
    parsed_windows = [
        (
            datetime.fromisoformat(str(window["start"])).astimezone(UTC),
            datetime.fromisoformat(str(window["end"])).astimezone(UTC),
        )
        for window in windows
    ]
    if not parsed_windows:
        return ()
    hours: list[datetime] = []
    cursor = day_start.astimezone(UTC)
    end_utc = day_end.astimezone(UTC)
    while cursor < end_utc:
        nxt = cursor + _HOUR
        if any(cursor < w_end and nxt > w_start for w_start, w_end in parsed_windows):
            hours.append(cursor)
        cursor = nxt
    return tuple(hours)


def _solar_daylight_hours(target_date: date, config: PlantConfiguration) -> tuple[datetime, ...]:
    day_start, day_end = local_day_bounds(target_date, config.timezone)
    window = daylight_window(target_date, config.timezone, config.latitude, config.longitude)
    if window.status == "polar_night" or not window.windows:
        return ()
    hours: list[datetime] = []
    cursor = day_start.astimezone(UTC)
    end_utc = day_end.astimezone(UTC)
    while cursor < end_utc:
        nxt = cursor + _HOUR
        if any(cursor < w_end and nxt > w_start for w_start, w_end in window.windows):
            hours.append(cursor)
        cursor = nxt
    return tuple(hours)


def _parse_hourly_energy(
    result: Mapping[str, Any],
) -> tuple[dict[datetime, tuple[datetime, float | None]], set[datetime]]:
    parsed: dict[datetime, tuple[datetime, float | None]] = {}
    invalid: set[datetime] = set()
    for row in cast(Sequence[Mapping[str, Any]], result.get("intervals") or ()):
        start = datetime.fromisoformat(str(row["start"])).astimezone(UTC)
        end = datetime.fromisoformat(str(row["end"])).astimezone(UTC)
        if start in parsed or end - start != _HOUR or row.get("complete") is False:
            invalid.add(start)
            parsed[start] = (end, None)
            continue
        parsed[start] = (end, stored_figure(row.get("energy_mwh")))
    return parsed, invalid


def _without_outage_baseline(
    issue: MethodIssue,
    version: MethodIssueVersion | None,
    stored: Mapping[str, Any],
    hourly_steps: tuple[Any, ...],
    known: KnownOutages,
    now: datetime,
) -> Mapping[str, Any] | None:
    if not known.stops and not known.losses:
        return stored
    source = version or issue
    try:
        with decoding("method_issue", issue.pk):
            stages = (
                {WHOLE_PLANT: source.whole_plant}
                if hasattr(source, "whole_plant")
                else source.stages
            )
            recorded_day = DayWithoutLosses.recorded(stages)
    except DamagedStoredDataError:
        recorded_day = None
    if recorded_day is not None:
        return forecast_under_outages(
            issue,
            version,
            losses=(),
            stops=(),
            resolution_minutes=60,
            now=now,
            day=recorded_day,
            stored=(stored, hourly_steps),
        )
    # Without DayWithoutLosses stages we can only trust `stored` as the clean baseline when
    # there are no partial losses already baked into the issue.
    if not known.losses:
        return stored
    return None


def _classify_outage_status(
    known: KnownOutages, scenario: Mapping[str, Any] | None = None
) -> PortfolioOutageStatus:
    if (scenario is not None and scenario.get("status") == "unknown_impact") or any(
        row.effect_unknown for row in known.stops
    ):
        return PortfolioOutageStatus.UNKNOWN_IMPACT
    if any(row.stops_plant for row in known.stops):
        return PortfolioOutageStatus.STOPPED
    if known.losses:
        return PortfolioOutageStatus.LIMITED
    return PortfolioOutageStatus.NONE


def _outage_details(
    plant_id: int, plant_label: str, known: KnownOutages
) -> tuple[PortfolioOutageDetail, ...]:
    items = (*known.stops, *(known.losses or ()))
    ordered = sorted(items, key=lambda row: (row.starts_at, row.incident_id))
    return tuple(
        PortfolioOutageDetail(
            plant_id=plant_id,
            plant_label=plant_label,
            starts_at=row.starts_at,
            ends_at=row.ends_at,
            effect=row.effect,
            grid_limit_mw=row.grid_limit_mw,
            available_dc_mw=row.available_dc_mw,
        )
        for row in ordered
    )


def _known_outages_for_day(
    revisions: Mapping[int, tuple[IncidentRevision, ...]],
    day_start: datetime,
    day_end: datetime,
    now: datetime,
) -> KnownOutages:
    selected = select_incidents_from_revisions(revisions, day_start, day_end, now)
    stops: list[IncidentEvidence] = []
    losses: list[IncidentEvidence] = []
    for row in selected:
        (stops if row.stops_plant or row.effect_unknown else losses).append(row)
    return KnownOutages(
        tuple(stops),
        tuple(losses),
        tuple(row for row in (*stops, *losses) if row.kind == "grid"),
    )


def _missing_plant_forecast(
    plant: Plant,
    *,
    display_name: str,
    eic: str,
    basis: MeasurementBasis,
    target_date: date,
    config: PlantConfiguration,
    outage_status: PortfolioOutageStatus,
    outage_details: tuple[PortfolioOutageDetail, ...],
) -> PortfolioPlantForecast:
    return PortfolioPlantForecast(
        plant_id=plant.pk,
        region_id=plant.region_id,
        name=plant.name,
        display_name=display_name,
        eic=eic,
        measurement_basis=basis,
        status=PortfolioForecastStatus.MISSING,
        outage_status=outage_status,
        provisional=False,
        issued_at=None,
        daylight_hours=_solar_daylight_hours(target_date, config),
        hours={},
        daily_forecast_mwh=None,
        daily_outage_impact_mwh=None,
        known_outage_impact_mwh=None,
        active_outages=outage_details,
        issue_id=None,
        version_id=None,
    )


def _resolve_update_status(
    plant: Plant,
    issue: MethodIssue,
    *,
    is_past: bool,
    withheld: bool,
    update_states: Mapping[tuple[int, datetime, datetime, str], str],
    due_by_plant: Mapping[int, Mapping[tuple[datetime, datetime, str], str]],
) -> PortfolioForecastStatus | None:
    if is_past:
        return PortfolioForecastStatus.UPDATING if withheld else None
    call_key = call_key_tuple(issue, cast(PlantConfiguration, issue.configuration).timezone)
    status = (
        due_by_plant[plant.pk].get(call_key)
        if plant.pk in due_by_plant
        else update_states.get((plant.pk, *call_key))
    )
    if withheld or status in _ACTIVE_UPDATE_STATUSES:
        return PortfolioForecastStatus.UPDATING
    if status in _FAILED_UPDATE_STATUSES:
        return PortfolioForecastStatus.UPDATE_FAILED
    return None


def _build_plant_forecast(
    plant: Plant,
    *,
    display_name: str,
    target_date: date,
    now: datetime,
    is_past: bool,
    issue: MethodIssue | None,
    version: MethodIssueVersion | None,
    known: KnownOutages | None,
    damaged: bool,
    update_states: Mapping[tuple[int, datetime, datetime, str], str],
    due_by_plant: Mapping[int, Mapping[tuple[datetime, datetime, str], str]],
) -> PortfolioPlantForecast:
    config = cast(PlantConfiguration, plant.current_configuration)
    basis = MeasurementBasis(config.measurement_basis)
    eic = _verified_eic(plant)
    day_start, day_end = local_day_bounds(target_date, config.timezone)
    if damaged or known is None:
        return _missing_plant_forecast(
            plant,
            display_name=display_name,
            eic=eic,
            basis=basis,
            target_date=target_date,
            config=config,
            outage_status=PortfolioOutageStatus.UNKNOWN_IMPACT,
            outage_details=(),
        )
    outage_details = _outage_details(plant.pk, display_name, known)
    if issue is None:
        return _missing_plant_forecast(
            plant,
            display_name=display_name,
            eic=eic,
            basis=basis,
            target_date=target_date,
            config=config,
            outage_status=_classify_outage_status(known),
            outage_details=outage_details,
        )

    try:
        stored, public_issue, hourly_steps = issued_day(issue, version, 60)
        result, _, scenario = overlay_method_figure(
            plant,
            issue,
            60,
            now,
            overlays=known.stops,
            version=version,
            replay=current_outage_figure,
            losses=known.losses,
        )
        baseline = _without_outage_baseline(issue, version, stored, hourly_steps, known, now)
    except DamagedStoredDataError as damage:
        log_fault("plant", plant.pk, target_date, "portfolio", damage)
        return _missing_plant_forecast(
            plant,
            display_name=display_name,
            eic=eic,
            basis=basis,
            target_date=target_date,
            config=config,
            outage_status=_classify_outage_status(known),
            outage_details=outage_details,
        )

    acted = result_to_act_on(result, scenario)
    outage_status = _classify_outage_status(known, scenario)
    daylight_block = cast(Mapping[str, Any], acted.get("daylight") or {})
    daylight_hours = _daylight_hours_from_windows(
        day_start,
        day_end,
        cast(Sequence[Mapping[str, Any]], daylight_block.get("windows") or ()),
    )
    if not daylight_hours:
        daylight_hours = _solar_daylight_hours(target_date, config)

    effective_map, invalid_effective = _parse_hourly_energy(acted)
    baseline_map, invalid_baseline = (
        _parse_hourly_energy(baseline) if baseline is not None else ({}, set())
    )

    hours: dict[datetime, PortfolioHourValue] = {}
    daylight_values: list[float] = []
    impact_values: list[float] = []
    has_missing_daylight = False
    has_unknown_impact = False
    for start_utc in daylight_hours:
        eff_pair = effective_map.get(start_utc)
        end_utc = eff_pair[0] if eff_pair is not None else start_utc + _HOUR
        eff_mwh = None if start_utc in invalid_effective or eff_pair is None else eff_pair[1]
        base_pair = baseline_map.get(start_utc)
        base_mwh = None if start_utc in invalid_baseline or base_pair is None else base_pair[1]
        hour_known = known.during(start_utc, end_utc)
        hour_outage_status = _classify_outage_status(hour_known)
        if eff_mwh is None:
            has_missing_daylight = True
            impact_mwh: float | None = None
            if hour_outage_status is not PortfolioOutageStatus.NONE:
                has_unknown_impact = True
        else:
            daylight_values.append(eff_mwh)
            if hour_outage_status is PortfolioOutageStatus.NONE:
                impact_mwh = 0.0
            elif hour_outage_status is PortfolioOutageStatus.UNKNOWN_IMPACT or base_mwh is None:
                impact_mwh = None
                has_unknown_impact = True
            else:
                impact_mwh = max(0.0, base_mwh - eff_mwh)
                impact_values.append(impact_mwh)
        hours[start_utc] = PortfolioHourValue(
            start_utc=start_utc,
            end_utc=end_utc,
            forecast_mwh=eff_mwh,
            without_outage_mwh=base_mwh,
            outage_impact_mwh=impact_mwh,
            outage_status=hour_outage_status,
        )

    flags = set(cast(Sequence[str], acted.get("quality_flags") or ()))
    daylight_complete = bool(daylight_block.get("complete", False))
    update_status = _resolve_update_status(
        plant,
        issue,
        is_past=is_past,
        withheld="outage_update_pending" in flags,
        update_states=update_states,
        due_by_plant=due_by_plant,
    )
    if update_status is not None:
        status = update_status
    elif not is_past and issue_is_stale(issue, now):
        status = PortfolioForecastStatus.STALE
    elif has_missing_daylight or not daylight_complete:
        status = PortfolioForecastStatus.INCOMPLETE
    else:
        status = PortfolioForecastStatus.READY

    daily_forecast = (
        None
        if has_missing_daylight or not daylight_complete or not daylight_hours
        else fsum(daylight_values)
    )
    if outage_status is PortfolioOutageStatus.NONE:
        daily_impact: float | None = 0.0
        known_impact: float | None = 0.0
    elif outage_status is PortfolioOutageStatus.UNKNOWN_IMPACT or has_unknown_impact:
        daily_impact = None
        known_impact = fsum(impact_values) if impact_values else None
    else:
        daily_impact = fsum(impact_values) if impact_values else 0.0
        known_impact = daily_impact

    issued_at = version.committed_at if version is not None else public_issue.issued_at
    provisional = provisional_record_days(issue, version) is not None
    return PortfolioPlantForecast(
        plant_id=plant.pk,
        region_id=plant.region_id,
        name=plant.name,
        display_name=display_name,
        eic=eic,
        measurement_basis=basis,
        status=status,
        outage_status=outage_status,
        provisional=provisional,
        issued_at=issued_at,
        daylight_hours=daylight_hours,
        hours=hours,
        daily_forecast_mwh=daily_forecast,
        daily_outage_impact_mwh=daily_impact,
        known_outage_impact_mwh=known_impact,
        active_outages=outage_details,
        issue_id=issue.pk,
        version_id=None if version is None else version.pk,
    )


def _exact_float(value: float | None) -> str | None:
    return None if value is None else repr(value + 0.0)


def _data_fingerprint(
    tenant_id: int,
    workspace_name: str,
    delivery_date: date,
    plants: Sequence[PortfolioPlantForecast],
) -> str:
    payload = {
        "schema": PORTFOLIO_SCHEMA_VERSION,
        "tenant_id": tenant_id,
        "workspace_name": workspace_name,
        "delivery_date": delivery_date.isoformat(),
        "plants": [
            {
                "id": plant.plant_id,
                "name": plant.display_name,
                "eic": plant.eic,
                "basis": plant.measurement_basis.value,
                "status": plant.status.value,
                "outage": plant.outage_status.value,
                "provisional": plant.provisional,
                "issue_id": plant.issue_id,
                "version_id": plant.version_id,
                "issued_at": plant.issued_at.isoformat() if plant.issued_at else None,
                "daily_forecast_mwh": _exact_float(plant.daily_forecast_mwh),
                "daily_outage_impact_mwh": _exact_float(plant.daily_outage_impact_mwh),
                "known_outage_impact_mwh": _exact_float(plant.known_outage_impact_mwh),
                "hours": [
                    [
                        start.isoformat(),
                        None
                        if (hour := plant.hours.get(start)) is None
                        else _exact_float(hour.forecast_mwh),
                        None
                        if (hour := plant.hours.get(start)) is None
                        else hour.outage_status.value,
                        None
                        if (hour := plant.hours.get(start)) is None
                        else _exact_float(hour.outage_impact_mwh),
                    ]
                    for start in plant.daylight_hours
                ],
                "outages": [
                    [
                        o.starts_at.isoformat(),
                        o.ends_at.isoformat() if o.ends_at else None,
                        o.effect,
                        _exact_float(o.grid_limit_mw),
                        _exact_float(o.available_dc_mw),
                    ]
                    for o in plant.active_outages
                ],
            }
            for plant in plants
        ],
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def portfolio_http_etag(portfolio: PortfolioDay, *, fmt: str, language: str | None) -> str:
    if fmt == "xlsx":
        fmt = "xlsx-archive" if portfolio.archived_weather else "xlsx-realtime"
    tag_input = f"{portfolio.etag}:{fmt}:{language or ''}".encode()
    return f'W/"{hashlib.sha256(tag_input).hexdigest()[:32]}"'


def _load_past_snapshot(
    eligible: Sequence[Plant],
    delivery_date: date,
    moment_now: datetime,
) -> tuple[
    dict[int, MethodIssue],
    dict[int, MethodIssueVersion],
    dict[int, KnownOutages],
    set[int],
]:
    issues_by_plant: dict[int, MethodIssue] = {}
    versions_by_issue: dict[int, MethodIssueVersion] = {}
    known_by_plant: dict[int, KnownOutages] = {}
    damaged_plants: set[int] = set()
    for plant in eligible:
        try:
            picked = chosen_days(
                plant,
                delivery_date,
                delivery_date,
                now=moment_now,
                mode="auto",
                replay=current_outage_figure,
            )[delivery_date]
        except DamagedStoredDataError as damage:
            log_fault("plant", plant.pk, delivery_date, "portfolio", damage)
            damaged_plants.add(plant.pk)
            continue
        known_by_plant[plant.pk] = picked.known
        if picked.issue is not None:
            issues_by_plant[plant.pk] = picked.issue
            if picked.version is not None:
                versions_by_issue[picked.issue.pk] = picked.version
    _batch_counted_losses(
        [
            (plant_id, versions_by_issue.get(issue.pk) or issue)
            for plant_id, issue in issues_by_plant.items()
        ]
    )
    return issues_by_plant, versions_by_issue, known_by_plant, damaged_plants


def _load_live_snapshot(
    eligible: Sequence[Plant],
    delivery_date: date,
    moment_now: datetime,
) -> tuple[
    dict[int, MethodIssue],
    dict[int, MethodIssueVersion],
    dict[int, KnownOutages],
    set[int],
    dict[tuple[int, datetime, datetime, str], str],
    dict[int, Mapping[tuple[datetime, datetime, str], str]],
]:
    plant_ids = [plant.pk for plant in eligible]
    issues_by_plant = _batch_issues(plant_ids, delivery_date, moment_now)
    versions_by_issue = _batch_versions(
        [issue.pk for issue in issues_by_plant.values()], moment_now
    )
    _batch_counted_losses(
        [
            (plant_id, versions_by_issue.get(issue.pk) or issue)
            for plant_id, issue in issues_by_plant.items()
        ]
    )
    min_day_start = (
        min(
            local_day_bounds(
                delivery_date, cast(PlantConfiguration, p.current_configuration).timezone
            )[0]
            for p in eligible
        )
        if eligible
        else local_day_bounds(delivery_date, MARKET_ZONE.key)[0]
    )
    revisions_by_plant = _batch_revisions(plant_ids, min_day_start, moment_now)
    known_by_plant: dict[int, KnownOutages] = {}
    damaged_plants: set[int] = set()
    for plant in eligible:
        config = cast(PlantConfiguration, plant.current_configuration)
        day_start, day_end = local_day_bounds(delivery_date, config.timezone)
        try:
            known = _known_outages_for_day(
                revisions_by_plant.get(plant.pk, {}), day_start, day_end, moment_now
            )
            if any(row.planned and row.overlaps(day_start, moment_now) for row in known.stops):
                known = answered_outages(plant, known, moment_now, {})
        except DamagedStoredDataError as damage:
            log_fault("plant", plant.pk, delivery_date, "portfolio", damage)
            damaged_plants.add(plant.pk)
            continue
        known_by_plant[plant.pk] = known
    update_states = _batch_update_states(issues_by_plant)
    due_by_plant: dict[int, Mapping[tuple[datetime, datetime, str], str]] = {}
    for plant in eligible:
        if (
            plant.pk not in damaged_plants
            and plant.pk in issues_by_plant
            and plant.forecast_updates_dirty_since is not None
        ):
            try:
                due_by_plant[plant.pk] = cast(
                    Mapping[tuple[datetime, datetime, str], str],
                    due_call_keys(plant, moment_now, target_dates=(delivery_date,)),
                )
            except DamagedStoredDataError as damage:
                log_fault("plant", plant.pk, delivery_date, "portfolio", damage)
                damaged_plants.add(plant.pk)
    return (
        issues_by_plant,
        versions_by_issue,
        known_by_plant,
        damaged_plants,
        update_states,
        due_by_plant,
    )


def load_portfolio_day(
    access: WorkspaceAccess | FeedGrant,
    tenant_id: int,
    *,
    target_date: date | None = None,
    now: datetime | None = None,
) -> PortfolioDay:
    """Load the approved, active portfolio forecast for `tenant_id` in one read snapshot."""
    moment_now = timezone.now() if now is None else now
    today_market = moment_now.astimezone(MARKET_ZONE).date()
    delivery_date = default_portfolio_date(moment_now) if target_date is None else target_date
    if (delivery_date - today_market).days not in FORECAST_DAYS:
        raise DomainError(ErrorCode.DATE_OUT_OF_RANGE)
    is_past = delivery_date < today_market

    with read_snapshot():
        if isinstance(access, FeedGrant):
            if access.tenant_id != tenant_id or not feed_grant_is_active(access, moment_now):
                raise FeedAuthError(ErrorCode.FEED_AUTH_INVALID)
        else:
            authorize(access, tenant_id)

        tenant_name = (
            Tenant.objects.filter(pk=tenant_id).values_list("name", flat=True).first() or ""
        )
        plant_qs: QuerySet[Plant] = (
            Plant.objects.filter(
                eligible_update_plant(),
                Q(region__tenant_id=tenant_id),
            )
            .select_related("region__tenant", "current_configuration", "epiasconnection")
            .order_by("id")
        )
        plant_qs = with_latest_capacity(plant_qs)
        if is_past:
            plant_qs = with_latest_regime(plant_qs)
        raw_plants = list(plant_qs)
        eligible = [
            plant
            for plant in raw_plants
            if (last_day := last_delivered_day(plant.region)) is None or delivery_date <= last_day
        ]

        update_states: dict[tuple[int, datetime, datetime, str], str] = {}
        due_by_plant: dict[int, Mapping[tuple[datetime, datetime, str], str]] = {}
        if is_past:
            issues_by_plant, versions_by_issue, known_by_plant, damaged_plants = (
                _load_past_snapshot(eligible, delivery_date, moment_now)
            )
        else:
            (
                issues_by_plant,
                versions_by_issue,
                known_by_plant,
                damaged_plants,
                update_states,
                due_by_plant,
            ) = _load_live_snapshot(eligible, delivery_date, moment_now)

    names = _display_names(eligible)
    forecasts = tuple(
        _build_plant_forecast(
            plant,
            display_name=names[plant.pk],
            target_date=delivery_date,
            now=moment_now,
            is_past=is_past,
            issue=issues_by_plant.get(plant.pk),
            version=(
                versions_by_issue.get(issue.pk)
                if (issue := issues_by_plant.get(plant.pk)) is not None
                else None
            ),
            known=known_by_plant.get(plant.pk),
            damaged=plant.pk in damaged_plants,
            update_states=update_states,
            due_by_plant=due_by_plant,
        )
        for plant in eligible
    )
    all_daylight = tuple(sorted({hour for plant in forecasts for hour in plant.daylight_hours}))
    issued_times = [plant.issued_at for plant in forecasts if plant.issued_at is not None]
    latest_issued = max(issued_times) if issued_times else None
    etag = _data_fingerprint(tenant_id, tenant_name, delivery_date, forecasts)
    return PortfolioDay(
        tenant_id=tenant_id,
        workspace_name=tenant_name,
        delivery_date=delivery_date,
        timezone=MARKET_ZONE.key,
        prepared_at=moment_now,
        plants=forecasts,
        daylight_hours=all_daylight,
        latest_issued_at=latest_issued,
        etag=etag,
    )
