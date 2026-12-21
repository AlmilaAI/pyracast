from dataclasses import asdict, dataclass, replace
from datetime import date
from zoneinfo import ZoneInfo

from pyracast.forecasts.faults import DamagedStoredDataError, decoding, log_fault
from pyracast.incidents.capacity_in_service import (
    DAY,
    PartialOutage,
    change_days,
    covers,
    dated_facts_in_service,
    dc_in_service_on,
    partial_outages,
    stations_out_on,
)
from pyracast.incidents.evidence import pinned_incidents
from pyracast.incidents.models import OutageEffect
from pyracast.method_forecasts.assemble import facts_digest
from pyracast.method_forecasts.inputs import pinned_ids, pins_reads
from pyracast.plants.capacity import Row, covering, local_day
from pyracast.plants.issue_choice import Chosen
from pyracast.plants.issued_forecasts import Issued, capacity_rows_for_source
from pyracast.plants.models import MethodIssue, MethodIssueVersion


@dataclass(frozen=True, slots=True)
class AssumedState:
    stations_in_service: int | None
    station_count: int | None
    panels_mwp: float
    whole_plant: bool
    since: date | None = None

    def as_dict(self) -> dict[str, object]:
        return {**asdict(self), "since": self.since.isoformat() if self.since else None}


def _partial(plant_id: int, ids: list[int]) -> tuple[PartialOutage, ...]:
    if not ids:
        return ()
    if len(set(ids)) != len(ids) or any(key <= 0 or key >= 2**63 for key in ids):
        raise ValueError("Invalid incident revision identifiers.")
    outages = pinned_incidents(plant_id, ids)
    if len({row.incident_id for row in outages}) != len(outages):
        raise ValueError("More than one revision for an outage.")
    for row in outages:
        if row.cancelled_at is not None or (row.ends_at and row.ends_at <= row.starts_at):
            raise ValueError("Invalid recorded outage period.")
        if (row.effect == OutageEffect.STATIONS_OUT) != bool(row.stations_out) or (
            row.effect == OutageEffect.REDUCED_CAPACITY
        ) != (row.available_dc_mw is not None):
            raise ValueError("Missing or inconsistent outage effect.")
    return partial_outages(outages)


def _uninterrupted_state(
    rows: tuple[Row, ...], losses: tuple[PartialOutage, ...], zone: str, start: date, target: date
) -> AssumedState:
    def on(day: date) -> AssumedState:
        row = covering(rows, day)
        out = stations_out_on(day, losses, zone)
        count = row.inverter_station_count
        panels = dc_in_service_on(day, row, losses, zone)
        return AssumedState(
            None if count is None else count - len(out),
            count,
            panels,
            not out and panels == row.dc_capacity_mw,
        )

    state = on(target)
    since = target
    for day in reversed(change_days(rows, losses, zone)):
        if not start < day <= target:
            continue
        if on(day) != state:
            return replace(state, since=since)
        since = day
    if on(start) != state:
        return replace(state, since=since)
    # History can begin partway through an unchanged run.
    if start > rows[0].first_day and on(start - DAY) == state:
        return state
    return replace(state, since=start)


def assumed_state_for_issue(
    issue: MethodIssue, *, version: MethodIssueVersion | None = None
) -> AssumedState | None:
    with decoding("method_issue", issue.pk):
        stored = version.inputs if version is not None else issue.inputs
        if not isinstance(stored, dict):
            raise TypeError("Invalid forecast inputs.")
        if not pins_reads(stored):
            return None
        zone = stored["site"]["timezone"]
        configuration = issue.configuration
        capacity = version.capacity if version is not None else issue.capacity
        if (
            configuration is None
            or zone != configuration.timezone
            or configuration.plant_id != issue.plant_id
            or issue.facts.plant_id != issue.plant_id
            or capacity.plant_id != issue.plant_id
        ):
            raise ValueError("Inconsistent forecast site.")
        ZoneInfo(zone)
        rows = capacity_rows_for_source(issue, version)
        if (
            not rows
            or (start := max(issue.facts.history_from, rows[0].first_day)) > issue.target_date
        ):
            raise ValueError("No capacity coverage for the forecast day.")
        losses = _partial(issue.plant_id, pinned_ids(stored["incident_revision_ids"]))
        facts = dated_facts_in_service(rows, losses, zone, configuration.measurement_basis)
        if facts_digest(facts) != stored["facts_sha256"]:
            raise ValueError("Recorded capacity in service does not match the forecast.")
        state = _uninterrupted_state(rows, losses, zone, start, issue.target_date)
        if (
            not state.whole_plant
            and state.since
            and any(
                local_day(loss.starts_at, zone) != state.since
                for loss in losses
                if loss.ends_at is None and covers(loss, issue.target_date, zone)
            )
        ):
            return replace(state, since=None)
        return state


def safe_assumed_state(
    issue: MethodIssue, *, version: MethodIssueVersion | None = None
) -> AssumedState | None:
    try:
        return assumed_state_for_issue(issue, version=version)
    except DamagedStoredDataError as damage:
        log_fault("plant", issue.plant_id, issue.target_date, "assumed_state", damage)
        return None


def assumed_state_payload(forecast: Chosen | Issued) -> dict[str, object] | None:
    if forecast.issue is None:
        return None
    version = forecast.version if isinstance(forecast, Chosen) else None
    state = safe_assumed_state(forecast.issue, version=version)
    return state.as_dict() if state else None
