import secrets
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import cast

from pyracast.hosted_weather.answers import usable_run
from pyracast.hosted_weather.models import (
    ACTIVE_CLAIMS,
    HISTORY_NO_DATA_THRESHOLD,
    UNSENT,
    AttemptOutcome,
    ChargeBucket,
    WeatherExtensionStatus,
    WeatherFeed,
    WeatherHistoryStop,
    WeatherPointRepairAllowance,
    WeatherPointSpend,
    WeatherPurchaseAttempt,
)
from pyracast.hosted_weather.rechecks import (
    ABSENCE,
    DeliveryOutcome,
    apply_history_response,
    grace_end,
    next_history_trial_at,
)
from pyracast.provider_retry import MAX_RETRY_AT

from .weather_feeds import point_fields
from .weather_history_state import PENDING_FIELDS, clear_pending

MAX_FAILURES = 6
RETRY_MINUTES = (1, 5, 15, 60)


def weather_attempt_at(
    next_attempt_at: datetime | None, next_trial_at: datetime | None
) -> datetime | None:
    return max((at for at in (next_attempt_at, next_trial_at) if at is not None), default=None)


@dataclass(frozen=True)
class FailedAttempt:
    failures: int

    @property
    def stopped(self) -> bool:
        return self.failures >= MAX_FAILURES

    def retry_at(self, now: datetime) -> datetime:
        start = min(now.astimezone(UTC), MAX_RETRY_AT)
        index = min(max(0, self.failures - 1), len(RETRY_MINUTES) - 1)
        delay = timedelta(minutes=RETRY_MINUTES[index], seconds=secrets.randbelow(31))
        return start + min(delay, MAX_RETRY_AT - start)


def failed_attempt(failures: int, *, reset: bool = False) -> FailedAttempt:
    return FailedAttempt(0 if reset else failures + 1)


def pending_attempt(feed: WeatherFeed) -> WeatherPurchaseAttempt | None:
    if feed.pending_attempt_token is None:
        return None
    return WeatherPurchaseAttempt.objects.select_related("item", "stored_run__evidence").get(
        token=feed.pending_attempt_token
    )


def stop_extension(spend: WeatherPointSpend, reason: WeatherHistoryStop, now: datetime) -> None:
    spend.extension_status = WeatherExtensionStatus.STOPPED
    spend.extension_stop_reason = reason
    spend.extension_stop_generation += 1
    spend.extension_stopped_at = now
    spend.extension_next_work_at = None
    spend.extension_next_attempt_at = None


def fail_extension(
    spend: WeatherPointSpend,
    reason: WeatherHistoryStop,
    now: datetime,
    retry_at: datetime | None = None,
) -> None:
    failure = failed_attempt(spend.extension_failures)
    spend.extension_failures = failure.failures
    if failure.stopped:
        stop_extension(spend, reason, now)
    else:
        spend.extension_next_attempt_at = retry_at or failure.retry_at(now)
        spend.extension_next_work_at = spend.extension_next_attempt_at


def _extension_response(
    spend: WeatherPointSpend, attempt: WeatherPurchaseAttempt, recheck: bool
) -> DeliveryOutcome:
    result = attempt.outcome
    now = attempt.settled_at
    if not now:
        return DeliveryOutcome.NEUTRAL
    if result in (AttemptOutcome.UNSUPPORTED_REQUEST, AttemptOutcome.MALFORMED_RESPONSE):
        stop_extension(
            spend,
            WeatherHistoryStop.REQUEST_REFUSED
            if result == AttemptOutcome.UNSUPPORTED_REQUEST
            else WeatherHistoryStop.UNREADABLE_RESPONSE,
            now,
        )
    elif result in (AttemptOutcome.TRANSIENT_FAILURE, AttemptOutcome.RATE_LIMITED):
        fail_extension(
            spend, WeatherHistoryStop.PROVIDER_UNAVAILABLE, now, attempt.retry_after_until
        )
    elif result == AttemptOutcome.STORED_USABLE or (
        result == AttemptOutcome.REUSED_EQUAL
        and attempt.stored_run
        and usable_run(attempt.stored_run)
    ):
        spend.extension_no_data_count = spend.extension_failures = 0
        spend.extension_next_trial_at = None
        return (
            DeliveryOutcome.NEW_VERSION_STORED
            if result == AttemptOutcome.STORED_USABLE
            else DeliveryOutcome.VALIDATED_HELD
        )
    elif not recheck:
        mature = attempt.item.kind != "single_run" or (
            attempt.armed_at
            and attempt.armed_at >= grace_end(attempt.item.model, attempt.item.first_hour)
        )
        if (result in ABSENCE and mature) or result in (
            AttemptOutcome.STORED_UNUSABLE,
            AttemptOutcome.REUSED_EQUAL,
        ):
            spend.extension_no_data_count = min(
                HISTORY_NO_DATA_THRESHOLD, spend.extension_no_data_count + 1
            )
            if spend.extension_no_data_count == HISTORY_NO_DATA_THRESHOLD:
                spend.extension_next_trial_at = next_history_trial_at(now)
    return DeliveryOutcome.NEUTRAL


def reconcile_pending_feed_attempt(
    feed: WeatherFeed,
    attempt: WeatherPurchaseAttempt,
    *,
    counters: tuple[WeatherPointSpend, WeatherPointRepairAllowance] | None = None,
    nowait: bool = False,
) -> DeliveryOutcome:
    if attempt.token != feed.pending_attempt_token or attempt.status in ACTIVE_CLAIMS:
        return DeliveryOutcome.NEUTRAL
    outcome = DeliveryOutcome.NEUTRAL
    extension = None
    if feed.pending_attempt_is_extension:
        extension = (
            counters[0]
            if counters
            else WeatherPointSpend.objects.select_for_update(nowait=nowait).get(
                **point_fields(feed)
            )
        )
    if attempt.status in UNSENT:
        if feed.pending_attempt_bucket == ChargeBucket.ENTRY:
            spend = extension or (
                counters[0]
                if counters
                else WeatherPointSpend.objects.select_for_update(nowait=nowait).get(
                    **point_fields(feed)
                )
            )
            spend.entry_calls -= 1
            spend.save(update_fields=("entry_calls",))
        elif feed.pending_attempt_bucket == ChargeBucket.REPAIR:
            # weatherpurchaseattempt_scope_chk requires a debit month for history purchases.
            repair = (
                counters[1]
                if counters
                else WeatherPointRepairAllowance.objects.select_for_update(nowait=nowait).get(
                    **point_fields(feed), month=cast(date, attempt.debit_month)
                )
            )
            repair.calls -= 1
            repair.save(update_fields=("calls",))
        if feed.pending_attempt_trial:
            if extension:
                extension.extension_next_trial_at = feed.pending_attempt_prev_trial_at
            else:
                feed.next_trial_at = feed.pending_attempt_prev_trial_at
    elif extension:
        outcome = _extension_response(extension, attempt, feed.pending_attempt_recheck)
    else:
        outcome = apply_history_response(feed, attempt, recheck=feed.pending_attempt_recheck)
    if extension:
        extension.save()
    clear_pending(feed)
    feed.save(
        update_fields=(
            *PENDING_FIELDS,
            "stop_generation",
            "stopped_at",
            "next_work_at",
            "next_work_tier",
            "next_trial_at",
            "no_data_count",
            "status",
            "stop_reason",
            "lease_token",
            "lease_expires_at",
            "next_attempt_at",
            "dispatched_at",
        )
    )
    return outcome
