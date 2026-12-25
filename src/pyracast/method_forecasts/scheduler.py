import logging
from collections.abc import Callable, Collection
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import partial
from typing import TypedDict

from django.db import close_old_connections
from django.db.models import Case, Count, Exists, OuterRef, Q, QuerySet, When
from dramatiq import Actor

from pyracast.accounts.fairness import band, select_fair_ids
from pyracast.background.deadlines import HEARTBEAT_LAG, LEASE, PUBLISH_BATCH
from pyracast.background.failures import (
    BACK_OFF,
    Deferrals,
    ItemsFailedError,
    PhaseOutcome,
    isolate,
    log_failure,
    publish_after,
    published_count,
    queued_messages,
    run_steps,
)
from pyracast.background.lease import claimable, holding
from pyracast.forecast_method.contract import Member
from pyracast.hosted_weather.models import MorningOpportunity, MorningOpportunityStatus
from pyracast.plants.layout import (
    LAYOUT_REFUSALS,
    layout_filters,
    with_latest_capacity_id,
)
from pyracast.plants.models import (
    CORRECTION,
    FAILED_VERSIONS,
    MethodIssue,
    MethodIssueOrigin,
    MethodIssueStatus,
    Plant,
    PlantMethodFacts,
    active_plant,
)
from pyracast.plants.morning_work import available_slots, morning_phase
from pyracast.regions.customer_order import (
    mailed_regions,
    plant_rank,
    region_ids,
    told_a_forecast,
    unseen_by_customers,
)
from pyracast.regions.models import Region, RegionStatus, approved_at_current_revision
from pyracast.update_clock import (
    MORNING_UTC,
    QUALIFIED_ZONES,
    active_due_shadow_slots,
    due_shadow_slots,
    morning_of,
    update_windows,
    window_checks,
)

from .assemble import slot_day
from .fetching import LATE, RunOutcome
from .gate import gate_run
from .inputs import site_epoch_facts_queryset, valid_site_facts_queryset
from .models import MethodCheck, MethodSlotJob, SlotPhase, SlotStatus
from .morning_schedule import pending_morning_opportunity_ids, schedule_morning_opportunities
from .readiness import ever_issued_live_paid, issued_as_the_plant_is_now
from .retrospective_throttle import live_work_open
from .slots import (
    WAITING,
    claimable_slots,
    issuable,
    morning_to_open,
    open_method_slots,
    slot_to_open,
)
from .weather_history_reconcile import reconcile_weather_availability, sweep_expired_weather_claims

logger = logging.getLogger(__name__)
DEFERRED = Deferrals(BACK_OFF)
SHADOW_DEFERRED = Deferrals(BACK_OFF)
# A morning forecasts its own day and the two after it.
REACH_OF_A_MORNING = timedelta(days=3)
TOMORROW_DUE_AFTER = timedelta(minutes=20)
SHADOW_DUE_AFTER = timedelta(minutes=60)
CLEAN_SHADOW_FAILED = (*LAYOUT_REFUSALS, "no_configuration", "facts_incomplete")
CLEAN_SHADOW_STALE = ("region_changed", "schedule_changed", "waiting_for_weather")
LATE_MORNINGS_DAYS = 14
LATE_MORNINGS_MINIMUM = 3
# A forward update and an access check share the queue with the morning's messages.
OTHER_METHOD_MESSAGES = 2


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
        list(enrolled),
        partial(_schedule, now=now),
        logger=logger,
        event="method_plant_failed",
        name=lambda facts: str(facts.plant_id),
        back_off=lambda facts: DEFERRED.defer(facts.plant_id, now),
    )


def _schedule_shadow_slot(facts: PlantMethodFacts, slot: datetime, now: datetime) -> None:
    if slot_to_open(facts, slot, now) is None:
        return
    MethodSlotJob.objects.get_or_create(
        plant=facts.plant,
        slot_at=slot,
        defaults={"phase": SlotPhase.SHADOW, "available_at": slot},
    )


