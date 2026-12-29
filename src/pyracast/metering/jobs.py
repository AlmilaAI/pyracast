import hashlib
import json
import logging
import time
import uuid
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from datetime import time as dt_time
from decimal import Decimal
from functools import partial
from typing import Literal, TypedDict, cast

from django.db import DatabaseError, transaction
from django.db.models import Exists, Max, OuterRef, Q, QuerySet
from django.db.models.functions import Coalesce
from django.utils import timezone

from pyracast.background.claims import (
    claim_unless_contended,
    is_lock_contention,
    left_unclaimed,
)
from pyracast.background.clock import Clock
from pyracast.background.deadlines import (
    ACTORS,
    DATABASE_LOCK_SECONDS,
    DATABASE_STATEMENT_SECONDS,
    DISPATCH_RESERVATION,
    TIME_LIMIT,
)
from pyracast.background.failures import BACK_OFF, run_steps
from pyracast.background.lease import RELEASED, held, holding, owns, release, take
from pyracast.background.retry_policy import METER_DELIVERY
from pyracast.epias import (
    TIMEZONE,
    EpiasCall,
    EpiasDay,
    EpiasError,
    canonical_decimal,
    kgup_day_bounds,
)
from pyracast.metering import period_store
from pyracast.metering.acquisition import expire_requirements, reconcile_completed_requirements
from pyracast.metering.collection_models import (
    ANSWERED,
    OPEN,
    MeterPeriod,
    MeterRequirement,
    MeterSubscription,
)
from pyracast.metering.market_calendar import istanbul_nightly_window
from pyracast.metering.market_priority import eligible_meter_jobs, open_meter_jobs
from pyracast.metering.meter_periods import settlement_collection_eligible
from pyracast.metering.models import (
    EpiasCollectionJob,
    EpiasConnection,
    EpiasJobError,
    EpiasJobStatus,
    EpiasSnapshot,
    EpiasSourceKind,
    MeterReceipt,
    MeterReceiptOutcome,
    MeterWithdrawal,
)
from pyracast.metering.period_store import Receipt
from pyracast.metering.plausibility import refuse_implausible_energy, without_negative_hours
from pyracast.metering.requirements import (
    admitted_requirement,
    fully_withdrawn_editions,
    fully_withdrawn_editions_for_feed,
    supersedes_generation,
)
from pyracast.metering.subscriptions import matches, private_start
from pyracast.plants.measurements import (
    published_meter_snapshots,
    rank_meter_snapshots,
    winning_meter_snapshot_rows,
)
from pyracast.plants.models import MeasurementBasis, Plant
from pyracast.provider_retry import next_retry_at
from pyracast.regions.models import Region
from pyracast.update_clock import in_update_window

logger = logging.getLogger(__name__)
LEASE_DURATION = ACTORS["collect_epias"].lease
_PUBLISH_RETRY_DELAYS = (0.25, 1.0)
# A job awaiting publication waits for EPIAS, not for a worker.
WAITING = (EpiasJobStatus.PENDING,)
type ProjectionAdmission = Callable[[int, datetime], bool]


@dataclass(frozen=True, slots=True)
class ProjectionPriority:
    foreground: bool
    deadline: datetime | None


type ProjectionClassifier = Callable[
    [Sequence[EpiasCollectionJob], datetime], dict[int, ProjectionPriority]
]


def default_projection_priorities(
    jobs: Sequence[EpiasCollectionJob], now: datetime
) -> dict[int, ProjectionPriority]:
    yesterday = now.astimezone(TIMEZONE).date() - timedelta(days=1)
    window = istanbul_nightly_window(now)
    deadline = window[1] if window is not None else None
    result: dict[int, ProjectionPriority] = {}
    for job in jobs:
        end_day = job.period_end_day or job.target_date
        covers_yesterday = job.target_date <= yesterday <= end_day
        result[job.pk] = ProjectionPriority(
            foreground=covers_yesterday,
            deadline=deadline if covers_yesterday else None,
        )
    return result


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


