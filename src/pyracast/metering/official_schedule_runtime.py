import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from http import HTTPStatus
from uuid import UUID

from django.db import transaction
from django.db.models import Exists, F, OuterRef, Q, QuerySet
from django.utils import timezone

from pyracast.background.claims import claim_unless_contended
from pyracast.background.clock import Clock
from pyracast.background.deadlines import ACTORS, LAST_REQUEST_START
from pyracast.background.failures import BACK_OFF, log_failure, log_retry, log_yield
from pyracast.background.lease import held, owns, release, take
from pyracast.background.retry_policy import PROVIDER_JOB
from pyracast.epias import (
    CREDENTIALS_MISSING,
    CREDENTIALS_REJECTED,
    TIMEZONE,
    EpiasCall,
    EpiasCredentialsError,
    EpiasError,
    response_changed,
)
from pyracast.metering.market_admission import (
    claim_schedule,
    finish_permit,
    job_retry_at,
    provider_cooldown,
    refused_call,
    request_scope,
)
from pyracast.metering.market_calls import UNIT_NOT_LISTED
from pyracast.metering.market_priority import (
    ExtraLiveDue,
    delivery_days_open,
    due,
    mark_market_served,
    past_plan_turn,
    provider_pause_ended,
)
from pyracast.metering.models import (
    EpiasJobError,
    EpiasJobStatus,
    OfficialScheduleDiscoveryError,
    OfficialScheduleJob,
    ScheduleDiscoveryJob,
)
from pyracast.metering.official_schedule_knowledge import complete_receipts, current_receipts
from pyracast.metering.official_schedule_policy import DAY
from pyracast.metering.official_schedule_precedence import preferred_schedule_mappings
from pyracast.metering.official_schedule_scheduler import (
    PUBLICATION_GAPS,
    automatic_return_at,
    automatic_return_window_open,
    eligible_collection_mappings,
    jobs_blocked_by_mapping_change,
)
from pyracast.metering.official_schedules import (
    CapacityRefusalError,
    SchedulePublication,
    UnitsNotListedError,
    collect_official_schedule,
)
from pyracast.metering.plan_months import PlanMonths
from pyracast.regions.customer_order import plant_rank

ACTOR = "collect_first_kgup"
PUBLICATION_RETRY = timedelta(minutes=30)
# Forecasts and stop checks share this thread, and a person waits ten seconds for the account.
LAST_DAY_START = timedelta(seconds=5)
FINAL_RETRY_MARGIN = timedelta(minutes=1)
logger = logging.getLogger(__name__)


@dataclass(slots=True)
class JobLease:
    job: OfficialScheduleJob
    token: UUID
    retry_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class _FinishResult:
    succeeded: bool
    deferred: bool = False


def _is_returning(job: OfficialScheduleJob) -> bool:
    return job.automatic_returns > 0 and job.recheck_requested_at is None


def _available(job: OfficialScheduleJob) -> bool:
    mappings = preferred_schedule_mappings(eligible_collection_mappings(), job.target_date)
    return (
        OfficialScheduleJob.objects.filter(pk=job.pk, mapping__in=mappings)
        .exclude(jobs_blocked_by_mapping_change(Q(retry_until__isnull=False)))
        .exists()
    )


def _stored(job: OfficialScheduleJob) -> bool:
    day = Q(mapping_id=job.mapping_id, target_date=job.target_date)
    if job.recheck_requested_at is None:
        return current_receipts().filter(day).exists()
    return complete_receipts().filter(day, recheck_requested_at=job.recheck_requested_at).exists()


def _save_outcome(
    job: OfficialScheduleJob,
    status: EpiasJobStatus,
    error: EpiasJobError | str,
) -> None:
    release(job)
    job.status = status
    job.last_error = error
    job.save()


def _succeed(job: OfficialScheduleJob) -> None:
    job.response_changed_at = None
    job.repair_requested_at = None
    _save_outcome(job, EpiasJobStatus.SUCCEEDED, "")


