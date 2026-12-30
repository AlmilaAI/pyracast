from bisect import bisect_left
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime
from enum import StrEnum
from hashlib import sha256
from itertools import accumulate
from typing import Any, cast
from zoneinfo import ZoneInfo

from django.db.models import Max, Q, QuerySet
from django.db.models.functions import TruncDate

from pyracast.incidents.evidence import (
    IncidentInterval,
    false_zeros,
    historical_incident_intervals,
    newest_incident_intervals,
)
from pyracast.incidents.models import IncidentRevision
from pyracast.json_transforms import KeyTransform
from pyracast.local_time import local_day_bounds
from pyracast.outage_engine.stops import Span
from pyracast.plants import present_version
from pyracast.plants.capacity import history_start
from pyracast.plants.models import (
    MethodIssue,
    MethodIssueOrigin,
    Plant,
    PlantCapacity,
    PlantConfiguration,
    PlantMethodFacts,
    ProductionObservation,
)
from pyracast.plants.present_version import issued_the_morning_before
from pyracast.stored_data import DamagedStoredDataError, log_fault

from .assemble import canonical_json
from .gate import slot_day
from .inputs import recorded_left_out
from .models import RetrospectiveRefusalReason, RetrospectiveUnit, UnitOutcome
from .part_out import WHOLE_PLANT


@dataclass(frozen=True, slots=True)
class Slot:
    target_date: date
    slot_at: datetime


class SlotState(StrEnum):
    ABSENT = "absent"
    HELD_LIVE = "held_live"
    CURRENT = "current"
    STALE = "stale"
    OTHER_VERSION = "other_version"
    INVALID_EVIDENCE = "invalid_evidence"


@dataclass(frozen=True, slots=True)
class SlotAssessment:
    slot: Slot
    state: SlotState
    source_issue_id: int | None = None
    source_mode: str | None = None
    replacement_key: str = ""
    current_incident_ids: tuple[int, ...] = ()
    # When a person last corrected production or the meter point, whatever else is stale.
    corrected_at: datetime | None = None
    source_version: str = ""
    # Calculations of another version stand on the day, shown or not.
    has_other_rows: bool = False

    @property
    def stands(self) -> bool:
        return self.state in (SlotState.HELD_LIVE, SlotState.CURRENT)

    @property
    def by_an_earlier_method(self) -> bool:
        return self.state == SlotState.OTHER_VERSION or (
            self.state == SlotState.STALE and self.source_version != present_version.PRESENT_VERSION
        )

    @property
    def saved(self) -> bool:
        return self.stands and not self.has_other_rows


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
    measurement_basis: str
    version: str

    @property
    def meter_known_by(self) -> datetime | None:
        return _instant(self.meter_cutoff if self.has_meter_cutoff else self.as_of)

    def reads(
        self, facts: PlantMethodFacts, capacity: PlantCapacity
    ) -> datetime | tuple[int, ...] | None:
        if self.capacity_id != capacity.pk or self.facts_id != facts.pk:
            return None
        cutoff = self.meter_known_by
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


@dataclass(frozen=True, slots=True)
class _Days:
    held: frozenset[Slot]
    # What a new forecast of the slot would replace: its estimate, else one of another version.
    sources: dict[Slot, _Stored]
    with_other_rows: frozenset[date]


def _held_by_live(rows: QuerySet[MethodIssue], slots: Sequence[Slot]) -> frozenset[Slot]:
    """The slots left to what was issued live. A slot stores one row of a day, so a live one made
    at the slot itself keeps it, whatever its status."""
    live = rows.filter(origin=MethodIssueOrigin.LIVE)
    days = set(issued_the_morning_before(live).values_list("target_date", flat=True))
    taken = set(
        live.filter(slot_at__in={slot.slot_at for slot in slots}).values_list(
            "target_date", "slot_at"
        )
    )
    return frozenset(
        slot
        for slot in slots
        if slot.target_date in days or (slot.target_date, slot.slot_at) in taken
    )


