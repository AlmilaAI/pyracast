from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import date, datetime
from typing import TYPE_CHECKING, Literal, TypedDict

from django.db.models import Count, Exists, F, OuterRef, Q, QuerySet, Subquery
from django.db.models.functions import Least

from pyracast.epias import TIMEZONE
from pyracast.metering.models import (
    EpiasConnection,
    EpiasJobStatus,
    OfficialScheduleBasis,
    OfficialScheduleDiscoveryError,
    OfficialScheduleJob,
    OfficialScheduleMapping,
    OfficialScheduleSource,
    ScheduleDiscoveryJob,
    ScheduleReceipt,
)
from pyracast.metering.official_schedule_discovery import current_discoveries
from pyracast.metering.official_schedule_knowledge import latest_receipts
from pyracast.metering.official_schedule_precedence import (
    preferred_schedule_days,
    preferred_schedule_mappings,
    preferred_schedule_receipts,
)
from pyracast.metering.official_schedule_scheduler import (
    DAY,
    HISTORY_DAYS,
    eligible_collection_mappings,
    eligible_mappings,
    mapping_change_holds,
    settled_collection_jobs,
)
from pyracast.metering.status import regions_with_capacity_refused_official_schedules
from pyracast.plants.models import MeasurementBasis, Plant

if TYPE_CHECKING:
    from django_stubs_ext import WithAnnotations


@dataclass(frozen=True)
class OfficialScheduleProgress:
    requested: int
    archived: int
    queued: int
    unavailable: int
    failed: int
    unconfigured: int
    withheld: int = 0

    @property
    def missing(self) -> int:
        return self.requested - self.archived - self.withheld


type CollectionStatus = Literal[
    "verified",
    "manual",
    "review",
    "stopped",
    "unavailable",
    "pending",
    "historical",
    "disconnected",
]


@dataclass(frozen=True, slots=True)
class OfficialScheduleCollection:
    status: CollectionStatus
    history_available: bool
    refusal: str = ""


@dataclass(frozen=True, slots=True)
class UnconfirmedPlanDays:
    mapping_id: int
    days: int
    starts_on: date
    ends_before: date | None


@dataclass(frozen=True, slots=True)
class BasisPeriod:
    first: date
    ends_before: date | None
    basis: MeasurementBasis


@dataclass(frozen=True, slots=True)
class MissedScheduleDay:
    day: date
    unpublished: bool


@dataclass(frozen=True, slots=True)
class ScheduleCoverage:
    first: date
    expected: int
    received: int
    waiting: int
    withheld: int = 0


@dataclass(frozen=True, slots=True)
class ScheduleCollectionFacts:
    coverage: ScheduleCoverage | None
    missed: tuple[MissedScheduleDay, ...]
    review_needed: bool


@dataclass(frozen=True, slots=True)
class ScheduleSteps:
    review: bool
    basis: bool
    missed: int


def needs_mapping_review(
    collection: OfficialScheduleCollection, facts: ScheduleCollectionFacts
) -> bool:
    return collection.status in ("review", "stopped") or facts.review_needed


def schedule_steps(plant_ids: Collection[int], now: datetime) -> dict[int, ScheduleSteps]:
    today = now.astimezone(TIMEZONE).date()
    collections = _collections(plant_ids, today, current_discoveries(plant_ids, now=now))
    facts = schedule_collection_facts(plant_ids, today)
    unconfirmed = set(
        _unconfirmed_days(plant_ids).values_list("mapping__plant_id", flat=True).distinct()
    )
    return {
        plant_id: ScheduleSteps(
            needs_mapping_review(collections[plant_id], facts[plant_id]),
            plant_id in unconfirmed,
            len(facts[plant_id].missed),
        )
        for plant_id in plant_ids
    }


class _Hold(TypedDict):
    on_hold: bool


type _HeldMapping = WithAnnotations[OfficialScheduleMapping, _Hold]


def _collection_mappings(plant_ids: Collection[int], today: date) -> dict[int, list[_HeldMapping]]:
    held = mapping_change_holds().filter(connection_revision_id=OuterRef("connection_revision_id"))
    mappings: dict[int, list[_HeldMapping]] = {plant_id: [] for plant_id in plant_ids}
    for mapping in (
        eligible_collection_mappings()
        .filter(plant_id__in=plant_ids, starts_on__lte=today)
        .annotate(on_hold=Exists(held))
    ):
        mappings[mapping.plant_id].append(mapping)
    return mappings


def schedule_collection(
    plant: Plant, today: date, discovery: ScheduleDiscoveryJob | None
) -> OfficialScheduleCollection:
    discoveries = {plant.pk: discovery} if discovery else {}
    collection = _collections((plant.pk,), today, discoveries)[plant.pk]
    return replace(collection, refusal=_refusal(plant))


