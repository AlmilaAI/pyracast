import logging
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from functools import partial
from uuid import UUID

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from pyracast.background.claims import claim_unless_contended
from pyracast.background.clock import Clock
from pyracast.background.deadlines import LAST_REQUEST_START, LEASE
from pyracast.background.failures import isolate, log_failure
from pyracast.background.lease import claimable, owns, release, take
from pyracast.background.retry_policy import PROVIDER_JOB
from pyracast.collection_window import NIGHT_RETRY_DELAY, next_attempt_start
from pyracast.epias import (
    BASE_URL,
    CREDENTIALS_REJECTED,
    RESPONSE_CHANGED_CODES,
    TIMEZONE,
    CallAllowance,
    EpiasCall,
    EpiasCredentialsError,
    EpiasDay,
    EpiasError,
    EpiasPlant,
    SendEvent,
)
from pyracast.metering import period_store, periods
from pyracast.metering.client import get_epias_client
from pyracast.metering.collection_models import (
    RESPONSE_FAULTS,
    CallKind,
    CheckReason,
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
from pyracast.metering.directory_models import DirectoryHead, DirectoryScope
from pyracast.metering.directory_reconcile import block_feed_for_directory, feed_directory_fault
from pyracast.metering.market_admission import (
    console_waiting,
    grant,
    job_retry_at,
    may_claim,
    owns_permit,
    probe_reserved,
    provider_cooldown,
    release_reservation,
    request_scope,
    scheduled_account_free,
)
from pyracast.metering.market_priority import (
    METER,
    ExtraLiveDue,
    leading_unpaused,
    meter_priority,
)
from pyracast.metering.models import (
    MeterReceipt,
    MeterReceiptOutcome,
    MeterRequest,
)
from pyracast.metering.period_store import Receipt, matches_period, period_data
from pyracast.metering.periods import record_send, store_answer
from pyracast.metering.requirements import (
    account_repair,
    open_meter_incidents,
    publication_check,
    record_fault,
)
from pyracast.metering.subscriptions import reconcile_collection_projections
from pyracast.update_clock import in_update_window

logger = logging.getLogger(__name__)

type YieldTurn = Callable[[datetime], bool]


@dataclass(frozen=True, slots=True)
class Claim:
    requirement: MeterRequirement
    token: UUID
    request: MeterRequest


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


def _directory_check(feed: MeterCollection) -> tuple[Fault | None, str, datetime | None, str]:
    scope = (
        DirectoryScope.SETTLEMENT
        if feed.source_kind == EpiasSourceKind.SETTLEMENT_INJECTION
        else DirectoryScope.REALTIME
    )
    head = (
        DirectoryHead.objects.select_related("current_edition")
        .filter(scope=scope, current_edition__isnull=False)
        .first()
    )
    if head is None or head.current_edition is None:
        return None, "", None, ""
    edition = head.current_edition
    fault = feed_directory_fault(edition, feed.eic, feed.provider_plant_id)
    if fault is not None:
        return fault, "", None, ""
    return None, feed.eic, edition.acquired_at, f"edition:{edition.pk}"


def _bind_request(
    req: MeterRequirement,
    now: datetime,
    *,
    eic: str,
    matched_at: datetime | None,
    edition_ref: str,
) -> MeterRequest:
    period = req.period
    feed = period.collection
    endpoint = (
        "injection-quantity"
        if feed.source_kind == EpiasSourceKind.SETTLEMENT_INJECTION
        else "realtime-generation"
    )
    return MeterRequest.objects.create(
        request_uuid=uuid.uuid4(),
        product=feed.source_kind,
        market_zone=TIMEZONE.key,
        endpoint=f"{BASE_URL}/{endpoint}",
        provider_identifier=feed.provider_plant_id,
        wire_start_day=period.period_start,
        wire_end_day=period.period_end,
        period_start=datetime.combine(period.period_start, time.min, TIMEZONE).astimezone(UTC),
        period_end=datetime.combine(
            period.period_end + timedelta(days=1), time.min, TIMEZONE
        ).astimezone(UTC),
        normalization_contract=feed.contract_version,
        eic=eic,
        directory_matched_at=matched_at,
        directory_edition_ref=edition_ref,
        requested_at=now,
    )


def _publish(
    req: MeterRequirement, receipt: Receipt, now: datetime, tx: MeterTransmission | None
) -> None:
    period = req.period
    data = receipt.data
    expected = ((period.period_end - period.period_start).days + 1) * 24
    supplied = sum(reading.total is not None for reading in data.readings)
    period.missing_hours = expected - supplied
    period.latest_checked_at = now
    destructive = (
        receipt.record.outcome == MeterReceiptOutcome.DESTRUCTIVE
        if receipt.record is not None
        else bool(period.latest_complete_at)
    )
    if supplied == expected:
        req.status = RequirementState.COMPLETE
        period.coverage_state = Coverage.COMPLETE
        period.latest_complete_at = now
        period.repair_exhausted_at = None
    else:
        req.status = RequirementState.PARTIAL if data.readings else RequirementState.EMPTY
        if destructive:
            period.coverage_state = Coverage.CONFLICT
            if tx:
                record_fault(period, Fault.WITHDRAWAL, now, tx)
        else:
            period.coverage_state = Coverage.PARTIAL if data.readings else Coverage.EMPTY
    if period.coverage_state != Coverage.CONFLICT and receipt.record is not None:
        period.latest_receipt = receipt.record
    period.save()
    req.receipt = receipt.record
    req.active_meter_request = None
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
            publication_check(req, now, data.readings)
    if period.coverage_state != Coverage.CONFLICT:
        transaction.on_commit(partial(reconcile_collection_projections, req.pk, now))


def _settle_page(
    tx: MeterTransmission,
    now: datetime,
    outcome: Outcome,
    status: int | None,
    *,
    stored_receipt: MeterReceipt | None = None,
) -> None:
    tx.status = TransmissionState.SETTLED
    tx.outcome_code = outcome
    tx.http_status = status
    tx.settled_at = now
    tx.stored_receipt = stored_receipt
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
        _settle_page(tx, now, _result(receipt), 200, stored_receipt=receipt.record)
    _publish(req, receipt, now, tx)
    return True


def pending_requirement_completion(now: datetime) -> Q:
    return claimable(RequirementState.RUNNING, now) & Q(active_meter_request__receipt__isnull=False)


def claim_requirement(
    identifier: int,
    clock: Clock,
    *,
    extra_live_due: ExtraLiveDue | None = None,
) -> Claim | None:
    if not MeterRequirement.objects.filter(pk=identifier, status=RequirementState.PENDING).exists():
        release_reservation(METER, identifier)
        return None
    skipped = probe_reserved(METER, identifier, clock.now(), extra_live_due=extra_live_due)
    with transaction.atomic():
        if not MeterRequirement.objects.filter(
            pk=identifier, status=RequirementState.PENDING
        ).exists():
            return None
        if not may_claim(
            METER, identifier, clock.now(), extra_live_due=extra_live_due, skipped=skipped
        ):
            MeterRequirement.objects.filter(pk=identifier, dispatched_at__isnull=False).update(
                dispatched_at=None
            )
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
        fault, eic, matched_at, edition_ref = _directory_check(feed)
        if fault is not None:
            block_feed_for_directory(feed, fault, now)
            return None
        if req.background:
            if in_update_window(clock.entered):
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
        request = _bind_request(req, now, eic=eic, matched_at=matched_at, edition_ref=edition_ref)
        req.active_meter_request = request
        req.save()
        grant(METER, identifier, token, now + LEASE)
        MeterTransmission.objects.create(
            requirement=req, token=token, generation=req.generation, reserved_at=now
        )
        return Claim(req, token, request)


@transaction.atomic
def _arm(claim: Claim, clock: Clock, call: EpiasCall) -> bool:
    permit = owns_permit(claim.token, clock.now(), lock=True)
    req = _locked(claim.requirement.pk)
    now = clock.now()
    if (
        not permit
        or not owns(req, claim.token, RequirementState.RUNNING, now)
        or req.generation != claim.requirement.generation
        or req.active_meter_request_id != claim.request.pk
        or req.period.collection.status != CollectionState.ACTIVE
        or (req.retry_until and now >= req.retry_until)
        or clock.elapsed() >= LAST_REQUEST_START.total_seconds()
    ):
        raise EpiasError("market_request_cancelled", retryable=False)
    fault, _, _, _ = _directory_check(req.period.collection)
    if fault is not None:
        block_feed_for_directory(req.period.collection, fault, now)
        return False
    pages = MeterTransmission.objects.filter(requirement=req, generation=req.generation)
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
            page_number=pages.filter(call_kind=CallKind.SIGN_IN).count() + 1,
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
    return True


def _receipt_outcome(stored: MeterReceipt) -> Outcome:
    if stored.outcome == MeterReceiptOutcome.CONFLICT:
        return Outcome.CHANGED
    if stored.outcome == MeterReceiptOutcome.CREDENTIALS:
        return Outcome.REJECTED if stored.error_code == CREDENTIALS_REJECTED else Outcome.MISSING
    if stored.outcome == MeterReceiptOutcome.RATE_LIMITED:
        return Outcome.RATE_LIMITED
    if stored.error_code in (
        "market_request_cancelled",
        "epias_deadline_exceeded",
        "retry_window_expired",
    ):
        return Outcome.DEADLINE
    if stored.http_status:
        return Outcome.SERVER if stored.http_status >= 500 else Outcome.CLIENT
    if stored.call_status in ("timeout", "network", "too_large", "slow_body"):
        return (
            Outcome.TOO_LARGE if stored.call_status == "too_large" else Outcome(stored.call_status)
        )
    if stored.error_code == "unsafe_epias_response":
        return Outcome.UNSAFE
    if stored.error_code == "epias_response_identity_mismatch":
        return Outcome.MISMATCH
    if stored.error_code == "invalid_epias_pagination":
        return Outcome.PAGINATION
    if stored.error_code in RESPONSE_CHANGED_CODES:
        return Outcome.CHANGED
    return Outcome.NETWORK


def _receipt_cause(stored: MeterReceipt) -> EpiasError:
    if stored.outcome == MeterReceiptOutcome.CREDENTIALS:
        return EpiasCredentialsError(stored.error_code, http_status=stored.http_status)
    return EpiasError(
        stored.error_code,
        http_status=stored.http_status,
        retry_after_seconds=stored.retry_after_seconds,
        retryable=stored.retryable,
        received=stored.outcome == MeterReceiptOutcome.INVALID,
    )


def _may_retry(req: MeterRequirement, stored: MeterReceipt) -> bool:
    return stored.retryable or (stored.http_status is not None and req.retry_until is not None)


def _retry_at(
    req: MeterRequirement,
    now: datetime,
    *,
    requested_at: datetime,
    recorded_at: datetime,
    pause: datetime | None,
    free: bool,
    cancelled: bool,
    armed: bool,
) -> datetime:
    if cancelled and not armed:
        return now
    if free and pause:
        return pause
    if cancelled and req.retry_until is not None:
        return max(
            now,
            next_attempt_start(
                requested_at, requested_at + NIGHT_RETRY_DELAY, req.retry_until, LEASE
            ),
        )
    return job_retry_at(
        recorded_at,
        req.attempts,
        pause,
        minimum=NIGHT_RETRY_DELAY if req.retry_until else timedelta(),
    )


def _retry(req: MeterRequirement, now: datetime, at: datetime, *, terminal: bool = False) -> None:
    end = req.retry_until
    req.available_at = (
        next_attempt_start(now, at, end, LEASE, pause_until=req.provider_pause_until) if end else at
    )
    if req.period.collection.status == CollectionState.STOPPED:
        req.status = RequirementState.SUPERSEDED
    elif (
        terminal
        or (end and req.available_at >= end)
        or (meter_priority(req) != 0 and PROVIDER_JOB.exhausted(req.attempts))
    ):
        req.status = RequirementState.FAILED
    else:
        req.status = RequirementState.PENDING
    req.active_meter_request = None
    req.dispatched_at = None
    release(req)
    req.save()
    if req.status != RequirementState.PENDING:
        account_repair(req, now)


class _SettledClock(Clock):
    """Keeps the reconciliation timestamp while preserving monotonic elapsed checks for leases."""

    def now(self) -> datetime:
        return self.entered


def _settle_stored(claim: Claim, clock: Clock, stored: MeterReceipt) -> bool:
    publication = (
        periods.publish_meter_edition(stored.edition_id, stored.pk, clock.now())
        if stored.edition_id is not None
        else None
    )
    feed = claim.requirement.period.collection
    plant = EpiasPlant(feed.provider_plant_id, feed.eic, "", "")
    receipt: Receipt | None = None
    if stored.outcome in (MeterReceiptOutcome.ADMITTED, MeterReceiptOutcome.DESTRUCTIVE):
        receipt = Receipt(
            period_data(stored, plant),
            stored.recorded_at,
            publication=publication,
            record=stored,
        )
        if period_store.store is not None:
            period_store.store.retain(claim.requirement, receipt)
    with transaction.atomic(durable=True):
        req = _locked(claim.requirement.pk)
        now = clock.now()
        lease_at = clock.entered + timedelta(seconds=clock.elapsed())
        pages = MeterTransmission.objects.filter(
            requirement=req, generation=claim.requirement.generation
        )
        pages.filter(status=TransmissionState.RESERVED).update(status=TransmissionState.CANCELLED)
        tx = (
            pages.filter(status__in=(TransmissionState.ARMED, TransmissionState.EXPIRED))
            .order_by("-page_number")
            .first()
        )
        outcome = _result(receipt) if receipt is not None else _receipt_outcome(stored)
        if tx:
            _settle_page(tx, now, outcome, stored.http_status, stored_receipt=stored)
        if (
            not owns(req, claim.token, RequirementState.RUNNING, lease_at)
            or req.generation != claim.requirement.generation
            or req.active_meter_request_id != claim.request.pk
        ):
            return False
        if receipt is not None:
            _publish(req, receipt, now, tx)
            return req.status == RequirementState.COMPLETE
        req.receipt = stored
        req.last_error = outcome
        req.last_call, req.last_call_status = stored.call_name, stored.call_status
        req.attempt_ended_at = stored.recorded_at
        cause = _receipt_cause(stored)
        pause, limited = provider_cooldown(stored.recorded_at, cause)
        req.provider_pause_until = pause
        yielded = stored.error_code == "market_account_unavailable"
        free = limited or yielded or stored.outcome == MeterReceiptOutcome.CREDENTIALS
        armed = pages.filter(armed_at__isnull=False).exists()
        if free or not armed:
            req.attempts -= 1
        if tx and str(outcome) in RESPONSE_FAULTS:
            record_fault(req.period, Fault(outcome), now, tx)
        cancelled = stored.error_code == "market_request_cancelled"
        unsent_deadline = not armed and stored.error_code == "epias_deadline_exceeded"
        at = (
            now
            if yielded
            else _retry_at(
                req,
                now,
                requested_at=claim.request.requested_at,
                recorded_at=stored.recorded_at,
                pause=pause,
                free=free,
                cancelled=cancelled or unsent_deadline,
                armed=armed,
            )
        )
        _retry(
            req,
            now,
            at,
            terminal=not free
            and not cancelled
            and not unsent_deadline
            and (str(outcome) in RESPONSE_FAULTS or not _may_retry(req, stored)),
        )
        return False


def _acquire(
    claim: Claim,
    clock: Clock,
    *,
    on_allowance: Callable[[CallAllowance | None], None] | None = None,
) -> EpiasDay:
    period = claim.requirement.period
    feed = period.collection
    plant = EpiasPlant(feed.provider_plant_id, feed.eic, "", "")
    deadline = clock.started + LAST_REQUEST_START.total_seconds()
    sequence = 0

    def current() -> bool:
        req = (
            MeterRequirement.objects.select_related("period__collection")
            .filter(
                pk=claim.requirement.pk,
                lease_token=claim.token,
                active_meter_request_id=claim.request.pk,
                status=RequirementState.RUNNING,
                generation=claim.requirement.generation,
                lease_expires_at__gt=clock.now(),
            )
            .first()
        )
        return (
            req is not None
            and req.period.collection.status == CollectionState.ACTIVE
            and (req.retry_until is None or clock.now() < req.retry_until)
        )

    def sent(event: SendEvent) -> None:
        nonlocal sequence
        if not _arm(claim, clock, event.call):
            raise EpiasError("market_request_cancelled", retryable=False)
        sequence += 1
        record_send(claim.request.pk, sequence, event, clock.now())

    with request_scope(
        claim.token,
        clock,
        current,
        on_send=sent,
        on_allowance=on_allowance,
        honor_allowance=True,
    ):
        client = get_epias_client()
        if feed.source_kind == EpiasSourceKind.SETTLEMENT_INJECTION:
            data = client.fetch_settlement(
                plant,
                period.period_start,
                period.period_end,
                deadline=deadline,
                whole=claim.requirement.attempts == 1
                and claim.requirement.reason not in (CheckReason.REPAIR, CheckReason.INCIDENT),
            )
        else:
            data = client.fetch_day(plant, period.period_start, deadline=deadline)
    if (
        not matches_period(data, period)
        or data.endpoint != claim.request.endpoint
        or len(data.supplied_revision) > 150
    ):
        raise EpiasError("epias_response_identity_mismatch", retryable=False)
    return data


def _claim_requirement_recovery(req_id: int, now: datetime) -> tuple[Claim, MeterReceipt] | None:
    with transaction.atomic(durable=True):
        if not MeterRequirement.objects.filter(
            pending_requirement_completion(now), pk=req_id
        ).exists():
            return None
        req = _locked(req_id)
        if (
            req.active_meter_request_id is None
            or not MeterRequirement.objects.filter(
                pending_requirement_completion(now), pk=req_id
            ).exists()
        ):
            return None
        request = MeterRequest.objects.select_for_update().get(pk=req.active_meter_request_id)
        req.lease_token = uuid.uuid4()
        req.lease_expires_at = now + LEASE
        req.save(update_fields=("lease_token", "lease_expires_at"))
        return Claim(req, req.lease_token, request), request.receipt


def _recover_claimed_requirement(req_id: int, now: datetime) -> tuple[bool, bool]:
    recovery = _claim_requirement_recovery(req_id, now)
    if recovery is None:
        return False, False
    claim, stored = recovery
    return True, _settle_stored(claim, _SettledClock(now), stored)


def recover_requirement(req_id: int, now: datetime) -> bool:
    _, completed = _recover_claimed_requirement(req_id, now)
    return completed


def reconcile_completed_requirements(now: datetime) -> int:
    pending = MeterRequirement.objects.filter(pending_requirement_completion(now)).order_by("pk")
    claimed = 0

    def recover(req_id: int) -> None:
        nonlocal claimed
        was_claimed, _ = _recover_claimed_requirement(req_id, now)
        claimed += int(was_claimed)

    isolate(
        pending.values_list("pk", flat=True),
        recover,
        logger=logger,
        event="meter_job_recovery_failed",
        name=str,
        back_off=lambda _: None,
    )
    return claimed


def acquire_meter_period(
    identifier: int,
    *,
    now: datetime | None = None,
    clock: Clock | None = None,
    extra_live_due: ExtraLiveDue | None = None,
    on_allowance: Callable[[CallAllowance | None], None] | None = None,
) -> bool:
    store = period_store.store
    if store is None:
        return False
    active_clock = clock or Clock(now or timezone.now())
    if MeterRequirement.objects.filter(
        pending_requirement_completion(active_clock.now()), pk=identifier
    ).exists():
        recover_requirement(identifier, active_clock.now())
        return False
    claim = claim_unless_contended(
        METER,
        identifier,
        lambda: claim_requirement(identifier, active_clock, extra_live_due=extra_live_due),
    )
    if claim is None:
        return False
    answer: EpiasDay | Exception
    try:
        answer = _acquire(claim, active_clock, on_allowance=on_allowance)
    except Exception as error:
        if not isinstance(error, EpiasError):
            log_failure(
                logger,
                "metering_job_failed",
                error,
                job=identifier,
                attempt=claim.requirement.attempts,
            )
        answer = error
    stored = store_answer(claim.request.pk, claim.token, active_clock.now(), answer)
    _settle_stored(claim, active_clock, stored)
    return stored.outcome in (MeterReceiptOutcome.ADMITTED, MeterReceiptOutcome.DESTRUCTIVE)


def _next_meter_period(
    clock: Clock,
    *,
    extra_live_due: ExtraLiveDue | None,
    yield_turn: YieldTurn | None,
    yield_history: YieldTurn | None,
) -> int | None:
    if clock.elapsed() >= LAST_REQUEST_START.total_seconds():
        return None
    now = clock.now()
    if not scheduled_account_free(now) or console_waiting():
        return None
    if yield_turn is not None and yield_turn(now):
        return None
    choice = leading_unpaused(now, extra_live_due=extra_live_due)
    if choice is None or choice.kind != METER:
        return None
    if choice.priority >= 5 and yield_history is not None and yield_history(now):
        return None
    if (
        MeterRequirement.objects.filter(
            pk=choice.work_id,
            period__collection__source_kind=EpiasSourceKind.SETTLEMENT_INJECTION,
        )
        .filter(Q(attempts__gt=0) | Q(reason__in=(CheckReason.REPAIR, CheckReason.INCIDENT)))
        .exists()
    ):
        return None
    return choice.work_id


def deliver_meter_period(
    identifier: int,
    *,
    now: datetime | None = None,
    extra_live_due: ExtraLiveDue | None = None,
    yield_turn: YieldTurn | None = None,
    yield_history: YieldTurn | None = None,
) -> None:
    """Acquire one meter period and keep taking the next leading meter period while the source
    states usable allowance headers and the worker thread and actor deadline allow."""
    if period_store.store is None:
        return
    clock = Clock(now or timezone.now())
    current: int | None = identifier
    while current is not None:
        allowance_stated = False

        def observe_allowance(allowance: CallAllowance | None) -> None:
            nonlocal allowance_stated
            allowance_stated = allowance is not None

        completed = acquire_meter_period(
            current,
            clock=clock,
            extra_live_due=extra_live_due,
            on_allowance=observe_allowance,
        )
        if not completed or not allowance_stated:
            return
        current = _next_meter_period(
            clock,
            extra_live_due=extra_live_due,
            yield_turn=yield_turn,
            yield_history=yield_history,
        )


def expire_requirements(now: datetime) -> None:
    due = MeterRequirement.objects.filter(
        (
            Q(status=RequirementState.RUNNING, lease_expires_at__lte=now)
            & ~Q(active_meter_request__receipt__isnull=False)
        )
        | Q(status=RequirementState.PENDING, retry_until__lte=now)
    )

    def expire(identifier: int) -> None:
        with transaction.atomic():
            req = _locked(identifier)
            if not due.filter(pk=identifier).exists():
                return
            pages = MeterTransmission.objects.filter(requirement=req, generation=req.generation)
            pages.filter(status=TransmissionState.RESERVED).update(
                status=TransmissionState.ABANDONED
            )
            pages.filter(status=TransmissionState.ARMED).update(
                status=TransmissionState.EXPIRED, expired_at=now
            )
            if _recover(req, now):
                return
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

    isolate(
        due.order_by("pk").values_list("pk", flat=True)[:100],
        expire,
        logger=logger,
        event="meter_requirement_expiry_failed",
        name=str,
        back_off=lambda _: None,
    )
