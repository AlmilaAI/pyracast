import logging
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, replace
from datetime import date
from typing import Any, Self
from zoneinfo import ZoneInfo

from pyracast.background.failures import limited_read
from pyracast.incidents.capacity_in_service import dated_facts_in_service, partial_outages
from pyracast.incidents.capacity_timeline import (
    DAY,
    CapacityTimeline,
    PartialOutage,
    capacity_timeline,
)
from pyracast.incidents.evidence import (
    incident_evidence,
    partial_loss_revisions,
    pinned_incidents,
    plant_revisions,
)
from pyracast.incidents.models import IncidentRevision, OutageEffect
from pyracast.incidents.open_losses import OpenLossPrompt, decode_optional_day
from pyracast.local_time import local_day_bounds
from pyracast.method_forecasts.assemble import facts_digest
from pyracast.method_forecasts.inputs import pinned_ids, pins_reads, recorded_capacity_until
from pyracast.method_forecasts.production_record import READ_LIMIT
from pyracast.plants.capacity import begun_by, local_day
from pyracast.plants.issue_choice import Chosen
from pyracast.plants.issued_forecasts import (
    Issued,
    capacity_rows_for_source,
    recorded_inputs,
    recorded_revision_ids,
    recorded_version_inputs,
)
from pyracast.plants.models import MethodIssue, MethodIssueVersion
from pyracast.stored_data import DamagedStoredDataError, decoding, log_fault

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class CountedLoss:
    """A partial loss in the words of the mail's question about it."""

    since: date
    stations_out_count: int | None
    panels_mwp: float | None

    @classmethod
    def from_outage(cls, outage: PartialOutage, zone: str) -> Self:
        return cls(
            local_day(outage.starts_at, zone), len(outage.stations) or None, outage.panels_mw
        )


@dataclass(frozen=True, slots=True)
class AssumedState:
    stations_in_service: int | None
    station_count: int | None
    panels_mwp: float
    whole_plant: bool
    since: date | None = None
    losses: tuple[CountedLoss, ...] = ()

    def as_dict(self) -> dict[str, object]:
        return {
            **asdict(self),
            "since": self.since.isoformat() if self.since else None,
            "losses": [{**asdict(loss), "since": loss.since.isoformat()} for loss in self.losses],
        }

    @classmethod
    def from_dict(cls, stored: Mapping[str, Any]) -> Self:
        return cls(
            **{
                **stored,
                "since": decode_optional_day(stored["since"]),
                "losses": tuple(
                    CountedLoss(**{**loss, "since": date.fromisoformat(loss["since"])})
                    for loss in stored["losses"]
                ),
            }
        )

    def asked_about_in_full(self, prompts: Iterable[OpenLossPrompt]) -> bool:
        asked = Counter(
            CountedLoss(prompt.since, prompt.stations_out_count, prompt.panels_mwp)
            for prompt in prompts
        )
        return Counter(self.losses) <= asked


type HeldRevisions = Mapping[int, IncidentRevision]


def _partial(
    plant_id: int, ids: list[int], held: HeldRevisions | None
) -> tuple[PartialOutage, ...]:
    if not ids:
        return ()
    if len(set(ids)) != len(ids) or any(key <= 0 or key >= 2**63 for key in ids):
        raise ValueError("Invalid incident revision identifiers.")
    outages = pinned_incidents(plant_id, ids, held=held)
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


def _uninterrupted_state(timeline: CapacityTimeline, start: date, target: date) -> AssumedState:
    def on(day: date) -> AssumedState:
        capacity = timeline.on(day)
        row, out = capacity.row, capacity.stations_out
        count = row.inverter_station_count
        return AssumedState(
            None if count is None else count - len(out),
            count,
            capacity.dc_mw,
            not out and capacity.dc_mw == row.dc_capacity_mw,
        )

    state = on(target)
    since = target
    for day in reversed(timeline.change_days()):
        if not start < day <= target:
            continue
        if on(day) != state:
            return replace(state, since=since)
        since = day
    if on(start) != state:
        return replace(state, since=since)
    # History can begin partway through an unchanged run.
    if start > timeline.periods[0].capacity.day and on(start - DAY) == state:
        return state
    return replace(state, since=start)


