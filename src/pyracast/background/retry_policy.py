from dataclasses import dataclass
from datetime import timedelta

from pyracast.provider_retry import checked_jitter_seconds


@dataclass(frozen=True)
class RetryPolicy:
    max_attempts: int

    def exhausted(self, attempts: int) -> bool:
        return attempts >= self.max_attempts


@dataclass(frozen=True)
class Backoff:
    longest_delay: timedelta

    def delay(self, attempts: int, *, jitter_seconds: int) -> timedelta:
        """30 s doubled for each attempt spent, at most the longest delay, plus jitter_seconds."""
        jitter = checked_jitter_seconds(jitter_seconds)
        doubled = min(30 * 2**attempts, self.longest_delay.total_seconds())
        return timedelta(seconds=doubled + jitter)


@dataclass(frozen=True)
class BackoffPolicy(Backoff, RetryPolicy):
    pass


# Collection and EPIAS jobs take their delays from the provider's answer and their windows.
PROVIDER_JOB = RetryPolicy(max_attempts=3)
METHOD_ISSUE = RetryPolicy(max_attempts=5)
PRODUCTION_IMPORT = RetryPolicy(max_attempts=5)
METER_DELIVERY = RetryPolicy(max_attempts=5)
RETROSPECTIVE_UNIT = RetryPolicy(max_attempts=3)
MAIL = BackoffPolicy(max_attempts=8, longest_delay=timedelta(minutes=30))
# Tried until its delivery window closes, often enough to leave before the next market gate.
FORECAST_MAIL = Backoff(longest_delay=timedelta(minutes=10))