def _schedule_shadow(now: datetime) -> None:
    due = due_shadow_slots(now)
    if not due:
        return
    active = active_due_shadow_slots(now)
    expired = tuple(slot for slot in due if slot not in active)
    MethodSlotJob.objects.filter(
        Q(slot_at__in=expired) | Q(slot_at__lt=morning_of(now)),
        Q(status__in=WAITING) | claimable(SlotStatus.RUNNING, now),
        phase=SlotPhase.SHADOW,
    ).update(
        status=SlotStatus.STALE,
        last_error="superseded",
        finished_at=now,
        lease_token=None,
        lease_expires_at=None,
        check_retry=None,
    )
    for slot in active:
        opened = MethodSlotJob.objects.filter(plant_id=OuterRef("plant_id"), slot_at=slot)
        enrolled = (
            valid_site_facts_queryset(slot, withdrawal_as_of=now)
            .filter(
                active_plant("plant__"),
                ~Exists(opened),
                plant__region__in=mailed_regions().values("pk"),
            )
            .exclude(plant_id__in=SHADOW_DEFERRED.active(now))
            .select_related("plant__region")
            .order_by("plant_id", "-revision")
            .distinct("plant_id")
        )
        isolate(
            list(enrolled),
            partial(_schedule_shadow_slot, slot=slot, now=now),
            logger=logger,
            event="method_shadow_plant_failed",
            name=lambda facts: str(facts.plant_id),
            back_off=lambda facts: SHADOW_DEFERRED.defer(facts.plant_id, now),
        )


def morning_goes_on(now: datetime) -> Q:
    """Whether the one forecast worker works on this morning's weather looks and forecasts."""
    reference, since = morning_of(now), now - HEARTBEAT_LAG
    forecasts = MethodSlotJob.objects.filter(
        holding(SlotStatus.RUNNING, now) | Q(finished_at__gte=since),
        morning_phase(),
        slot_at=reference,
    )
    checks = MethodCheck.objects.filter(job__slot_at=reference, finished_at__gte=since)
    looks = MorningOpportunity.objects.filter(
        holding(MorningOpportunityStatus.RUNNING, now) | Q(sealed_at__gte=since),
        reference_at=reference,
    )
    return Q(Exists(forecasts)) | Q(Exists(checks)) | Q(Exists(looks))


def silent_forecasts_in_turn(
    now: datetime, customers: QuerySet[Region] | None = None
) -> QuerySet[MethodSlotJob]:
    """Forecasts nobody outside Pyracast sees: they follow all others, so while the morning goes on
    a long wait is no fault."""
    return open_method_slots(now, now).filter(
        morning_goes_on(now), unseen_by_customers("plant__region", region_ids, customers)
    )


def missing_tomorrow_reference(now: datetime) -> datetime:
    return morning_of(now - TOMORROW_DUE_AFTER)


def regions_missing_tomorrow(
    now: datetime, *, plants_in_turn: Collection[int] | None = None
) -> QuerySet[Plant, int]:
    """`plants_in_turn` are those of `silent_forecasts_in_turn`, where the caller has read them."""
    if plants_in_turn is None:
        plants_in_turn = list(silent_forecasts_in_turn(now).values_list("plant_id", flat=True))
    reference = missing_tomorrow_reference(now)
    enrolled = site_epoch_facts_queryset().filter(
        plant_id=OuterRef("pk"), recorded_at__lte=reference
    )
    ever_issued = issued_as_the_plant_is_now(now)
    saved = ever_issued.filter(reference_at__gte=reference)
    missing = Q()
    for zone in QUALIFIED_ZONES:
        day = slot_day(reference, zone) + timedelta(days=1)
        missing |= Q(~Exists(saved.filter(target_date=day)), region__timezone=zone)
    filters = layout_filters()
    return (
        with_latest_capacity_id(Plant.objects.active(), reference, days_ahead=1)
        .filter(
            approved_at_current_revision("region__"),
            Exists(enrolled),
            Exists(ever_issued),
            missing,
            ~Q(pk__in=plants_in_turn),
            filters.computable,
            region__approved_at__lte=reference,
        )
        .values_list("region_id", flat=True)
    )


