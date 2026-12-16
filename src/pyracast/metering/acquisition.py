import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import partial
from uuid import UUID

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from pyracast.background.admission import lock_admission
from pyracast.background.claims import claim_unless_contended
from pyracast.background.clock import Clock
from pyracast.background.deadlines import LAST_REQUEST_START, LEASE
from pyracast.background.failures import log_failure
from pyracast.background.lease import owns, release, take
from pyracast.background.retry_policy import PROVIDER_JOB
from pyracast.collection_window import NIGHT_RETRY_DELAY, next_attempt_start
from pyracast.epias import (
    CREDENTIALS_REJECTED,
    EpiasCall,
    EpiasCredentialsError,
    EpiasError,
    EpiasPlant,
    response_changed,
    trace_transmissions,
)
from pyracast.metering import period_store
from pyracast.metering.client import get_epias_client
from pyracast.metering.collection_models import (
    RESPONSE_FAULTS,
    CallKind,
    CollectionState,
    Coverage,
    EpiasSourceKind,
    Fault,
    MeterCollection,
    MeterPeriod,
    MeterRequirement,
    MeterTransmission,
    Outcome,
    RequirementState,
    TransmissionState,
)
from pyracast.metering.market_admission import (
    finish_permit,
    grant,
    job_retry_at,
    may_claim,
    owns_permit,
    provider_cooldown,
    refused_call,
)
from pyracast.metering.market_priority import METER, LiveDue, meter_priority
from pyracast.metering.period_store import Receipt, matches_period
from pyracast.metering.requirements import (
    account_repair,
    open_meter_incidents,
    publication_check,
    record_fault,
)
from pyracast.metering.subscriptions import reconcile_collection_projections
from pyracast.update_clock import in_update_window

logger = logging.getLogger(__name__)

type Admission = Callable[[int, datetime], bool]


@dataclass(frozen=True, slots=True)
class Claim:
    requirement: MeterRequirement
    token: UUID


def _locked(identifier: int) -> MeterRequirement:
    feed_id, period_id = MeterRequirement.objects.values_list(
        "period__collection_id", "period_id"
    ).get(pk=identifier)
    feed = MeterCollection.objects.select_for_update().get(pk=feed_id)
    period = MeterPeriod.objects.select_for_update().get(pk=period_id, collection=feed)
    req = MeterRequirement.objects.select_for_update().get(pk=identifier, period=period)
    period.collection = feed
    req.period = period
    return req


def _publish(
    req: MeterRequirement, receipt: Receipt, now: datetime, tx: MeterTransmission | None
) -> None:
    period = req.period
    data = receipt.data
    expected = ((period.period_end - period.period_start).days + 1) * 24
    supplied = sum(reading.total is not None for reading in data.readings)
    period.missing_hours = expected - supplied
    period.latest_checked_at = now
    if supplied == expected:
        req.status = RequirementState.COMPLETE
        period.coverage_state = Coverage.COMPLETE
        period.latest_complete_at = now
        period.repair_exhausted_at = None
    else:
        req.status = RequirementState.PARTIAL if data.readings else RequirementState.EMPTY
        if period.latest_complete_at:
            period.coverage_state = Coverage.CONFLICT
            if tx:
                record_fault(period, Fault.WITHDRAWAL, now, tx)
        else:
            period.coverage_state = Coverage.PARTIAL if data.readings else Coverage.EMPTY
    period.save()
    req.last_error = req.last_call = req.last_call_status = ""
    req.attempt_ended_at = now
    release(req)
    req.save()
    if tx:
        incidents = open_meter_incidents().filter(
            period=period,
            collection=period.collection,
            required_edition=period.collection.public_scope_key,
        )
        if req.status != RequirementState.COMPLETE:
            incidents = incidents.exclude(fault_kind=Fault.WITHDRAWAL)
        incidents.update(resolved_at=now, resolved_by_transmission=tx)
    if req.status != RequirementState.COMPLETE:
        account_repair(req, now)
        if period.collection.status == CollectionState.ACTIVE:
            publication_check(req, now)
    if period.coverage_state != Coverage.CONFLICT:
        transaction.on_commit(partial(reconcile_collection_projections, req.pk, now))


