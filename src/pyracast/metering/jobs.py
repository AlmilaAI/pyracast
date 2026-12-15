import hashlib
import json
import logging
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import TypedDict, cast
from zoneinfo import ZoneInfo

from django.db import transaction
from django.db.models import Case, Exists, F, OuterRef, QuerySet, Value, When
from django.utils import timezone

from pyracast.background.admission import lock_admission
from pyracast.background.claims import claim_unless_contended
from pyracast.background.clock import Clock
from pyracast.background.deadlines import ACTORS, LAST_REQUEST_START
from pyracast.background.failures import BACK_OFF, log_failure
from pyracast.background.lease import RELEASED, held, owns, release, take
from pyracast.background.retry_policy import PROVIDER_JOB
from pyracast.collection_window import NIGHT_RETRY_DELAY, next_attempt_start
from pyracast.epias import (
    TIMEZONE,
    EpiasCall,
    EpiasCredentialsError,
    EpiasDay,
    EpiasError,
    EpiasPlant,
    response_changed,
)
from pyracast.metering.client import get_epias_client
from pyracast.metering.market_admission import (
    finish_permit,
    grant,
    may_claim,
    provider_cooldown,
    refused_call,
    request_scope,
    reserve_ids,
)
from pyracast.metering.market_priority import (
    METER,
    due_epias_jobs,
    eligible_meter_jobs,
    matching_meter_identity,
    open_meter_jobs,
)
from pyracast.metering.meter_periods import settlement_collection_eligible
from pyracast.metering.models import (
    EpiasCollectionJob,
    EpiasConnection,
    EpiasJobError,
    EpiasJobStatus,
    EpiasSnapshot,
    EpiasSourceKind,
)
from pyracast.metering.plausibility import refuse_implausible_energy
from pyracast.plants.models import Plant
from pyracast.provider_retry import next_retry_at
from pyracast.regions.models import Region

ProductionAdmission = Callable[[int, datetime], bool]
Fetcher = Callable[[EpiasPlant, date], EpiasDay]
LEASE_DURATION = ACTORS["collect_epias"].lease
DISPATCH_BATCH = 100
# A job awaiting publication waits for EPIAS, not for a worker.
WAITING = (EpiasJobStatus.PENDING,)
CREDENTIAL_ERRORS = (EpiasJobError.CREDENTIALS_MISSING, EpiasJobError.CREDENTIALS_REJECTED)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class EpiasLease:
    job: EpiasCollectionJob
    token: uuid.UUID


@dataclass(frozen=True)
class DailyProduction:
    target_date: date
    raw_payload: dict[str, object]
    readings: list[dict[str, object]]
    complete: bool


class _RawReading(TypedDict):
    date: str


def _locked_job(job_id: int) -> EpiasCollectionJob | None:
    hint = (
        EpiasCollectionJob.objects.filter(pk=job_id)
        .values("connection__plant__region_id", "connection__plant_id", "connection_id")
        .first()
    )
    if hint is None:
        return None
    if (
        not Region.objects.select_for_update()
        .filter(pk=hint["connection__plant__region_id"])
        .exists()
    ):
        return None
    Plant.objects.select_for_update().values_list("pk", flat=True).get(
        pk=hint["connection__plant_id"]
    )
    if not EpiasConnection.objects.select_for_update().filter(pk=hint["connection_id"]).exists():
        return None
    return EpiasCollectionJob.objects.select_for_update().filter(pk=job_id).first()


def job_collects_current_meter(
    job: EpiasCollectionJob,
    connection: EpiasConnection,
    *,
    eligible_settlements: set[int] | None = None,
) -> bool:
    return (
        connection.enabled
        and (
            job.source_kind != EpiasSourceKind.SETTLEMENT_INJECTION
            or (
                connection.pk in eligible_settlements
                if eligible_settlements is not None
                else settlement_collection_eligible(connection)
            )
        )
        and connection.revision == job.connection_revision
        and job.source_kind in EpiasSourceKind.values
        and job.provider_plant.get("eic") == connection.eic
        and job.provider_plant.get("id")
        == (
            connection.settlement_plant_id
            if job.source_kind == EpiasSourceKind.SETTLEMENT_INJECTION
            else connection.provider_plant_id
        )
        and connection.plant.current_configuration_id == job.configuration_id
    )


def _current(job: EpiasCollectionJob) -> bool:
    return eligible_meter_jobs().filter(pk=job.pk).exists()


def _nightly_retry(job: EpiasCollectionJob) -> bool:
    return (
        job.retry_until is not None
        and job.source_kind == EpiasSourceKind.REALTIME_GENERATION
        and job.target_date == job.scheduled_for.astimezone(TIMEZONE).date() - timedelta(days=1)
    )


