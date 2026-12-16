from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, time, timedelta

from django.db.models import Case, F, Q, QuerySet, When
from django.db.models.functions import JSONObject, TruncDate

from pyracast.background.deadlines import ACTORS, DISPATCH_RESERVATION
from pyracast.background.lease import claimable
from pyracast.epias import TIMEZONE
from pyracast.metering.lookup_queue import lookup_candidate
from pyracast.metering.models import (
    EpiasCollectionJob,
    EpiasJobStatus,
    EpiasSourceKind,
    MeterRequirement,
    OfficialScheduleJob,
    ScheduleDiscoveryJob,
)
from pyracast.metering.scheduler import settlement_candidate
from pyracast.plants.models import active_plant
from pyracast.plants.morning_work import method_work_due
from pyracast.regions.models import approved_at_current_revision
from pyracast.update_clock import update_windows

FIRST_PLAN_TIME = time(0, 5)
METER = "acquire_meter_period"
type LiveDue = Callable[[datetime, datetime], bool]
PLAN = "collect_first_kgup"
DISCOVERY = "discover_first_kgup"
LOOKUP = "look_up_eic"
SETTLEMENT = "refresh_settlement_directory"
CONSOLE = "manual_plan"


@dataclass(frozen=True, slots=True)
class Candidate:
    kind: str
    work_id: int
    priority: int
    due_at: datetime

    def order(self) -> tuple[int, datetime, bool, int, str]:
        return self.priority, self.due_at, self.kind != PLAN, self.work_id, self.kind


def history_allowed(now: datetime, extra_live_due: LiveDue | None = None) -> bool:
    duration = ACTORS[METER].longest_run
    return (
        not update_windows(now, duration)
        and not method_work_due(now, now + duration)
        and not (extra_live_due and extra_live_due(now, now + duration))
    )


def _daily_meter() -> Q:
    return Q(
        period__collection__source_kind=EpiasSourceKind.REALTIME_GENERATION,
        period__period_start=TruncDate("scheduled_for", tzinfo=TIMEZONE) - timedelta(days=1),
        retry_until__isnull=False,
    )


def meter_priority(job: MeterRequirement) -> int:
    if job.retry_until is None:
        return 5 if job.background else 1
    if (
        job.period.collection.source_kind == EpiasSourceKind.REALTIME_GENERATION
        and job.period.period_start
        == job.scheduled_for.astimezone(TIMEZONE).date() - timedelta(days=1)
    ):
        return 0
    return 1


def _first_meter(jobs: QuerySet[MeterRequirement], priority: int, field: str) -> Candidate | None:
    row = jobs.order_by(field, "available_at", "pk").values_list("pk", field).first()
    return Candidate(METER, row[0], priority, row[1]) if row else None


def due(now: datetime) -> Q:
    return (
        (Q(status=EpiasJobStatus.PENDING) | claimable(EpiasJobStatus.RUNNING, now))
        & (Q(dispatched_at__isnull=True) | Q(dispatched_at__lte=now - DISPATCH_RESERVATION))
        & provider_pause_ended(now)
        & Q(available_at__lte=now)
    )


def provider_pause_ended(now: datetime) -> Q:
    return Q(provider_pause_until__isnull=True) | Q(provider_pause_until__lte=now)


def delivery_days_open(now: datetime) -> Q:
    local_now = now.astimezone(TIMEZONE)
    latest = local_now.date()
    if local_now.time() < FIRST_PLAN_TIME:
        latest -= timedelta(days=1)
    return Q(target_date__lte=latest)


def open_meter_jobs(now: datetime) -> QuerySet[EpiasCollectionJob]:
    return EpiasCollectionJob.objects.filter(
        Q(status=EpiasJobStatus.PENDING) | claimable(EpiasJobStatus.RUNNING, now)
    )


def matching_meter_identity() -> Q:
    return Q(
        connection__enabled=True,
        connection_revision=F("connection__revision"),
        provider_plant__contains=JSONObject(
            eic=F("connection__eic"),
            id=Case(
                When(
                    source_kind=EpiasSourceKind.SETTLEMENT_INJECTION,
                    then=F("connection__settlement_plant_id"),
                ),
                default=F("connection__provider_plant_id"),
            ),
        ),
        configuration_id=F("plant__current_configuration_id"),
        configuration__region_id=F("plant__region_id"),
        configuration__region_revision=F("plant__region__revision"),
    ) & ~Q(
        source_kind=EpiasSourceKind.SETTLEMENT_INJECTION,
        connection__settlement_plant_id__isnull=True,
    )


def eligible_meter_jobs() -> QuerySet[EpiasCollectionJob]:
    return EpiasCollectionJob.objects.filter(
        matching_meter_identity(),
        active_plant("plant__"),
        approved_at_current_revision("plant__region__"),
    )


def due_requirements(now: datetime) -> QuerySet[MeterRequirement]:
    return MeterRequirement.objects.filter(
        Q(retry_until__isnull=True) | Q(retry_until__gt=now),
        provider_pause_ended(now),
        status="pending",
        period__collection__status="active",
        available_at__lte=now,
    )


def leading(
    now: datetime, *, background_meter_id: int | None = None, extra_live_due: LiveDue | None = None
) -> Candidate | None:
    plans = OfficialScheduleJob.objects.filter(due(now), delivery_days_open(now))
    meters = due_requirements(now).filter(Q(background=False) | Q(pk=background_meter_id))
    plan = (
        plans.filter(retry_until__gt=now)
        .alias(
            closing_at=Case(When(retry_until__lte=now + timedelta(minutes=30), then="retry_until"))
        )
        .order_by(F("closing_at").asc(nulls_last=True), "-retry_until", "available_at", "pk")
        .values_list("pk", "retry_until")
        .first()
    )
    urgent = [
        candidate
        for candidate in (
            Candidate(PLAN, plan[0], 0, plan[1]) if plan and plan[1] else None,
            _first_meter(meters.filter(_daily_meter()), 0, "retry_until"),
        )
        if candidate
    ]
    if urgent:
        return min(urgent, key=Candidate.order)
    if nightly := _first_meter(meters.filter(background=False), 1, "available_at"):
        return nightly
    discovery = (
        ScheduleDiscoveryJob.objects.filter(due(now))
        .order_by("available_at", "pk")
        .values_list("pk", "available_at")
        .first()
    )
    if discovery:
        return Candidate(DISCOVERY, discovery[0], 2, discovery[1])
    allowed = history_allowed(now, extra_live_due)
    if allowed:
        directories = [
            Candidate(kind, item[1], 3, item[0])
            for kind, item in (
                (LOOKUP, lookup_candidate(now)),
                (SETTLEMENT, settlement_candidate(now)),
            )
            if item is not None
        ]
        if directories:
            return min(directories, key=Candidate.order)
    history = plans.order_by("available_at", "pk").values_list("pk", "available_at").first()
    if history:
        return Candidate(PLAN, history[0], 4, history[1])
    return _first_meter(meters, 5, "available_at") if allowed else None
