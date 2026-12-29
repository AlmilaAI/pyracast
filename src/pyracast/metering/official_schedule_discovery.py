import logging
from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID

from django.db import transaction
from django.db.models import Case, Exists, F, OuterRef, Q, QuerySet, Value, When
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
    EpiasCredentialsError,
    EpiasError,
    response_changed,
)
from pyracast.metering import official_schedules
from pyracast.metering.market_admission import (
    claim_schedule,
    finish_permit,
    job_retry_at,
    provider_cooldown,
    refused_call,
    request_scope,
)
from pyracast.metering.market_priority import (
    DISCOVERY_PRIORITY,
    ExtraLiveDue,
    due,
    mark_market_served,
    provider_pause_ended,
)
from pyracast.metering.models import (
    EpiasConnectionRevision,
    EpiasJobStatus,
    OfficialScheduleDiscoveryError,
    OfficialScheduleMapping,
    ScheduleDiscoveryJob,
)
from pyracast.metering.official_schedule_scheduler import removed_under, verified_by
from pyracast.plants.models import active_plant
from pyracast.regions.models import approved_at_current_revision

DISCOVERY_ACTOR = "discover_first_kgup"
DISCOVERY_BATCH = 12
DISCOVERY_RETRY = timedelta(hours=1)
DISCOVERY_RETURN = timedelta(days=1)
UNMATCHED = "epias_schedule_discovery_unmatched"
logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class DiscoveryLease:
    job_id: int
    connection_revision_id: int
    connection_id: int
    revision: int
    token: UUID
    repair: bool


@dataclass(frozen=True, slots=True)
class _FinishResult:
    succeeded: bool
    deferred: bool = False


def _revisions() -> QuerySet[EpiasConnectionRevision]:
    return EpiasConnectionRevision.objects.filter(
        active_plant("connection__plant__"),
        approved_at_current_revision("connection__plant__region__"),
        connection__plant__region__timezone=TIMEZONE.key,
        connection__enabled=True,
        connection__revision=F("revision"),
        connection__provider_plant_id=F("provider_plant_id"),
        connection__eic=F("eic"),
    )


def _current_mappings(now: datetime) -> QuerySet[OfficialScheduleMapping]:
    local_day = now.astimezone(TIMEZONE).date()
    return OfficialScheduleMapping.objects.filter(
        Q(ends_before__isnull=True) | Q(ends_before__gt=local_day),
        starts_on__lte=local_day,
        revoked_at__isnull=True,
    )


def enqueue_discovery(now: datetime) -> None:
    existing = (
        _current_mappings(now)
        .filter(plant_id=OuterRef("connection__plant_id"))
        .filter(Q(connection_revision__isnull=True) | verified_by(OuterRef("pk")))
    )
    revoked = OfficialScheduleMapping.objects.filter(removed_under(OuterRef("pk")))
    returning = Q(
        status=EpiasJobStatus.FAILED,
        last_error__in=(
            OfficialScheduleDiscoveryError.PROVIDER_FAILURE,
            OfficialScheduleDiscoveryError.UNMATCHED,
        ),
        available_at__lte=now,
    )
    restartable = ScheduleDiscoveryJob.objects.filter(
        Q(status=EpiasJobStatus.SUPERSEDED) | returning
    )
    identifiers = (
        _revisions()
        .filter(
            Q(official_schedule_discovery__isnull=True)
            | Q(official_schedule_discovery__in=restartable)
        )
        .filter(~Exists(existing), ~Exists(revoked))
        .order_by("pk")
        .values_list("pk", flat=True)[:DISCOVERY_BATCH]
    )
    revisions = list(identifiers)
    rate_limited = Q(
        status=EpiasJobStatus.SUPERSEDED,
        last_error=OfficialScheduleDiscoveryError.PROVIDER_FAILURE,
    )
    restartable.filter(connection_revision_id__in=revisions).update(
        status=EpiasJobStatus.PENDING,
        available_at=Case(When(rate_limited, then=F("available_at")), default=Value(now)),
        dispatched_at=None,
        attempts=Case(When(rate_limited, then=F("attempts")), default=Value(0)),
        last_error=Case(
            When(last_error=OfficialScheduleDiscoveryError.UNMATCHED, then=F("last_error")),
            default=Value(""),
        ),
    )
    ScheduleDiscoveryJob.objects.bulk_create(
        [
            ScheduleDiscoveryJob(connection_revision_id=identifier, available_at=now)
            for identifier in revisions
        ],
        ignore_conflicts=True,
    )


def _save_outcome(
    job: ScheduleDiscoveryJob,
    status: EpiasJobStatus,
    reason: OfficialScheduleDiscoveryError | str = "",
) -> None:
    release(job)
    job.status = status
    job.last_error = reason
    job.save()