def _ending_status(reason: str) -> EpiasJobStatus:
    return (
        EpiasJobStatus.AWAITING_PUBLICATION if reason in PUBLICATION_GAPS else EpiasJobStatus.FAILED
    )


def _settle_or_return(job: OfficialScheduleJob, now: datetime, reason: str) -> None:
    next_at = automatic_return_at(job, now, reason)
    if next_at is None:
        _save_outcome(job, _ending_status(reason), reason)
        return
    job.automatic_returns += 1
    job.attempts = PROVIDER_JOB.max_attempts - 1
    job.available_at = next_at
    job.dispatched_at = None
    _save_outcome(job, EpiasJobStatus.PENDING, reason)


def _daily_retry_until(job: OfficialScheduleJob) -> datetime | None:
    return None if _is_returning(job) else job.retry_until


def claim_official_schedule(
    job_id: int, now: datetime, *, extra_live_due: ExtraLiveDue | None = None
) -> JobLease | None:
    return claim_schedule(
        ACTOR,
        job_id,
        now,
        ACTORS[ACTOR].lease,
        _claim_private,
        extra_live_due=extra_live_due,
    )


@transaction.atomic
def _claim_private(job_id: int, now: datetime, token: UUID) -> JobLease | None:
    job = (
        OfficialScheduleJob.objects.select_for_update(of=("self",), skip_locked=True)
        .select_related("mapping")
        .filter(delivery_days_open(now), provider_pause_ended(now), pk=job_id)
        .first()
    )
    if (
        job is None
        or job.status not in (EpiasJobStatus.PENDING, EpiasJobStatus.RUNNING)
        or job.available_at > now
        or held(job, EpiasJobStatus.RUNNING, now)
    ):
        return None
    if not _available(job):
        _save_outcome(job, EpiasJobStatus.SUPERSEDED, job.last_error if _is_returning(job) else "")
        return None
    if _stored(job):
        _succeed(job)
        return None
    if job.retry_until is not None and job.retry_until <= now:
        job.retry_until = None
        if not _is_returning(job):
            job.attempts = 0
    if (
        _is_returning(job)
        and job.last_error
        and not automatic_return_window_open(job, now, job.last_error)
    ):
        _save_outcome(job, _ending_status(job.last_error), job.last_error)
        return None
    if _daily_retry_until(job) is None and PROVIDER_JOB.exhausted(job.attempts):
        reason = job.last_error if _is_returning(job) else ""
        _settle_or_return(job, now, reason or EpiasJobError.ATTEMPTS_EXHAUSTED)
        return None
    take(job, EpiasJobStatus.RUNNING, now, ACTORS[ACTOR].lease)
    job.lease_token = token
    job.save()
    mark_market_served(
        ACTOR, job_id, 0 if job.retry_until else 3 if job.recheck_requested_at else 4, now
    )
    return JobLease(job, token)


def _lease_row(lease: JobLease, now: datetime) -> OfficialScheduleJob | None:
    job = (
        OfficialScheduleJob.objects.select_for_update(of=("self",))
        .select_related("mapping")
        .filter(pk=lease.job.pk)
        .first()
    )
    if job is not None and owns(job, lease.token, EpiasJobStatus.RUNNING, now):
        return job
    return None


def _collection_retry_at(
    job: OfficialScheduleJob, now: datetime, next_at: datetime, *, rate_limited: bool
) -> datetime | None:
    deadline = _daily_retry_until(job)
    if deadline is None:
        return None if PROVIDER_JOB.exhausted(job.attempts) else next_at
    last_start = deadline - FINAL_RETRY_MARGIN
    if (
        not rate_limited
        and now < last_start < next_at
        and (job.provider_pause_until or now) <= last_start
    ):
        return last_start
    return next_at


