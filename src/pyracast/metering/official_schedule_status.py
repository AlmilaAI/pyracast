from collections.abc import Iterable
from dataclasses import dataclass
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
    OfficialScheduleSnapshot,
    OfficialScheduleSource,
    ScheduleDiscoveryJob,
    ScheduleReceipt,
)
from pyracast.metering.official_schedule_discovery import official_schedule_discovery_status
from pyracast.metering.official_schedule_knowledge import latest_receipts
from pyracast.metering.official_schedule_precedence import (
    preferred_schedule_days,
    preferred_schedule_mappings,
    preferred_schedule_receipts,
)
from pyracast.metering.official_schedule_scheduler import (
    DAY,
    HISTORY_DAYS,
    collection_days,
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


def schedule_steps(plant: Plant, now: datetime) -> ScheduleSteps:
    today = now.astimezone(TIMEZONE).date()
    discovery = official_schedule_discovery_status(plant.pk, now=now)
    collection = schedule_collection(plant, today, discovery, include_refusal=False)
    facts = schedule_collection_facts(plant, today)
    return ScheduleSteps(
        needs_mapping_review(collection, facts),
        bool(unconfirmed_plan_days(plant)),
        len(facts.missed),
    )


def schedule_collection(
    plant: Plant,
    today: date,
    discovery: ScheduleDiscoveryJob | None,
    *,
    include_refusal: bool = True,
) -> OfficialScheduleCollection:
    mappings = eligible_collection_mappings().filter(plant=plant, starts_on__lte=today)
    held = mapping_change_holds().filter(connection_revision_id=OuterRef("connection_revision_id"))
    source, on_hold = preferred_schedule_mappings(mappings, today).annotate(
        on_hold=Exists(held)
    ).values_list("source", "on_hold").first() or (None, False)
    history_available = source is not None or mappings.exists()
    reason = discovery.last_error if discovery else ""
    status: CollectionStatus
    if source == OfficialScheduleSource.MANUAL:
        status = "manual"
    elif (
        reason
        in (
            OfficialScheduleDiscoveryError.UNMATCHED,
            OfficialScheduleDiscoveryError.AMBIGUOUS,
            OfficialScheduleDiscoveryError.MAPPING_CHANGED,
            OfficialScheduleDiscoveryError.REVOKED,
        )
        or on_hold
    ):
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
    elif EpiasConnection.objects.filter(plant=plant, enabled=True).exists():
        status = "pending"
    elif history_available:
        status = "historical"
    else:
        status = "disconnected"
    return OfficialScheduleCollection(
        status, history_available, _refusal(plant) if include_refusal else ""
    )


def _refusal(plant: Plant) -> str:
    if regions_with_capacity_refused_official_schedules().filter(mapping__plant=plant).exists():
        return "capacity_refused"
    projected = OfficialScheduleSnapshot.objects.filter(
        mapping_id=OuterRef("mapping_id"), target_date=OuterRef("target_date")
    )
    withheld = OfficialScheduleJob.objects.filter(
        ~Exists(projected),
        mapping__in=preferred_schedule_mappings(
            eligible_collection_mappings(), OuterRef("target_date")
        ),
        mapping__plant=plant,
        status=EpiasJobStatus.FAILED,
        last_error="coherence_unproven",
    )
    return "coherence_unproven" if withheld.exists() else ""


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


def unconfirmed_plan_days(plant: Plant) -> tuple[UnconfirmedPlanDays, ...]:
    mappings = eligible_mappings().filter(plant=plant, source=OfficialScheduleSource.EPIAS_PMS)
    days = _stored_days_before_confirmation(ScheduleReceipt.objects.filter(mapping__in=mappings))
    rows = (
        days.values("mapping_id", "mapping__starts_on", "scope_end")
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


def schedule_collection_facts(plant: Plant, today: date) -> ScheduleCollectionFacts:
    floor = today - (HISTORY_DAYS - 1) * DAY
    days = collection_days(plant.pk, floor, today)
    expected = {(mapping.pk, day) for day, mapping in days.items()}
    saved = _received(expected, floor, today)
    received = {day for _, day in saved}
    settled = set()
    missed = []
    for day, status, is_missed in settled_collection_jobs(days):
        settled.add(day)
        if is_missed:
            missed.append(MissedScheduleDay(day, status == EpiasJobStatus.AWAITING_PUBLICATION))
    missing = days.keys() - received
    review_needed = (
        mapping_change_holds()
        .filter(connection_revision_id__in={days[day].connection_revision_id for day in missing})
        .exists()
    )
    coverage = (
        ScheduleCoverage(
            first=min(days),
            expected=len(days),
            received=len(received),
            withheld=sum(outcome == "withheld" for outcome in saved.values()),
            waiting=len(missing - settled),
        )
        if days
        else None
    )
    return ScheduleCollectionFacts(coverage, tuple(missed), review_needed)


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


def latest_schedule_archive(plant: Plant) -> OfficialScheduleSnapshot | None:
    ids = _saved(plant).filter(outcome="coherent").values("snapshot_id")
    return (
        OfficialScheduleSnapshot.objects.filter(pk__in=ids)
        .defer("unit_series")
        .order_by("-target_date", "-retrieved_at")
        .first()
    )


def schedule_recheck(plant: Plant, day: date) -> OfficialScheduleJob | None:
    mappings = preferred_schedule_mappings(eligible_mappings().filter(plant=plant), day)
    return OfficialScheduleJob.objects.filter(
        mapping__in=mappings, target_date=day, recheck_requested_at__isnull=False
    ).first()
