import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import Enum, auto

from pyracast.background.lease import release
from pyracast.hosted_weather.answers import usable_run
from pyracast.hosted_weather.models import (
    ACTIVE_CLAIMS,
    HISTORY_NO_DATA_THRESHOLD,
    UNSENT,
    AttemptOutcome,
    ChargeBucket,
    WeatherFeed,
    WeatherFeedStatus,
    WeatherHistoryStop,
    WeatherPointRepairAllowance,
    WeatherPointSpend,
    WeatherPurchaseAttempt,
)
from pyracast.hosted_weather.rechecks import ABSENCE, grace_end
from pyracast.provider_retry import MAX_RETRY_AT

from .weather_feeds import point_fields
from .weather_history_state import PENDING_FIELDS, clear_pending

MAX_FAILURES = 6
RETRY_MINUTES = (1, 5, 15, 60)
HISTORY_TRIAL_INTERVAL = timedelta(hours=1)


class DeliveryOutcome(Enum):
    NEUTRAL = auto()
    VALIDATED_HELD = auto()
    NEW_VERSION_STORED = auto()


def next_history_trial_at(now: datetime) -> datetime:
    return now.astimezone(UTC) + HISTORY_TRIAL_INTERVAL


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


def _count_first_miss(feed: WeatherFeed, observed: datetime) -> None:
    feed.no_data_count = min(HISTORY_NO_DATA_THRESHOLD, feed.no_data_count + 1)
    if feed.no_data_count == HISTORY_NO_DATA_THRESHOLD:
        due = next_history_trial_at(observed)
        feed.next_trial_at = max(feed.next_trial_at or due, due)


def pending_attempt(feed: WeatherFeed) -> WeatherPurchaseAttempt | None:
    if feed.pending_attempt_token is None:
        return None
    return WeatherPurchaseAttempt.objects.select_related("item", "stored_run__evidence").get(
        token=feed.pending_attempt_token
    )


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
    result = attempt.outcome
    if attempt.status in UNSENT:
        if feed.pending_attempt_bucket == ChargeBucket.ENTRY:
            spend = (
                counters[0]
                if counters
                else WeatherPointSpend.objects.select_for_update(nowait=nowait).get(
                    **point_fields(feed)
                )
            )
            spend.entry_calls -= 1
            spend.save(update_fields=("entry_calls",))
        elif feed.pending_attempt_bucket == ChargeBucket.REPAIR:
            if attempt.debit_month is None:
                raise ValueError("Missing repair debit month")
            repair = (
                counters[1]
                if counters
                else WeatherPointRepairAllowance.objects.select_for_update(nowait=nowait).get(
                    **point_fields(feed), month=attempt.debit_month
                )
            )
            repair.calls -= 1
            repair.save(update_fields=("calls",))
        if feed.pending_attempt_trial:
            feed.next_trial_at = feed.pending_attempt_prev_trial_at
    elif result in (AttemptOutcome.UNSUPPORTED_REQUEST, AttemptOutcome.MALFORMED_RESPONSE):
        feed.status = WeatherFeedStatus.STOPPED
        feed.stop_generation += 1
        feed.stopped_at = attempt.settled_at
        feed.next_work_at = feed.next_work_tier = None
        feed.stop_reason = (
            WeatherHistoryStop.REQUEST_REFUSED
            if result == AttemptOutcome.UNSUPPORTED_REQUEST
            else WeatherHistoryStop.UNREADABLE_RESPONSE
        )
        release(feed)
        feed.next_attempt_at = None
        feed.dispatched_at = None
    elif result == AttemptOutcome.STORED_USABLE or (
        result == AttemptOutcome.REUSED_EQUAL
        and attempt.stored_run
        and usable_run(attempt.stored_run)
    ):
        feed.no_data_count = 0
        feed.next_trial_at = None
        outcome = (
            DeliveryOutcome.NEW_VERSION_STORED
            if result == AttemptOutcome.STORED_USABLE
            else DeliveryOutcome.VALIDATED_HELD
        )
    elif not feed.pending_attempt_recheck and attempt.settled_at:
        mature = attempt.item.kind != "single_run" or (
            attempt.armed_at
            and attempt.armed_at >= grace_end(attempt.item.model, attempt.item.first_hour)
        )
        if (result in ABSENCE and mature) or result in (
            AttemptOutcome.STORED_UNUSABLE,
            AttemptOutcome.REUSED_EQUAL,
        ):
            _count_first_miss(feed, attempt.settled_at)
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