def _settle_page(
    tx: MeterTransmission, now: datetime, outcome: Outcome, status: int | None
) -> None:
    tx.status = TransmissionState.SETTLED
    tx.outcome_code = outcome
    tx.http_status = status
    tx.settled_at = now
    tx.save()


def _result(receipt: Receipt) -> Outcome:
    data = receipt.data
    hours = ((data.end_day or data.day) - data.day).days * 24 + 24
    if not data.readings:
        return Outcome.EMPTY
    return (
        Outcome.COMPLETE
        if sum(r.total is not None for r in data.readings) == hours
        else Outcome.PARTIAL
    )


def _recover(req: MeterRequirement, now: datetime) -> bool:
    if (
        period_store.store is None
        or (receipt := period_store.store.held(req)) is None
        or not matches_period(receipt.data, req.period)
        or receipt.available_at > now
    ):
        return False
    tx = (
        MeterTransmission.objects.filter(
            Q(status__in=(TransmissionState.ARMED, TransmissionState.EXPIRED))
            | Q(status=TransmissionState.SETTLED, outcome_code=_result(receipt)),
            requirement=req,
            generation=req.generation,
            call_kind=CallKind.PAGE,
        )
        .order_by("-page_number")
        .first()
    )
    if tx and tx.status != TransmissionState.SETTLED:
        _settle_page(tx, now, _result(receipt), 200)
    _publish(req, receipt, now, tx)
    return True


@transaction.atomic
def claim_requirement(
    identifier: int,
    clock: Clock,
    *,
    admit: Admission | None = None,
    extra_live_due: LiveDue | None = None,
) -> Claim | None:
    pending = MeterRequirement.objects.filter(pk=identifier, status=RequirementState.PENDING)
    if not pending.exists():
        return None
    if pending.filter(background=True).exists():
        lock_admission()
    if not may_claim(METER, identifier, clock.now(), extra_live_due=extra_live_due):
        return None
    req = _locked(identifier)
    feed = req.period.collection
    now = clock.now()
    if (
        req.status != RequirementState.PENDING
        or feed.status != CollectionState.ACTIVE
        or req.available_at > now
        or (req.retry_until and now >= req.retry_until)
        or (req.provider_pause_until and req.provider_pause_until > now)
    ):
        return None
    if _recover(req, now):
        return None
    if req.background:
        if in_update_window(clock.entered) or admit is None or not admit(identifier, now):
            req.dispatched_at = None
            req.save(update_fields=("dispatched_at",))
            return None
        feed.last_served_at = now
        feed.save(update_fields=("last_served_at",))
    req.generation = req.period.next_generation
    req.period.next_generation += 1
    req.period.save(update_fields=("next_generation",))
    req.dispatched_at = None
    token = take(req, RequirementState.RUNNING, now, LEASE)
    req.save()
    grant(METER, identifier, token, now + LEASE)
    MeterTransmission.objects.create(
        requirement=req, token=token, generation=req.generation, reserved_at=now
    )
    return Claim(req, token)


