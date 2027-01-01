from bisect import bisect_left
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime
from enum import StrEnum
from functools import lru_cache
from hashlib import sha256
from itertools import accumulate
from typing import Any, cast
from zoneinfo import ZoneInfo

from django.conf import settings
from django.db.models import Case, Max, Q, QuerySet, When
from django.db.models.functions import TruncDate

from pyracast.incidents.evidence import (
    IncidentInterval,
    false_zeros,
    historical_incident_intervals,
    newest_incident_intervals,
    select_incidents,
)
from pyracast.incidents.models import IncidentRevision
from pyracast.json_transforms import KeyTransform
from pyracast.local_time import local_day_bounds
from pyracast.outage_engine.stops import Span
from pyracast.plants import present_version
from pyracast.plants.capacity import capacity_rows, history_start
from pyracast.plants.issued_forecasts import days_shown_live
from pyracast.plants.measurements import meter_configuration_snapshot, select_configuration_meter
from pyracast.plants.models import (
    MethodIssue,
    MethodIssueOrigin,
    MethodIssueStatus,
    Plant,
    PlantCapacity,
    PlantConfiguration,
    PlantMethodFacts,
    ProductionObservation,
)
from pyracast.shared_correction.centre_version import CENTRE_VERSIONS
from pyracast.stored_data import DamagedStoredDataError, log_fault

from .archived_weather import ArchiveAsked, archive_is_cut
from .assemble import canonical_json
from .gate import horizons, slot_day
from .inputs import recorded_left_out
from .models import RetrospectiveRefusalReason, RetrospectiveUnit, UnitOutcome
from .part_out import WHOLE_PLANT
from .standing_hours import Interruptions, interruptions
from .weather_history_eligibility import earlier_start


@dataclass(frozen=True, slots=True)
class Slot:
    target_date: date
    slot_at: datetime


class SlotState(StrEnum):
    ABSENT = "absent"
    # Readers show what was issued live for the day.
    HELD_LIVE = "held_live"
    # A live forecast that readers cannot show keeps the slot, and a slot stores one row a day.
    TAKEN = "taken"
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
    # Its outages are others now, and it still shows on the present meter point.
    shown_with_other_outages: bool = False
    source_version: str = ""
    # Calculations of another version stand on the day, shown or not.
    has_other_rows: bool = False
    # Why the live forecast of a taken slot cannot be shown.
    refusal: str = ""

    @property
    def stands(self) -> bool:
        return self.state in (SlotState.HELD_LIVE, SlotState.CURRENT)

    @property
    def ending(self) -> tuple[UnitOutcome, str] | None:
        """How the slot ends where nothing is calculated for it."""
        if self.state == SlotState.TAKEN:
            return UnitOutcome.NOT_COMPUTED, self.refusal
        return (UnitOutcome.ALREADY_THERE, "") if self.stands else None

    @property
    def by_an_earlier_method(self) -> bool:
        return self.state == SlotState.OTHER_VERSION or (
            self.state == SlotState.STALE and self.source_version != present_version.PRESENT_VERSION
        )

    @property
    def settled(self) -> bool:
        return self.ending is not None and not self.has_other_rows

    @property
    def only_to_clear(self) -> bool:
        """Nothing is calculated, but the day must not end with these rows left."""
        return self.ending is not None and self.has_other_rows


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
    # The digests of the fit that corrected it; None where its base stands alone.
    fit: Any
    # Calculated for a closing of the market, not for the morning's first look.
    for_closing: bool = False
    unchecked_interruptions: bool = False
    learns_price_stops: bool = False
    stood: Any = None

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
    # Where a forecast of each slot asked for is or would be stored.
    places: tuple[Slot, ...]
    shown_live: frozenset[date]
    # The slots that a live forecast keeps, and its status.
    taken: dict[Slot, str]
    # What a new forecast of the place would replace: its estimate, else one of another version.
    sources: dict[Slot, _Stored]
    with_other_rows: frozenset[date]

    def without_source(self, slot: Slot) -> SlotAssessment:
        if slot.target_date in self.shown_live:
            return SlotAssessment(slot, SlotState.HELD_LIVE)
        if (status := self.taken.get(slot)) is None:
            return SlotAssessment(slot, SlotState.ABSENT)
        # One that was issued is not shown because the plant's records moved on.
        issued = status == MethodIssueStatus.ISSUED
        refusal = RetrospectiveRefusalReason.SUPERSEDED_INPUTS if issued else status
        return SlotAssessment(slot, SlotState.TAKEN, refusal=refusal)


