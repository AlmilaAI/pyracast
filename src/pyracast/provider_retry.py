import logging
import math
import secrets
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime

logger = logging.getLogger(__name__)
_MAX_RETRY_SECONDS = (datetime.max - datetime.min) // timedelta(seconds=1)
MAX_RETRY_AT = datetime.max.replace(tzinfo=UTC) - timedelta(days=1)
MAX_JITTER_SECONDS = 30
LONGEST_PAUSE_SECONDS = 86_400


def checked_jitter_seconds(value: int) -> int:
    if type(value) is not int or not 0 <= value <= MAX_JITTER_SECONDS:
        raise ValueError(f"jitter_seconds must be an integer between 0 and {MAX_JITTER_SECONDS}")
    return value


def draw_jitter_seconds() -> int:
    return secrets.randbelow(MAX_JITTER_SECONDS + 1)


def retry_after_seconds(value: str | None) -> int | None:
    if value is None or len(value) > 128:
        return None
    try:
        seconds = (
            int(value)
            if value.isascii() and value.isdecimal()
            else math.ceil((parsedate_to_datetime(value) - datetime.now(UTC)).total_seconds())
        )
    except ValueError, TypeError, OverflowError:
        return None
    return max(0, min(_MAX_RETRY_SECONDS, seconds))


def retry_after_within_a_day(value: str | None, service: str) -> int | None:
    seconds = retry_after_seconds(value)
    if seconds is None or seconds <= LONGEST_PAUSE_SECONDS:
        return seconds
    logger.warning("retry_after_shortened service=%s seconds=%s", service, seconds)
    return LONGEST_PAUSE_SECONDS


def retryable_status(status: int) -> bool:
    return status in {408, 425, 429} or (500 <= status < 600 and status not in {501, 505})


def next_provider_day(now: datetime) -> datetime:
    # Provider allowances reset at UTC midnight; the margin keeps a request ahead of the
    # provider's own reset from being refused and blocking the account for another day.
    tomorrow = now.astimezone(UTC).date() + timedelta(days=1)
    return datetime.combine(tomorrow, datetime.min.time(), tzinfo=UTC) + timedelta(minutes=2)


def rate_limit_retry_after(retry_after: int | None) -> int:
    return 900 if retry_after is None else retry_after


def retry_delay(
    attempts: int,
    retry_after: int | None = None,
    *,
    minimum_seconds: int = 0,
    jitter_seconds: int,
) -> timedelta:
    jitter = checked_jitter_seconds(jitter_seconds)
    base = max(
        30 * 2 ** min(attempts, 6), minimum_seconds, min(retry_after or 0, _MAX_RETRY_SECONDS)
    )
    return timedelta(seconds=base + jitter)


def next_retry_at(
    now: datetime, attempts: int, retry_after: int | None = None, *, minimum_seconds: int = 0
) -> datetime:
    try:
        return min(
            now.astimezone(UTC)
            + retry_delay(
                attempts,
                retry_after,
                minimum_seconds=minimum_seconds,
                jitter_seconds=draw_jitter_seconds(),
            ),
            MAX_RETRY_AT,
        )
    except OverflowError:
        return MAX_RETRY_AT
