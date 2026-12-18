import hashlib
import json
import uuid
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import TypedDict, cast

from django.db import transaction
from django.utils import timezone

from pyracast.background.claims import claim_unless_contended
from pyracast.background.clock import Clock
from pyracast.background.deadlines import ACTORS
from pyracast.background.failures import BACK_OFF
from pyracast.background.lease import RELEASED, held, owns, release, take
from pyracast.epias import TIMEZONE, EpiasCall, EpiasDay, EpiasError
from pyracast.metering import period_store
from pyracast.metering.acquisition import expire_requirements, reconcile_completed_requirements
from pyracast.metering.collection_models import ANSWERED, Coverage, MeterSubscription
from pyracast.metering.market_priority import eligible_meter_jobs, open_meter_jobs
from pyracast.metering.meter_periods import settlement_collection_eligible
from pyracast.metering.models import (
    EpiasCollectionJob,
    EpiasConnection,
    EpiasJobError,
    EpiasJobStatus,
    EpiasSnapshot,
    EpiasSourceKind,
    MeterWithdrawal,
)
from pyracast.metering.period_store import Receipt
from pyracast.metering.plausibility import refuse_implausible_energy
from pyracast.metering.subscriptions import matches, private_start
from pyracast.plants.models import MeasurementBasis, Plant
from pyracast.regions.models import Region

LEASE_DURATION = ACTORS["collect_epias"].lease
# A job awaiting publication waits for EPIAS, not for a worker.
WAITING = (EpiasJobStatus.PENDING,)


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
    MeterSubscription.objects.select_for_update(of=("self",)).filter(
        epiascollectionjob__pk=job_id
    ).values_list("pk", flat=True).first()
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
    sub = job.subscription
    req = job.requirement
    return (
        sub is not None
        and req is not None
        and req.status in ANSWERED
        and sub.collection_id == req.period.collection_id
        and req.period.coverage_state != Coverage.CONFLICT
        and not req.period.meterrequirement_set.filter(
            status__in=ANSWERED, generation__gt=req.generation
        ).exists()
        and job.target_date == req.period.period_start
        and (job.period_end_day or job.target_date) == req.period.period_end
        and job.source_kind == sub.source_kind
        and job.configuration.measurement_basis == MeasurementBasis.NET_EXPORT
        and job.plant_id == sub.plant_id
        and matches(sub, job.connection)
        and eligible_meter_jobs().filter(pk=job.pk).exists()
    )


def claim_epias_job(job_id: int, now: datetime) -> EpiasLease | None:
    clock = Clock(now)
    with transaction.atomic():
        job = _locked_job(job_id)
        now = clock.now()
        if (
            job is None
            or job.status not in (EpiasJobStatus.PENDING, EpiasJobStatus.RUNNING)
            or job.available_at > now
            or held(job, EpiasJobStatus.RUNNING, now)
        ):
            return None
        if (
            job.requirement
            and job.requirement.status in ("pending", "running")
            and job_collects_current_meter(job, job.connection)
            and eligible_meter_jobs().filter(pk=job.pk).exists()
        ):
            return None
        if not _current(job):
            job.status = EpiasJobStatus.SUPERSEDED
            job.active_meter_request = None
            release(job)
            job.save()
            return None
        token = take(job, EpiasJobStatus.RUNNING, now, LEASE_DURATION)
        job.save()
        return EpiasLease(job, token)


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