def _pending_reason(job: OfficialScheduleJob, now: datetime, reason: EpiasJobError) -> str:
    if _is_returning(job) and (
        job.last_error in PUBLICATION_GAPS
        or (reason in PUBLICATION_GAPS and not automatic_return_window_open(job, now, reason))
    ):
        return job.last_error
    return reason


def _daily_plan_not_ready(job: OfficialScheduleJob, now: datetime, error: EpiasError) -> bool:
    deadline = _daily_retry_until(job)
    return (
        deadline is not None
        and now < deadline
        and error.call == EpiasCall.PLAN
        and error.http_status == HTTPStatus.BAD_REQUEST
    )


def _absence_reason(job: OfficialScheduleJob, now: datetime, error: Exception | None) -> str | None:
    if (
        not isinstance(error, UnitsNotListedError)
        or job.target_date >= now.astimezone(TIMEZONE).date()
    ):
        return None
    return UNIT_NOT_LISTED if error.catalogue_after_day_end else EpiasJobError.UNPUBLISHED_DATA


def _finish(
    lease: JobLease, now: datetime, error: Exception | None, *, collected: bool
) -> _FinishResult:
    answered = _absence_reason(lease.job, now, error) is not None or (
        isinstance(error, EpiasError) and _daily_plan_not_ready(lease.job, now, error)
    )
    if not finish_permit(lease.token, now, None if answered else error):
        return _FinishResult(False)
    return _finish_private(lease, now, error=error, collected=collected)


@transaction.atomic
def _finish_private(
    lease: JobLease, now: datetime, error: Exception | None, *, collected: bool
) -> _FinishResult:
    job = _lease_row(lease, now)
    if job is None:
        return _FinishResult(False)
    job.last_call, job.last_call_status = refused_call(error)
    job.provider_pause_until, rate_limited = provider_cooldown(now, error)
    yielded = isinstance(error, EpiasError) and str(error) == "market_account_unavailable"
    job.attempts -= int(rate_limited or yielded or isinstance(error, EpiasCredentialsError))
    if not _available(job) or (
        isinstance(error, EpiasError) and str(error) == "epias_schedule_mapping_unavailable"
    ):
        superseded_reason = ""
        if rate_limited:
            job.available_at = job_retry_at(
                now, job.attempts, job.provider_pause_until, minimum=PUBLICATION_RETRY
            )
            superseded_reason = EpiasJobError.PROVIDER_FAILURE
        _save_outcome(
            job,
            EpiasJobStatus.SUPERSEDED,
            job.last_error if _is_returning(job) else superseded_reason,
        )
        return _FinishResult(False)
    if isinstance(error, CapacityRefusalError):
        job.capacity_refused_at = now
        job.capacity_refused_configuration_id = error.configuration_id
        job.capacity_refused_capacity_id = error.capacity_id
        _save_outcome(job, EpiasJobStatus.FAILED, EpiasJobError.CAPACITY_REFUSED)
        return _FinishResult(False)
    if collected or _stored(job):
        job.last_call = job.last_call_status = ""
        _succeed(job)
        return _FinishResult(True)
    if absence := _absence_reason(job, now, error):
        _save_outcome(job, EpiasJobStatus.AWAITING_PUBLICATION, absence)
        return _FinishResult(False)
    retryable = (
        not isinstance(error, EpiasError)
        or error.retryable
        or _daily_plan_not_ready(job, now, error)
    )
    if isinstance(error, EpiasCredentialsError):
        reason = (
            EpiasJobError.CREDENTIALS_MISSING
            if str(error) == CREDENTIALS_MISSING
            else EpiasJobError.CREDENTIALS_REJECTED
        )
        next_at = now + BACK_OFF
        job.provider_pause_until = next_at
        retryable = True
    else:
        reason = EpiasJobError.PROVIDER_FAILURE
        if error is not None and response_changed(error):
            reason = EpiasJobError.RESPONSE_CHANGED
            retryable = False
            job.response_changed_at = now
        elif error is None:
            reason = EpiasJobError.UNPUBLISHED_DATA
        elif isinstance(error, EpiasError) and str(error) == "epias_official_schedule_partial":
            reason = EpiasJobError.PARTIAL_DATA
        elif (
            isinstance(error, EpiasError)
            and not error.retryable
            and str(error) == "epias_schedule_identity_mismatch"
            and job.retry_until is not None
            and job.mapping.connection_revision_id is not None
        ):
            ScheduleDiscoveryJob.objects.update_or_create(
                connection_revision_id=job.mapping.connection_revision_id,
                defaults={
                    "status": EpiasJobStatus.FAILED,
                    "available_at": now,
                    "last_error": OfficialScheduleDiscoveryError.MAPPING_CHANGED,
                    "lease_token": None,
                    "lease_expires_at": None,
                },
            )
        next_at = job_retry_at(
            now, job.attempts, job.provider_pause_until, minimum=PUBLICATION_RETRY
        )
    next_at = max(next_at, lease.retry_at or now)
    retry_at = (
        _collection_retry_at(job, now, next_at, rate_limited=rate_limited) if retryable else None
    )
    if retry_at is not None:
        job.available_at = retry_at
        job.dispatched_at = None
        _save_outcome(job, EpiasJobStatus.PENDING, _pending_reason(job, now, reason))
        return _FinishResult(False, deferred=True)
    _settle_or_return(job, now, reason)
    return _FinishResult(False)


