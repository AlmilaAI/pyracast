import logging
from collections import Counter
from collections.abc import Hashable, Iterable, Mapping
from dataclasses import asdict, dataclass, replace
from datetime import date, timedelta
from typing import Any, Self
from zoneinfo import ZoneInfo

from pyracast.background.failures import limited_read
from pyracast.incidents.capacity_in_service import dated_facts_in_service
from pyracast.incidents.capacity_timeline import (
    DAY,
    CapacityInService,
    CapacityTimeline,
    PartialOutage,
    capacity_timeline,
)
from pyracast.incidents.evidence import (
    evidence_of,
    partial_loss_revision_ids,
    partial_outages,
    pinned_revisions,
)
from pyracast.incidents.models import IncidentRevision, OutageEffect
from pyracast.incidents.open_losses import (
    OpenLossPrompt,
    OpenLossQuestionKind,
    decode_optional_day,
)
from pyracast.local_time import local_day_bounds
from pyracast.method_forecasts.assemble import facts_digest
from pyracast.method_forecasts.inputs import pinned_ids, pins_reads, recorded_capacity_until
from pyracast.method_forecasts.production_record import READ_LIMIT
from pyracast.plants.capacity import begun_by, local_day
from pyracast.plants.issue_choice import Chosen
from pyracast.plants.issued_forecasts import (
    Issued,
    capacity_rows_for_source,
    recorded_capacity_bases,
    recorded_inputs,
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
    stations_out: tuple[int, ...] = ()

    @classmethod
    def from_outage(cls, outage: PartialOutage, zone: str) -> Self:
        return cls(
            local_day(outage.starts_at, zone),
            len(outage.stations) or None,
            outage.panels_mw,
            tuple(sorted(outage.stations)),
        )


@dataclass(frozen=True, slots=True)
class AssumedState:
    stations_in_service: int | None
    station_count: int | None
    panels_mwp: float
    whole_plant: bool
    since: date | None = None
    losses: tuple[CountedLoss, ...] = ()
    # Out on the day before.
    stations_back: int = 0

    def as_dict(self) -> dict[str, object]:
        return {
            **asdict(self),
            "since": self.since.isoformat() if self.since else None,
            "losses": [
                {
                    "since": loss.since.isoformat(),
                    "stations_out_count": loss.stations_out_count,
                    "panels_mwp": loss.panels_mwp,
                    **({"stations_out": list(loss.stations_out)} if loss.stations_out else {}),
                }
                for loss in self.losses
            ],
        }

    @classmethod
    def from_dict(cls, stored: Mapping[str, Any]) -> Self:
        return cls(
            **{
                **stored,
                "since": decode_optional_day(stored["since"]),
                "losses": tuple(
                    CountedLoss(
                        since=date.fromisoformat(loss["since"]),
                        stations_out_count=loss["stations_out_count"],
                        panels_mwp=loss["panels_mwp"],
                        stations_out=tuple(loss.get("stations_out") or ()),
                    )
                    for loss in stored["losses"]
                ),
            }
        )

    def _counted_stations(self) -> frozenset[int] | None:
        if any(
            loss.stations_out_count is not None and not loss.stations_out for loss in self.losses
        ):
            return None
        return frozenset(station for loss in self.losses for station in loss.stations_out)

    def counts_loss(self, prompt: OpenLossPrompt) -> bool | None:
        """Whether tomorrow's forecast counted this station prompt as out; None when unknown."""
        if prompt.question == OpenLossQuestionKind.RAN_OVER or not prompt.stations_out:
            return None
        counted = self._counted_stations()
        if counted is None:
            return None
        asked = frozenset(prompt.stations_out)
        if asked <= counted:
            return True
        if asked.isdisjoint(counted):
            return False
        return None

    def asked_about_in_full(self, prompts: Iterable[OpenLossPrompt]) -> bool:
        open_prompts = [
            prompt
            for prompt in prompts
            if prompt.question
            not in (OpenLossQuestionKind.RAN_OVER, OpenLossQuestionKind.METER_CONTRADICTION)
        ]
        counted_stations = self._counted_stations()
        if counted_stations is None:
            return False
        asked_stations = frozenset(
            station
            for prompt in open_prompts
            if self.counts_loss(prompt) is True
            for station in prompt.stations_out
        )
        if not (counted_stations <= asked_stations):
            return False
        counted_panels = Counter(
            (loss.since, loss.panels_mwp)
            for loss in self.losses
            if loss.panels_mwp is not None and loss.stations_out_count is None
        )
        asked_panels = Counter(
            (prompt.since, prompt.panels_mwp)
            for prompt in open_prompts
            if prompt.panels_mwp is not None and prompt.stations_out_count is None
        )
        return counted_panels <= asked_panels


def _is_revision_id(key: object) -> bool:
    return isinstance(key, int) and 0 < key < 2**63


def _partial(
    plant_id: int, ids: list[int], held: Mapping[int, IncidentRevision] | None
) -> tuple[PartialOutage, ...]:
    if not ids:
        return ()
    if len(set(ids)) != len(ids) or not all(map(_is_revision_id, ids)):
        raise ValueError("Invalid incident revision identifiers.")
    outages = evidence_of(pinned_revisions(plant_id, ids) if held is None else held, ids)
    if len({row.incident_id for row in outages}) != len(outages):
        raise ValueError("More than one revision for an outage.")
    for row in outages:
        if row.cancelled_at is not None or (row.ends_at and row.ends_at <= row.starts_at):
            raise ValueError("Invalid recorded outage period.")
        if (row.effect == OutageEffect.STATIONS_OUT) != bool(row.stations_out) or (
            row.effect == OutageEffect.REDUCED_CAPACITY
        ) != (row.available_dc_mw is not None):
            raise ValueError("Missing or inconsistent outage effect.")
    return tuple(loss for loss in partial_outages(outages) if loss.grid_limit_mw is None)


def _constant_on(timeline: CapacityTimeline, day: date, zone: str) -> CapacityInService | None:
    day_start, day_end = local_day_bounds(day, zone)
    slices = timeline.slices(day_start, day_end)
    first = slices[0][2]
    if any(
        (cap.stations_out, cap.dc_mw) != (first.stations_out, first.dc_mw)
        for _, _, cap in slices[1:]
    ):
        return None
    return first


def _uninterrupted_state(
    timeline: CapacityTimeline, start: date, target: date, zone: str
) -> AssumedState | None:
    def on(day: date) -> AssumedState | None:
        capacity = _constant_on(timeline, day, zone)
        if capacity is None:
            return None
        row, out = capacity.row, capacity.stations_out
        count = row.inverter_station_count
        return AssumedState(
            None if count is None else count - len(out),
            count,
            capacity.dc_mw,
            not out and capacity.dc_mw == row.dc_capacity_mw,
        )

    state = on(target)
    if state is None:
        return None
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


@dataclass(frozen=True, slots=True)
class _RecordedCapacity:
    """The capacity in service, day by day, that a forecast was calculated with."""

    timeline: CapacityTimeline
    start: date
    zone: str

    def state_on(self, day: date) -> AssumedState | None:
        if self.start > day:
            raise ValueError("No capacity coverage for the forecast day.")
        base = _uninterrupted_state(self.timeline, self.start, day, self.zone)
        if base is None:
            return None
        in_force = self.timeline.on(day).losses
        state = replace(
            base,
            losses=tuple(CountedLoss.from_outage(loss, self.zone) for loss in in_force),
            stations_back=self._stations_back_on(day),
        )
        if (
            not state.whole_plant
            and state.since
            and any(
                local_day(loss.starts_at, self.zone) != state.since
                for loss in in_force
                if loss.back_at is None
            )
        ):
            return replace(state, since=None)
        return state

    def _stations_back_on(self, day: date) -> int:
        if day == self.start:
            return 0
        day_start = local_day_bounds(day, self.zone)[0]
        before = self.timeline.at(day_start - timedelta(microseconds=1)).capacity.stations_out
        at_start = self.timeline.at(day_start).capacity.stations_out
        return len(before - at_start)


def _recorded_capacity(
    issue: MethodIssue,
    version: MethodIssueVersion | None,
    revisions: Mapping[int, IncidentRevision] | None = None,
) -> _RecordedCapacity | None:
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
        start = max(issue.facts.history_from, min(row.first_day for row in rows))
        losses = _partial(issue.plant_id, pinned_ids(stored["incident_revision_ids"]), revisions)
        facts = dated_facts_in_service(rows, losses, zone, configuration.measurement_basis)
        if facts_digest(facts) != stored["facts_sha256"]:
            raise ValueError("Recorded capacity in service does not match the forecast.")
        return _RecordedCapacity(
            capacity_timeline(rows, losses, zone),
            start,
            zone,
        )


def assumed_state_for_issue(
    issue: MethodIssue, *, version: MethodIssueVersion | None = None
) -> AssumedState | None:
    recorded = _recorded_capacity(issue, version)
    with decoding("method_issue", issue.pk):
        return None if recorded is None else recorded.state_on(issue.target_date)


def safe_assumed_state(
    issue: MethodIssue, *, version: MethodIssueVersion | None = None
) -> AssumedState | None:
    try:
        return assumed_state_for_issue(issue, version=version)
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


def reduced_states(
    plant_id: int, forecasts: Mapping[int, int | None]
) -> dict[int, dict[str, object]]:
    """Of forecasts (issue and version), those that counted on less than the whole plant."""
    losses = partial_loss_revision_ids(plant_id)
    if not losses:
        return {}
    bases = recorded_capacity_bases(plant_id, forecasts, losses)
    # Forecasts on one basis share its reading, so a year costs as much as its changes.
    readers = {basis: issue_id for issue_id, (_, basis) in bases.items()}
    issues = recorded_inputs(plant_id, readers.values())
    versions = recorded_version_inputs(
        plant_id, [key for issue_id in issues if (key := forecasts[issue_id]) is not None]
    )
    revisions = pinned_revisions(
        plant_id,
        {
            key
            for issue_id, issue in issues.items()
            for key in versions.get(issue_id, issue).inputs["incident_revision_ids"]
            if _is_revision_id(key)
        },
    )
    recorded: dict[Hashable, _RecordedCapacity | None] = {}
    for basis, issue_id in readers.items():
        issue = issues[issue_id]
        try:
            recorded[basis] = _recorded_capacity(issue, versions.get(issue_id), revisions)
        except DamagedStoredDataError as damage:
            log_fault("plant", plant_id, issue.target_date, "assumed_state", damage)
    return {
        issue_id: state.as_dict()
        for issue_id, (day, basis) in bases.items()
        if (capacity := recorded.get(basis)) is not None
        and capacity.start <= day
        and (state := capacity.state_on(day)) is not None
        and not state.whole_plant
    }