def _write_days(job: EpiasCollectionJob, receipt: Receipt, now: datetime) -> None:
    data = receipt.data
    sub = cast(MeterSubscription, job.subscription)
    start = private_start(sub, job.configuration)
    daily = _daily_production(data, json.loads(data.raw_payload), start)
    try:
        refuse_implausible_energy(
            job.configuration,
            ((r.period_start, r.total) for r in data.readings if r.period_start >= start),
            EpiasCall(job.source_kind),
        )
    except EpiasError:
        job.status = EpiasJobStatus.FAILED
        job.last_error = EpiasJobError.RESPONSE_CHANGED
        job.last_call = job.last_call_status = ""
        return
    prior = (
        EpiasSnapshot.objects.filter(
            connection_id=job.connection_id,
            configuration_id=job.configuration_id,
            source_kind=job.source_kind,
            job__connection_revision__gte=sub.meter_period_start,
            job__connection_revision__lte=job.connection_revision,
            target_date__range=(data.day, data.end_day or data.day),
            complete=True,
        )
        .order_by("target_date", "-available_at", "-pk")
        .distinct("target_date")
    )
    previous = {row.target_date: row for row in prior}
    pub_ids = [
        row.meter_publication_id
        for row in previous.values()
        if row.meter_publication_id is not None
    ]
    notices = MeterWithdrawal.by_publication(pub_ids, now) if pub_ids else {}
    incoming_pub_id = receipt.publication.pk if receipt.publication is not None else None
    snapshots = []
    for day in daily:
        digest = hashlib.sha256(
            json.dumps(day.raw_payload, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        known = previous.get(day.target_date)
        withdrawn_replace = (
            known is not None
            and known.meter_publication_id is not None
            and incoming_pub_id is not None
            and known.meter_publication_id != incoming_pub_id
            and any(
                w.overlaps_day(day.target_date) for w in notices.get(known.meter_publication_id, ())
            )
        )
        if (
            known
            and not withdrawn_replace
            and (
                not day.complete or known.content_sha256 == digest or known.readings == day.readings
            )
        ):
            continue
        snapshots.append(
            EpiasSnapshot(
                job=job,
                attempt=job.attempts,
                target_date=day.target_date,
                connection_id=job.connection_id,
                configuration_id=job.configuration_id,
                source_kind=job.source_kind,
                provider_plant=job.provider_plant,
                endpoint=data.endpoint,
                meter_publication=receipt.publication,
                collected_at=data.collected_at,
                available_at=now,
                raw_payload=day.raw_payload,
                readings=day.readings,
                content_sha256=digest,
                complete=day.complete,
            )
        )
    EpiasSnapshot.objects.bulk_create(snapshots)
    if not daily:
        job.status = EpiasJobStatus.SUPERSEDED
    elif all(day.complete for day in daily):
        job.status = EpiasJobStatus.SUCCEEDED
    else:
        job.status = EpiasJobStatus.AWAITING_PUBLICATION
        job.last_error = (
            EpiasJobError.PARTIAL_DATA
            if any(d.readings for d in daily)
            else EpiasJobError.UNPUBLISHED_DATA
        )
    if snapshots:
        from pyracast.plants.preparation import request_preparation

        request_preparation([job.plant_id], now)


def run_epias_job(job_id: int, *, now: datetime | None = None) -> bool:
    clock = Clock(now or timezone.now())
    lease = claim_unless_contended(
        "collect_epias", job_id, lambda: claim_epias_job(job_id, clock.entered)
    )
    if lease is None:
        return False
    return _publish(lease, clock)


def _publish(lease: EpiasLease, clock: Clock) -> bool:
    with transaction.atomic():
        job = _locked_job(lease.job.pk)
        at = clock.now()
        if job is None or not owns(job, lease.token, EpiasJobStatus.RUNNING, at):
            return False
        req = job.requirement
        if not _current(job) or req is None:
            job.status = EpiasJobStatus.SUPERSEDED
        elif (
            period_store.store is None
            or (receipt := period_store.store.held(req)) is None
            or receipt.available_at > at
            or not period_store.matches_period(receipt.data, req.period)
        ):
            job.status = EpiasJobStatus.PENDING
            job.available_at = at + BACK_OFF
        else:
            job.attempt_ended_at = at
            _write_days(job, receipt, at)
        job.active_meter_request = None
        release(job)
        job.save()
        return job.status == EpiasJobStatus.SUCCEEDED


def reconcile_completed_meter_jobs(now: datetime) -> None:
    reconcile_completed_requirements(now)


def pending_epias_ids(now: datetime, *, limit: int = 100) -> list[int]:
    if limit < 1:
        return []
    return list(
        open_meter_jobs(now)
        .filter(subscription__active=True, requirement__status__in=ANSWERED, available_at__lte=now)
        .order_by("available_at", "pk")
        .values_list("pk", flat=True)[:limit]
    )


def expire_meter_jobs(now: datetime) -> None:
    expire_requirements(now)
    open_meter_jobs(now).filter(requirement__status__in=("failed", "superseded")).update(
        status=EpiasJobStatus.SUPERSEDED, **RELEASED, active_meter_request=None
    )