def _fail(job: ScheduleDiscoveryJob, now: datetime, reason: OfficialScheduleDiscoveryError) -> None:
    if reason == OfficialScheduleDiscoveryError.PROVIDER_FAILURE:
        job.available_at = now + DISCOVERY_RETURN
    _save_outcome(job, EpiasJobStatus.FAILED, reason)


def _claim(
    job_id: int, now: datetime, *, extra_live_due: ExtraLiveDue | None = None
) -> DiscoveryLease | None:
    return claim_schedule(
        DISCOVERY_ACTOR,
        job_id,
        now,
        ACTORS[DISCOVERY_ACTOR].lease,
        _claim_private,
        extra_live_due=extra_live_due,
    )


@transaction.atomic
def _claim_private(job_id: int, now: datetime, token: UUID) -> DiscoveryLease | None:
    job = (
        ScheduleDiscoveryJob.objects.select_for_update(of=("self",), skip_locked=True)
        .select_related("connection_revision__connection")
        .filter(provider_pause_ended(now), pk=job_id)
        .first()
    )
    if (
        job is None
        or job.status not in (EpiasJobStatus.PENDING, EpiasJobStatus.RUNNING)
        or job.available_at > now
        or held(job, EpiasJobStatus.RUNNING, now)
    ):
        return None
    revision = job.connection_revision
    active = _current_mappings(now).filter(plant_id=revision.connection.plant_id)
    if (
        not _revisions().filter(pk=revision.pk).exists()
        or active.filter(connection_revision__isnull=True).exists()
    ):
        _save_outcome(job, EpiasJobStatus.SUPERSEDED)
    elif active.filter(verified_by(revision.pk)).exists():
        _save_outcome(job, EpiasJobStatus.SUCCEEDED)
    elif PROVIDER_JOB.exhausted(job.attempts):
        _fail(job, now, OfficialScheduleDiscoveryError.PROVIDER_FAILURE)
    else:
        take(job, EpiasJobStatus.RUNNING, now, ACTORS[DISCOVERY_ACTOR].lease)
        job.lease_token = token
        job.save()
        mark_market_served(DISCOVERY_ACTOR, job_id, DISCOVERY_PRIORITY, now)
        return DiscoveryLease(
            job.pk,
            revision.pk,
            revision.connection_id,
            revision.revision,
            token,
            job.attempts > 1 or job.last_error == OfficialScheduleDiscoveryError.UNMATCHED,
        )
    return None


def _leased_job(lease: DiscoveryLease, now: datetime) -> ScheduleDiscoveryJob | None:
    job = (
        ScheduleDiscoveryJob.objects.select_for_update(of=("self",)).filter(pk=lease.job_id).first()
    )
    if job is not None and owns(job, lease.token, EpiasJobStatus.RUNNING, now):
        return job
    return None


def _finish(
    lease: DiscoveryLease, now: datetime, *, verified: bool, error: Exception | None
) -> _FinishResult:
    if not finish_permit(lease.token, now, error):
        return _FinishResult(False)
    return _finish_private(lease, now, error=error, verified=verified)


@transaction.atomic
def _finish_private(
    lease: DiscoveryLease, now: datetime, *, verified: bool, error: Exception | None
) -> _FinishResult:
    job = _leased_job(lease, now)
    if job is None:
        return _FinishResult(False)
    job.last_call, job.last_call_status = refused_call(error)
    job.provider_pause_until, rate_limited = provider_cooldown(now, error)
    job.attempts -= int(rate_limited)
    if not _revisions().filter(pk=lease.connection_revision_id).exists() or (
        not verified and error is None
    ):
        reason = ""
        if rate_limited:
            job.available_at = job_retry_at(
                now, job.attempts, job.provider_pause_until, minimum=DISCOVERY_RETRY
            )
            reason = OfficialScheduleDiscoveryError.PROVIDER_FAILURE
        _save_outcome(job, EpiasJobStatus.SUPERSEDED, reason)
        return _FinishResult(False)
    if verified:
        _save_outcome(job, EpiasJobStatus.SUCCEEDED)
        return _FinishResult(True)
    if isinstance(error, EpiasCredentialsError):
        job.attempts -= 1
        job.available_at = now + BACK_OFF
        job.provider_pause_until = job.available_at
        _save_outcome(
            job, EpiasJobStatus.PENDING, OfficialScheduleDiscoveryError.CREDENTIALS_UNAVAILABLE
        )
        return _FinishResult(False)
    reason = OfficialScheduleDiscoveryError.PROVIDER_FAILURE
    if isinstance(error, EpiasError):
        if str(error) == UNMATCHED:
            job.available_at = now + DISCOVERY_RETURN
            job.dispatched_at = None
            job.attempts = 0
            _save_outcome(job, EpiasJobStatus.PENDING, OfficialScheduleDiscoveryError.UNMATCHED)
            return _FinishResult(False)
        identities = {
            "epias_schedule_discovery_ambiguous": OfficialScheduleDiscoveryError.AMBIGUOUS,
            "epias_schedule_unit_scope_overlap": OfficialScheduleDiscoveryError.AMBIGUOUS,
            "epias_schedule_plan_link_revoked": OfficialScheduleDiscoveryError.REVOKED,
        }
        reason = identities.get(str(error), reason)
    exhausted = PROVIDER_JOB.exhausted(job.attempts)
    if (not isinstance(error, EpiasError) or error.retryable) and not exhausted:
        job.available_at = job_retry_at(
            now, job.attempts, job.provider_pause_until, minimum=DISCOVERY_RETRY
        )
        _save_outcome(job, EpiasJobStatus.PENDING, reason)
        return _FinishResult(False, deferred=True)
    _fail(job, now, reason)
    return _FinishResult(False)