def claim_epias_job(
    job_id: int, now: datetime, *, admit_background: ProductionAdmission | None = None
) -> EpiasLease | None:
    clock = Clock(now)
    with transaction.atomic():
        if EpiasCollectionJob.objects.filter(pk=job_id, background=True).exists():
            lock_admission()
        if not may_claim(METER, job_id, now):
            return None
        job = _locked_job(job_id)
        now = clock.now()
        if (
            job is None
            or job.status not in {EpiasJobStatus.PENDING, EpiasJobStatus.RUNNING}
            or job.available_at > now
        ):
            return None
        if held(job, EpiasJobStatus.RUNNING, now):
            return None
        if job.background:
            if admit_background is None or not admit_background(job.pk, now):
                EpiasCollectionJob.objects.filter(pk=job.pk).update(dispatched_at=None)
                return None
            job.dispatched_at = None
        if not _current(job):
            job.status = EpiasJobStatus.SUPERSEDED
        elif job.retry_until is not None and now >= job.retry_until:
            job.status = EpiasJobStatus.FAILED
            if job.last_error not in CREDENTIAL_ERRORS:
                job.last_error = EpiasJobError.RETRY_WINDOW_EXPIRED
        elif not _nightly_retry(job) and PROVIDER_JOB.exhausted(job.attempts):
            job.status = EpiasJobStatus.FAILED
            job.last_error = EpiasJobError.ATTEMPTS_EXHAUSTED
        else:
            if job.background:
                Plant.objects.filter(pk=job.plant_id).update(last_background_served_at=now)
            token = take(job, EpiasJobStatus.RUNNING, now, LEASE_DURATION)
            if job.retry_until is not None:
                job.available_at = next_attempt_start(
                    now, now + NIGHT_RETRY_DELAY, job.retry_until, LEASE_DURATION
                )
            job.save()
            grant(METER, job.pk, token, now + LEASE_DURATION)
            return EpiasLease(job, token)
        release(job)
        job.save()
        return None


def _owns(job: EpiasCollectionJob, lease: EpiasLease, now: datetime) -> bool:
    return owns(job, lease.token, EpiasJobStatus.RUNNING, now)


def _finish_failure(
    lease: EpiasLease,
    now: datetime,
    retry_after: int | None,
    *,
    error: EpiasJobError = EpiasJobError.PROVIDER_FAILURE,
    retryable: bool = True,
    waiting: bool = False,
    cause: Exception | None = None,
) -> None:
    """``waiting``: nothing was asked of EPIAS, so the attempt is returned."""
    clock = Clock(now)
    with transaction.atomic():
        if not finish_permit(lease.token, now, cause):
            return
        job = _locked_job(lease.job.pk)
        now = clock.now()
        if job is None or not _owns(job, lease, now):
            return
        job.attempt_ended_at = now
        job.last_error = error
        job.last_call, job.last_call_status = refused_call(cause)
        pause, rate_limited = provider_cooldown(now, cause)
        if rate_limited:
            job.attempts -= 1
            _schedule_retry(job, now, pause or now, pause_until=pause)
        elif waiting:
            job.attempts -= 1
            back_off_ends = now + BACK_OFF
            _schedule_retry(job, now, back_off_ends, pause_until=back_off_ends)
        elif not retryable:
            job.status = EpiasJobStatus.FAILED
        else:
            _schedule_retry(job, now, _failure_retry_at(job, now, retry_after), pause_until=pause)
        if not _current(job):
            job.status = EpiasJobStatus.SUPERSEDED
        release(job)
        job.save()


def _failure_retry_at(job: EpiasCollectionJob, now: datetime, retry_after: int | None) -> datetime:
    minimum = NIGHT_RETRY_DELAY if job.retry_until is not None else timedelta()
    return next_retry_at(
        now, job.attempts, retry_after, minimum_seconds=int(minimum.total_seconds())
    )


def _partial_data_retry_at(job: EpiasCollectionJob, now: datetime) -> datetime:
    if job.retry_until is not None:
        return now + NIGHT_RETRY_DELAY
    return now + timedelta(minutes=30 * 2 ** (job.attempts - 1))


def _schedule_retry(
    job: EpiasCollectionJob, now: datetime, at: datetime, *, pause_until: datetime | None = None
) -> None:
    job.available_at = (
        at
        if job.retry_until is None
        else next_attempt_start(now, at, job.retry_until, LEASE_DURATION, pause_until=pause_until)
    )
    job.status = EpiasJobStatus.PENDING
    if (job.retry_until is not None and job.available_at >= job.retry_until) or (
        not _nightly_retry(job) and PROVIDER_JOB.exhausted(job.attempts)
    ):
        job.status = EpiasJobStatus.FAILED