def _log_fetch_failure(job_id: int, error: Exception, *, deferred: bool) -> None:
    call, status = refused_call(error)
    fields: dict[str, object] = {"job": job_id, "call": call or "-", "status": status or "-"}
    if (
        deferred
        and type(error) is EpiasError
        and str(error) not in (CREDENTIALS_MISSING, CREDENTIALS_REJECTED)
    ):
        if str(error) == "market_account_unavailable":
            log_yield(logger, "official_schedule_fetch_failed", error, **fields)
        else:
            log_retry(logger, "official_schedule_fetch_failed", error, **fields)
    else:
        log_failure(logger, "official_schedule_fetch_failed", error, **fields)


def run_official_schedule_job(
    job_id: int,
    *,
    now: datetime | None = None,
    clock: Clock | None = None,
    months: PlanMonths | None = None,
    extra_live_due: ExtraLiveDue | None = None,
) -> bool:
    clock = clock or Clock(now or timezone.now())
    lease = claim_unless_contended(
        ACTOR,
        job_id,
        lambda: claim_official_schedule(job_id, clock.now(), extra_live_due=extra_live_due),
    )
    if lease is None:
        return False
    first_try = lease.job.attempts == 1 and not _is_returning(lease.job)
    history = lease.job.recheck_requested_at is None and lease.job.retry_until is None
    publication = SchedulePublication(
        lease.token,
        clock,
        lambda checked_at: _lease_row(lease, checked_at) is not None,
        recheck_requested_at=lease.job.recheck_requested_at,
        refresh=lease.job.attempts == 1 and lease.job.recheck_requested_at is not None,
        repair=bool(
            lease.job.repair_requested_at
            or lease.job.automatic_returns
            or lease.job.attempts > 1
            or lease.job.response_changed_at
        ),
        repair_requested_at=lease.job.repair_requested_at,
        purpose="repair"
        if lease.job.recheck_requested_at
        else "daily"
        if lease.job.retry_until
        else "history",
        # After a failure the day's own answer settles it.
        months=months if history and first_try else None,
    )
    error = None
    collected = False
    try:

        def current() -> bool:
            return OfficialScheduleJob.objects.filter(
                pk=job_id, lease_token=lease.token
            ).exists() and _available(lease.job)

        with request_scope(lease.token, clock, current):
            collected = (
                collect_official_schedule(
                    lease.job.mapping_id,
                    lease.job.target_date,
                    deadline=clock.started + LAST_REQUEST_START.total_seconds(),
                    publication=publication,
                )
                is not None
            )
    except Exception as failed:
        error = failed
    lease.retry_at = publication.retry_at
    finished_at = clock.now()
    result = _finish(lease, finished_at, error, collected=collected)
    if error is not None and _absence_reason(lease.job, finished_at, error) is None:
        _log_fetch_failure(job_id, error, deferred=result.deferred)
    return result.succeeded