def _collections(
    plant_ids: Collection[int], today: date, discoveries: Mapping[int, ScheduleDiscoveryJob]
) -> dict[int, OfficialScheduleCollection]:
    connected = set(
        EpiasConnection.objects.filter(plant_id__in=plant_ids, enabled=True).values_list(
            "plant_id", flat=True
        )
    )
    return {
        plant_id: OfficialScheduleCollection(
            _collection_status(
                preferred_schedule_days(mappings, today, today).get(today),
                discoveries.get(plant_id),
                connected=plant_id in connected,
                history_available=bool(mappings),
            ),
            history_available=bool(mappings),
        )
        for plant_id, mappings in _collection_mappings(plant_ids, today).items()
    }


def _collection_status(
    mapping: _HeldMapping | None,
    discovery: ScheduleDiscoveryJob | None,
    *,
    connected: bool,
    history_available: bool,
) -> CollectionStatus:
    source = mapping.source if mapping else None
    reason = discovery.last_error if discovery else ""
    status: CollectionStatus
    if source == OfficialScheduleSource.MANUAL:
        status = "manual"
    elif reason in (
        OfficialScheduleDiscoveryError.UNMATCHED,
        OfficialScheduleDiscoveryError.AMBIGUOUS,
        OfficialScheduleDiscoveryError.MAPPING_CHANGED,
        OfficialScheduleDiscoveryError.REVOKED,
    ) or (mapping is not None and mapping.on_hold):
        status = "review"
    elif source == OfficialScheduleSource.EPIAS_PMS:
        status = "verified"
    elif (
        discovery
        and discovery.status == EpiasJobStatus.FAILED
        and reason == OfficialScheduleDiscoveryError.PROVIDER_FAILURE
    ):
        status = "stopped"
    elif reason in (
        OfficialScheduleDiscoveryError.PROVIDER_FAILURE,
        OfficialScheduleDiscoveryError.CREDENTIALS_UNAVAILABLE,
    ):
        status = "unavailable"
    elif discovery and discovery.status == EpiasJobStatus.SUCCEEDED:
        status = "review"
    elif connected:
        status = "pending"
    elif history_available:
        status = "historical"
    else:
        status = "disconnected"
    return status


def _refusal(plant: Plant) -> str:
    if regions_with_capacity_refused_official_schedules().filter(mapping__plant=plant).exists():
        return "capacity_refused"
    return ""


class StoredDayScope(TypedDict):
    scope_end: date | None


def _stored_days_before_confirmation(
    receipts: QuerySet[ScheduleReceipt], *, after: date | None = None
) -> QuerySet[WithAnnotations[ScheduleReceipt, StoredDayScope]]:
    confirmations = OfficialScheduleBasis.objects.filter(mapping_id=OuterRef("mapping_id"))
    if after is not None:
        confirmations = confirmations.filter(starts_on__gt=after)
    else:
        confirmations = confirmations.filter(knowledge__available_at__isnull=False)
    next_start = confirmations.order_by("starts_on").values("starts_on")[:1]
    return (
        preferred_schedule_receipts(latest_receipts(receipts).filter(outcome="coherent"))
        .annotate(scope_end=Least("mapping__ends_before", Subquery(next_start)))
        .filter(Q(scope_end__isnull=True) | Q(target_date__lt=F("scope_end")))
    )


def _unconfirmed_days(
    plant_ids: Collection[int],
) -> QuerySet[WithAnnotations[ScheduleReceipt, StoredDayScope]]:
    mappings = eligible_mappings().filter(
        plant_id__in=plant_ids, source=OfficialScheduleSource.EPIAS_PMS
    )
    return _stored_days_before_confirmation(ScheduleReceipt.objects.filter(mapping__in=mappings))


def unconfirmed_plan_days(plant: Plant) -> tuple[UnconfirmedPlanDays, ...]:
    rows = (
        _unconfirmed_days((plant.pk,))
        .values("mapping_id", "mapping__starts_on", "scope_end")
        .annotate(days=Count("target_date", distinct=True))
        .order_by("mapping__starts_on", "mapping_id")
        .values_list("mapping_id", "days", "mapping__starts_on", "scope_end")
    )
    return tuple(UnconfirmedPlanDays(*row) for row in rows)


def confirmed_plan_days(mapping_id: int, starts_on: date) -> int:
    snapshots = ScheduleReceipt.objects.filter(mapping_id=mapping_id, target_date__gte=starts_on)
    days = _stored_days_before_confirmation(snapshots, after=starts_on)
    return days.values("target_date").distinct().count()


def basis_periods(
    confirmations: Iterable[OfficialScheduleBasis], ends_before: date | None
) -> tuple[BasisPeriod, ...]:
    # Match official_schedule_hours when multiple confirmations start on the same day.
    latest = {
        record.starts_on: MeasurementBasis(record.measurement_basis)
        for record in sorted(confirmations, key=lambda record: (record.confirmed_at, record.pk))
    }
    periods: list[BasisPeriod] = []
    for first, basis in sorted(latest.items(), reverse=True):
        if ends_before is not None and first >= ends_before:
            continue
        if periods and periods[-1].basis == basis:
            periods[-1] = BasisPeriod(first, periods[-1].ends_before, basis)
        else:
            periods.append(BasisPeriod(first, ends_before, basis))
        ends_before = first
    return tuple(reversed(periods))


