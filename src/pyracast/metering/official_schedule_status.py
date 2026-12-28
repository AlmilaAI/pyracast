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
from pyracast.metering.official_schedule_history import PlanHistory
from pyracast.metering.official_schedule_knowledge import (
    latest_receipts,
    standing_basis_confirmations,
)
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
    "unmatched",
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
    held_day_missing: bool


@dataclass(frozen=True, slots=True)
class ScheduleSteps:
    review: bool
    basis: bool
    missed: int


def needs_mapping_review(collection: OfficialScheduleCollection, *, held_day_missing: bool) -> bool:
    return collection.status in ("review", "stopped") or held_day_missing


def schedule_steps(plant_ids: Collection[int], now: datetime) -> dict[int, ScheduleSteps]:
    today = now.astimezone(TIMEZONE).date()
    first = _first_collection_day(today)
    mappings = _collection_mappings(plant_ids, today)
    collections = _collections(mappings, today, current_discoveries(plant_ids, now=now))
    days_by_plant = {
        plant_id: preferred_schedule_days(rows, first, today) for plant_id, rows in mappings.items()
    }
    used = {mapping for days in days_by_plant.values() for mapping in days.values()}
    held_days = {
        (mapping.pk, day)
        for days in days_by_plant.values()
        for day, mapping in days.items()
        if mapping.on_hold
    }
    received = _received(held_days, first, today)
    settled = _settled_days(used, first, today)
    days_to_check = (held_days - received.keys()) | {
        key for key, missed in settled.items() if missed is not None
    }
    history = PlanHistory.read({mapping_id for mapping_id, _ in days_to_check}, first, today)
    days_by_plant = {
        plant_id: history.expected_days(days) for plant_id, days in days_by_plant.items()
    }
    unconfirmed = set(
        _unconfirmed_days(plant_ids).values_list("mapping__plant_id", flat=True).distinct()
    )
    return {
        plant_id: ScheduleSteps(
            review=needs_mapping_review(
                collections[plant_id], held_day_missing=_held_day_missing(days, received)
            ),
            basis=plant_id in unconfirmed,
            missed=len(_missed_days(days, settled)),
        )
        for plant_id, days in days_by_plant.items()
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
    mappings = _collection_mappings((plant.pk,), today)
    collection = _collections(mappings, today, discoveries)[plant.pk]
    return replace(collection, refusal=_refusal(plant))


def _collections(
    mappings_by_plant: Mapping[int, list[_HeldMapping]],
    today: date,
    discoveries: Mapping[int, ScheduleDiscoveryJob],
) -> dict[int, OfficialScheduleCollection]:
    connected = set(
        EpiasConnection.objects.filter(plant_id__in=mappings_by_plant, enabled=True).values_list(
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
        for plant_id, mappings in mappings_by_plant.items()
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
        OfficialScheduleDiscoveryError.AMBIGUOUS,
        OfficialScheduleDiscoveryError.MAPPING_CHANGED,
        OfficialScheduleDiscoveryError.REVOKED,
    ) or (mapping is not None and mapping.on_hold):
        status = "review"
    elif source == OfficialScheduleSource.EPIAS_PMS:
        status = "verified"
    elif reason == OfficialScheduleDiscoveryError.UNMATCHED:
        status = "unmatched"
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
    confirmations = standing_basis_confirmations().filter(mapping_id=OuterRef("mapping_id"))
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
    confirmed_from_start = standing_basis_confirmations().filter(
        mapping_id=OuterRef("pk"),
        knowledge__available_at__isnull=False,
        starts_on__lte=OuterRef("starts_on"),
    )
    mappings = eligible_mappings().filter(
        ~Exists(confirmed_from_start),
        plant_id__in=plant_ids,
        source=OfficialScheduleSource.EPIAS_PMS,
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
    items = list(rows)
    if not items:
        return ()
    history = PlanHistory.read(
        {key for key, _, _, _ in items}, min(first for _, _, first, _ in items)
    )
    return tuple(
        UnconfirmedPlanDays(key, count, next(history.spans(key, first, end))[0], end)
        for key, count, first, end in items
    )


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


def schedule_collection_facts(plant: Plant, today: date) -> ScheduleCollectionFacts:
    first = _first_collection_day(today)
    mappings = _collection_mappings((plant.pk,), today)[plant.pk]
    history = PlanHistory.read({mapping.pk for mapping in mappings}, first, today)
    days = history.expected_days(preferred_schedule_days(mappings, first, today))
    expected = {(mapping.pk, day) for day, mapping in days.items()}
    received = _received(expected, first, today)
    settled = _settled_days(days.values(), first, today)
    coverage = (
        ScheduleCoverage(
            first=min(days),
            expected=len(expected),
            received=len(received),
            withheld=sum(outcome == "withheld" for outcome in received.values()),
            waiting=len(expected - received.keys() - settled.keys()),
        )
        if days
        else None
    )
    return ScheduleCollectionFacts(
        coverage,
        _missed_days(days, settled),
        held_day_missing=_held_day_missing(days, received),
    )


def _first_collection_day(today: date) -> date:
    return today - (HISTORY_DAYS - 1) * DAY


def _settled_days(
    mappings: Iterable[OfficialScheduleMapping], first: date, last: date
) -> dict[tuple[int, date], MissedScheduleDay | None]:
    return {
        (mapping_id, day): MissedScheduleDay(day, status == EpiasJobStatus.AWAITING_PUBLICATION)
        if is_missed
        else None
        for mapping_id, day, status, is_missed in settled_collection_jobs(
            {mapping.pk for mapping in mappings}, first, last
        )
    }


def _missed_days(
    days: Mapping[date, OfficialScheduleMapping],
    settled: Mapping[tuple[int, date], MissedScheduleDay | None],
) -> tuple[MissedScheduleDay, ...]:
    return tuple(
        missed
        for day, mapping in sorted(days.items(), key=lambda item: item[0], reverse=True)
        if (missed := settled.get((mapping.pk, day))) is not None
    )


def _held_day_missing(
    days: Mapping[date, _HeldMapping], received: Mapping[tuple[int, date], str]
) -> bool:
    return any(
        mapping.on_hold and (mapping.pk, day) not in received for day, mapping in days.items()
    )


def schedule_progress(plant: Plant, first: date, last: date) -> OfficialScheduleProgress:
    mappings = list(
        eligible_mappings()
        .filter(plant=plant, starts_on__lte=last)
        .filter(Q(ends_before__isnull=True) | Q(ends_before__gt=first))
    )
    preferred = preferred_schedule_days(mappings, first, last)
    history = PlanHistory.read({mapping.pk for mapping in mappings}, first, last)
    expected = history.expected_days(preferred)
    covered = {(mapping.pk, day) for day, mapping in expected.items()}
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
    unconfigured = (last - first).days + 1 - len(preferred)
    requested = len(covered) + unconfigured
    return OfficialScheduleProgress(
        requested=requested,
        archived=sum(outcome == "coherent" for outcome in saved.values()),
        withheld=sum(outcome == "withheld" for outcome in saved.values()),
        queued=len(states[EpiasJobStatus.PENDING]) + len(states[EpiasJobStatus.RUNNING]),
        unavailable=len(states[EpiasJobStatus.AWAITING_PUBLICATION]),
        failed=len(states[EpiasJobStatus.FAILED]),
        unconfigured=unconfigured,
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
