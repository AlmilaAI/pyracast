from collections.abc import Callable
from datetime import UTC, datetime, timedelta, timezone
from email.utils import format_datetime
from typing import Any, cast

import pytest

from pyracast import provider_retry
from pyracast.method_forecasts.weather_history_attempts import FailedAttempt, failed_attempt
from pyracast.provider_retry import (
    MAX_JITTER_SECONDS,
    MAX_RETRY_AT,
    checked_jitter_seconds,
    next_retry_at,
    retry_after_seconds,
    retry_delay,
)
from tests.support.domain import NOW

MAX_RETRY_SECONDS = 315_537_897_599


def test_retry_after_two_days_is_not_shortened() -> None:
    assert retry_after_seconds("172800") == 172800
    assert next_retry_at(NOW, 1, 172800) == NOW + timedelta(days=2)


def test_retry_after_http_date_preserves_long_future_hint(monkeypatch: pytest.MonkeyPatch) -> None:
    class FixedClock:
        @staticmethod
        def now(zone: object) -> datetime:
            return NOW

    monkeypatch.setattr("pyracast.provider_retry.datetime", FixedClock)
    assert retry_after_seconds(format_datetime(NOW + timedelta(days=2))) == 172800


@pytest.mark.parametrize("header", ["9" * 128, "Fri, 31 Dec 9999 23:59:59 GMT"])
def test_pathological_hint_saturates_to_the_last_representable_instant(
    monkeypatch: pytest.MonkeyPatch,
    retry_jitter: Callable[[int], None],
    header: str,
) -> None:
    class FixedClock(datetime):
        @classmethod
        def now(cls, tz: object = None) -> FixedClock:
            return cls(2026, 11, 9, 13, tzinfo=UTC)

    monkeypatch.setattr("pyracast.provider_retry.datetime", FixedClock)
    retry_jitter(30)
    delay = retry_after_seconds(header)
    assert delay is not None
    retry_at = next_retry_at(NOW, 1, delay)
    assert retry_at == datetime.max.replace(tzinfo=UTC) - timedelta(days=1)
    from zoneinfo import ZoneInfo

    assert retry_at.astimezone(ZoneInfo("Europe/Istanbul")).year == 9999


def test_checked_jitter_seconds_and_fixture_accept_only_whole_seconds_in_range(
    retry_jitter: Callable[[int], None],
) -> None:
    for seconds in range(MAX_JITTER_SECONDS + 1):
        assert checked_jitter_seconds(seconds) == seconds
    for invalid in (-1, 31, True, False, 0.5):
        with pytest.raises(ValueError, match="jitter_seconds"):
            checked_jitter_seconds(cast(Any, invalid))
    retry_jitter(30)
    assert provider_retry.draw_jitter_seconds() == 30
    with pytest.raises(ValueError, match="jitter_seconds"):
        retry_jitter(31)


def test_draw_jitter_seconds_draws_a_bounded_whole_second(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.undo()
    assert provider_retry.draw_jitter_seconds.__name__ == "draw_jitter_seconds"
    value = provider_retry.draw_jitter_seconds()
    assert type(value) is int
    assert 0 <= value <= MAX_JITTER_SECONDS


@pytest.mark.parametrize("jitter", [0, 30])
@pytest.mark.parametrize(
    ("failures", "minutes"),
    [(0, 1), (1, 1), (2, 5), (3, 15), (4, 60), (5, 60), (6, 60), (7, 60)],
)
def test_weather_failed_attempt_ladder_adds_explicit_jitter_in_utc(
    failures: int, minutes: int, jitter: int
) -> None:
    result = FailedAttempt(failures).retry_at(NOW, jitter_seconds=jitter)
    assert result == NOW + timedelta(minutes=minutes, seconds=jitter)
    assert result.tzinfo == UTC


def test_weather_failed_attempt_tracks_reset_stop_timezone_and_max_cap() -> None:
    assert failed_attempt(4) == FailedAttempt(5)
    assert not failed_attempt(4).stopped
    assert failed_attempt(5) == FailedAttempt(6)
    assert failed_attempt(5).stopped
    assert failed_attempt(5, reset=True) == FailedAttempt(0)
    assert not failed_attempt(5, reset=True).stopped

    local_now = NOW.astimezone(timezone(timedelta(hours=3)))
    normalized = FailedAttempt(2).retry_at(local_now, jitter_seconds=30)
    assert normalized == NOW + timedelta(minutes=5, seconds=30)
    assert normalized.tzinfo == UTC

    near_max = MAX_RETRY_AT - timedelta(seconds=75)
    assert FailedAttempt(1).retry_at(near_max, jitter_seconds=0) == MAX_RETRY_AT - timedelta(
        seconds=15
    )
    assert FailedAttempt(1).retry_at(near_max, jitter_seconds=30) == MAX_RETRY_AT
    for moment in (MAX_RETRY_AT, MAX_RETRY_AT + timedelta(hours=12)):
        for jitter in (0, 30):
            assert FailedAttempt(1).retry_at(moment, jitter_seconds=jitter) == MAX_RETRY_AT


@pytest.mark.parametrize("invalid", [-1, 31, True, False, 0.5])
def test_weather_failed_attempt_rejects_invalid_jitter(invalid: object) -> None:
    with pytest.raises(ValueError, match="jitter_seconds"):
        FailedAttempt(1).retry_at(NOW, jitter_seconds=cast(Any, invalid))


@pytest.mark.parametrize("jitter", [0, 30])
@pytest.mark.parametrize(
    ("attempts", "base"),
    [
        (0, 30),
        (1, 60),
        (2, 120),
        (3, 240),
        (4, 480),
        (5, 960),
        (6, 1920),
        (7, 1920),
        (100, 1920),
    ],
)
def test_retry_delay_attempt_ladder_caps_exponent_before_adding_jitter(
    attempts: int, base: int, jitter: int
) -> None:
    assert retry_delay(attempts, jitter_seconds=jitter) == timedelta(seconds=base + jitter)


@pytest.mark.parametrize("jitter", [0, 30])
@pytest.mark.parametrize(
    ("attempts", "retry_after", "minimum_seconds", "base"),
    [
        (1, None, 0, 60),
        (1, 0, 0, 60),
        (1, 10, 0, 60),
        (1, 60, 0, 60),
        (1, 900, 0, 900),
        (1, 172800, 0, 172800),
        (1, MAX_RETRY_SECONDS + 500, 0, MAX_RETRY_SECONDS),
        (1, None, 1800, 1800),
        (1, None, 2400, 2400),
        (6, None, 2400, 2400),
        (1, 2400, 1800, 2400),
        (1, 900, 1800, 1800),
    ],
)
def test_retry_jitter_is_bounded_and_preserves_provider_minimum(
    attempts: int, retry_after: int | None, minimum_seconds: int, base: int, jitter: int
) -> None:
    assert retry_delay(
        attempts, retry_after, minimum_seconds=minimum_seconds, jitter_seconds=jitter
    ) == timedelta(seconds=base + jitter)


@pytest.mark.parametrize("invalid", [-1, 31, True, False, 0.5])
def test_retry_delay_rejects_invalid_jitter(invalid: object) -> None:
    with pytest.raises(ValueError, match="jitter_seconds"):
        checked_jitter_seconds(cast(Any, invalid))
    with pytest.raises(ValueError, match="jitter_seconds"):
        retry_delay(1, jitter_seconds=cast(Any, invalid))
# Run once beside this change.
