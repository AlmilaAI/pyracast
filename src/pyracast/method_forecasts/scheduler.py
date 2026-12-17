import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import partial
from typing import TypedDict

from django.db import close_old_connections
from django.db.models import Case, Count, Exists, OuterRef, Q, QuerySet, When
from dramatiq import Actor

from pyracast.accounts.fairness import band, select_fair_ids
from pyracast.background.deadlines import PUBLISH_BATCH
from pyracast.background.failures import (
    BACK_OFF,
    Deferrals,
    ItemsFailedError,
    PhaseOutcome,
    isolate,
    log_failure,
    publish_after,
)
from pyracast.background.lease import claimable, holding
from pyracast.forecast_method.contract import Member
from pyracast.forecasts.jobs.ready import slot_bound_jobs
from pyracast.plants.layout import (
    layout_filters,
    with_latest_capacity_id,
)
from pyracast.plants.models import (
    Plant,
    PlantMethodFacts,
    active_plant,
)
from pyracast.regions.models import RegionStatus, approved_at_current_revision
from pyracast.update_clock import (
    MORNING_UTC,
    QUALIFIED_ZONES,
    catch_up_checks,
    morning_of,
    window_checks,
)

from .assemble import slot_day
from .fetching import LATE, RunOutcome
from .gate import gate_run
from .inputs import site_epoch_facts_queryset, valid_site_facts_queryset
from .models import MethodCheck, MethodSlotJob, SlotPhase, SlotStatus
from .morning_schedule import pending_morning_opportunity_ids, schedule_morning_opportunities
from .readiness import ever_issued_live_paid
from .slots import WAITING, claimable_slots, issuable, morning_to_open
from .weather_history_reconcile import reconcile_weather_availability, sweep_expired_weather_claims

logger = logging.getLogger(__name__)
DEFERRED = Deferrals(BACK_OFF)
TOMORROW_DUE_AFTER = timedelta(minutes=20)
LATE_MORNINGS_DAYS = 14
LATE_MORNINGS_MINIMUM = 3


def _schedule(facts: PlantMethodFacts, now: datetime) -> None:
    plant = facts.plant
    reference = morning_to_open(facts, now)
    if reference is None:
        return
    MethodSlotJob.objects.filter(
        plant=plant, slot_at__lt=reference, slot_at__time=MORNING_UTC.replace(tzinfo=None)
    ).filter(Q(status__in=WAITING) | claimable(SlotStatus.RUNNING, now)).update(
        status=SlotStatus.STALE,
        last_error="superseded",
        finished_at=now,
        lease_token=None,
        lease_expires_at=None,
        check_retry=None,
    )
    MethodSlotJob.objects.get_or_create(
        plant=plant, slot_at=reference, defaults={"available_at": window_checks(reference)[0]}
    )


def _schedule_enrolled(now: datetime) -> None:
    reference = morning_of(now)
    opened = MethodSlotJob.objects.filter(plant_id=OuterRef("plant_id"), slot_at=reference)
    enrolled = (
        valid_site_facts_queryset(reference, withdrawal_as_of=now)
        .filter(active_plant("plant__"), ~Exists(opened))
        .exclude(plant_id__in=DEFERRED.active(now))
        .select_related("plant__region")
        .order_by("plant_id", "-revision")
        .distinct("plant_id")
    )
    isolate(
        enrolled.iterator(),
        partial(_schedule, now=now),
        logger=logger,
        event="method_plant_failed",
        name=lambda facts: str(facts.plant_id),
        back_off=lambda facts: DEFERRED.defer(facts.plant_id, now),
    )


def awaiting_method_issue(now: datetime) -> Q:
    reference = morning_of(now)
    if now >= catch_up_checks(reference)[0]:
        return Q(pk__in=[])
    last = window_checks(reference)[-1]
    unfinished = MethodSlotJob.objects.filter(
        issuable(),
        Q(status=SlotStatus.PENDING)
        | Q(status=SlotStatus.RETRY, available_at__lte=last)
        | holding(SlotStatus.RUNNING, now),
        plant__region_id=OuterRef("binding__region_id"),
        plant__region__tenant__is_internal=False,
        plant__region__approved_binding_id=OuterRef("binding_id"),
        slot_at=reference,
        phase=SlotPhase.WINDOW,
    )
    return slot_bound_jobs() & Q(Exists(unfinished), scheduled_for__range=(reference, last))


def missing_tomorrow_reference(now: datetime) -> datetime:
    return morning_of(now - TOMORROW_DUE_AFTER)


def regions_missing_tomorrow(now: datetime) -> QuerySet[Plant, int]:
    reference = missing_tomorrow_reference(now)
    enrolled = site_epoch_facts_queryset().filter(
        plant_id=OuterRef("pk"), recorded_at__lte=reference
    )
    ever_issued = ever_issued_live_paid(now)
    saved = ever_issued.filter(reference_at__gte=reference)
    missing = Q()
    for zone in QUALIFIED_ZONES:
        day = slot_day(reference, zone) + timedelta(days=1)
        missing |= Q(~Exists(saved.filter(target_date=day)), region__timezone=zone)
    filters = layout_filters()
    return (
        with_latest_capacity_id(Plant.objects.active())
        .filter(
            approved_at_current_revision("region__"),
            Exists(enrolled),
            Exists(ever_issued),
            missing,
            filters.computable,
            region__approved_at__lte=reference,
        )
        .values_list("region_id", flat=True)
    )


