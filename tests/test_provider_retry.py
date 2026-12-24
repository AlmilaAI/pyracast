from collections.abc import Callable
from datetime import UTC, datetime, timedelta, timezone
from email.utils import format_datetime
from typing import Any, cast

import pytest

from pyracast import provider_retry
from pyracast.background.clock import Clock
from pyracast.connections.contracts import ProviderError
from pyracast.forecasts.models import CollectionJob, RequestAttempt, RequestPurpose
from pyracast.forecasts.quota import (
    RequestDeferredError,
    record_provider_failure,
    reserve_account_request,
)
from pyracast.method_forecasts.weather_history_attempts import FailedAttempt, failed_attempt
from pyracast.provider_retry import (
    MAX_JITTER_SECONDS,
    MAX_RETRY_AT,
    checked_jitter_seconds,
    next_retry_at,
    retry_after_seconds,
)
from tests.support.domain import NOW, FakeAdapter, make_system, with_provider_site
from tests.support.jobs import calculate, collect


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


@pytest.mark.django_db(transaction=True)
def test_long_throttling_hint_blocks_every_new_account_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(Clock, "elapsed", lambda _clock: 0.0)
    system = with_provider_site(make_system(approved=True))
    job = CollectionJob.objects.get()

    def fail() -> None:
        raise ProviderError("private", status_code=429, retry_after_seconds=172800)

    assert not collect(job.pk, FakeAdapter(fail), calculate, NOW)
    job.refresh_from_db()
    assert job.available_at == NOW + timedelta(days=2)
    with pytest.raises(RequestDeferredError) as caught:
        reserve_account_request(
            system.account, NOW + timedelta(days=1), purpose=RequestPurpose.VALIDATION
        )
    assert caught.value.available_at == NOW + timedelta(days=2)
    assert RequestAttempt.objects.filter(purpose="forecast").count() == 1


@pytest.mark.django_db(transaction=True)
def test_pathological_throttling_hint_remains_a_durable_safe_deferral() -> None:
    system = with_provider_site(make_system())
    delay = retry_after_seconds("9" * 128)
    record_provider_failure(
        system.account, ProviderError("private", status_code=429, retry_after_seconds=delay), NOW
    )
    system.account.refresh_from_db()
    assert system.account.request_blocked_until == datetime.max.replace(tzinfo=UTC) - timedelta(
        days=1
    )
    with pytest.raises(RequestDeferredError):
        reserve_account_request(
            system.account, NOW + timedelta(days=365), purpose=RequestPurpose.VALIDATION
        )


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
