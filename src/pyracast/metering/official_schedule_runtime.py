import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import partial
from http import HTTPStatus
from uuid import UUID

from django.db import transaction
from django.db.models import Exists, OuterRef, Q, QuerySet
from django.utils import timezone
from dramatiq import Actor

from pyracast.background.claims import claim_unless_contended
from pyracast.background.clock import Clock
from pyracast.background.deadlines import ACTORS, LAST_REQUEST_START
from pyracast.background.failures import BACK_OFF, log_failure, publish_after
from pyracast.background.lease import held, owns, release, take
from pyracast.background.retry_policy import PROVIDER_JOB
from pyracast.epias import (
    CREDENTIALS_MISSING,
    EpiasCall,
    EpiasCredentialsError,
    EpiasError,
    response_changed,
)
from pyracast.metering.market_admission import (
    finish_permit,
    grant,
    job_retry_at,
    may_claim,
    provider_cooldown,
    refused_call,
    request_scope,
    reserve_ids,
)
from pyracast.metering.market_priority import (
    ExtraLiveDue,
    delivery_days_open,
    due,
    mark_market_served,
    provider_pause_ended,
)
from pyracast.metering.models import (
    EpiasJobError,
    EpiasJobStatus,
    OfficialScheduleDiscoveryError,
    OfficialScheduleJob,
    ScheduleDiscoveryJob,
)
from pyracast.metering.official_schedule_knowledge import complete_receipts
from pyracast.metering.official_schedule_precedence import preferred_schedule_mappings
from pyracast.metering.official_schedule_scheduler import (
    PUBLICATION_GAPS,
    automatic_return_at,
    automatic_return_window_open,
    eligible_collection_mappings,
    enqueue_official_schedule_jobs,
    jobs_blocked_by_mapping_change,
)
from pyracast.metering.official_schedules import SchedulePublication, collect_official_schedule

ACTOR = "collect_first_kgup"
PUBLICATION_RETRY = timedelta(minutes=30)
FINAL_RETRY_MARGIN = timedelta(minutes=1)
logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class JobLease:
    job: OfficialScheduleJob
    token: UUID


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
    snapshots = complete_receipts().filter(mapping_id=job.mapping_id, target_date=job.target_date)
    if job.recheck_requested_at is not None:
        snapshots = snapshots.filter(
            Q(retrieved_at__gte=job.recheck_requested_at)
            | Q(recheck_requested_at=job.recheck_requested_at)
        )
    return snapshots.exists()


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


@transaction.atomic
def claim_official_schedule(
    job_id: int, now: datetime, *, extra_live_due: ExtraLiveDue | None = None
) -> JobLease | None:
    if not may_claim(ACTOR, job_id, now, extra_live_due=extra_live_due):
        return None
    job = (
        OfficialScheduleJob.objects.select_for_update(of=("self",))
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
    token = take(job, EpiasJobStatus.RUNNING, now, ACTORS[ACTOR].lease)
    job.save()
    grant(ACTOR, job_id, token, now + ACTORS[ACTOR].lease)
    mark_market_served(ACTOR, job_id, 0 if job.retry_until else 4, now)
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


@transaction.atomic
def _finish(lease: JobLease, now: datetime, error: Exception | None, *, collected: bool) -> bool:
    awaiting_publication = isinstance(error, EpiasError) and _daily_plan_not_ready(
        lease.job, now, error
    )
    if not finish_permit(lease.token, now, None if awaiting_publication else error):
        return False
    job = _lease_row(lease, now)
    if job is None:
        return False
    job.last_call, job.last_call_status = refused_call(error)
    job.provider_pause_until, rate_limited = provider_cooldown(now, error)
    job.attempts -= int(rate_limited or isinstance(error, EpiasCredentialsError))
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
        return False
    if collected or _stored(job):
        job.last_call = job.last_call_status = ""
        _succeed(job)
        return True
    retryable = not isinstance(error, EpiasError) or error.retryable or awaiting_publication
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
    retry_at = (
        _collection_retry_at(job, now, next_at, rate_limited=rate_limited) if retryable else None
    )
    if retry_at is not None:
        job.available_at = retry_at
        job.dispatched_at = None
        _save_outcome(job, EpiasJobStatus.PENDING, _pending_reason(job, now, reason))
    else:
        _settle_or_return(job, now, reason)
    return False


def run_official_schedule_job(
    job_id: int, *, now: datetime | None = None, extra_live_due: ExtraLiveDue | None = None
) -> bool:
    clock = Clock(now or timezone.now())
    lease = claim_unless_contended(
        ACTOR,
        job_id,
        lambda: claim_official_schedule(job_id, clock.now(), extra_live_due=extra_live_due),
    )
    if lease is None:
        return False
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
                    publication=SchedulePublication(
                        lease.token,
                        clock,
                        lambda checked_at: _lease_row(lease, checked_at) is not None,
                        lease.job.recheck_requested_at,
                    ),
                )
                is not None
            )
    except Exception as failed:
        error = failed
        call, status = refused_call(failed)
        log_failure(
            logger,
            "official_schedule_fetch_failed",
            failed,
            job=job_id,
            call=call or "-",
            status=status or "-",
        )
    return _finish(lease, clock.now(), error, collected=collected)


def deliver_official_schedule(
    job_id: int, *, extra_live_due: ExtraLiveDue | None = None
) -> None:
    run_official_schedule_job(job_id, extra_live_due=extra_live_due)


def due_official_collections(now: datetime) -> QuerySet[OfficialScheduleJob]:
    candidates = OfficialScheduleJob.objects.filter(due(now), delivery_days_open(now))
    if ScheduleDiscoveryJob.objects.filter(
        due(now), connection_revision__connection__plant__region__tenant__is_internal=False
    ).exists():
        candidates = candidates.filter(retry_until__gt=now)
    return candidates


def actionable_official_collection(now: datetime) -> bool:
    mappings = preferred_schedule_mappings(eligible_collection_mappings(), OuterRef("target_date"))
    archived = complete_receipts().filter(
        mapping_id=OuterRef("mapping_id"), target_date=OuterRef("target_date")
    )
    due_jobs = (
        due_official_collections(now)
        .filter(mapping__plant__region__tenant__is_internal=False)
        .filter(Exists(mappings.filter(pk=OuterRef("mapping_id"))))
        .exclude(jobs_blocked_by_mapping_change(Q(retry_until__isnull=False)))
    )
    return due_jobs.exclude(
        Q(recheck_requested_at__isnull=True) & Exists(archived)
        | Q(recheck_requested_at__isnull=False)
        & Exists(
            archived.filter(
                Q(retrieved_at__gte=OuterRef("recheck_requested_at"))
                | Q(recheck_requested_at=OuterRef("recheck_requested_at"))
            )
        )
    ).exists()


def reserve_official_schedule_jobs(now: datetime) -> list[int]:
    return reserve_ids(ACTOR, now)


def dispatch_official_schedule(actor: Actor[[int], None], *, now: datetime) -> int:
    return publish_after(
        partial(enqueue_official_schedule_jobs, now),
        partial(reserve_official_schedule_jobs, now),
        actor,
        logger=logger,
        phase="official_schedule",
    )
