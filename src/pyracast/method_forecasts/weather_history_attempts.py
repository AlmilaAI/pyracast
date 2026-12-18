import secrets
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import cast

from pyracast.hosted_weather.models import (
    ACTIVE_CLAIMS,
    UNSENT,
    ChargeBucket,
    WeatherFeed,
    WeatherPointRepairAllowance,
    WeatherPointSpend,
    WeatherPurchaseAttempt,
)
from pyracast.hosted_weather.rechecks import DeliveryOutcome, apply_history_response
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
            feed.next_trial_at = feed.pending_attempt_prev_trial_at
    else:
        outcome = apply_history_response(feed, attempt, recheck=feed.pending_attempt_recheck)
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