def _daily_production(
    data: EpiasDay, raw: dict[str, object], production_start: datetime
) -> list[DailyProduction]:
    end_day = data.end_day or data.day
    settlement = data.source_kind == EpiasSourceKind.SETTLEMENT_INJECTION.value
    daily = []
    for offset in range((end_day - data.day).days + 1):
        target_date = data.day + timedelta(days=offset)
        midnight = datetime.combine(target_date, time.min, TIMEZONE)
        expected_hours = {
            f"{hour:02}:00"
            for hour in range(24)
            if midnight + timedelta(hours=hour) >= production_start
        }
        if not expected_hours:
            continue
        rows = [
            row
            for row in data.readings
            if row.timestamp.date() == target_date and row.period_start >= production_start
        ]
        day_raw = raw
        if settlement or len(expected_hours) < 24:
            items = [
                item
                for item in cast(list[_RawReading], raw["items"])
                if (stamp := datetime.fromisoformat(item["date"]).astimezone(TIMEZONE)).date()
                == target_date
                and stamp >= production_start
            ]
            day_raw = (
                {
                    "items": items,
                    "request_period": {"start_day": str(data.day), "end_day": str(end_day)},
                }
                if settlement
                else raw | {"items": items}
            )
        readings: list[dict[str, object]] = [
            {
                "provider_timestamp": row.timestamp.isoformat(),
                "hour": row.hour,
                "period_start": row.period_start.isoformat(),
                "period_end": row.period_end.isoformat(),
                "total_mwh": str(row.total) if row.total is not None else None,
                "sun_mwh": str(row.sun) if row.sun is not None else None,
            }
            for row in rows
        ]
        complete = (
            len(rows) == len(expected_hours)
            and {row.hour for row in rows} == expected_hours
            and all(row.total is not None for row in rows)
        )
        daily.append(DailyProduction(target_date, day_raw, readings, complete))
    return daily


def _publish(lease: EpiasLease, data: EpiasDay, now: datetime) -> bool:
    clock = Clock(now)
    raw = json.loads(data.raw_payload)
    with transaction.atomic():
        if not finish_permit(lease.token, now):
            return False
        job = _locked_job(lease.job.pk)
        now = clock.now()
        if job is None or not _owns(job, lease, now):
            return False
        job.attempt_ended_at = now
        if not _current(job):
            job.status = EpiasJobStatus.SUPERSEDED
        else:
            configuration = job.configuration
            refuse_implausible_energy(
                configuration,
                ((reading.period_start, reading.total) for reading in data.readings),
                EpiasCall(job.source_kind),
            )
            start = datetime.combine(
                configuration.production_start, time.min, ZoneInfo(configuration.timezone)
            ).astimezone(UTC)
            daily = _daily_production(data, raw, start)
            for day in daily:
                digest = hashlib.sha256(
                    json.dumps(day.raw_payload, sort_keys=True, separators=(",", ":")).encode()
                ).hexdigest()
                EpiasSnapshot.objects.get_or_create(
                    job=job,
                    attempt=job.attempts,
                    target_date=day.target_date,
                    defaults={
                        "connection_id": job.connection_id,
                        "configuration_id": job.configuration_id,
                        "source_kind": job.source_kind,
                        "provider_plant": job.provider_plant,
                        "endpoint": data.endpoint,
                        "collected_at": data.collected_at,
                        "available_at": now,
                        "raw_payload": day.raw_payload,
                        "readings": day.readings,
                        "content_sha256": digest,
                        "complete": day.complete,
                    },
                )
            if not daily:
                job.status = EpiasJobStatus.SUPERSEDED
                job.last_error = ""
            elif all(day.complete for day in daily):
                job.status = EpiasJobStatus.SUCCEEDED
                job.last_error = ""
            elif job.source_kind == EpiasSourceKind.SETTLEMENT_INJECTION:
                job.status = EpiasJobStatus.AWAITING_PUBLICATION
                job.last_error = (
                    EpiasJobError.UNPUBLISHED_DATA
                    if not any(day.readings for day in daily)
                    else EpiasJobError.PARTIAL_DATA
                )
            else:
                job.last_error = EpiasJobError.PARTIAL_DATA
                _schedule_retry(job, now, _partial_data_retry_at(job, now))
        release(job)
        job.save()
        if job.status != EpiasJobStatus.SUPERSEDED:
            from pyracast.plants.preparation import request_preparation

            request_preparation([job.plant_id])
        return job.status == EpiasJobStatus.SUCCEEDED