def regions_with_stopped_forecasts(now: datetime) -> QuerySet[Plant, int]:
    """Had live forecasts, but none since the location or meter point changed."""
    return (
        Plant.objects.active()
        .filter(
            approved_at_current_revision("region__"),
            Exists(ever_issued_live_paid(now))
            | Exists(told_a_forecast(now).filter(pk=OuterRef("region_id"))),
            ~Exists(issued_as_the_plant_is_now(now)),
            region__timezone__in=QUALIFIED_ZONES,
            region__approved_at__lte=missing_tomorrow_reference(now),
        )
        .values_list("region_id", flat=True)
    )


def _newest_forecasts_ahead(now: datetime) -> QuerySet[MethodIssue]:
    ahead = MethodIssue.objects.filter(
        origin=MethodIssueOrigin.LIVE,
        status=MethodIssueStatus.ISSUED,
        reference_at__gte=now - REACH_OF_A_MORNING,
        target_date__gte=now.date(),
    )
    newer = ahead.filter(
        plant_id=OuterRef("plant_id"),
        target_date=OuterRef("target_date"),
        slot_at__gt=OuterRef("slot_at"),
    )
    return ahead.filter(~Exists(newer))


def regions_with_failed_version(now: datetime) -> QuerySet[Plant, int]:
    """Where the newest forecast of a day ahead stands in for a version that failed."""
    standing = _newest_forecasts_ahead(now).filter(
        plant_id=OuterRef("pk"), diagnostics__has_key=FAILED_VERSIONS
    )
    return Plant.objects.active().filter(Exists(standing)).values_list("region_id", flat=True)


def regions_with_broken_version(now: datetime) -> tuple[int, ...]:
    """Where a version failed for a day after it last worked for it anywhere, once that is so at two
    plants: the fault is then the version's own and meets the next plant too. The base alone is no
    proof that it works, nor is another day, which reads other runs."""
    forecasts = list(
        _newest_forecasts_ahead(now)
        .filter(
            active_plant("plant__"),
            plant__region__status=RegionStatus.APPROVED,
            plant__region__tenant__is_internal=False,
        )
        .values_list(
            "plant__region_id",
            "target_date",
            "version",
            "issued_at",
            f"diagnostics__{FAILED_VERSIONS}",
            f"diagnostics__{CORRECTION}",
        )
    )
    broken: set[int] = set()
    for name, day in {
        (name, day) for _, day, _, _, failed, _ in forecasts for name in failed or ()
    }:
        of_the_day = [forecast for forecast in forecasts if forecast[1] == day]
        worked = [
            issued_at
            for _, _, version, issued_at, _, correction in of_the_day
            if version == name and correction is None
        ]
        since = {
            region_id
            for region_id, _, _, issued_at, failed, _ in of_the_day
            if name in (failed or ()) and (not worked or issued_at > max(worked))
        }
        if len(since) > 1:
            broken |= since
    return tuple(sorted(broken))