def deliver_official_schedule(
    job_id: int, *, now: datetime | None = None, extra_live_due: ExtraLiveDue | None = None
) -> None:
    """Collect one day and, for a past day, the rest of its month under claims of their own."""
    clock = Clock(now or timezone.now())
    months = PlanMonths()
    following: int | None = job_id
    while following is not None:
        run_official_schedule_job(
            following, clock=clock, months=months, extra_live_due=extra_live_due
        )
        following = _following_day(following, clock)


def _following_day(job_id: int, clock: Clock) -> int | None:
    """The next earlier day of the month never asked for, while this plant has the turn.

    Live work, the morning and a pause of the account are checked by the claim itself, and a day
    that could not be claimed is still due. A fault of the answer ends the piece, so that a changed
    source cannot fail a month of days in one go.
    """
    if clock.elapsed() >= LAST_DAY_START.total_seconds():
        return None
    now = clock.now()
    served = (
        OfficialScheduleJob.objects.filter(
            pk=job_id,
            last_error__in=("", *PUBLICATION_GAPS, UNIT_NOT_LISTED),
            retry_until__isnull=True,
            recheck_requested_at__isnull=True,
        )
        .exclude(due(now))
        .first()
    )
    if served is None:
        return None
    open_days = OfficialScheduleJob.objects.filter(due(now))
    day = (
        open_days.filter(
            mapping_id=served.mapping_id,
            target_date__range=(served.target_date.replace(day=1), served.target_date - DAY),
            # A later try gets the whole time of a piece of its own.
            attempts=0,
            automatic_returns=0,
            retry_until__isnull=True,
            recheck_requested_at__isnull=True,
        )
        .annotate(
            rank=plant_rank("mapping__plant"),
            internal=F("mapping__plant__region__tenant__is_internal"),
        )
        .order_by("-target_date")
        .values_list("pk", "rank", "internal")
        .first()
    )
    if day is None:
        return None
    following, rank, internal = day
    turn = past_plan_turn(open_days, now, internal)
    return following if turn is not None and rank <= turn.rank else None


def due_official_collections(now: datetime) -> QuerySet[OfficialScheduleJob]:
    discoveries_due = ScheduleDiscoveryJob.objects.filter(
        due(now), connection_revision__connection__plant__region__tenant__is_internal=False
    ).exclude(last_error=OfficialScheduleDiscoveryError.UNMATCHED)
    return OfficialScheduleJob.objects.filter(
        due(now),
        delivery_days_open(now),
        Q(retry_until__gt=now) | ~Exists(discoveries_due),
    )


def actionable_official_collection_jobs(now: datetime) -> QuerySet[OfficialScheduleJob]:
    mappings = preferred_schedule_mappings(eligible_collection_mappings(), OuterRef("target_date"))
    day = Q(mapping_id=OuterRef("mapping_id"), target_date=OuterRef("target_date"))
    due_jobs = (
        due_official_collections(now)
        .filter(mapping__plant__region__tenant__is_internal=False)
        .filter(Exists(mappings.filter(pk=OuterRef("mapping_id"))))
        .exclude(jobs_blocked_by_mapping_change(Q(retry_until__isnull=False)))
    )
    return due_jobs.exclude(
        Q(recheck_requested_at__isnull=True) & Exists(current_receipts().filter(day))
        | Q(recheck_requested_at__isnull=False)
        & Exists(
            complete_receipts().filter(day, recheck_requested_at=OuterRef("recheck_requested_at"))
        )
    )
