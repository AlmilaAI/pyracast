import logging
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import partial, reduce
from operator import or_
from typing import TypedDict

from django.db import close_old_connections, transaction
from django.db.models import Case, Count, Exists, OuterRef, Q, QuerySet, Subquery, When
from dramatiq import Actor

from pyracast.accounts.fairness import band, select_fair_ids
from pyracast.background.deadlines import HEARTBEAT_LAG, PUBLISH_BATCH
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
from pyracast.plants.morning_work import (
    at_a_refresh_slot,
    customers_await_morning,
    morning_phase,
)
from pyracast.plants.present_version import at_the_morning, of_the_morning
from pyracast.regions.customer_order import (
    plant_rank,
    region_ids,
    told_a_forecast,
    unseen_by_customers,
)
from pyracast.regions.models import Region, RegionStatus, approved_at_current_revision
from pyracast.regions.review import beginning
from pyracast.update_clock import (
    QUALIFIED_ZONES,
    grid_passed,
    is_refresh_slot,
    morning_of,
    window_checks,
)

from .fetching import COMPLETE, LATE, RunOutcome
from .gate import gate_run, slot_day
from .inputs import site_epoch_facts_queryset, valid_site_facts_queryset
from .models import MethodCheck, MethodSlotJob, SlotPhase, SlotStatus
from .morning_schedule import pending_morning_opportunity_ids, schedule_morning_opportunities
from .readiness import ever_issued_live_paid, issued_as_the_plant_is_now
from .refresh import refresh_paused
from .refresh_reads import attempts, due_refreshes, round_rank
from .runtime import CheckAttempt
from .slots import (
    WAITING,
    claimable_slots,
    issuable,
    morning_to_open,
    mornings_to_open,
    open_method_slots,
)
from .weather_history_reconcile import reconcile_weather_availability, sweep_expired_weather_claims

logger = logging.getLogger(__name__)
DEFERRED = Deferrals(BACK_OFF)
# A morning forecasts its own day and the two after it.
REACH_OF_A_MORNING = timedelta(days=3)
TOMORROW_DUE_AFTER = timedelta(minutes=20)
LATE_MORNINGS_DAYS = 14
LATE_MORNINGS_MINIMUM = 3
# Two mornings in a row without a model have happened and passed by themselves.
SILENT_MORNINGS = 3
# A forward update and an access check share the queue with the morning's messages.
OTHER_METHOD_MESSAGES = 2


def _supersede(jobs: QuerySet[MethodSlotJob], now: datetime) -> None:
    jobs.filter(Q(status__in=WAITING) | claimable(SlotStatus.RUNNING, now)).update(
        status=SlotStatus.STALE,
        last_error="superseded",
        finished_at=now,
        lease_token=None,
        lease_expires_at=None,
        check_retry=None,
    )


def _open_morning_slots(plant_ids: Sequence[int], reference: datetime, now: datetime) -> None:
    available_at = window_checks(reference)[0]
    with transaction.atomic():
        # Lock plants in PK order before jobs (matching runtime.lock_plant_for_forecast),
        # keep FOR KEY SHARE FK inserts unblocked, and serialize concurrent morning batches.
        locked_ids = list(
            Plant.objects.select_for_update(no_key=True)
            .filter(pk__in=plant_ids)
            .order_by("pk")
            .values_list("pk", flat=True)
        )
        existing = set(
            MethodSlotJob.objects.filter(plant_id__in=locked_ids, slot_at=reference).values_list(
                "plant_id", flat=True
            )
        )
        to_open = [pk for pk in locked_ids if pk not in existing]
        if not to_open:
            return
        stale = (
            MethodSlotJob.objects.filter(
                at_the_morning("slot_at"), plant_id__in=to_open, slot_at__lt=reference
            )
            .filter(Q(status__in=WAITING) | claimable(SlotStatus.RUNNING, now))
            .order_by("pk")
            .select_for_update()
            .values("pk")
        )
        MethodSlotJob.objects.filter(pk__in=Subquery(stale)).update(
            status=SlotStatus.STALE,
            last_error="superseded",
            finished_at=now,
            lease_token=None,
            lease_expires_at=None,
            check_retry=None,
        )
        MethodSlotJob.objects.bulk_create(
            [
                MethodSlotJob(plant_id=pk, slot_at=reference, available_at=available_at)
                for pk in to_open
            ]
        )


