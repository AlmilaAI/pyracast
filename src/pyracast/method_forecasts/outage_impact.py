import logging
from collections.abc import Mapping
from datetime import UTC, date, datetime, timedelta
from math import fsum, isfinite
from typing import Any, cast
from zoneinfo import ZoneInfo

from pyracast.incidents.acknowledgements import ImpactEstimate, ImpactInputs
from pyracast.incidents.capacity_in_service import partial_outages
from pyracast.incidents.evidence import IncidentEvidence
from pyracast.incidents.models import IncidentRevision, OutageEffect, PlantIncident
from pyracast.local_time import local_day_bounds
from pyracast.method_forecasts.other_figure import strict_forecast_under_outages
from pyracast.method_forecasts.part_out import DayWithoutLosses
from pyracast.plants.capacity import Row, capacity_rows, in_force, latest_capacity
from pyracast.plants.forecasting import stored_figure
from pyracast.plants.incident_forecasts import KnownOutages, known_outages
from pyracast.plants.incident_policy import for_meter
from pyracast.plants.issue_choice import (
    current_forward_days,
    forward_issues_with_version,
)
from pyracast.plants.issued_forecasts import capacity_for_source
from pyracast.plants.method_outlook import issued_day
from pyracast.plants.models import MethodIssue, MethodIssueVersion, Plant, PlantConfiguration
from pyracast.stored_data import DamagedStoredDataError, decoding

logger = logging.getLogger(__name__)
_HOUR = timedelta(hours=1)
_ZERO = timedelta()
_NEGATIVE_TOLERANCE_MWH = -1e-6
_ZERO_TOLERANCE_MWH = 1e-9


def _covered_local_days(starts_at: datetime, ends_at: datetime, zone: ZoneInfo) -> tuple[date, ...]:
    first = starts_at.astimezone(zone).date()
    last = (ends_at - timedelta(microseconds=1)).astimezone(zone).date()
    return tuple(first + timedelta(days=offset) for offset in range((last - first).days + 1))


def _target_revision_id(incident: PlantIncident) -> int:
    return int(
        IncidentRevision.objects.values_list("pk", flat=True).get(
            incident_id=incident.pk, revision=incident.revision
        )
    )


def _overlapping_revision_ids(known: KnownOutages) -> tuple[int, ...]:
    return tuple(sorted({row.revision_id for row in (*known.stops, *(known.losses or ()))}))


def read_impact_inputs(plant: Plant, incident: PlantIncident, as_of: datetime) -> ImpactInputs:
    """Lightweight read of the revision-pinned inputs for lock-time validation."""
    target_rev_id = _target_revision_id(incident)
    config = plant.current_configuration
    cap = latest_capacity(plant.pk, as_of=as_of)
    config_id = None if config is None else config.pk
    cap_id = None if cap is None else cap.pk
    ends_at = incident.ends_at
    if (
        incident.cancelled_at is not None
        or ends_at is None
        or incident.effect == OutageEffect.UNKNOWN
        or config is None
        or cap is None
    ):
        return ImpactInputs(target_rev_id, config_id, cap_id, (), ())
    zone = ZoneInfo(plant.region.timezone)
    days = _covered_local_days(incident.starts_at, ends_at, zone)
    issues = list(
        forward_issues_with_version(plant.pk, days[0], days[-1], known_by=as_of)
        .select_related(None)
        .only("pk")
    )
    issue_versions = tuple(
        sorted(
            (
                row.pk,
                None if (vid := getattr(row, "latest_version_id", None)) is None else int(vid),
            )
            for row in issues
        )
    )
    range_start = local_day_bounds(days[0], zone.key)[0]
    range_end = local_day_bounds(days[-1], zone.key)[1]
    known = known_outages(plant.pk, range_start, range_end, as_of)
    return ImpactInputs(
        target_rev_id,
        config_id,
        cap_id,
        issue_versions,
        _overlapping_revision_ids(known),
    )


def _resolution_for_day(
    starts_at: datetime,
    ends_at: datetime,
    day_start: datetime,
    day_end: datetime,
    payloads: Mapping[str, Any],
) -> int | None:
    if "60" not in payloads:
        return None
    start_utc, end_utc = day_start.astimezone(UTC), day_end.astimezone(UTC)
    for boundary in (starts_at, ends_at):
        moment = boundary.astimezone(UTC)
        if start_utc < moment < end_utc and (moment - start_utc) % _HOUR != _ZERO:
            return 15 if "15" in payloads else None
    return 60


def _capacity_matches(
    issue: MethodIssue,
    version: MethodIssueVersion | None,
    latest_rows: tuple[Row, ...],
    day: date,
) -> bool:
    pinned = capacity_for_source(issue, version)
    latest = in_force(latest_rows, day)
    return latest is not None and (
        pinned.limits,
        pinned.arrays,
        pinned.stations,
        pinned.inverter_station_count,
    ) == (
        latest.limits,
        latest.arrays,
        latest.stations,
        latest.inverter_station_count,
    )


def _interval_deltas(
    without_result: Mapping[str, Any],
    with_result: Mapping[str, Any],
) -> list[float] | None:
    without_rows = without_result["intervals"]
    with_rows = with_result["intervals"]
    if len(without_rows) != len(with_rows):
        return None
    deltas: list[float] = []
    for wo_row, w_row in zip(without_rows, with_rows, strict=True):
        if (
            wo_row.get("start") != w_row.get("start")
            or wo_row.get("end") != w_row.get("end")
            or wo_row.get("complete") is not True
            or w_row.get("complete") is not True
        ):
            return None
        wo_energy = stored_figure(wo_row.get("energy_mwh"))
        w_energy = stored_figure(w_row.get("energy_mwh"))
        if wo_energy is None or w_energy is None or wo_energy < 0.0 or w_energy < 0.0:
            return None
        deltas.append(wo_energy - w_energy)
    return deltas


