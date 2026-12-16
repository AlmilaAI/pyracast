from datetime import datetime, timedelta
from uuid import UUID

from django.db import transaction
from django.utils import timezone

from pyracast.openmeteo.client import OpenMeteoError, RefusalReasonClass
from pyracast.openmeteo.series import ModelSeries
from pyracast.provider_retry import MAX_RETRY_AT

from .answers import admit_answer
from .coordination import Clock, lock_attempt, lock_feedback, release_claim
from .extension_evidence import record_extension_result
from .models import (
    AttemptOutcome,
    AttemptStatus,
    WeatherHistoryHold,
    WeatherLiveFeedback,
    WeatherPurchaseAttempt,
)
from .rechecks import ABSENCE, observe
from .rows import SeriesMismatchError


def classify_fault(error: OpenMeteoError) -> AttemptOutcome:
    if error.code == "provider_run_empty":
        return AttemptOutcome.EXPLICIT_EMPTY
    if error.code == "provider_run_unavailable":
        return AttemptOutcome.VERIFIED_ABSENCE
    if error.code in ("provider_access_denied", "paid_mode_required", "invalid_api_key"):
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


def _feedback(token: UUID) -> WeatherHistoryHold | WeatherLiveFeedback:
    current = WeatherPurchaseAttempt.objects.select_related("item").get(token=token)
    if current.slot_at is None:
        return WeatherHistoryHold.objects.select_for_update().get(pk=1)
    return lock_feedback(current.item.mode, current.slot_at)


def refuse_history_access(hold: WeatherHistoryHold, now: datetime) -> None:
    hold.access_refused = True
    hold.refusal_generation += 1
    hold.access_refused_at = now
    hold.save(update_fields=("access_refused", "refusal_generation", "access_refused_at"))


def _fault(
    attempt: WeatherPurchaseAttempt,
    now: datetime,
    error: OpenMeteoError,
    feedback: WeatherHistoryHold | WeatherLiveFeedback | None,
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
    if outcome == AttemptOutcome.ACCESS_REFUSED and feedback is not None:
        if isinstance(feedback, WeatherHistoryHold):
            refuse_history_access(feedback, now)
        else:
            feedback.access_refused = True
            feedback.save(update_fields=("access_refused",))
    until = backoff
    if error.retry_after_seconds is not None:
        limit = (MAX_RETRY_AT - now) // timedelta(seconds=1)
        until = now + timedelta(seconds=min(error.retry_after_seconds, limit))
    if until is None:
        return
    attempt.retry_after_until = until
    if isinstance(feedback, WeatherHistoryHold):
        feedback.until = max(feedback.until or until, until)
        feedback.save(update_fields=("until",))
    elif isinstance(feedback, WeatherLiveFeedback):
        feedback.blocked_until = max(feedback.blocked_until or until, until)
        feedback.save(update_fields=("blocked_until",))
    elif error.status_code == 503:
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
    feedback = None
    if isinstance(response, OpenMeteoError) and classify_fault(response) in (
        AttemptOutcome.ACCESS_REFUSED,
        AttemptOutcome.RATE_LIMITED,
    ):
        feedback = _feedback(token)
    attempt = lock_attempt(token)
    if attempt.status not in (AttemptStatus.ARMED, AttemptStatus.EXPIRED_IN_FLIGHT):
        return attempt
    now = sample()
    if isinstance(response, OpenMeteoError):
        attempt.received_at = now
        _fault(attempt, now, response, feedback, backoff)
    else:
        try:
            usable = admit_answer(attempt, response, sample)
        except SeriesMismatchError:
            attempt.outcome = AttemptOutcome.MALFORMED_RESPONSE
        else:
            record = response.requests[-1]
            attempt.received_at = record.received_at
            if usable is not None:
                observe(attempt, now, usable=usable, fetched_at=record.fetched_at)
    attempt.status = AttemptStatus.SETTLED
    attempt.settled_at = now
    attempt.save()
    release_claim(attempt)
    record_extension_result(attempt, now)
    return attempt