def _locked_job(job_id: int, *, nowait: bool = False) -> EpiasCollectionJob | None:
    hint = (
        EpiasCollectionJob.objects.filter(pk=job_id)
        .values("connection__plant__region_id", "connection__plant_id", "connection_id")
        .first()
    )
    if hint is None:
        return None
    if (
        not Region.objects.select_for_update(nowait=nowait)
        .filter(pk=hint["connection__plant__region_id"])
        .exists()
    ):
        return None
    Plant.objects.select_for_update(nowait=nowait).values_list("pk", flat=True).get(
        pk=hint["connection__plant_id"]
    )
    if (
        not EpiasConnection.objects.select_for_update(nowait=nowait)
        .filter(pk=hint["connection_id"])
        .exists()
    ):
        return None
    MeterSubscription.objects.select_for_update(of=("self",), nowait=nowait).filter(
        epiascollectionjob__pk=job_id
    ).values_list("pk", flat=True).first()
    return EpiasCollectionJob.objects.select_for_update(nowait=nowait).filter(pk=job_id).first()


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


def _current(job: EpiasCollectionJob, now: datetime) -> bool:
    sub = job.subscription
    if (
        sub is None
        or job.source_kind != sub.source_kind
        or job.configuration.measurement_basis != MeasurementBasis.NET_EXPORT
        or job.plant_id != sub.plant_id
        or not matches(sub, job.connection)
        or not eligible_meter_jobs().filter(pk=job.pk).exists()
    ):
        return False
    req = job.requirement
    if req is not None:
        if (
            sub.collection_id != req.period.collection_id
            or job.target_date != req.period.period_start
            or (job.period_end_day or job.target_date) != req.period.period_end
            or not req.period.meterrequirement_set.filter(
                admitted_requirement(), pk=req.pk
            ).exists()
        ):
            return False
        edition_id = (
            MeterReceipt.objects.filter(pk=cast(int, req.receipt_id))
            .values_list("edition_id", flat=True)
            .get()
        )
        newer_rows = list(
            req.period.meterrequirement_set.filter(
                admitted_requirement(), generation__gt=req.generation
            ).values_list("generation", "receipt__edition_id")
        )
        check_ids = {ed for _, ed in newer_rows if ed is not None}
        check_ids.add(edition_id)
        withdrawn = fully_withdrawn_editions(now, check_ids)
        if edition_id in withdrawn:
            return False
        return not any(
            supersedes_generation(
                gen,
                req.generation,
                admitted=True,
                fully_withdrawn=ed is not None and ed in withdrawn,
            )
            for gen, ed in newer_rows
        )
    if job.receipt_id is None:
        return False
    withdrawn = fully_withdrawn_editions_for_feed(sub.collection, now)
    if (
        withdrawn
        and MeterReceipt.objects.filter(pk=job.receipt_id, edition_id__in=withdrawn).exists()
    ):
        return False
    admitted = MeterRequirement.objects.filter(admitted_requirement(), period_id=OuterRef("pk"))
    if withdrawn:
        admitted = admitted.exclude(receipt__edition_id__in=withdrawn)
    return (
        MeterPeriod.objects.filter(
            collection_id=sub.collection_id,
            period_start=job.target_date,
            period_end=job.period_end_day or job.target_date,
            latest_receipt_id=job.receipt_id,
            latest_receipt__outcome=MeterReceiptOutcome.ADMITTED,
            latest_receipt__edition__publication__isnull=False,
        )
        .exclude(Exists(admitted))
        .exists()
    )


def _end_unclaimed(job: EpiasCollectionJob, status: EpiasJobStatus) -> None:
    job.status = status
    job.active_meter_request = None
    job.dispatched_at = None
    release(job)
    job.save()


def _last_stored_attempt(job: EpiasCollectionJob) -> int:
    stored = EpiasSnapshot.objects.filter(job=job).aggregate(last=Max("attempt"))["last"]
    return stored or 0