def _schedule(facts: PlantMethodFacts, now: datetime) -> None:
    reference = morning_to_open(facts, now)
    if reference is None:
        return
    _open_morning_slots((facts.plant_id,), reference, now)


def _schedule_refreshes(now: datetime) -> None:
    morning = morning_of(now)
    _supersede(
        MethodSlotJob.objects.filter(morning_phase(), at_a_refresh_slot(), slot_at__lt=morning),
        now,
    )
    if not is_refresh_slot(now) or refresh_paused(now) or customers_await_morning(now):
        return
    due = due_refreshes(morning, now, exclude_plant_ids=DEFERRED.active(now))
    if not due:
        return
    with transaction.atomic():
        locked = list(
            Plant.objects.select_for_update(skip_locked=True)
            .filter(pk__in=list(due))
            .order_by("pk")
            .values_list("pk", flat=True)
        )
        attempts(due, morning, now)
        MethodSlotJob.objects.bulk_create(
            [
                MethodSlotJob(
                    plant_id=pk,
                    slot_at=due[pk].slot,
                    available_at=now,
                    check_retry=CheckAttempt(
                        due[pk].slot, now, now, (), (), due[pk].outcomes
                    ).record(),
                )
                for pk in locked
                if due[pk].ready(morning, now)
            ],
            ignore_conflicts=True,
        )


def _schedule_batch(enrolled: Sequence[PlantMethodFacts], now: datetime) -> None:
    due = mornings_to_open(enrolled, now)
    if not due:
        return
    _open_morning_slots(sorted(due), morning_of(now), now)


