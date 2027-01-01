from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from django.db.models import F

from pyracast import provider_retry
from pyracast.hosted_weather.answers import physical_runs, usable_run
from pyracast.hosted_weather.models import (
    ACTIVE_CLAIMS,
    HISTORY_NO_DATA_THRESHOLD,
    UNSENT,
    AttemptOutcome,
    HostedRunRecheck,
    WeatherExtensionStatus,
    WeatherFeed,
    WeatherHistoryStop,
    WeatherPointSpend,
    WeatherPurchaseAttempt,
    WeatherReceipt,
)
from pyracast.hosted_weather.rechecks import (
    ABSENCE,
    MAX_FAILURES,
    DeliveryOutcome,
    apply_history_response,
    grace_end,
    next_history_trial_at,
)
from pyracast.hosted_weather.roads import HISTORY_ENDPOINT, next_open_road
from pyracast.hosted_weather.selection import active_contracts
from pyracast.hosted_weather.withdrawals import coverage_without
from pyracast.openmeteo.access import Mode, Road

from .weather_history_state import PENDING_FIELDS, clear_pending, point_fields

UNANSWERED = (
    AttemptOutcome.MALFORMED_RESPONSE,
    AttemptOutcome.RATE_LIMITED,
    AttemptOutcome.TRANSIENT_FAILURE,
)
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

    def retry_at(self, now: datetime, *, jitter_seconds: int) -> datetime:
        jitter = provider_retry.checked_jitter_seconds(jitter_seconds)
        start = min(now.astimezone(UTC), provider_retry.MAX_RETRY_AT)
        index = min(max(0, self.failures - 1), len(RETRY_MINUTES) - 1)
        delay = timedelta(minutes=RETRY_MINUTES[index], seconds=jitter)
        return start + min(delay, provider_retry.MAX_RETRY_AT - start)


def failed_attempt(failures: int, *, reset: bool = False) -> FailedAttempt:
    return FailedAttempt(0 if reset else failures + 1)


def unanswered_reason(outcome: str) -> WeatherHistoryStop:
    if outcome == AttemptOutcome.MALFORMED_RESPONSE:
        return WeatherHistoryStop.UNREADABLE_RESPONSE
    return WeatherHistoryStop.PROVIDER_UNAVAILABLE


def pending_attempt(feed: WeatherFeed) -> WeatherPurchaseAttempt | None:
    if feed.pending_attempt_token is None:
        return None
    return WeatherPurchaseAttempt.objects.select_related("item", "stored_run__evidence").get(
        token=feed.pending_attempt_token
    )


def items_that_failed(feed: WeatherFeed) -> set[tuple[str, str, datetime]]:
    """Model, kind and first hour of what the last request failed for or brought no readable
    weather of. A refusal for too many requests says nothing about its days."""
    rows = WeatherPurchaseAttempt.objects.filter(
        item__in=HostedRunRecheck.objects.filter(
            active_contracts(Mode(feed.mode), ""), **point_fields(feed)
        ),
        generation=F("item__next_generation") - 1,
        outcome__in=(AttemptOutcome.MALFORMED_RESPONSE, AttemptOutcome.TRANSIENT_FAILURE),
    )
    return set(rows.values_list("item__model", "item__kind", "item__first_hour"))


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
        spend.extension_next_attempt_at = retry_at or failure.retry_at(
            now, jitter_seconds=provider_retry.draw_jitter_seconds()
        )
        spend.extension_next_work_at = spend.extension_next_attempt_at


_EXTENSION_FIELDS = (
    "extension_status",
    "extension_stop_reason",
    "extension_stop_generation",
    "extension_stopped_at",
    "extension_failures",
    "extension_no_data_count",
    "extension_next_trial_at",
    "extension_next_attempt_at",
    "extension_next_work_at",
)


def another_history_road_open(
    feed: WeatherFeed, attempt: WeatherPurchaseAttempt, now: datetime
) -> bool:
    road = (
        WeatherReceipt.objects.filter(attempt=attempt)
        .values_list("service__mode", flat=True)
        .first()
    )
    return bool(road and next_open_road(Mode(feed.mode), Road(road), HISTORY_ENDPOINT, now))


def _extension_response(
    feed: WeatherFeed, spend: WeatherPointSpend, attempt: WeatherPurchaseAttempt, recheck: bool
) -> DeliveryOutcome:
    result = attempt.outcome
    now = attempt.settled_at
    if not now:
        return DeliveryOutcome.NEUTRAL
    if result == AttemptOutcome.UNSUPPORTED_REQUEST:
        stop_extension(spend, WeatherHistoryStop.REQUEST_REFUSED, now)
    elif result == AttemptOutcome.RATE_LIMITED and another_history_road_open(feed, attempt, now):
        return DeliveryOutcome.NEUTRAL
    elif result in UNANSWERED:
        fail_extension(spend, unanswered_reason(result), now, attempt.retry_after_until)
    elif result == AttemptOutcome.STORED_USABLE or (
        result == AttemptOutcome.REUSED_EQUAL
        and attempt.stored_run
        and usable_run(attempt.stored_run)
    ):
        if recheck and isinstance(attempt, WeatherPurchaseAttempt):
            withdrawn = next(
                (row for row in physical_runs(attempt.item) if hasattr(row, "withdrawal")), None
            )
            if withdrawn and not coverage_without(withdrawn, feed, now).ready:
                return DeliveryOutcome.NEUTRAL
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
    spend: WeatherPointSpend | None = None,
    nowait: bool = False,
    store_miss: bool = False,
) -> DeliveryOutcome:
    if attempt.token != feed.pending_attempt_token or attempt.status in ACTIVE_CLAIMS:
        return DeliveryOutcome.NEUTRAL
    outcome = DeliveryOutcome.NEUTRAL
    extension = None
    if feed.pending_attempt_is_extension:
        extension = spend or WeatherPointSpend.objects.select_for_update(nowait=nowait).get(
            **point_fields(feed)
        )
    if attempt.status in UNSENT or store_miss:
        if feed.pending_attempt_trial:
            if extension:
                extension.extension_next_trial_at = feed.pending_attempt_prev_trial_at
            else:
                feed.next_trial_at = feed.pending_attempt_prev_trial_at
    elif extension:
        outcome = _extension_response(feed, extension, attempt, feed.pending_attempt_recheck)
    else:
        outcome = apply_history_response(feed, attempt, recheck=feed.pending_attempt_recheck)
    if extension:
        extension.save(update_fields=_EXTENSION_FIELDS)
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
