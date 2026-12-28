from datetime import datetime, timedelta
from uuid import UUID

from django.db import transaction
from django.utils import timezone

from pyracast.openmeteo.access import OPEN_FILES, Road
from pyracast.openmeteo.client import ExchangeOutcome, OpenMeteoError, RefusalReasonClass
from pyracast.openmeteo.series import ModelSeries

from .accounting import lock_receipt, settle_receipt
from .answers import admit_answer
from .coordination import Clock, lock_attempt, release_claim
from .extension_evidence import record_extension_result
from .light import check_light
from .models import (
    AttemptBuyer,
    AttemptOutcome,
    AttemptStatus,
    RecheckCause,
    WeatherPurchaseAttempt,
    WeatherService,
)
from .rechecks import ABSENCE, defer_faulty_item, observe
from .rows import SeriesMismatchError


def classify_fault(error: OpenMeteoError) -> AttemptOutcome:
    if error.code == "provider_run_empty":
        return AttemptOutcome.EXPLICIT_EMPTY
    if error.code == "provider_run_unavailable":
        return AttemptOutcome.VERIFIED_ABSENCE
    if error.code == "provider_authentication_failed":
        return AttemptOutcome.AUTHENTICATION_FAILED
    if error.code == "provider_access_denied":
        return AttemptOutcome.UNKNOWN_DENIAL
    if error.code == "provider_quota_exceeded":
        return AttemptOutcome.QUOTA_EXCEEDED
    if error.code in ("paid_mode_required", "invalid_api_key"):
        return AttemptOutcome.ACCESS_REFUSED
    if error.status_code == 429:
        return AttemptOutcome.RATE_LIMITED
    if error.retryable:
        return AttemptOutcome.TRANSIENT_FAILURE
    if error.code in (
        "invalid_provider_schema",
        "unsafe_provider_response",
        "provider_response_too_large",
    ):
        return AttemptOutcome.MALFORMED_RESPONSE
    return AttemptOutcome.UNSUPPORTED_REQUEST


def _fault(
    attempt: WeatherPurchaseAttempt,
    service: WeatherService,
    now: datetime,
    error: OpenMeteoError,
    backoff: datetime | None,
) -> None:
    outcome = classify_fault(error)
    attempt.outcome = outcome
    if outcome == AttemptOutcome.UNSUPPORTED_REQUEST:
        attempt.refusal_reason_class = (
            error.refusal_reason_class or RefusalReasonClass.NON_400_REFUSAL
        )
    if outcome in (*ABSENCE, AttemptOutcome.UNSUPPORTED_REQUEST):
        observe(attempt, now)
    until = backoff
    if error.retry_after_seconds is not None:
        until = now + timedelta(seconds=error.retry_after_seconds)
    if until is None:
        return
    attempt.retry_after_until = until
    if error.status_code == 503:
        if Road(service.mode) in OPEN_FILES:
            service.rate_limited_until = max(service.rate_limited_until or until, until)
            service.save(update_fields=("rate_limited_until",))
        else:
            item = attempt.item
            item.retry_after_until = max(item.retry_after_until or until, until)
            item.save(update_fields=("retry_after_until",))


@transaction.atomic(durable=True)
def settle_acquisition_attempt(
    token: UUID,
    response: ModelSeries | OpenMeteoError,
    *,
    clock: Clock | None = None,
    backoff: datetime | None = None,
) -> WeatherPurchaseAttempt:
    sample = clock or timezone.now
    receipt = lock_receipt(token)
    attempt = lock_attempt(token)
    if attempt.status not in (AttemptStatus.ARMED, AttemptStatus.EXPIRED_IN_FLIGHT):
        return attempt
    now = sample()
    if isinstance(response, OpenMeteoError):
        attempt.received_at = now
        _fault(attempt, receipt.service, now, response, backoff)
        result = ExchangeOutcome(
            response.status_code,
            response.reported_cost,
            response.reported_cost_invalid,
            response.retry_after_seconds,
            response.code,
        )
    else:
        record = response.requests[-1]
        result = ExchangeOutcome(200, record.reported_cost, record.reported_cost_invalid)
        try:
            check_light(response)
            usable = admit_answer(attempt, response, sample)
        except SeriesMismatchError:
            attempt.outcome = AttemptOutcome.MALFORMED_RESPONSE
        else:
            attempt.received_at = record.received_at
            if usable is not None or attempt.item.cause == RecheckCause.WITHDRAWN_REPAIR:
                observe(attempt, now, usable=usable, fetched_at=record.fetched_at)
    store_miss = receipt.service.mode in OPEN_FILES and not attempt.stored_run_id
    if attempt.buyer == AttemptBuyer.HISTORY and not store_miss:
        defer_faulty_item(attempt, now)
    settle_receipt(receipt, result, now, item=attempt.item)
    attempt.status = AttemptStatus.SETTLED
    attempt.settled_at = now
    attempt.save()
    release_claim(attempt)
    if not store_miss:
        record_extension_result(attempt, now)
    return attempt
