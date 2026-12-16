import json
from decimal import Decimal
from io import StringIO

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from pyracast.accounts.authorization import Platform
from pyracast.background.deadlines import LAST_REQUEST_START
from pyracast.hosted_weather.models import WeatherHistorySettings, WeatherReceipt, WeatherService
from pyracast.hosted_weather.settlement import classify_fault
from pyracast.method_forecasts import weather_history_delivery as delivery
from pyracast.method_forecasts import weather_history_reservations as reservations
from pyracast.method_forecasts.weather_accounts import (
    change_weather_credential,
    record_weather_opening_balance,
    update_weather_terms,
)
from pyracast.method_forecasts.weather_history_operations import set_weather_history_limits
from pyracast.openmeteo.access import access_for
from pyracast.openmeteo.client import OpenMeteoError
from tests.support.concurrency import behind_open_transaction, paused_in
from tests.support.weather_accounts import deny_access, history_calls, refused
from tests.support.weather_loads import (
    AS_OF,
    DAY,
    SECOND,
    WeatherScenario,
    charged,
    request_key,
    weather_feed,
)
from tests.support.weather_loads import weather as weather

pytestmark = pytest.mark.django_db(transaction=True)


def _verified_period(weather: WeatherScenario, spent: int) -> None:
    operator = Platform(weather.admin)
    update_weather_terms(
        operator,
        expected_version=1,
        monthly_allowance=Decimal(10_000),
        reset_day=1,
        reset_hour_utc=0,
        max_processing_slots=2,
        max_pending_queue=4,
        weight_rules={"single_runs": 2},
        reference="December terms",
    )
    start = AS_OF.replace(day=1, hour=0, second=0)
    record_weather_opening_balance(
        operator,
        expected_revision=2,
        starts_at=start,
        ends_at=start.replace(year=2027, month=1),
        opening_calls=spent,
        opening_weight=Decimal(spent),
        opening_lag_buffer=Decimal(0),
        opening_evidence_at=AS_OF,
        reference="December statement",
    )


@pytest.mark.parametrize(
    ("spent", "stop"), [(None, "missing monthly allowance"), (10_000, "no operational capacity")]
)
def test_rehearsal_reports_missing_or_exhausted_capacity(
    weather: WeatherScenario, spent: int | None, stop: str
) -> None:
    if spent is None:
        WeatherService.objects.filter(mode="paid").update(active_terms=None)
    else:
        _verified_period(weather, spent)
    output = StringIO()
    with pytest.raises(CommandError) as error:
        call_command("rehearse_weather_feeds", username=weather.admin.username, stdout=output)
    assert error.value.returncode == 2
    assert json.loads(output.getvalue())["stops"] == [stop]
    assert not weather.requests


def test_local_limits_cannot_supply_missing_terms_for_approval(weather: WeatherScenario) -> None:
    pending = weather.plant(approved=False)
    WeatherService.objects.filter(mode="paid").update(active_terms=None)
    set_weather_history_limits(
        Platform(weather.admin), 2000, 400, 8000, expected=(2500, 500, 10_000)
    )
    assert WeatherHistorySettings.objects.get().calls_per_month == 8000
    page = weather.page(pending)
    assert "Estimate unavailable" in page
    assert "0 calls (0 weight)" not in page
    assert not weather.requests


def test_approval_shows_the_refusal_even_with_verified_capacity(weather: WeatherScenario) -> None:
    pending = weather.plant(approved=False)
    _verified_period(weather, spent=0)
    deny_access(AS_OF)
    page = weather.page(pending)
    assert "initial weather requests" in page
    assert "Rolling usage limit applies." not in page
    assert "Stopped: The weather service refused access" in page
    assert not weather.requests


def test_last_history_unit_goes_to_a_feed_with_an_affordable_request(
    weather: WeatherScenario,
) -> None:
    _verified_period(weather, spent=7999)
    forward = weather_feed(weather.plant(), calls=2500, entry_limit_reached=True)
    weather.clock.advance(DAY)
    cold = weather.feeds(weather.plant("East", longitude=36)).get()
    weather.slice(cold.pk)
    forward.refresh_from_db()
    assert forward.dispatched_at is forward.last_served_at is None
    assert [request_key(request).kind for _, request in weather.requests] == ["fixed_24h"]
    assert charged(cold) == history_calls() == 1
    assert WeatherReceipt.objects.get().billed_weight == 1


def test_a_pause_while_dispatch_waits_for_the_account_preserves_the_turn(
    weather: WeatherScenario,
) -> None:
    feed = weather.feeds(weather.plant()).get()
    _, messages = behind_open_transaction(
        lambda: change_weather_credential(Platform(weather.admin), "pause", ""),
        weather.publish,
        expect_waiter="blocks",
    )
    feed.refresh_from_db()
    assert messages == []
    assert feed.dispatched_at is feed.last_served_at is None
    assert charged(feed) == history_calls() == 0
    assert not WeatherReceipt.objects.exists()
    change_weather_credential(Platform(weather.admin), "resume", "")
    assert [message.args[0] for message in weather.publish()] == [feed.pk]


@pytest.mark.parametrize("key", ["", "bad key"])
def test_local_configuration_errors_are_access_refusals(key: str) -> None:
    with pytest.raises(OpenMeteoError) as error:
        access_for(key, production=True)
    assert classify_fault(error.value) == "access_refused"


def test_free_access_after_claim_releases_the_paid_feed_without_spending(
    weather: WeatherScenario,
) -> None:
    feed = weather.feeds(weather.plant()).get()
    weather.monkeypatch.setattr(
        delivery, "configured_access", lambda: access_for("", production=False)
    )
    weather.slice(feed.pk)
    feed.refresh_from_db()
    assert (feed.attempts, feed.status, feed.failures) == (1, "active", 0)
    assert feed.lease_token is None
    assert feed.dispatched_at is None
    assert not refused()
    assert not weather.requests
    assert charged(feed) == history_calls() == 0
    assert not WeatherReceipt.objects.exists()


@pytest.mark.parametrize("boundary", ["morning", "actor"])
def test_a_deadline_reached_during_the_item_check_prevents_reservation(
    weather: WeatherScenario, boundary: str
) -> None:
    feed = weather.feeds(weather.plant()).get()
    elapsed = LAST_REQUEST_START
    if boundary == "morning":
        weather.clock.now = (AS_OF + DAY).replace(hour=5, minute=29, second=59)
        elapsed = SECOND
    paused_in(
        weather.monkeypatch,
        reservations,
        "pending_purchase",
        lambda: weather.slice(feed.pk),
        lambda: weather.clock.advance(elapsed),
        after=True,
    )
    feed.refresh_from_db()
    assert feed.status == "active"
    assert feed.pending_attempt_token is feed.lease_token is None
    assert charged(feed) == history_calls() == 0
    assert not WeatherReceipt.objects.exists()
    assert not weather.requests
