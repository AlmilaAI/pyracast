from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, time, timedelta

from django.db.models import Case, F, Q, QuerySet, When
from django.db.models.functions import JSONObject, TruncDate

from pyracast.background.deadlines import ACTORS, DISPATCH_RESERVATION
from pyracast.background.lease import claimable
from pyracast.epias import TIMEZONE
from pyracast.metering.directory_models import DirectoryRefresh, DirectoryRefreshStatus
from pyracast.metering.meter_periods import settlement_connections
from pyracast.metering.models import (
    EpiasCollectionJob,
    EpiasJobStatus,
    EpiasSourceKind,
    OfficialRequest,
    OfficialScheduleJob,
    ScheduleDiscoveryJob,
)
from pyracast.plants.models import active_plant
from pyracast.plants.morning_work import method_work_due
from pyracast.regions.models import approved_at_current_revision
from pyracast.update_clock import update_windows

FIRST_PLAN_TIME = time(0, 5)
METER = "collect_epias"
PLAN = "collect_first_kgup"
PUBLICATION = "collect_official_publication"
DISCOVERY = "discover_first_kgup"
DIRECTORY = "refresh_market_directory"
type ExtraLiveDue = Callable[[datetime, datetime], bool]
CONSOLE = "manual_plan"


@dataclass(frozen=True, slots=True)
class Candidate:
    kind: str
    work_id: int
    priority: int
    due_at: datetime

    def order(self) -> tuple[int, datetime, bool, int, str]:
        return self.priority, self.due_at, self.kind != PLAN, self.work_id, self.kind


def history_allowed(now: datetime, *, extra_live_due: ExtraLiveDue | None = None) -> bool:
    duration = ACTORS[METER].longest_run
    return (
        not update_windows(now, duration)
        and not method_work_due(now, now + duration)
        and (extra_live_due is None or not extra_live_due(now, now + duration))
    )


def _daily_meter() -> Q:
    return Q(
        source_kind=EpiasSourceKind.REALTIME_GENERATION,
        target_date=TruncDate("scheduled_for", tzinfo=TIMEZONE) - timedelta(days=1),
        retry_until__isnull=False,
    )


def meter_priority(job: EpiasCollectionJob) -> int:
    if job.retry_until is None:
        return 5
    if (
        job.source_kind == EpiasSourceKind.REALTIME_GENERATION
        and job.target_date == job.scheduled_for.astimezone(TIMEZONE).date() - timedelta(days=1)
    ):
        return 0
    return 1


def _first_meter(jobs: QuerySet[EpiasCollectionJob], priority: int, field: str) -> Candidate | None:
    row = jobs.order_by(field, "available_at", "pk").values_list("pk", field).first()
    return Candidate(METER, row[0], priority, row[1]) if row else None