def _schedule_enrolled(now: datetime) -> None:
    reference = morning_of(now)
    opened = MethodSlotJob.objects.filter(plant_id=OuterRef("plant_id"), slot_at=reference)
    enrolled = list(
        valid_site_facts_queryset(reference, withdrawal_as_of=now)
        .filter(active_plant("plant__"), ~Exists(opened))
        .exclude(plant_id__in=DEFERRED.active(now))
        .select_related("plant__region")
        .order_by("plant_id", "-revision")
        .distinct("plant_id")
    )
    if enrolled:
        try:
            _schedule_batch(enrolled, now)
        except Exception as error:
            # One bad plant must not block the rest of the morning's slots.
            log_failure(logger, "method_plants_batch_failed", error, plants=len(enrolled))
            close_old_connections()
            isolate(
                enrolled,
                partial(_schedule, now=now),
                logger=logger,
                event="method_plant_failed",
                name=lambda facts: str(facts.plant_id),
                back_off=lambda facts: DEFERRED.defer(facts.plant_id, now),
            )
    _schedule_refreshes(now)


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
        at_the_morning("slot_at"),
        morning_goes_on(now),
        unseen_by_customers("plant__region", region_ids, customers),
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
    saved = ever_issued.filter(of_the_morning(), reference_at__gte=reference)
    missing = Q()
    for zone in QUALIFIED_ZONES:
        day = slot_day(reference, zone) + timedelta(days=1)
        missing |= Q(~Exists(saved.filter(target_date=day)), region__timezone=zone)
    filters = layout_filters()
    return (
        with_latest_capacity_id(Plant.objects.active(), reference, days_ahead=1)
        .alias(began=beginning("region__", now))
        .filter(
            approved_at_current_revision("region__"),
            Exists(enrolled),
            Exists(ever_issued.filter(reference_at__lte=reference)),
            missing,
            ~Q(pk__in=plants_in_turn),
            filters.computable,
            began__lte=reference,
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
        Q(reference_at__gt=OuterRef("reference_at"))
        | Q(reference_at=OuterRef("reference_at"), slot_at__gt=OuterRef("slot_at")),
        plant_id=OuterRef("plant_id"),
        target_date=OuterRef("target_date"),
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


class RegionOfChecks(TypedDict):
    job__plant__region_id: int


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
    last_at: datetime


def late_mornings(now: datetime) -> dict[int, LateMornings]:
    counts = {row["job__plant__region_id"]: row["mornings"] for row in late_morning_counts(now)}
    reference = morning_of(now)
    recent = tuple(reference - timedelta(days=day) for day in range(LATE_MORNINGS_DAYS))
    checks = (
        _watched_checks(now)
        .filter(job__slot_at__in=recent, job__plant__region_id__in=counts)
        .exclude(late_days=[])
        .values_list("job__plant__region_id", "job__slot_at", "issued")
    )
    members: dict[int, set[str]] = {region: set() for region in counts}
    last_at: dict[int, datetime] = {}
    for region, slot_at, issued in checks:
        prev = last_at.get(region)
        if prev is None or slot_at > prev:
            last_at[region] = slot_at
        for row in issued:
            members[region].update(
                member for member, reason in row.get("fallbacks", {}).items() if reason in LATE
            )
    return {
        region: LateMornings(
            count,
            tuple(member for member in Member if member in members[region]),
            last_at[region],
        )
        for region, count in counts.items()
    }


def _silence_counts(member: Member, mornings: Collection[datetime]) -> dict[str, Count]:
    asked = Q(runs__contains=[{"member": member.value}], job__slot_at__in=mornings)
    whole = Q()
    for outcome in COMPLETE:
        whole |= Q(runs__contains=[{"member": member.value, "outcome": outcome.value}])
    return {
        f"asked_{member.value}": Count("job__slot_at", distinct=True, filter=asked),
        f"whole_{member.value}": Count("pk", filter=whole),
    }


def _silences(now: datetime) -> QuerySet[MethodCheck, RegionOfChecks]:
    """With a flag for each model: every one of the last mornings whose looks are over asked for
    it, and it brought no whole run since the first. A morning's look that finds one ends the
    silence, of a late run or an evening's."""
    last = morning_of(now)
    if not grid_passed(last, now):
        last -= timedelta(days=1)
    mornings = [last - timedelta(days=back) for back in range(SILENT_MORNINGS)]
    counts: dict[str, Count] = {}
    flags: dict[str, Q] = {}
    for member in Member:
        counts |= _silence_counts(member, mornings)
        flags[member.value] = Q(
            **{f"asked_{member.value}": SILENT_MORNINGS, f"whole_{member.value}": 0}
        )
    return (
        _watched_checks(now)
        .filter(job__slot_at__gte=mornings[-1])
        .order_by()
        .values("job__plant__region_id")
        .annotate(**counts)
        .annotate(**flags)
        .filter(reduce(or_, (Q(**{name: True}) for name in flags)))
    )


def regions_with_a_silent_model(now: datetime) -> QuerySet[MethodCheck, int]:
    return _silences(now).values_list("job__plant__region_id", flat=True)


def silent_models(now: datetime) -> dict[int, tuple[Member, ...]]:
    return {
        region: tuple(member for member, silent in zip(Member, flags, strict=True) if silent)
        for region, *flags in _silences(now).values_list("job__plant__region_id", *Member)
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


def pending_method_job_ids(now: datetime, rank: Case | None = None) -> list[int]:
    if rank is None:
        rank = round_rank(morning_of(now), now)
    due = (
        claimable_slots(now, include_refresh=True)
        .filter(issuable() | _changed_region())
        .alias(
            round_rank=rank,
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
            buckets=("round_rank", "customer_rank", "phase_rank", "slot_at"),
            limit=PUBLISH_BATCH,
        )
        if ids:
            return ids
    return []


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