def _log_discovery_failure(job_id: int, error: Exception, *, deferred: bool) -> None:
    if (
        deferred
        and type(error) is EpiasError
        and error.retryable
        and not response_changed(error)
        and str(error) not in (CREDENTIALS_MISSING, CREDENTIALS_REJECTED)
    ):
        if str(error) == "market_account_unavailable":
            log_yield(logger, "official_schedule_discovery_failed", error, job=job_id)
        else:
            log_retry(logger, "official_schedule_discovery_failed", error, job=job_id)
    else:
        log_failure(logger, "official_schedule_discovery_failed", error, job=job_id)


def run_official_schedule_discovery(
    job_id: int, *, now: datetime | None = None, extra_live_due: ExtraLiveDue | None = None
) -> bool:
    clock = Clock(now or timezone.now())
    lease = claim_unless_contended(
        DISCOVERY_ACTOR,
        job_id,
        lambda: _claim(job_id, clock.now(), extra_live_due=extra_live_due),
    )
    if lease is None:
        return False
    verified = False
    error = None
    try:

        def current() -> bool:
            return (
                ScheduleDiscoveryJob.objects.filter(
                    pk=job_id,
                    lease_token=lease.token,
                    status=EpiasJobStatus.RUNNING,
                    lease_expires_at__gt=clock.now(),
                ).exists()
                and _revisions().filter(pk=lease.connection_revision_id).exists()
                and not _current_mappings(clock.now())
                .filter(
                    plant__epiasconnection=lease.connection_id, connection_revision__isnull=True
                )
                .exists()
            )

        with request_scope(lease.token, clock, current):
            verified = (
                official_schedules.discover_official_schedule_mapping(
                    lease.connection_id,
                    lease.revision,
                    now=clock.now(),
                    deadline=clock.started + LAST_REQUEST_START.total_seconds(),
                    publication=official_schedules.SchedulePublication(
                        lease.token,
                        clock,
                        lambda checked_at: _leased_job(lease, checked_at) is not None,
                        repair=lease.repair,
                    ),
                )
                is not None
            )
    except Exception as failed:
        error = failed
    result = _finish(lease, clock.now(), verified=verified, error=error)
    if error is not None and (not isinstance(error, EpiasError) or str(error) != UNMATCHED):
        _log_discovery_failure(job_id, error, deferred=result.deferred)
    return result.succeeded


def deliver_official_schedule_discovery(
    job_id: int, *, extra_live_due: ExtraLiveDue | None = None
) -> None:
    run_official_schedule_discovery(job_id, extra_live_due=extra_live_due)


def due_discoveries(now: datetime) -> QuerySet[ScheduleDiscoveryJob]:
    return ScheduleDiscoveryJob.objects.filter(due(now))


def actionable_discovery_jobs(now: datetime) -> QuerySet[ScheduleDiscoveryJob]:
    covered = _current_mappings(now).filter(
        Q(connection_revision__isnull=True) | verified_by(OuterRef("connection_revision_id")),
        plant_id=OuterRef("connection_revision__connection__plant_id"),
    )
    return (
        due_discoveries(now)
        .exclude(last_error=OfficialScheduleDiscoveryError.UNMATCHED)
        .filter(
            ~Exists(covered),
            connection_revision__in=_revisions(),
            connection_revision__connection__plant__region__tenant__is_internal=False,
        )
    )


def current_discoveries(
    plant_ids: Collection[int], *, now: datetime
) -> dict[int, ScheduleDiscoveryJob]:
    """The search for each plant's market unit; none for a plant whose link was set by hand."""
    manual = _current_mappings(now).filter(
        plant_id=OuterRef("connection_revision__connection__plant_id"),
        connection_revision__isnull=True,
    )
    jobs = ScheduleDiscoveryJob.objects.filter(
        ~Exists(manual),
        connection_revision__in=_revisions().filter(connection__plant_id__in=plant_ids),
    ).select_related("connection_revision__connection")
    return {job.connection_revision.connection.plant_id: job for job in jobs}