def _taken(rows: QuerySet[MethodIssue], slots: Sequence[Slot]) -> dict[Slot, str]:
    live = rows.filter(
        origin=MethodIssueOrigin.LIVE, slot_at__in={slot.slot_at for slot in slots}
    ).values_list("target_date", "slot_at", "status")
    return {Slot(day, at): status for day, at, status in live}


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
            fit=KeyTransform("fit", KeyTransform("calculation", "inputs")),
            for_closing=Q(inputs__has_key="weather_until"),
            unchecked_interruptions=Q(inputs__has_key="meter_sha256")
            & ~Q(inputs__has_key="checked_interruptions"),
            learns_price_stops=Q(inputs__has_key="learns_price_stops"),
            stood=Case(
                When(unchecked_interruptions=True, then=KeyTransform("stood_hours", "inputs"))
            ),
        )
        # The last of a day is the one readers show, unless one has the present morning's slot.
        .order_by("issued_at", "slot_at", "pk")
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
            "fit",
            "for_closing",
            "unchecked_interruptions",
            "learns_price_stops",
            "stood",
        )
    )


def _stored(plant: Plant, slots: Sequence[Slot], now: datetime) -> _Days:
    days = {slot.target_date for slot in slots}
    rows = MethodIssue.objects.filter(plant=plant, target_date__in=days)
    shown_live = days_shown_live(plant.pk, days, now)
    taken = _taken(rows, slots)
    estimates: dict[Slot, _Stored] = {}
    outdated: dict[date, _Stored] = {}
    newest: dict[date, Slot] = {}
    for day, at, *pins in _estimates(rows.filter(target_date__in=days - shown_live)):
        row = estimates[Slot(day, at)] = _Stored(*pins)
        # One from two mornings before cannot be made again at its own slot.
        if horizons(at, plant.region.timezone)[0] == day:
            newest[day] = Slot(day, at)
        if row.version != present_version.PRESENT_VERSION:
            outdated[day] = row
    # Beside a live forecast that keeps the slot, an estimate of the day is renewed where it is.
    places = tuple(newest.get(slot.target_date, slot) if slot in taken else slot for slot in slots)
    sources = {
        slot: source
        for slot in places
        if slot not in taken
        and (source := estimates.get(slot) or outdated.get(slot.target_date)) is not None
    }
    others = (
        rows.replaceable()
        .filter(present_version.of_another_version())
        .values_list("target_date", flat=True)
    )
    return _Days(places, shown_live, taken, sources, frozenset(others))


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
    archive: ArchiveAsked = archive_is_cut,
) -> tuple[SlotAssessment, ...]:
    days = _stored(plant, slots, now)
    assessed = (
        _classify_sources(plant, facts, capacity, days.sources, now, archive)
        if days.sources
        else {}
    )
    return tuple(
        replace(
            assessed.get(slot) or days.without_source(slot),
            has_other_rows=slot.target_date in days.with_other_rows,
        )
        for slot in days.places
    )


def _renews_for_the_closing(
    plant: Plant,
    facts: PlantMethodFacts,
    stored: Collection[_Stored],
    now: datetime,
    archive: ArchiveAsked,
) -> bool:
    """Whether the estimates of a morning are due for the market's closing: once, with the whole
    archive of weather and after the plant learns from as early as it can."""
    return (
        not all(row.for_closing for row in stored)
        and earlier_start(plant, facts, slot_day(now, plant.region.timezone)) is None
        and archive(plant.region, now)
    )


def _fit_since(row: _Stored, day: date) -> Mapping[str, str] | None:
    """The present fit of the day, where another one corrected the estimate."""
    present = present_version.PRESENT_VERSION
    if not settings.PYRACAST_FITS_PAST or row.fit is None or row.version != present:
        return None
    digests = CENTRE_VERSIONS[present].fit_on(day).digests
    return None if row.fit == digests else digests


def _source_state(row: _Stored, *, up_to_date: bool) -> SlotState:
    if not up_to_date:
        return SlotState.STALE
    if row.version != present_version.PRESENT_VERSION:
        return SlotState.OTHER_VERSION
    return SlotState.CURRENT