def regions_missing_shadow_issue(now: datetime) -> tuple[int, ...]:
    slots = due_shadow_slots(now - SHADOW_DUE_AFTER)
    if not slots:
        return ()
    ever_issued = issued_as_the_plant_is_now(now)
    clean = (
        Q(status__in=(SlotStatus.SUCCEEDED, SlotStatus.NO_NEW_RUN))
        | Q(status=SlotStatus.FAILED, last_error__in=CLEAN_SHADOW_FAILED)
        | Q(status=SlotStatus.STALE, last_error__in=CLEAN_SHADOW_STALE)
    )
    missing = Q()
    for slot in slots:
        enrolled = site_epoch_facts_queryset().filter(
            plant_id=OuterRef("pk"), recorded_at__lte=slot
        )
        settled = MethodSlotJob.objects.filter(
            clean,
            plant_id=OuterRef("pk"),
            slot_at=slot,
            phase=SlotPhase.SHADOW,
        )
        missing |= Q(Exists(enrolled), ~Exists(settled), region__approved_at__lte=slot)
    filters = layout_filters()
    return tuple(
        with_latest_capacity_id(Plant.objects.active(), now, days_ahead=0)
        .filter(
            approved_at_current_revision("region__"),
            Exists(ever_issued),
            missing,
            filters.computable,
            region__in=mailed_regions().values("pk"),
            region__timezone__in=QUALIFIED_ZONES,
        )
        .values_list("region_id", flat=True)
        .distinct()
        .order_by("region_id")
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


def _changed_region() -> Q:
    outside_update_zone = (
        Q(status__in=WAITING)
        & ~Q(plant__region__timezone__in=QUALIFIED_ZONES)
        & ~Q(plant__region__status=RegionStatus.SUSPENDED)
    )
    return active_plant("plant__") & (
        Q(plant__region__status=RegionStatus.PENDING) | outside_update_zone
    )


def pending_method_job_ids(now: datetime) -> list[int]:
    due = (
        claimable_slots(now)
        .filter(issuable() | _changed_region())
        .alias(
            customer_rank=plant_rank("plant"),
            phase_rank=Case(When(phase=SlotPhase.WINDOW, then=0), default=1),
        )
    )
    for internal in (False, True):
        ids = select_fair_ids(
            band("method", internal),
            due.filter(plant__region__tenant__is_internal=internal),
            tenant_field="plant__region__tenant_id",
            plant_field="plant_id",
            buckets=("customer_rank", "phase_rank", "slot_at"),
            limit=PUBLISH_BATCH,
        )
        if ids:
            return ids
    return []


def pending_shadow_job_ids(now: datetime) -> list[int]:
    if not active_due_shadow_slots(now) or update_windows(now, LEASE):
        return []
    due = MethodSlotJob.objects.filter(
        available_slots(now),
        phase=SlotPhase.SHADOW,
        plant__region__in=mailed_regions().values("pk"),
    ).filter(issuable() | _changed_region())
    if (
        not due.exists()
        or MethodSlotJob.objects.filter(
            holding(SlotStatus.RUNNING, now), phase=SlotPhase.SHADOW
        ).exists()
        or live_work_open(now)
    ):
        return []
    selections = (
        select_fair_ids(
            band("shadow_method", internal),
            due.filter(plant__region__tenant__is_internal=internal),
            tenant_field="plant__region__tenant_id",
            plant_field="plant_id",
            buckets=("slot_at",),
            limit=1,
        )
        for internal in (False, True)
    )
    return next(filter(None, selections), [])


class _Announcements:
    """Each morning message runs the first job that waits (morning_turns.py), so the messages still
    in the queue already stand for as many jobs, and only the rest is sent."""

    def __init__(self, queued: int) -> None:
        self._standing = max(0, queued - OTHER_METHOD_MESSAGES)

    def missing(self, pending: Callable[[], list[int]]) -> list[int]:
        ids = pending()
        covered = min(self._standing, len(ids))
        self._standing -= covered
        return ids[: len(ids) - covered]


def dispatch_method_issues(
    weather: Actor[[int], None], actor: Actor[[int], None], now: datetime
) -> PhaseOutcome:
    published = 0
    failures = []
    try:
        run_steps(
            (
                ("weather_availability", reconcile_weather_availability),
                ("expired_weather_claims", sweep_expired_weather_claims),
            ),
            logger=logger,
            phase="method",
        )
    except Exception as error:
        failures.append(type(error).__name__)
    announcements = _Announcements(queued_messages(actor, logger))
    for group, schedule, pending, target in (
        ("points", schedule_morning_opportunities, pending_morning_opportunity_ids, weather),
        ("plants", _schedule_enrolled, pending_method_job_ids, actor),
        ("shadow", _schedule_shadow, pending_shadow_job_ids, actor),
    ):
        try:
            published += publish_after(
                partial(schedule, now),
                partial(announcements.missing, partial(pending, now)),
                target,
                logger=logger,
                phase="method",
            )
        except ItemsFailedError as error:
            published += published_count(error) or 0
            failures.append(f"method_{group}_failed:{error.count}")
        except Exception as error:
            published += published_count(error) or 0
            failures.append(type(error).__name__)
            log_failure(logger, "method_publish_failed", error, group=group)
            close_old_connections()
    return PhaseOutcome(published, ",".join(failures))