def _day_impact_deltas(
    issue: MethodIssue,
    version: MethodIssueVersion | None,
    incident: PlantIncident,
    ends_at: datetime,
    day: date,
    day_known: KnownOutages,
    config: PlantConfiguration,
    latest_rows: tuple[Row, ...],
    as_of: datetime,
    zone_key: str,
) -> list[float] | None:
    source = version or issue
    payloads = cast(Mapping[str, Any], source.payloads)
    day_start, day_end = local_day_bounds(day, zone_key)
    resolution = _resolution_for_day(incident.starts_at, ends_at, day_start, day_end, payloads)
    if resolution is None:
        return None
    with_stops = tuple(row for row in day_known.stops if row.stops_plant)
    without_stops = tuple(row for row in with_stops if row.incident_id != incident.pk)
    with_loss_ev = tuple(day_known.losses or ())
    without_loss_ev = tuple(row for row in with_loss_ev if row.incident_id != incident.pk)
    with_losses = for_meter(partial_outages(with_loss_ev), config.measurement_basis)
    without_losses = for_meter(partial_outages(without_loss_ev), config.measurement_basis)
    try:
        with decoding("method_issue", issue.pk):
            day_without_losses = DayWithoutLosses.recorded(source.stages)
        base_result, _, base_steps = issued_day(issue, version, resolution)
        if (with_losses or without_losses) and (
            day_without_losses is None or not _capacity_matches(issue, version, latest_rows, day)
        ):
            return None
        stored = (base_result, base_steps)
        with_result = strict_forecast_under_outages(
            issue,
            version,
            losses=with_losses,
            stops=with_stops,
            resolution_minutes=resolution,
            now=as_of,
            day=day_without_losses,
            stored=stored,
        )
        without_result = strict_forecast_under_outages(
            issue,
            version,
            losses=without_losses,
            stops=without_stops,
            resolution_minutes=resolution,
            now=as_of,
            day=day_without_losses,
            stored=stored,
        )
    except DamagedStoredDataError:
        return None
    if with_result is None or without_result is None:
        return None
    return _interval_deltas(without_result, with_result)


def _target_present(all_known: tuple[IncidentEvidence, ...], incident: PlantIncident) -> bool:
    return any(
        row.incident_id == incident.pk and row.revision == incident.revision for row in all_known
    )


def estimate_incident_impact(
    plant: Plant, incident: PlantIncident, as_of: datetime
) -> ImpactEstimate:
    """Estimate marginal MWh loss of `incident` across its covered live forecast days.

    Returns `impact_mwh=None` whenever full, reliable measurement is unavailable:
    missing forecast day, open-ended or unknown-effect outage, overlapping unknown outage,
    missing partial-loss base stages, capacity mismatch, or incomplete intervals.
    """
    target_rev_id = _target_revision_id(incident)
    config = plant.current_configuration
    cap = latest_capacity(plant.pk, as_of=as_of)
    config_id = None if config is None else config.pk
    cap_id = None if cap is None else cap.pk
    ends_at = incident.ends_at
    if (
        incident.cancelled_at is not None
        or ends_at is None
        or incident.effect == OutageEffect.UNKNOWN
        or config is None
        or cap is None
    ):
        return ImpactEstimate(None, ImpactInputs(target_rev_id, config_id, cap_id, (), ()), as_of)
    zone = ZoneInfo(plant.region.timezone)
    days = _covered_local_days(incident.starts_at, ends_at, zone)
    forward = {
        day: (chosen.issue, chosen.version)
        for day, chosen in current_forward_days(plant.pk, days[0], days[-1], known_by=as_of).items()
        if chosen.issue is not None
    }
    issue_versions = tuple(
        sorted(
            (issue.pk, None if version is None else version.pk)
            for issue, version in forward.values()
        )
    )
    range_start = local_day_bounds(days[0], zone.key)[0]
    range_end = local_day_bounds(days[-1], zone.key)[1]
    known = known_outages(plant.pk, range_start, range_end, as_of)
    inputs = ImpactInputs(
        target_rev_id,
        config.pk,
        cap.pk,
        issue_versions,
        _overlapping_revision_ids(known),
    )
    if any(day not in forward for day in days):
        return ImpactEstimate(None, inputs, as_of)
    all_known = (*known.stops, *(known.losses or ()))
    if not _target_present(all_known, incident):
        return ImpactEstimate(None, inputs, as_of)
    if any(row.effect_unknown and row.overlaps(incident.starts_at, ends_at) for row in known.stops):
        return ImpactEstimate(None, inputs, as_of)
    latest_rows = capacity_rows(cap)
    all_deltas: list[float] = []
    for day in days:
        day_start, day_end = local_day_bounds(day, zone.key)
        day_issue, day_version = forward[day]
        deltas = _day_impact_deltas(
            day_issue,
            day_version,
            incident,
            ends_at,
            day,
            known.during(day_start, day_end),
            config,
            latest_rows,
            as_of,
            zone.key,
        )
        if deltas is None:
            return ImpactEstimate(None, inputs, as_of)
        all_deltas.extend(deltas)
    total = fsum(all_deltas)
    if not isfinite(total) or total < _NEGATIVE_TOLERANCE_MWH:
        logger.warning(
            "outage_impact_negative plant_id=%s incident_id=%s revision=%s delta=%s",
            plant.pk,
            incident.pk,
            incident.revision,
            total,
        )
        return ImpactEstimate(None, inputs, as_of)
    impact = 0.0 if total <= _ZERO_TOLERANCE_MWH else total
    return ImpactEstimate(impact, inputs, as_of)
