from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from enum import StrEnum
from hashlib import sha256
from typing import Any

from django.db.models import F, Q

from pyracast.forecasts.faults import DamagedStoredDataError, log_fault
from pyracast.incidents.evidence import (
    IncidentInterval,
    historical_incident_intervals,
    newest_incident_intervals,
)
from pyracast.incidents.models import IncidentRevision
from pyracast.incidents.stop_decisions import false_zeros
from pyracast.irradiance import local_day_bounds
from pyracast.json_transforms import KeyTransform
from pyracast.outage_engine.stops import Span
from pyracast.plants.capacity import history_start
from pyracast.plants.models import (
    MethodIssue,
    MethodIssueOrigin,
    Plant,
    PlantCapacity,
    PlantMethodFacts,
)

from .assemble import canonical_json, slot_day
from .inputs import recorded_left_out
from .models import RetrospectiveRefusalReason, RetrospectiveUnit, UnitOutcome


@dataclass(frozen=True, slots=True)
class Slot:
    target_date: date
    slot_at: datetime


class SlotState(StrEnum):
    ABSENT = "absent"
    HELD_LIVE = "held_live"
    CURRENT = "current"
    STALE = "stale"
    INVALID_EVIDENCE = "invalid_evidence"


@dataclass(frozen=True, slots=True)
class SlotAssessment:
    slot: Slot
    state: SlotState
    source_issue_id: int | None = None
    source_mode: str | None = None
    replacement_key: str = ""
    current_incident_ids: tuple[int, ...] = ()

    @property
    def saved(self) -> bool:
        return self.state in (SlotState.HELD_LIVE, SlotState.CURRENT)


