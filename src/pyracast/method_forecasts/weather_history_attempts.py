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
    WeatherAcquisitionAttempt,
    WeatherHistoryLoad,
    WeatherHistoryStatus,
    WeatherHistoryStop,
)
from pyracast.hosted_weather.rechecks import ABSENCE, grace_end
from pyracast.provider_retry import MAX_RETRY_AT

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

    def retry_at(self, now: datetime, retry_after: int | None) -> datetime:
        jitter = secrets.randbelow(31) if retry_after is None else 0
        return _retry_deadline(now, max(1, self.failures), retry_after, jitter)


def failed_attempt(failures: int, *, reset: bool = False) -> FailedAttempt:
    return FailedAttempt(0 if reset else failures + 1)


def _retry_deadline(now: datetime, failures: int, retry_after: int | None, jitter: int) -> datetime:
    start = min(now.astimezone(UTC), MAX_RETRY_AT)
    if retry_after is None:
        delay = timedelta(minutes=RETRY_MINUTES[min(failures - 1, len(RETRY_MINUTES) - 1)])
        delay += timedelta(seconds=jitter)
    else:
        delay = timedelta(seconds=retry_after)
    return start + min(delay, MAX_RETRY_AT - start)


def _count_first_miss(load: WeatherHistoryLoad, observed: datetime) -> None:
    load.no_data_count = min(HISTORY_NO_DATA_THRESHOLD, load.no_data_count + 1)
    if load.no_data_count == HISTORY_NO_DATA_THRESHOLD:
        due = next_history_trial_at(observed)
        load.next_trial_at = max(load.next_trial_at or due, due)


def pending_attempt(load: WeatherHistoryLoad) -> WeatherAcquisitionAttempt | None:
    if load.pending_attempt_token is None:
        return None
    return WeatherAcquisitionAttempt.objects.select_related("item", "stored_run__evidence").get(
        token=load.pending_attempt_token
    )


def reconcile_pending_load_attempt(
    load: WeatherHistoryLoad, attempt: WeatherAcquisitionAttempt
) -> DeliveryOutcome:
    if attempt.token != load.pending_attempt_token or attempt.status in ACTIVE_CLAIMS:
        return DeliveryOutcome.NEUTRAL
    outcome = DeliveryOutcome.NEUTRAL
    result = attempt.outcome
    if attempt.status in UNSENT:
        load.calls -= 1
        if load.pending_attempt_trial:
            load.next_trial_at = load.pending_attempt_prev_trial_at
    elif result in (AttemptOutcome.UNSUPPORTED_REQUEST, AttemptOutcome.MALFORMED_RESPONSE):
        load.status = WeatherHistoryStatus.STOPPED
        load.stop_reason = (
            WeatherHistoryStop.REQUEST_REFUSED
            if result == AttemptOutcome.UNSUPPORTED_REQUEST
            else WeatherHistoryStop.UNREADABLE_RESPONSE
        )
        release(load)
        load.next_attempt_at = None
        load.dispatched_at = None
    elif result == AttemptOutcome.STORED_USABLE or (
        result == AttemptOutcome.REUSED_EQUAL
        and attempt.stored_run
        and usable_run(attempt.stored_run)
    ):
        load.no_data_count = 0
        load.next_trial_at = None
        outcome = (
            DeliveryOutcome.NEW_VERSION_STORED
            if result == AttemptOutcome.STORED_USABLE
            else DeliveryOutcome.VALIDATED_HELD
        )
    elif not load.pending_attempt_recheck and attempt.settled_at:
        mature = attempt.item.kind != "single_run" or (
            attempt.armed_at
            and attempt.armed_at >= grace_end(attempt.item.model, attempt.item.first_hour)
        )
        if (result in ABSENCE and mature) or result in (
            AttemptOutcome.STORED_UNUSABLE,
            AttemptOutcome.REUSED_EQUAL,
        ):
            _count_first_miss(load, attempt.settled_at)
    clear_pending(load)
    load.save(
        update_fields=(
            *PENDING_FIELDS,
            "calls",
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