@transaction.atomic
def _arm(claim: Claim, clock: Clock, call: EpiasCall) -> None:
    permit = owns_permit(claim.token, clock.now(), lock=True)
    req = _locked(claim.requirement.pk)
    now = clock.now()
    if (
        not permit
        or not owns(req, claim.token, RequirementState.RUNNING, now)
        or req.generation != claim.requirement.generation
        or req.period.collection.status != CollectionState.ACTIVE
        or (req.retry_until and now >= req.retry_until)
        or clock.elapsed() >= LAST_REQUEST_START.total_seconds()
    ):
        raise EpiasError("market_request_cancelled", retryable=False)
    pages = MeterTransmission.objects.filter(token=claim.token)
    previous = pages.filter(status=TransmissionState.ARMED).first()
    if previous:
        sign_in = previous.call_kind == CallKind.SIGN_IN
        _settle_page(
            previous, now, Outcome.SIGNED_IN if sign_in else Outcome.PAGE, 201 if sign_in else 200
        )
    tx: MeterTransmission | None
    if call == EpiasCall.SIGN_IN:
        tx = pages.create(
            requirement=req,
            token=claim.token,
            generation=req.generation,
            reserved_at=now,
            call_kind=CallKind.SIGN_IN,
        )
    else:
        tx = pages.filter(status=TransmissionState.RESERVED).first()
        if tx is None:
            tx = pages.create(
                requirement=req,
                token=claim.token,
                generation=req.generation,
                reserved_at=now,
                page_number=pages.filter(call_kind=CallKind.PAGE).count() + 1,
            )
    tx.status = TransmissionState.ARMED
    tx.armed_at = now
    tx.claim_expires_at = req.lease_expires_at
    tx.save()


def _failure(error: Exception) -> Outcome:
    if isinstance(error, EpiasCredentialsError):
        return Outcome.REJECTED if error.args[0] == CREDENTIALS_REJECTED else Outcome.MISSING
    if isinstance(error, EpiasError):
        if error.args[0] in ("market_request_cancelled", "epias_deadline_exceeded"):
            return Outcome.DEADLINE
        if error.http_status == 429:
            return Outcome.RATE_LIMITED
        if error.http_status:
            return Outcome.SERVER if error.http_status >= 500 else Outcome.CLIENT
        if error.transport:
            return Outcome.TOO_LARGE if error.transport == "too_large" else Outcome(error.transport)
        if error.args[0] == "unsafe_epias_response":
            return Outcome.UNSAFE
        if error.args[0] == "epias_response_identity_mismatch":
            return Outcome.MISMATCH
        if response_changed(error):
            return (
                Outcome.PAGINATION
                if error.args[0] == "invalid_epias_pagination"
                else Outcome.CHANGED
            )
    return Outcome.NETWORK


def _retry(req: MeterRequirement, now: datetime, at: datetime, *, terminal: bool = False) -> None:
    end = req.retry_until
    req.available_at = (
        next_attempt_start(now, at, end, LEASE, pause_until=req.provider_pause_until) if end else at
    )
    if req.period.collection.status != CollectionState.ACTIVE:
        req.status = RequirementState.SUPERSEDED
    elif (
        terminal
        or (end and req.available_at >= end)
        or (meter_priority(req) != 0 and PROVIDER_JOB.exhausted(req.attempts))
    ):
        req.status = RequirementState.FAILED
    else:
        req.status = RequirementState.PENDING
    release(req)
    req.save()
    if req.status != RequirementState.PENDING:
        account_repair(req, now)


@transaction.atomic
def _settle(claim: Claim, clock: Clock, answer: Receipt | Exception) -> None:
    error = answer if isinstance(answer, Exception) else None
    permitted = finish_permit(claim.token, clock.now(), error)
    req = _locked(claim.requirement.pk)
    now = clock.now()
    pages = MeterTransmission.objects.filter(token=claim.token)
    pages.filter(status=TransmissionState.RESERVED).update(status=TransmissionState.CANCELLED)
    tx = pages.filter(status__in=(TransmissionState.ARMED, TransmissionState.EXPIRED)).first()
    outcome = _result(answer) if isinstance(answer, Receipt) else _failure(answer)
    if tx:
        status = (
            200
            if isinstance(answer, Receipt)
            else answer.http_status
            if isinstance(answer, EpiasError)
            else None
        )
        _settle_page(tx, now, outcome, status)
    if (
        not permitted
        or not owns(req, claim.token, RequirementState.RUNNING, now)
        or req.generation != claim.requirement.generation
    ):
        return
    if isinstance(answer, Receipt):
        _publish(req, answer, now, tx)
        return
    req.last_error = outcome
    req.last_call, req.last_call_status = refused_call(answer)
    req.attempt_ended_at = now
    pause, limited = provider_cooldown(now, answer)
    req.provider_pause_until = pause
    free = limited or isinstance(answer, EpiasCredentialsError)
    if free or not pages.filter(armed_at__isnull=False).exists():
        req.attempts -= 1
    if tx and str(outcome) in RESPONSE_FAULTS:
        record_fault(req.period, Fault(outcome), now, tx)
    at = (
        pause
        if free and pause
        else job_retry_at(
            now, req.attempts, pause, minimum=NIGHT_RETRY_DELAY if req.retry_until else timedelta()
        )
    )
    _retry(
        req,
        now,
        at,
        terminal=not free
        and (
            str(outcome) in RESPONSE_FAULTS
            or (isinstance(answer, EpiasError) and not answer.retryable)
        ),
    )