def assumed_state_for_issue(
    issue: MethodIssue,
    *,
    version: MethodIssueVersion | None = None,
    held: HeldRevisions | None = None,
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
        rows = begun_by(capacity_rows_for_source(issue, version), recorded_capacity_until(stored))
        if (
            not rows
            or (start := max(issue.facts.history_from, rows[0].first_day)) > issue.target_date
        ):
            raise ValueError("No capacity coverage for the forecast day.")
        losses = _partial(issue.plant_id, pinned_ids(stored["incident_revision_ids"]), held)
        facts = dated_facts_in_service(rows, losses, zone, configuration.measurement_basis)
        if facts_digest(facts) != stored["facts_sha256"]:
            raise ValueError("Recorded capacity in service does not match the forecast.")
        timeline = capacity_timeline(rows, losses, zone)
        in_force = timeline.on(issue.target_date).losses
        state = replace(
            _uninterrupted_state(timeline, start, issue.target_date),
            losses=tuple(CountedLoss.from_outage(loss, zone) for loss in in_force),
        )
        if (
            not state.whole_plant
            and state.since
            and any(
                local_day(loss.starts_at, zone) != state.since
                for loss in in_force
                if loss.back_at is None
            )
        ):
            return replace(state, since=None)
        return state


def safe_assumed_state(
    issue: MethodIssue,
    *,
    version: MethodIssueVersion | None = None,
    held: HeldRevisions | None = None,
) -> AssumedState | None:
    try:
        return assumed_state_for_issue(issue, version=version, held=held)
    except DamagedStoredDataError as damage:
        log_fault("plant", issue.plant_id, issue.target_date, "assumed_state", damage)
        return None


def limited_assumed_state(
    issue: MethodIssue, version: MethodIssueVersion | None
) -> AssumedState | None:
    """Call it outside a transaction: a read that fails or takes too long gives no state."""
    return limited_read(
        lambda: safe_assumed_state(issue, version=version),
        None,
        limit=READ_LIMIT,
        logger=logger,
        event="assumed_state_read_failed",
        plant_id=issue.plant_id,
    )


def assumed_state_payload(forecast: Chosen | Issued) -> dict[str, object] | None:
    if forecast.issue is None:
        return None
    version = forecast.version if isinstance(forecast, Chosen) else None
    state = safe_assumed_state(forecast.issue, version=version)
    return state.as_dict() if state else None


def _may_reduce(revision: IncidentRevision, day: date, zone: str) -> bool:
    try:
        return incident_evidence(revision).overlaps(*local_day_bounds(day, zone))
    except DamagedStoredDataError:
        # The forecast's own reading names the damage.
        return True


def reduced_states(
    plant_id: int, forecasts: Mapping[int, int | None]
) -> dict[int, dict[str, object]]:
    """Of forecasts (issue and version), those that counted on less than the whole plant. A year
    of days costs a few reads, and only where a part of the plant was ever out."""
    losses = {revision.pk: revision for revision in partial_loss_revisions(plant_id)}
    if not losses:
        return {}
    pinned = recorded_revision_ids(plant_id, forecasts)
    reduced = {
        issue_id: ids
        for issue_id, (day, zone, ids) in pinned.items()
        if any(_may_reduce(losses[key], day, zone) for key in ids if key in losses)
    }
    issues = recorded_inputs(plant_id, reduced)
    version_ids = [forecasts[key] for key in reduced]
    versions = {
        version.issue_id: version
        for version in recorded_version_inputs(
            plant_id, [version_id for version_id in version_ids if version_id is not None]
        )
    }
    held = plant_revisions(plant_id, {key for ids in reduced.values() for key in ids})
    states = {
        issue_id: safe_assumed_state(issue, version=versions.get(issue_id), held=held)
        for issue_id, issue in issues.items()
    }
    return {
        issue_id: state.as_dict()
        for issue_id, state in states.items()
        if state is not None and not state.whole_plant
    }