@lru_cache(maxsize=128)
def _learning_records(
    plant_id: int, start: datetime, cutoff: datetime
) -> tuple[tuple[int, datetime | None, bool], ...]:
    return tuple(
        (row.revision_id, row.learnt_from, row.called)
        for row in select_incidents(plant_id, start, cutoff, cutoff, learning=True)
    )


# Estimates made together share a fixed meter cutoff. Read that history once per set of
# exclusions, then look up the state at each morning without using subsequent readings.
@lru_cache(maxsize=128)
def _interruptions_at(
    plant: Plant,
    capacity: PlantCapacity,
    start: datetime,
    cutoff: datetime,
    basis: str,
    revisions: tuple[int, ...],
    omitted: tuple[Span, ...],
) -> Interruptions:
    configurations, watermark = meter_configuration_snapshot(plant, cutoff)
    rows, _ = select_configuration_meter(
        configurations,
        start,
        cutoff,
        cutoff,
        measurement_basis=basis,
        capacity=capacity,
        evidence_id_cutoff=watermark,
        incident_revision_ids=list(revisions),
    )
    return interruptions(capacity_rows(capacity), rows, omitted)


def _learning_changed(
    plant: Plant,
    capacity: PlantCapacity,
    start: datetime,
    row: _Stored,
    target_start: datetime,
    learnt_before: date,
) -> bool:
    cutoff = row.meter_known_by
    if (
        not row.unchecked_interruptions
        or plant.region.timezone != "Europe/Istanbul"
        or cutoff is None
        or cutoff <= start
    ):
        return False
    revisions = tuple(
        pk
        for pk, until, called in _learning_records(plant.pk, start, cutoff)
        if (until is None or target_start < until) and not (called and row.learns_price_stops)
    )
    left = recorded_left_out({"stood_hours": row.stood or [], "false_zeros": row.false_zeros or []})
    history = _interruptions_at(
        plant, capacity, start, cutoff, row.measurement_basis, revisions, left.spans
    )
    return history.applies_before(learnt_before)


def _classify_sources(
    plant: Plant,
    facts: PlantMethodFacts,
    capacity: PlantCapacity,
    stored: dict[Slot, _Stored],
    now: datetime,
    archive: ArchiveAsked,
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
    closing_due = _renews_for_the_closing(plant, facts, stored.values(), now, archive)
    present = present_version.PRESENT_VERSION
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
        fit = _fit_since(row, slot.target_date)
        fresh = previous == current and row.answered == explained and laid_over and fit is None
        corrected_at = corrections.made_after(row, learnt_before)
        # Another version's estimate is renewed by who renews versions, and then for the closing.
        for_closing = closing_due and not row.for_closing and row.version == present
        fresh = fresh and not for_closing and corrected_at is None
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
        if for_closing:
            identity["for_closing"] = True
        if fit is not None:
            identity["fit"] = fit
        if corrected_at is not None:
            identity["corrected_at"] = corrected_at.isoformat()
        if (
            fresh
            and row.version == present
            and _learning_changed(
                plant, capacity, start, row, bounds[slot.target_date][0], learnt_before
            )
        ):
            identity["interruptions"] = True
            fresh = False
        results[slot] = SlotAssessment(
            slot,
            SlotState.INVALID_EVIDENCE if invalid else _source_state(row, up_to_date=fresh),
            row.pk,
            row.mode,
            sha256(canonical_json(identity).encode()).hexdigest(),
            current,
            corrected_at,
            previous != current and row.measurement_basis == corrections.measurement_basis,
            source_version=row.version,
        )
    return results


def classify_slot(
    plant: Plant,
    facts: PlantMethodFacts,
    capacity: PlantCapacity,
    slot: Slot,
    now: datetime,
    archive: ArchiveAsked = archive_is_cut,
) -> SlotAssessment:
    return classify_slots(plant, facts, capacity, (slot,), now, archive)[0]


def replacement_stop(
    unit: RetrospectiveUnit,
    assessment: SlotAssessment | None,
) -> tuple[UnitOutcome, str] | None:
    # A live forecast that took the slot since moves the day's work to the slot of its estimate.
    if assessment is not None and assessment.slot == Slot(unit.target_date, unit.slot_at):
        if assessment.ending is not None:
            return assessment.ending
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