def run_epias_job(
    job_id: int,
    *,
    fetch: Fetcher | None = None,
    now: datetime | None = None,
    admit_background: ProductionAdmission | None = None,
) -> bool:
    clock = Clock(now or timezone.now())
    deadline = clock.started + LAST_REQUEST_START.total_seconds()
    lease = claim_unless_contended(
        "collect_epias",
        job_id,
        lambda: claim_epias_job(job_id, clock.entered, admit_background=admit_background),
    )
    if lease is None:
        return False
    try:
        request_at = clock.now()
        if lease.job.retry_until is not None and request_at >= lease.job.retry_until:
            _finish_failure(lease, request_at, None, error=EpiasJobError.RETRY_WINDOW_EXPIRED)
            return False
        plant = EpiasPlant(**lease.job.provider_plant)

        def current() -> bool:
            current_job = EpiasCollectionJob.objects.filter(
                pk=job_id,
                lease_token=lease.token,
                status=EpiasJobStatus.RUNNING,
                lease_expires_at__gt=clock.now(),
            ).first()
            return (
                current_job is not None
                and (current_job.retry_until is None or clock.now() < current_job.retry_until)
                and _current(current_job)
            )

        with request_scope(lease.token, clock, current):
            if fetch is not None:
                data = fetch(plant, lease.job.target_date)
            elif lease.job.source_kind == EpiasSourceKind.SETTLEMENT_INJECTION:
                data = get_epias_client().fetch_settlement(
                    plant,
                    lease.job.target_date,
                    lease.job.period_end_day or lease.job.target_date,
                    deadline=deadline,
                )
            else:
                data = get_epias_client().fetch_day(plant, lease.job.target_date, deadline=deadline)
        if (
            data.plant.id != plant.id
            or data.plant.eic != plant.eic
            or data.day != lease.job.target_date
            or data.source_kind != lease.job.source_kind
            or data.end_day != lease.job.period_end_day
        ):
            raise EpiasError("epias_response_identity_mismatch")
        return _publish(lease, data, clock.now())
    except EpiasCredentialsError as exc:
        logger.warning("metering_credentials_unusable job=%s code=%s", job_id, exc.args[0])
        _finish_failure(
            lease,
            clock.now(),
            None,
            error=EpiasJobError(exc.args[0]),
            waiting=True,
            cause=exc,
        )
        return False
    except Exception as exc:
        log_failure(logger, "metering_job_failed", exc, job=job_id, attempt=lease.job.attempts)
        if response_changed(exc):
            _finish_failure(
                lease,
                clock.now(),
                None,
                error=EpiasJobError.RESPONSE_CHANGED,
                retryable=False,
                cause=exc,
            )
            return False
        retry_after = exc.retry_after_seconds if isinstance(exc, EpiasError) else None
        _finish_failure(
            lease,
            clock.now(),
            retry_after,
            retryable=exc.retryable if isinstance(exc, EpiasError) else True,
            cause=exc,
        )
        return False


def due_background_epias_jobs(now: datetime) -> QuerySet[EpiasCollectionJob]:
    return (
        (due_epias_jobs(now) & eligible_meter_jobs())
        .filter(background=True)
        .order_by("available_at", "pk")
    )


@transaction.atomic
def supersede_stale_background_jobs(now: datetime) -> None:
    # A restored or reapproved region can resume work with the same identity.
    matching = EpiasCollectionJob.objects.filter(matching_meter_identity(), pk=OuterRef("pk"))
    identifiers = list(
        open_meter_jobs(now)
        .filter(~Exists(matching), background=True)
        .select_for_update(of=("self",), skip_locked=True)
        .order_by("pk")
        .values_list("pk", flat=True)[:DISPATCH_BATCH]
    )
    EpiasCollectionJob.objects.filter(pk__in=identifiers).update(
        status=EpiasJobStatus.SUPERSEDED, dispatched_at=None, **RELEASED
    )


def pending_epias_ids(now: datetime, *, limit: int = 100) -> list[int]:
    if limit < 1:
        return []
    expire_meter_jobs(now)
    return reserve_ids(METER, now)


def expire_meter_jobs(now: datetime) -> None:
    supersede_stale_background_jobs(now)
    open_jobs = open_meter_jobs(now)
    eligible = eligible_meter_jobs().filter(pk=OuterRef("pk"))
    open_jobs.filter(~Exists(eligible), background=False, available_at__lte=now).update(
        status=EpiasJobStatus.SUPERSEDED, **RELEASED
    )
    open_jobs.filter(retry_until__lte=now).update(
        status=EpiasJobStatus.FAILED,
        last_error=Case(
            When(last_error__in=CREDENTIAL_ERRORS, then=F("last_error")),
            default=Value(EpiasJobError.RETRY_WINDOW_EXPIRED),
        ),
        **RELEASED,
    )