def claim_epias_job(
    job_id: int,
    now: datetime,
    *,
    admit_background: ProjectionAdmission | None = None,
    classify: ProjectionClassifier | None = None,
) -> EpiasLease | None:
    clock = Clock(now)
    classifier = classify or default_projection_priorities
    admitted = admit_background is None
    if admit_background is not None:
        candidate = _projection_rows(
            open_meter_jobs(now).filter(pk=job_id, available_at__lte=now)
        ).first()
        if candidate and not classifier((candidate,), now)[candidate.pk].foreground:
            admitted = admit_background(job_id, clock.now())
    with transaction.atomic():
        job = _locked_job(job_id)
        now = clock.now()
        if (
            job is None
            or job.status not in (EpiasJobStatus.PENDING, EpiasJobStatus.RUNNING)
            or held(job, EpiasJobStatus.RUNNING, now)
        ):
            return None
        if job.available_at > now:
            if job.status == EpiasJobStatus.PENDING and job.dispatched_at is not None:
                job.dispatched_at = None
                job.save(update_fields=("dispatched_at",))
            return None
        if (
            job.requirement
            and job.requirement.status in ("pending", "running")
            and job_collects_current_meter(job, job.connection)
            and eligible_meter_jobs().filter(pk=job.pk).exists()
        ):
            if job.dispatched_at is not None:
                job.dispatched_at = None
                job.save(update_fields=("dispatched_at",))
            return None
        if not _current(job, now):
            _end_unclaimed(job, EpiasJobStatus.SUPERSEDED)
            return None
        # Every run that ends itself leaves RUNNING, so only lost runs in a row are counted. Stored
        # days are keyed by their attempt, so the numbers go on after the last one stored.
        stored = _last_stored_attempt(job)
        lost = job.attempts - stored if job.status == EpiasJobStatus.RUNNING else 0
        if METER_DELIVERY.exhausted(lost):
            job.last_error = EpiasJobError.ATTEMPTS_EXHAUSTED
            job.attempt_ended_at = now
            _end_unclaimed(job, EpiasJobStatus.FAILED)
            return None
        # A region lock wait can cross the start of morning protection.
        now = clock.now()
        if (
            admit_background is not None
            and (not admitted or in_update_window(now))
            and not classifier((job,), now)[job.pk].foreground
        ):
            if job.dispatched_at is not None:
                job.dispatched_at = None
                job.save(update_fields=("dispatched_at",))
            return None
        job.dispatched_at = None
        job.attempts = stored + lost
        token = take(job, EpiasJobStatus.RUNNING, now, LEASE_DURATION)
        job.save()
        return EpiasLease(job, token)


def expected_day_hours(day: date, start_bound: datetime) -> frozenset[str]:
    midnight = datetime.combine(day, dt_time.min, TIMEZONE)
    return frozenset(
        f"{hour:02}:00" for hour in range(24) if midnight + timedelta(hours=hour) >= start_bound
    )


def day_readings_complete(
    day: date,
    rows: Sequence[tuple[str, object]],
    start_bound: datetime,
) -> bool:
    expected = expected_day_hours(day, start_bound)
    return (
        bool(expected)
        and len(rows) == len(expected)
        and {hour for hour, _ in rows} == expected
        and all(total is not None for _, total in rows)
    )


def _daily_production(
    data: EpiasDay, raw: dict[str, object], production_start: datetime
) -> list[DailyProduction]:
    end_day = data.end_day or data.day
    settlement = data.source_kind == EpiasSourceKind.SETTLEMENT_INJECTION.value
    daily = []
    for offset in range((end_day - data.day).days + 1):
        target_date = data.day + timedelta(days=offset)
        expected_hours = expected_day_hours(target_date, production_start)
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
        complete = day_readings_complete(
            target_date, [(row.hour, row.total) for row in rows], production_start
        )
        daily.append(DailyProduction(target_date, day_raw, readings, complete))
    return daily


def _canonical_value(value: object) -> str | None:
    if value is None:
        return None
    return canonical_decimal(Decimal(str(value)))