def _estimates(rows: QuerySet[MethodIssue]) -> QuerySet[MethodIssue, tuple[Any, ...]]:
    return (
        rows.filter(origin=MethodIssueOrigin.RETROSPECTIVE)
        .annotate(
            pinned=Q(inputs__has_any_keys=["incident_revision_ids", "facts_sha256"]),
            as_of=KeyTransform("as_of", "inputs"),
            has_meter_cutoff=Q(inputs__has_key="meter_known_by"),
            meter_cutoff=KeyTransform("meter_known_by", "inputs"),
            incidents=KeyTransform("incident_revision_ids", "inputs"),
            zeros=KeyTransform("false_zeros", "inputs"),
        )
        .order_by("slot_at", "pk")
        .values_list(
            "target_date",
            "slot_at",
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
            "configuration__measurement_basis",
            "version",
        )
    )


def _stored(plant: Plant, slots: Sequence[Slot]) -> _Days:
    rows = MethodIssue.objects.filter(
        plant=plant, target_date__in={slot.target_date for slot in slots}
    )
    held = _held_by_live(rows, slots)
    free = [slot for slot in slots if slot not in held]
    estimates: dict[Slot, _Stored] = {}
    outdated: dict[date, _Stored] = {}
    for day, at, *pins in _estimates(rows.filter(target_date__in={s.target_date for s in free})):
        row = estimates[Slot(day, at)] = _Stored(*pins)
        if row.version != present_version.PRESENT_VERSION:
            outdated[day] = row
    sources = {
        slot: source
        for slot in free
        if (source := estimates.get(slot) or outdated.get(slot.target_date)) is not None
    }
    others = (
        rows.replaceable()
        .filter(present_version.of_another_version())
        .values_list("target_date", flat=True)
    )
    return _Days(held, sources, frozenset(others))


def _partial_loss_days(
    intervals: Sequence[IncidentInterval],
    bounds: Mapping[date, tuple[datetime, datetime]],
) -> frozenset[date]:
    partial = tuple(loss for loss in intervals if loss.takes_a_part)
    if not partial:
        return frozenset()
    return frozenset(
        day
        for day, (target_start, target_end) in bounds.items()
        if any(loss.overlaps(target_start, target_end) for loss in partial)
    )


def _whole_plant_issues(plant_id: int, issue_ids: Collection[int]) -> QuerySet[MethodIssue, int]:
    return MethodIssue.objects.filter(
        plant_id=plant_id,
        pk__in=issue_ids,
        stages__isnull=False,
        stages__has_key=WHOLE_PLANT,
    ).values_list("pk", flat=True)


def _whole_plant_issue_ids(plant_id: int, issue_ids: Collection[int]) -> frozenset[int]:
    if not issue_ids:
        return frozenset()
    return frozenset(_whole_plant_issues(plant_id, issue_ids))


@dataclass(frozen=True, slots=True)
class _Corrections:
    """What people changed in the plant's record. Market readings are stored apart from it."""

    measurement_basis: str
    meter_point_at: datetime
    days: tuple[date, ...]
    latest: tuple[datetime, ...]

    def made_after(self, row: _Stored, learnt_before: date) -> datetime | None:
        moments = []
        if row.measurement_basis != self.measurement_basis:
            moments.append(self.meter_point_at)
        known_by, index = row.meter_known_by, bisect_left(self.days, learnt_before)
        if known_by is not None and index and self.latest[index - 1] > known_by:
            moments.append(self.latest[index - 1])
        return max(moments, default=None)