def due(now: datetime, *, reserved_id: int | None = None) -> Q:
    return (
        (Q(status=EpiasJobStatus.PENDING) | claimable(EpiasJobStatus.RUNNING, now))
        & (
            Q(dispatched_at__isnull=True)
            | Q(dispatched_at__lte=now - DISPATCH_RESERVATION)
            | Q(pk=reserved_id)
        )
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


def pending_completion(now: datetime) -> Q:
    return claimable(EpiasJobStatus.RUNNING, now) & Q(active_meter_request__receipt__isnull=False)


def open_meter_jobs(now: datetime) -> QuerySet[EpiasCollectionJob]:
    return EpiasCollectionJob.objects.filter(
        Q(status=EpiasJobStatus.PENDING) | claimable(EpiasJobStatus.RUNNING, now)
    ).exclude(pending_completion(now))


def due_epias_jobs(now: datetime) -> QuerySet[EpiasCollectionJob]:
    return open_meter_jobs(now).filter(
        Q(retry_until__isnull=True) | Q(retry_until__gt=now), available_at__lte=now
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
    ) & (
        ~Q(source_kind=EpiasSourceKind.SETTLEMENT_INJECTION)
        | Q(connection_id__in=settlement_connections().values("pk"))
    )


def eligible_meter_jobs() -> QuerySet[EpiasCollectionJob]:
    return EpiasCollectionJob.objects.filter(
        matching_meter_identity(),
        active_plant("plant__"),
        approved_at_current_revision("plant__region__"),
    )


def due_directory_refreshes(now: datetime) -> QuerySet[DirectoryRefresh]:
    return DirectoryRefresh.objects.filter(
        Q(status=DirectoryRefreshStatus.PENDING) | claimable(DirectoryRefreshStatus.RUNNING, now),
        available_at__lte=now,
    )


def leading(
    now: datetime,
    *,
    background_meter_id: int | None = None,
    reserved: tuple[str, int] | None = None,
    extra_live_due: ExtraLiveDue | None = None,
) -> Candidate | None:
    def eligible(kind: str) -> Q:
        return due(now, reserved_id=reserved[1] if reserved and reserved[0] == kind else None)

    plans = OfficialScheduleJob.objects.filter(eligible(PLAN), delivery_days_open(now))
    meters = (due_epias_jobs(now) & eligible_meter_jobs()).filter(
        Q(background=False) | Q(pk=background_meter_id)
    )
    public = OfficialRequest.objects.filter(eligible(PUBLICATION), status="pending")
    closing = now + timedelta(minutes=30)
    daily: list[Candidate] = []
    for kind, jobs in ((PLAN, plans), (PUBLICATION, public.filter(purpose="daily"))):
        row = (
            jobs.filter(retry_until__gt=now)
            .alias(closing_at=Case(When(retry_until__lte=closing, then="retry_until")))
            .order_by(F("closing_at").asc(nulls_last=True), "-retry_until", "available_at", "pk")
            .values_list("pk", "retry_until")
            .first()
        )
        if row and row[1]:
            daily.append(Candidate(kind, row[0], 0, row[1]))

    def daily_order(item: Candidate) -> tuple[bool, timedelta, bool]:
        if item.due_at <= closing:
            return False, item.due_at - now, item.kind != PLAN
        return True, now - item.due_at, item.kind != PLAN

    urgent = [
        candidate
        for candidate in (
            min(daily, key=daily_order) if daily else None,
            _first_meter(meters.filter(_daily_meter()), 0, "retry_until"),
        )
        if candidate
    ]
    if urgent:
        return min(urgent, key=Candidate.order)
    if nightly := _first_meter(meters.filter(retry_until__isnull=False), 1, "available_at"):
        return nightly
    discovery = (
        ScheduleDiscoveryJob.objects.filter(eligible(DISCOVERY))
        .order_by("available_at", "pk")
        .values_list("pk", "available_at")
        .first()
    )
    if discovery:
        return Candidate(DISCOVERY, discovery[0], 2, discovery[1])
    if catalogue := public.filter(purpose="catalogue").order_by("available_at", "pk").first():
        return Candidate(PUBLICATION, catalogue.pk, 2, catalogue.available_at)
    if recheck := public.filter(purpose="recheck").order_by("available_at", "pk").first():
        return Candidate(PUBLICATION, recheck.pk, 3, recheck.available_at)
    if (
        plan := plans.filter(recheck_requested_at__isnull=False)
        .order_by("available_at", "pk")
        .first()
    ):
        return Candidate(PLAN, plan.pk, 3, plan.available_at)
    allowed = history_allowed(now, extra_live_due=extra_live_due)
    if allowed:
        directory = due_directory_refreshes(now).order_by("available_at", "pk").first()
        if directory:
            return Candidate(DIRECTORY, directory.pk, 3, directory.available_at)
    history = plans.order_by("available_at", "pk").values_list("pk", "available_at").first()
    if history:
        return Candidate(PLAN, history[0], 4, history[1])
    if allowed and (request := public.order_by("available_at", "pk").first()):
        return Candidate(PUBLICATION, request.pk, 4, request.available_at)
    return _first_meter(meters, 5, "available_at") if allowed else None