def schedule_collection_facts(
    plant_ids: Collection[int], today: date
) -> dict[int, ScheduleCollectionFacts]:
    floor = today - (HISTORY_DAYS - 1) * DAY
    days_by_plant = {
        plant_id: preferred_schedule_days(mappings, floor, today)
        for plant_id, mappings in _collection_mappings(plant_ids, today).items()
    }
    expected = {
        (mapping.pk, day) for days in days_by_plant.values() for day, mapping in days.items()
    }
    received = _received(expected, floor, today)
    settled = {
        (mapping_id, day): MissedScheduleDay(day, status == EpiasJobStatus.AWAITING_PUBLICATION)
        if is_missed
        else None
        for mapping_id, day, status, is_missed in settled_collection_jobs(
            {mapping_id for mapping_id, _ in expected}, floor, today
        )
    }
    return {
        plant_id: _collection_facts(days, received, settled)
        for plant_id, days in days_by_plant.items()
    }


def _collection_facts(
    days: Mapping[date, _HeldMapping],
    received: Mapping[tuple[int, date], str],
    settled: Mapping[tuple[int, date], MissedScheduleDay | None],
) -> ScheduleCollectionFacts:
    keys = {(mapping.pk, day) for day, mapping in days.items()}
    missing = keys - received.keys()
    missed = (day for key in keys & settled.keys() if (day := settled[key]) is not None)
    coverage = (
        ScheduleCoverage(
            first=min(days),
            expected=len(keys),
            received=len(keys) - len(missing),
            withheld=sum(received[key] == "withheld" for key in keys - missing),
            waiting=len(missing - settled.keys()),
        )
        if days
        else None
    )
    return ScheduleCollectionFacts(
        coverage,
        tuple(sorted(missed, key=lambda missed_day: missed_day.day, reverse=True)),
        review_needed=any(days[day].on_hold for _, day in missing),
    )


def schedule_progress(plant: Plant, first: date, last: date) -> OfficialScheduleProgress:
    mappings = list(
        eligible_mappings()
        .filter(plant=plant, starts_on__lte=last)
        .filter(Q(ends_before__isnull=True) | Q(ends_before__gt=first))
    )
    covered = {
        (mapping.pk, day) for day, mapping in preferred_schedule_days(mappings, first, last).items()
    }
    dates = (first, last)
    mapping_ids = [mapping.pk for mapping in mappings]
    saved = _received(covered, first, last)
    rows = OfficialScheduleJob.objects.filter(
        mapping_id__in=mapping_ids, target_date__range=dates
    ).values_list("mapping_id", "target_date", "status")
    states: dict[EpiasJobStatus, set[tuple[int, date]]] = {
        status: set()
        for status in (
            EpiasJobStatus.PENDING,
            EpiasJobStatus.RUNNING,
            EpiasJobStatus.AWAITING_PUBLICATION,
            EpiasJobStatus.FAILED,
        )
    }
    for mapping_id, day, status in rows:
        identity = (mapping_id, day)
        if status in states and identity in covered and identity not in saved:
            states[EpiasJobStatus(status)].add(identity)
    requested = (last - first).days + 1
    return OfficialScheduleProgress(
        requested=requested,
        archived=sum(outcome == "coherent" for outcome in saved.values()),
        withheld=sum(outcome == "withheld" for outcome in saved.values()),
        queued=len(states[EpiasJobStatus.PENDING]) + len(states[EpiasJobStatus.RUNNING]),
        unavailable=len(states[EpiasJobStatus.AWAITING_PUBLICATION]),
        failed=len(states[EpiasJobStatus.FAILED]),
        unconfigured=requested - len(covered),
    )


def _received(
    expected: set[tuple[int, date]], first: date, last: date
) -> dict[tuple[int, date], str]:
    rows = latest_receipts(
        ScheduleReceipt.objects.filter(
            mapping_id__in={key for key, _ in expected}, target_date__range=(first, last)
        )
    )
    return {
        (key, day): outcome
        for key, day, outcome in rows.values_list("mapping_id", "target_date", "outcome")
        if (key, day) in expected
    }


def _saved(plant: Plant) -> QuerySet[ScheduleReceipt]:
    mappings = eligible_mappings().filter(plant=plant)
    return preferred_schedule_receipts(
        latest_receipts(ScheduleReceipt.objects.filter(mapping__in=mappings))
    )


def has_saved_schedule_evidence(plant: Plant) -> bool:
    return _saved(plant).exists()


@dataclass(frozen=True)
class LatestScheduleArchive:
    target_date: date
    saved_at: datetime


def latest_schedule_archive(plant: Plant) -> LatestScheduleArchive | None:
    row = (
        _saved(plant)
        .filter(outcome="coherent")
        .order_by("-target_date", "-knowledge__sequence")
        .values_list("target_date", "knowledge__available_at")
        .first()
    )
    return LatestScheduleArchive(row[0], row[1]) if row and row[1] is not None else None


def schedule_recheck(plant: Plant, day: date) -> OfficialScheduleJob | None:
    mappings = preferred_schedule_mappings(eligible_mappings().filter(plant=plant), day)
    return OfficialScheduleJob.objects.filter(
        mapping__in=mappings, target_date=day, recheck_requested_at__isnull=False
    ).first()