def _acquire(claim: Claim, clock: Clock) -> Receipt:
    period = claim.requirement.period
    feed = period.collection
    plant = EpiasPlant(feed.provider_plant_id, feed.eic, "", "")
    deadline = clock.started + LAST_REQUEST_START.total_seconds()
    with trace_transmissions(partial(_arm, claim, clock)):
        client = get_epias_client()
        if feed.source_kind == EpiasSourceKind.SETTLEMENT_INJECTION:
            data = client.fetch_settlement(
                plant, period.period_start, period.period_end, deadline=deadline
            )
        else:
            data = client.fetch_day(plant, period.period_start, deadline=deadline)
    if not matches_period(data, period):
        raise EpiasError("epias_response_identity_mismatch", retryable=False)
    return Receipt(data, clock.now())


def acquire_meter_period(identifier: int, *, admit: Admission, now: datetime | None = None) -> None:
    store = period_store.store
    if store is None:
        return
    clock = Clock(now or timezone.now())
    claim = claim_unless_contended(
        METER, identifier, lambda: claim_requirement(identifier, clock, admit=admit)
    )
    if claim is None:
        return
    try:
        receipt = _acquire(claim, clock)
    except Exception as error:
        if not isinstance(error, EpiasError):
            log_failure(
                logger,
                "metering_job_failed",
                error,
                job=identifier,
                attempt=claim.requirement.attempts,
            )
        _settle(claim, clock, error)
        return
    store.retain(claim.requirement, receipt)
    _settle(claim, clock, receipt)


def expire_requirements(now: datetime) -> None:
    due = MeterRequirement.objects.filter(
        Q(status=RequirementState.RUNNING, lease_expires_at__lte=now)
        | Q(status=RequirementState.PENDING, retry_until__lte=now)
    )
    for identifier in due.order_by("pk").values_list("pk", flat=True)[:100]:
        with transaction.atomic():
            req = _locked(identifier)
            if not due.filter(pk=identifier).exists():
                continue
            pages = MeterTransmission.objects.filter(requirement=req, generation=req.generation)
            pages.filter(status=TransmissionState.RESERVED).update(
                status=TransmissionState.ABANDONED
            )
            pages.filter(status=TransmissionState.ARMED).update(
                status=TransmissionState.EXPIRED, expired_at=now
            )
            if _recover(req, now):
                continue
            if (
                req.status == RequirementState.RUNNING
                and not pages.filter(call_kind=CallKind.PAGE, armed_at__isnull=False).exists()
            ):
                req.attempts -= 1
            if not req.last_error and req.retry_until and now >= req.retry_until:
                req.last_error = Outcome.DEADLINE
            retry = now + NIGHT_RETRY_DELAY
            if req.lease_expires_at is not None:
                started = req.lease_expires_at - LEASE
                retry = started + NIGHT_RETRY_DELAY
                if req.retry_until:
                    retry = max(
                        req.lease_expires_at,
                        next_attempt_start(started, retry, req.retry_until, LEASE),
                    )
            _retry(
                req,
                now,
                retry,
                terminal=bool(req.retry_until and now >= req.retry_until),
            )