def _corrections(
    plant: Plant, stored: dict[Slot, _Stored], start: datetime, now: datetime
) -> _Corrections:
    configuration = cast(PlantConfiguration, plant.current_configuration)
    zone = plant.region.timezone
    known = [moment for row in stored.values() if (moment := row.meter_known_by) is not None]
    end, _ = local_day_bounds(max(slot_day(slot.slot_at, zone) for slot in stored), zone)
    changed = (
        ProductionObservation.objects.filter(
            plant=plant,
            measurement_basis=configuration.measurement_basis,
            is_current=True,
            starts_at__gte=start,
            starts_at__lt=end,
            created_at__gt=min(known, default=now),
            created_at__lte=now,
        )
        .annotate(day=TruncDate("starts_at", tzinfo=ZoneInfo(zone)))
        .values("day")
        .annotate(latest=Max("created_at"))
        .order_by("day")
        .values_list("day", "latest")
    )
    days, latest = zip(*changed, strict=True) if changed else ((), ())
    return _Corrections(
        configuration.measurement_basis,
        configuration.created_at,
        days,
        tuple(accumulate(latest, max)),
    )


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
    days = _stored(plant, slots)
    assessed = _classify_sources(plant, facts, capacity, days.sources, now) if days.sources else {}
    return tuple(
        replace(
            assessed.get(
                slot,
                SlotAssessment(
                    slot,
                    SlotState.HELD_LIVE if slot in days.held else SlotState.ABSENT,
                ),
            ),
            has_other_rows=slot.target_date in days.with_other_rows,
        )
        for slot in slots
    )


def _source_state(row: _Stored, *, up_to_date: bool) -> SlotState:
    if not up_to_date:
        return SlotState.STALE
    if row.version != present_version.PRESENT_VERSION:
        return SlotState.OTHER_VERSION
    return SlotState.CURRENT


def _classify_sources(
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
    corrections = _corrections(plant, stored, start, now)
    bounds = {day: local_day_bounds(day, zone) for day in {slot.target_date for slot in stored}}
    partial_days = _partial_loss_days(intervals, bounds)
    # Read `stages ? 'whole_plant'` only for estimates whose target day hits a partial loss.
    whole_plant_ids = _whole_plant_issue_ids(
        plant.pk, {row.pk for slot, row in stored.items() if slot.target_date in partial_days}
    )
    results = {}
    for slot, row in stored.items():
        learnt_before = slot_day(slot.slot_at, zone)
        slot_start, _ = local_day_bounds(learnt_before, zone)
        _, target_end = bounds[slot.target_date]
        end = max(slot_start, target_end)
        current = _overlap(intervals, start, end)
        previous = reads[slot]
        if isinstance(previous, datetime):
            past = history[previous]
            previous = None if past is None else _overlap(past, start, end)
        explained = tuple(asked for asked in answered if asked[0] < slot_start)
        # A forecast with a loss that keeps no whole plant has pushed it through the calculation.
        laid_over = slot.target_date not in partial_days or row.pk in whole_plant_ids
        fresh = previous == current and row.answered == explained and laid_over
        corrected_at = corrections.made_after(row, learnt_before)
        state = _source_state(row, up_to_date=fresh and corrected_at is None)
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
        if corrected_at is not None:
            identity["corrected_at"] = corrected_at.isoformat()
        results[slot] = SlotAssessment(
            slot,
            SlotState.INVALID_EVIDENCE if invalid else state,
            row.pk,
            row.mode,
            sha256(canonical_json(identity).encode()).hexdigest(),
            current,
            corrected_at,
            source_version=row.version,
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
        if assessment.stands:
            return UnitOutcome.ALREADY_THERE, ""
        if (
            assessment.state == SlotState.INVALID_EVIDENCE
            and assessment.source_issue_id == unit.replaces_issue_id
        ):
            # A repair can restore the exact inputs that were valid at planning.
            unit.replacement_key = assessment.replacement_key
            return UnitOutcome.NOT_COMPUTED, RetrospectiveRefusalReason.INVALID_EVIDENCE
        if (
            assessment.state in (SlotState.STALE, SlotState.OTHER_VERSION)
            and assessment.source_issue_id == unit.replaces_issue_id
            and assessment.replacement_key == unit.replacement_key
        ):
            return None
    return UnitOutcome.NOT_COMPUTED, RetrospectiveRefusalReason.SUPERSEDED_INPUTS