def _normalized_readings(
    readings: Sequence[Mapping[str, object]],
) -> list[tuple[datetime, datetime, str, str | None, str | None, bool]]:
    normalized = []
    for row in readings:
        start = datetime.fromisoformat(str(row["period_start"])).astimezone(UTC)
        end = datetime.fromisoformat(str(row["period_end"])).astimezone(UTC)
        hour = row.get("hour")
        normalized.append(
            (
                start,
                end,
                str(hour) if hour is not None else start.astimezone(TIMEZONE).strftime("%H:%M"),
                _canonical_value(row.get("total_mwh")),
                _canonical_value(row.get("sun_mwh")),
                bool(row.get("reported", True)),
            )
        )
    return normalized


def readings_equal(
    existing: Sequence[Mapping[str, object]], incoming: Sequence[Mapping[str, object]]
) -> bool:
    return existing == incoming or _normalized_readings(existing) == _normalized_readings(incoming)


def _write_days(job: EpiasCollectionJob, receipt: Receipt, now: datetime) -> None:
    data = replace(
        receipt.data,
        readings=without_negative_hours(job.configuration, receipt.data.readings),
    )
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
    prior = winning_meter_snapshot_rows(
        rank_meter_snapshots(
            published_meter_snapshots(now).filter(
                connection_id=job.connection_id,
                configuration_id=job.configuration_id,
                source_kind=job.source_kind,
                provider_plant__id=data.plant.id,
                provider_plant__eic=data.plant.eic,
                job__provider_plant__id=data.plant.id,
                job__provider_plant__eic=data.plant.eic,
                job__connection_revision__gte=sub.meter_period_start,
                job__connection_revision__lte=job.connection_revision,
                complete=True,
            ),
            data.day,
            data.end_day or data.day,
        )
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
                not day.complete
                or known.content_sha256 == digest
                or readings_equal(known.readings, day.readings)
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
        from pyracast.plants.stop_checks import readings_arrived

        first_day = min(snapshot.target_date for snapshot in snapshots)
        readings_arrived(job.plant_id, kgup_day_bounds(first_day)[0], now)


def run_epias_job(
    job_id: int,
    *,
    now: datetime | None = None,
    admit_background: ProjectionAdmission | None = None,
    classify: ProjectionClassifier | None = None,
    monotonic: Callable[[], float] = time.monotonic,
    wait: Callable[[float], None] = time.sleep,
) -> bool:
    deadline = monotonic() + TIME_LIMIT.total_seconds()
    clock = Clock(now or timezone.now())
    try:
        dispatched_stamp = (
            EpiasCollectionJob.objects.filter(pk=job_id, status=EpiasJobStatus.PENDING)
            .values_list("dispatched_at", flat=True)
            .first()
        )
    except DatabaseError as error:
        if not left_unclaimed(error, "collect_epias", job_id):
            raise
        return False
    lease = claim_unless_contended(
        "collect_epias",
        job_id,
        lambda: claim_epias_job(
            job_id, clock.now(), admit_background=admit_background, classify=classify
        ),
    )
    if lease is None:
        if dispatched_stamp is not None:
            release_epias_dispatch(job_id, dispatched_stamp)
        return False
    return _publish(lease, clock, monotonic=monotonic, wait=wait, deadline=deadline)


@dataclass(frozen=True, slots=True)
class _Contended:
    error_type: str


def _job_period_and_receipt(
    job: EpiasCollectionJob, store: period_store.MeterPeriodStore
) -> tuple[MeterPeriod, Receipt] | None:
    req = job.requirement
    if req is not None:
        receipt = store.held(req)
        return (req.period, receipt) if receipt is not None else None
    sub = cast(MeterSubscription, job.subscription)
    receipt_id = cast(int, job.receipt_id)
    period = MeterPeriod.objects.select_related("collection").get(
        collection_id=sub.collection_id,
        period_start=job.target_date,
        period_end=job.period_end_day or job.target_date,
    )
    receipt = period_store.held_receipt(receipt_id, period.collection)
    return (period, receipt) if receipt is not None else None


def _publish_locked(job: EpiasCollectionJob, at: datetime) -> bool:
    if not _current(job, at):
        job.status = EpiasJobStatus.SUPERSEDED
    elif (
        period_store.store is None
        or (resolved := _job_period_and_receipt(job, period_store.store)) is None
        or resolved[1].available_at > at
        or not period_store.matches_period(resolved[1].data, resolved[0])
    ):
        job.status = EpiasJobStatus.PENDING
        job.available_at = at + BACK_OFF
    else:
        _, receipt = resolved
        if receipt.record is not None:
            job.receipt = receipt.record
        job.attempt_ended_at = at
        _write_days(job, receipt, at)
    job.active_meter_request = None
    job.dispatched_at = None
    release(job)
    job.save()
    return job.status == EpiasJobStatus.SUCCEEDED


def _publish_once(
    lease: EpiasLease,
    clock: Clock,
    *,
    nowait: bool,
) -> bool | Literal["ownership_lost"] | _Contended:
    acquired = False
    try:
        with transaction.atomic():
            job = _locked_job(lease.job.pk, nowait=True) if nowait else _locked_job(lease.job.pk)
            acquired = True
            at = clock.now()
            if job is None or not owns(job, lease.token, EpiasJobStatus.RUNNING, at):
                return "ownership_lost"
            return _publish_locked(job, at)
    except DatabaseError as error:
        if acquired or not is_lock_contention(error):
            raise
        return _Contended(type(error.__cause__).__name__)


def _publish_budget_seconds(
    expires_at: datetime,
    clock: Clock,
    *,
    monotonic: Callable[[], float],
    deadline: float,
) -> float:
    actor_left = deadline - monotonic()
    lease_left = (expires_at - clock.now()).total_seconds()
    return min(actor_left, lease_left)


def _defer_contended(
    lease: EpiasLease,
    clock: Clock,
) -> Literal["deferred", "ownership_lost", "lease_fallback"]:
    try:
        with transaction.atomic():
            job = (
                EpiasCollectionJob.objects.select_for_update(of=("self",), skip_locked=True)
                .filter(pk=lease.job.pk)
                .first()
            )
            if job is None:
                return (
                    "lease_fallback"
                    if EpiasCollectionJob.objects.filter(pk=lease.job.pk).exists()
                    else "ownership_lost"
                )
            at = clock.now()
            if not owns(job, lease.token, EpiasJobStatus.RUNNING, at):
                return "ownership_lost"
            job.status = EpiasJobStatus.PENDING
            job.available_at = next_retry_at(at, 0)
            job.active_meter_request = None
            job.dispatched_at = None
            release(job)
            job.attempts = _last_stored_attempt(job)
            job.save(
                update_fields=(
                    "status",
                    "available_at",
                    "active_meter_request",
                    "dispatched_at",
                    "lease_token",
                    "lease_expires_at",
                    "attempts",
                )
            )
            return "deferred"
    except DatabaseError as error:
        if is_lock_contention(error):
            return "lease_fallback"
        raise


def _publish_fallback(
    lease: EpiasLease,
    clock: Clock,
    *,
    expires_at: datetime,
    monotonic: Callable[[], float],
    deadline: float,
) -> Literal["deferred", "ownership_lost", "lease_fallback"]:
    if expires_at <= clock.now():
        return "ownership_lost"
    if (
        _publish_budget_seconds(expires_at, clock, monotonic=monotonic, deadline=deadline)
        <= DATABASE_LOCK_SECONDS
    ):
        return "lease_fallback"
    return _defer_contended(lease, clock)


def _publish(
    lease: EpiasLease,
    clock: Clock,
    *,
    monotonic: Callable[[], float] = time.monotonic,
    wait: Callable[[float], None] = time.sleep,
    deadline: float | None = None,
) -> bool:
    expires_at = lease.job.lease_expires_at
    if expires_at is None or expires_at <= clock.now():
        return False
    publish_deadline = monotonic() + TIME_LIMIT.total_seconds() if deadline is None else deadline
    if (
        _publish_budget_seconds(expires_at, clock, monotonic=monotonic, deadline=publish_deadline)
        <= DATABASE_LOCK_SECONDS
    ):
        return False
    outcome = _publish_once(lease, clock, nowait=False)
    if not isinstance(outcome, _Contended):
        return outcome is True
    last_error = outcome.error_type
    retries = 0
    for delay in _PUBLISH_RETRY_DELAYS:
        if (
            _publish_budget_seconds(
                expires_at, clock, monotonic=monotonic, deadline=publish_deadline
            )
            <= delay + DATABASE_STATEMENT_SECONDS
        ):
            break
        wait(delay)
        if (
            _publish_budget_seconds(
                expires_at, clock, monotonic=monotonic, deadline=publish_deadline
            )
            <= DATABASE_STATEMENT_SECONDS
        ):
            break
        retries += 1
        outcome = _publish_once(lease, clock, nowait=True)
        if not isinstance(outcome, _Contended):
            if outcome == "ownership_lost":
                logger.warning(
                    "job_finish_contended kind=collect_epias job_id=%s error_type=%s "
                    "retries=%s outcome=ownership_lost",
                    lease.job.pk,
                    last_error,
                    retries,
                )
                return False
            logger.info(
                "job_finish_recovered kind=collect_epias job_id=%s error_type=%s retries=%s",
                lease.job.pk,
                last_error,
                retries,
            )
            return outcome
        last_error = outcome.error_type
    deferred = _publish_fallback(
        lease,
        clock,
        expires_at=expires_at,
        monotonic=monotonic,
        deadline=publish_deadline,
    )
    logger.warning(
        "job_finish_contended kind=collect_epias job_id=%s error_type=%s retries=%s outcome=%s",
        lease.job.pk,
        last_error,
        retries,
        deferred,
    )
    return False


def reconcile_completed_meter_jobs(now: datetime) -> int:
    return reconcile_completed_requirements(now)


def _projection_rows(rows: QuerySet[EpiasCollectionJob]) -> QuerySet[EpiasCollectionJob]:
    return rows.select_related(
        "subscription__collection",
        "connection",
        "configuration",
        "plant__region",
        "requirement",
    )


def _edition_not_in(field: str, withdrawn_editions: Collection[int]) -> Q:
    if not withdrawn_editions:
        return Q()
    return Q(**{f"{field}__isnull": True}) | ~Q(**{f"{field}__in": withdrawn_editions})


def _newer_admitted_requirement(withdrawn_editions: Collection[int]) -> Exists:
    newer = MeterRequirement.objects.filter(
        admitted_requirement(),
        period_id=OuterRef("requirement__period_id"),
        generation__gt=OuterRef("requirement__generation"),
    )
    if withdrawn_editions:
        newer = newer.exclude(receipt__edition_id__in=withdrawn_editions)
    return Exists(newer)


def _current_held_period(withdrawn_editions: Collection[int]) -> Exists:
    period_admitted = MeterRequirement.objects.filter(
        admitted_requirement(),
        period_id=OuterRef("pk"),
    )
    if withdrawn_editions:
        period_admitted = period_admitted.exclude(receipt__edition_id__in=withdrawn_editions)
    periods = MeterPeriod.objects.filter(
        collection_id=OuterRef("subscription__collection_id"),
        period_start=OuterRef("target_date"),
        period_end=Coalesce(OuterRef("period_end_day"), OuterRef("target_date")),
        latest_receipt_id=OuterRef("receipt_id"),
        latest_receipt__outcome=MeterReceiptOutcome.ADMITTED,
        latest_receipt__edition__publication__isnull=False,
    ).exclude(Exists(period_admitted))
    if withdrawn_editions:
        periods = periods.exclude(latest_receipt__edition_id__in=withdrawn_editions)
    return Exists(periods)


def current_projection_filter(
    now: datetime,
    *,
    withdrawn_editions: Collection[int] | None = None,
) -> Q:
    withdrawn = fully_withdrawn_editions(now) if withdrawn_editions is None else withdrawn_editions
    req_branch = (
        admitted_requirement("requirement__")
        & ~Q(_newer_admitted_requirement(withdrawn))
        & _edition_not_in("requirement__receipt__edition_id", withdrawn)
    )
    held_branch = Q(requirement__isnull=True, receipt__isnull=False) & Q(
        _current_held_period(withdrawn)
    )
    return req_branch | held_branch


def _open_ready_projections(now: datetime) -> QuerySet[EpiasCollectionJob]:
    return open_meter_jobs(now).filter(
        Q(dispatched_at__isnull=True) | Q(dispatched_at__lte=now - DISPATCH_RESERVATION),
        subscription__active=True,
        available_at__lte=now,
    )


def _ready_projections(
    now: datetime,
    *,
    withdrawn_editions: Collection[int] | None = None,
) -> QuerySet[EpiasCollectionJob]:
    return _projection_rows(
        _open_ready_projections(now).filter(
            current_projection_filter(now, withdrawn_editions=withdrawn_editions)
        )
    )


def _in_flight_projections(
    now: datetime,
    *,
    withdrawn_editions: Collection[int] | None = None,
) -> QuerySet[EpiasCollectionJob]:
    return _projection_rows(
        EpiasCollectionJob.objects.filter(
            current_projection_filter(now, withdrawn_editions=withdrawn_editions),
            holding(EpiasJobStatus.RUNNING, now)
            | Q(status=EpiasJobStatus.PENDING, dispatched_at__gt=now - DISPATCH_RESERVATION),
            subscription__active=True,
        )
    )


def pending_epias_ids(
    now: datetime,
    *,
    limit: int = 100,
    include_background: bool | Callable[[], bool] = True,
    classify: ProjectionClassifier | None = None,
    withdrawn_editions: Callable[[], Collection[int]] | None = None,
) -> list[int]:
    if limit <= 0 or not _open_ready_projections(now).exists():
        return []
    withdrawn = (
        fully_withdrawn_editions(now) if withdrawn_editions is None else withdrawn_editions()
    )
    ready = list(_ready_projections(now, withdrawn_editions=withdrawn))
    if not ready:
        return []
    classifier = classify or default_projection_priorities
    priorities = classifier(ready, now)
    foreground = [job for job in ready if priorities[job.pk].foreground]
    foreground.sort(
        key=lambda job: (
            priorities[job.pk].deadline is None,
            priorities[job.pk].deadline or now,
            -job.target_date.toordinal(),
            job.available_at,
            job.pk,
        )
    )
    selected = [job.pk for job in foreground[:limit]]
    if len(selected) < limit:
        background = [job for job in ready if not priorities[job.pk].foreground]
        if background and (
            include_background() if callable(include_background) else include_background
        ):
            in_flight = list(_in_flight_projections(now, withdrawn_editions=withdrawn))
            in_flight_priorities = classifier(in_flight, now) if in_flight else {}
            in_flight_bg = sum(
                1 for priority in in_flight_priorities.values() if not priority.foreground
            )
            bg_room = max(0, min(limit - len(selected), limit - in_flight_bg))
            if bg_room > 0:
                background.sort(key=lambda job: (job.available_at, job.pk))
                selected.extend(job.pk for job in background[:bg_room])
    return selected


def reserve_epias_dispatch(
    job_id: int,
    now: datetime,
    withdrawn_editions: Collection[int] | None = None,
) -> bool:
    with transaction.atomic():
        row = (
            open_meter_jobs(now)
            .filter(
                current_projection_filter(now, withdrawn_editions=withdrawn_editions),
                Q(dispatched_at__isnull=True) | Q(dispatched_at__lte=now - DISPATCH_RESERVATION),
                pk=job_id,
                subscription__active=True,
                available_at__lte=now,
            )
            .select_for_update(of=("self",), skip_locked=True)
            .first()
        )
        if row is None:
            return False
        row.dispatched_at = now
        row.save(update_fields=("dispatched_at",))
        return True


def release_epias_dispatch(job_id: int, dispatched_at: datetime) -> None:
    try:
        with transaction.atomic():
            row = (
                EpiasCollectionJob.objects.filter(
                    pk=job_id, status=EpiasJobStatus.PENDING, dispatched_at=dispatched_at
                )
                .select_for_update(of=("self",), skip_locked=True)
                .first()
            )
            if row is not None:
                row.dispatched_at = None
                row.save(update_fields=("dispatched_at",))
    except DatabaseError as error:
        if not is_lock_contention(error):
            raise
        logger.warning(
            "job_dispatch_release_contended kind=collect_epias job_id=%s error_type=%s",
            job_id,
            type(error.__cause__).__name__,
        )


def _retry_exhausted_jobs(now: datetime) -> None:
    """Once a day, so that a reading comes in by itself once the fault that ended it is repaired.
    Failed readings are told by the day they were scheduled for, so a new failure is told again."""
    today = datetime.combine(now.astimezone(TIMEZONE).date(), dt_time.min, TIMEZONE)
    eligible_meter_jobs().filter(
        status=EpiasJobStatus.FAILED,
        last_error=EpiasJobError.ATTEMPTS_EXHAUSTED,
        attempt_ended_at__lt=today,
        subscription__active=True,
    ).update(
        status=EpiasJobStatus.PENDING,
        last_error="",
        scheduled_for=now,
        available_at=now,
        dispatched_at=None,
    )


def _read_whole_since(withdrawn_editions: Collection[int]) -> Q:
    """Jobs still waiting for a publication whose period a later check has since read whole.
    Projection would queue again a job whose own requirement is still open.
    """
    later_success = EpiasCollectionJob.objects.filter(
        status=EpiasJobStatus.SUCCEEDED,
        connection_id=OuterRef("connection_id"),
        connection_revision=OuterRef("connection_revision"),
        configuration_id=OuterRef("configuration_id"),
        requirement__period_id=OuterRef("requirement__period_id"),
        requirement__generation__gt=OuterRef("requirement__generation"),
    )
    return Q(
        Exists(later_success),
        _newer_admitted_requirement(withdrawn_editions),
        status=EpiasJobStatus.AWAITING_PUBLICATION,
    ) & ~Q(requirement__status__in=OPEN)


def _supersede_stale_jobs(now: datetime) -> None:
    withdrawn = fully_withdrawn_editions(now)
    own_withdrawn = Q(requirement__receipt__edition_id__in=withdrawn) if withdrawn else Q(pk__in=())
    stale_held = Q(requirement__isnull=True, receipt__isnull=False) & ~Q(
        _current_held_period(withdrawn)
    )
    open_meter_jobs(now).filter(
        Q(requirement__status__in=("failed", "superseded"))
        | (Q(requirement__status__in=ANSWERED) & ~admitted_requirement("requirement__"))
        | (
            admitted_requirement("requirement__")
            & (_newer_admitted_requirement(withdrawn) | own_withdrawn)
        )
        | stale_held
    ).update(
        status=EpiasJobStatus.SUPERSEDED,
        **RELEASED,
        active_meter_request=None,
        dispatched_at=None,
    )
    EpiasCollectionJob.objects.filter(_read_whole_since(withdrawn)).update(
        status=EpiasJobStatus.SUPERSEDED
    )
    EpiasCollectionJob.objects.filter(
        status=EpiasJobStatus.PENDING,
        dispatched_at__lte=now - DISPATCH_RESERVATION,
    ).update(dispatched_at=None)


def expire_meter_jobs(now: datetime) -> None:
    run_steps(
        (
            ("requirements", partial(expire_requirements, now)),
            ("exhausted_jobs", partial(_retry_exhausted_jobs, now)),
            ("stale_jobs", partial(_supersede_stale_jobs, now)),
        ),
        logger=logger,
        phase="meter_expiry",
    )