def _instant(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return None
    return moment if moment.utcoffset() is not None else None


@dataclass(frozen=True, slots=True)
class _Stored:
    pk: int
    mode: str
    capacity_id: int
    facts_id: int
    pinned: bool
    as_of: object
    has_meter_cutoff: bool
    meter_cutoff: object
    incident_ids: object
    false_zeros: Any

    def reads(
        self, facts: PlantMethodFacts, capacity: PlantCapacity
    ) -> datetime | tuple[int, ...] | None:
        if self.capacity_id != capacity.pk or self.facts_id != facts.pk:
            return None
        cutoff = _instant(self.meter_cutoff if self.has_meter_cutoff else self.as_of)
        if not self.pinned:
            return cutoff
        ids = self.incident_ids
        if (
            cutoff is None
            or _instant(self.as_of) is None
            or not isinstance(ids, list)
            or any(type(pk) is not int or pk <= 0 for pk in ids)
            or len(set(ids)) != len(ids)
        ):
            return None
        return tuple(sorted(ids))

    @property
    def answered(self) -> tuple[Span, ...]:
        return recorded_left_out({"false_zeros": self.false_zeros or []}).asked


def _stored(plant: Plant, slots: Sequence[Slot]) -> tuple[set[Slot], dict[Slot, _Stored]]:
    requested = set(slots)
    rows = (
        MethodIssue.objects.customer_visible()
        .filter(plant=plant, target_date__in={slot.target_date for slot in slots})
        .annotate(
            day_ahead=Q(issued_at__lt=F("cutoff_at")),
            pinned=Q(inputs__has_any_keys=["incident_revision_ids", "facts_sha256"]),
            as_of=KeyTransform("as_of", "inputs"),
            has_meter_cutoff=Q(inputs__has_key="meter_known_by"),
            meter_cutoff=KeyTransform("meter_known_by", "inputs"),
            incidents=KeyTransform("incident_revision_ids", "inputs"),
            zeros=KeyTransform("false_zeros", "inputs"),
        )
        .values_list(
            "target_date",
            "slot_at",
            "origin",
            "day_ahead",
            "pk",
            "mode",
            "capacity_id",
            "facts_id",
            "pinned",
            "as_of",
            "has_meter_cutoff",
            "meter_cutoff",
            "incidents",
            "zeros",
        )
    )
    live_days = set()
    live_slots = set()
    stored = {}
    for day, at, origin, day_ahead, *pins in rows:
        slot = Slot(day, at)
        if origin == MethodIssueOrigin.LIVE:
            live_slots.add(slot)
            if day_ahead:
                live_days.add(day)
        elif slot in requested:
            stored[slot] = _Stored(*pins)
    live_slots.update(slot for slot in slots if slot.target_date in live_days)
    return live_slots, {slot: row for slot, row in stored.items() if slot not in live_slots}


def _overlap(
    intervals: tuple[IncidentInterval, ...], start: datetime, end: datetime
) -> tuple[int, ...]:
    return tuple(sorted(row.revision_id for row in intervals if row.overlaps(start, end)))


def classify_slots(
    plant: Plant,
    facts: PlantMethodFacts,
    capacity: PlantCapacity,
    slots: Sequence[Slot],
    now: datetime,
) -> tuple[SlotAssessment, ...]:
    live, stored = _stored(plant, slots)
    assessments = {slot: SlotAssessment(slot, SlotState.HELD_LIVE) for slot in live}
    if stored:
        assessments.update(_classify_estimates(plant, facts, capacity, stored, now))
    return tuple(assessments.get(slot, SlotAssessment(slot, SlotState.ABSENT)) for slot in slots)


def _classify_estimates(
    plant: Plant,
    facts: PlantMethodFacts,
    capacity: PlantCapacity,
    stored: dict[Slot, _Stored],
    now: datetime,
) -> dict[Slot, SlotAssessment]:
    zone = plant.region.timezone
    start, _ = local_day_bounds(history_start(facts.history_from, capacity), zone)
    reads = {slot: row.reads(facts, capacity) for slot, row in stored.items()}
    history = historical_incident_intervals(
        plant.pk, {read for read in reads.values() if isinstance(read, datetime)}, start
    )
    invalid = None
    try:
        intervals = newest_incident_intervals(plant.pk, now, start=start)
    except DamagedStoredDataError as error:
        if error.kind != "incident_revision":
            raise
        log_fault(
            "plant", plant.pk, min(slot.target_date for slot in stored), "retrospective", error
        )
        latest = (
            IncidentRevision.objects.filter(incident__plant=plant, created_at__lte=now)
            .order_by("-pk")
            .values_list("pk", flat=True)
            .first()
        )
        invalid = {"invalid_evidence": latest}
        intervals = ()
    answered = [zeros.asked for zeros in false_zeros(plant.pk, start, now, now)]
    results = {}
    for slot, row in stored.items():
        slot_start, _ = local_day_bounds(slot_day(slot.slot_at, zone), zone)
        _, target_end = local_day_bounds(slot.target_date, zone)
        end = max(slot_start, target_end)
        current = _overlap(intervals, start, end)
        previous = reads[slot]
        if isinstance(previous, datetime):
            past = history[previous]
            previous = None if past is None else _overlap(past, start, end)
        explained = tuple(asked for asked in answered if asked[0] < slot_start)
        fresh = previous == current and row.answered == explained
        state = SlotState.CURRENT if fresh else SlotState.STALE
        identity: dict[str, object] = {
            "source_issue_id": row.pk,
            "facts_id": facts.pk,
            "capacity_id": capacity.pk,
            "region_revision": plant.region.revision,
            "configuration_id": plant.current_configuration_id,
            "incident_revision_ids": invalid or current,
        }
        if explained:
            identity["answered_zeros"] = [
                [first.isoformat(), last.isoformat()] for first, last in explained
            ]
        results[slot] = SlotAssessment(
            slot,
            SlotState.INVALID_EVIDENCE if invalid else state,
            row.pk,
            row.mode,
            sha256(canonical_json(identity).encode()).hexdigest(),
            current,
        )
    return results


def classify_slot(
    plant: Plant, facts: PlantMethodFacts, capacity: PlantCapacity, slot: Slot, now: datetime
) -> SlotAssessment:
    return classify_slots(plant, facts, capacity, (slot,), now)[0]


def replacement_stop(
    unit: RetrospectiveUnit,
    assessment: SlotAssessment | None,
) -> tuple[UnitOutcome, str] | None:
    if assessment is not None:
        if assessment.saved:
            return UnitOutcome.ALREADY_THERE, ""
        if (
            assessment.state == SlotState.INVALID_EVIDENCE
            and assessment.source_issue_id == unit.replaces_issue_id
        ):
            # A repair can restore the exact inputs that were valid at planning.
            unit.replacement_key = assessment.replacement_key
            return UnitOutcome.NOT_COMPUTED, RetrospectiveRefusalReason.INVALID_EVIDENCE
        if (
            assessment.state == SlotState.STALE
            and assessment.source_issue_id == unit.replaces_issue_id
            and assessment.replacement_key == unit.replacement_key
        ):
            return None
    return UnitOutcome.NOT_COMPUTED, RetrospectiveRefusalReason.SUPERSEDED_INPUTS