class LateMorningCount(TypedDict):
    job__plant__region_id: int
    mornings: int


def _watched_checks(now: datetime) -> QuerySet[MethodCheck]:
    enrolled = PlantMethodFacts.objects.filter(
        plant_id=OuterRef("job__plant_id"), recorded_at__lte=now
    )
    return MethodCheck.objects.filter(
        active_plant("job__plant__"),
        approved_at_current_revision("job__plant__region__"),
        Exists(enrolled),
        job__plant__region__timezone__in=QUALIFIED_ZONES,
        finished_at__lte=now,
    )


def late_morning_counts(now: datetime) -> QuerySet[MethodCheck, LateMorningCount]:
    reference = morning_of(now)
    recent = tuple(reference - timedelta(days=day) for day in range(LATE_MORNINGS_DAYS))
    return (
        _watched_checks(now)
        .filter(job__slot_at__in=recent)
        .exclude(late_days=[])
        .order_by()
        .values("job__plant__region_id")
        .annotate(mornings=Count("job__slot_at", distinct=True))
        .filter(mornings__gte=LATE_MORNINGS_MINIMUM)
    )


@dataclass(frozen=True)
class LateMornings:
    count: int
    members: tuple[Member, ...]


def late_mornings(now: datetime) -> dict[int, LateMornings]:
    counts = {row["job__plant__region_id"]: row["mornings"] for row in late_morning_counts(now)}
    reference = morning_of(now)
    recent = tuple(reference - timedelta(days=day) for day in range(LATE_MORNINGS_DAYS))
    checks = (
        _watched_checks(now)
        .filter(job__slot_at__in=recent, job__plant__region_id__in=counts)
        .exclude(late_days=[])
        .values_list("job__plant__region_id", "issued")
    )
    members: dict[int, set[str]] = {region: set() for region in counts}
    for region, issued in checks:
        for row in issued:
            members[region].update(
                member for member, reason in row.get("fallbacks", {}).items() if reason in LATE
            )
    return {
        region: LateMornings(count, tuple(member for member in Member if member in members[region]))
        for region, count in counts.items()
    }


def unreadable_weather(now: datetime) -> QuerySet[MethodCheck]:
    reference = morning_of(now)
    if window_checks(reference)[-1] > now:
        reference -= timedelta(days=1)
    readable = (
        RunOutcome.COMPLETE,
        RunOutcome.HELD,
        RunOutcome.PARTIAL,
        RunOutcome.PERMANENT_GAP,
        RunOutcome.EMPTY,
    )
    flags = {}
    for member in Member:
        run = gate_run(member, reference).isoformat()
        identity = {"member": member.value, "run": run}
        recovered = Q()
        for outcome in readable:
            recovered |= Q(runs__contains=[{**identity, "outcome": outcome.value}])
        later = MethodCheck.objects.filter(
            recovered,
            job_id=OuterRef("job_id"),
            check_at__gt=OuterRef("check_at"),
            finished_at__lte=now,
        )
        invalid = MethodCheck.objects.filter(
            job_id=OuterRef("job_id"),
            runs__contains=[{**identity, "outcome": RunOutcome.INVALID.value}],
            finished_at__lte=now,
        ).filter(~Exists(later))
        flags[f"unreadable_{member.value}"] = Exists(invalid)
    selected = Q()
    for name in flags:
        selected |= Q(**{name: True})
    return (
        _watched_checks(now)
        .filter(job__slot_at=reference, check_at=window_checks(reference)[-1])
        .annotate(**flags)
        .filter(selected)
    )


def pending_method_job_ids(now: datetime) -> list[int]:
    outside_update_zone = (
        Q(status__in=WAITING)
        & ~Q(plant__region__timezone__in=QUALIFIED_ZONES)
        & ~Q(plant__region__status=RegionStatus.SUSPENDED)
    )
    changed_region = active_plant("plant__") & (
        Q(plant__region__status=RegionStatus.PENDING) | outside_update_zone
    )
    due = (
        claimable_slots(now)
        .filter(issuable() | changed_region)
        .alias(phase_rank=Case(When(phase=SlotPhase.WINDOW, then=0), default=1))
    )
    for internal in (False, True):
        ids = select_fair_ids(
            band("method", internal),
            due.filter(plant__region__tenant__is_internal=internal),
            tenant_field="plant__region__tenant_id",
            plant_field="plant_id",
            buckets=("phase_rank", "slot_at"),
            limit=PUBLISH_BATCH,
        )
        if ids:
            return ids
    return []


def dispatch_method_issues(
    weather: Actor[[int], None], actor: Actor[[int], None], now: datetime
) -> PhaseOutcome:
    reconcile_weather_availability()
    sweep_expired_weather_claims()
    published = 0
    failures = []
    for group, schedule, pending, target in (
        ("points", schedule_morning_opportunities, pending_morning_opportunity_ids, weather),
        ("plants", _schedule_enrolled, pending_method_job_ids, actor),
    ):
        try:
            published += publish_after(
                partial(schedule, now), partial(pending, now), target, logger=logger, phase="method"
            )
        except ItemsFailedError as error:
            published += error.published or 0
            failures.append(f"method_{group}_failed:{error.count}")
        except Exception as error:
            failures.append(type(error).__name__)
            log_failure(logger, "method_publish_failed", error, group=group)
            close_old_connections()
    return PhaseOutcome(published, ",".join(failures))
