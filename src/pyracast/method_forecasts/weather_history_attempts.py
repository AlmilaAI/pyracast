import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import Enum, auto

from pyracast.provider_retry import MAX_RETRY_AT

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
