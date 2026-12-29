from collections.abc import Callable
from datetime import timedelta
from importlib import import_module, util
from typing import Any

import httpx
import pytest
from django.db import IntegrityError, connections
from django.db import connection as database
from django.test import override_settings
from django.urls import reverse

from pyracast.accounts.authorization import Platform
from pyracast.hosted_weather.models import (
    HostedRun,
    HostedRunRecheck,
    WeatherFeed,
    WeatherService,
)
from pyracast.method_forecasts.weather_feed_planning import delivery_items
from pyracast.method_forecasts.weather_history_reservations import (
    ReservationDecision,
)
from pyracast.method_forecasts.weather_history_spending import allowance_used
from pyracast.openmeteo.series import Model
from pyracast.orchestration.delivery_health import delivery_health
from pyracast.plants.models import (
    Plant,
)
from pyracast.regions.models import Region, RegionStatus
from tests.support.admin_setup import form_fields
from tests.support.concurrency import committed_elsewhere
from tests.support.delivery_health import alarm_count, health_count
from tests.support.weather_accounts import (
    confirm_point_fix,
    history_usage,
    key_refusal,
    proof,
    refused,
    seed_calls,
)
from tests.support.weather_loads import (
    AS_OF,
    DAY,
    ENTRY_START,
    GATE_DAY,
    HOUR,
    SECOND,
    TODAY,
    InterruptedDeliveryError,
    WeatherKey,
    WeatherScenario,
    charged,
    dispatch_slice,
    history_rows,
    incident_pair,
    midnight,
    missing_keys,
    new_load,
    plant_without_weather,
    quote_has,
    quote_history,
    request_key,
    seed_held,
    verified_absence,
    weather_answer,
    weather_feed,
)
from tests.support.weather_loads import (
    weather as weather,
)

pytestmark = pytest.mark.django_db(transaction=True)


def _retry(weather: WeatherScenario, plant: Plant) -> None:
    name = "pyracast.method_forecasts.weather_history_operations"
    assert util.find_spec(name) is not None, (
        "Expose the authorized weather history Retry operation."
    )
    feed = weather.feeds(plant).get()
    if feed.stop_reason == "request_refused":
        confirm_point_fix(weather.admin)
    assert import_module(name).retry_weather_feed(
        Platform(weather.admin),
        feed.pk,
        expected_generation=feed.stop_generation,
        now=weather.clock.now,
    )


@pytest.mark.usefixtures("paid_road_only")
@pytest.mark.parametrize("failure", ["stop", "reset", "reset-at-cap"])
def test_weather_transient_faults_retry_exactly_once_per_delivery(
    weather: WeatherScenario, failure: str
) -> None:
    load = new_load(weather, plant_without_weather(weather))
    weather.answer = lambda _: httpx.Response(503)
    for count, minutes in enumerate((1, 5, 15, 60, 60), start=1):
        started = weather.clock.now
        weather.slice(load.pk)
        load.refresh_from_db()
        assert (load.failures, charged(load)) == (count, count)
        due = started + timedelta(minutes=minutes)
        assert load.next_attempt_at == due
        weather.clock.now = due - SECOND
        assert weather.publish() == []
        assert len(weather.requests) == count
        weather.clock.now = due
    if failure == "stop":
        weather.slice(load.pk)
        load.refresh_from_db()
        assert (load.status, load.stop_reason, charged(load)) == (
            "stopped",
            "provider_unavailable",
            6,
        )
        assert alarm_count("weather_history_stopped", weather.clock.now) == 1
    else:
        limited = failure == "reset-at-cap"
        if limited:
            weather.limits(6, 10000)
        weather.answer = weather_answer
        weather.slice(load.pk)
        load.refresh_from_db()
        assert (load.status, load.failures, charged(load)) == (
            ("active", 0, 6) if limited else ("active", 0, 25)
        )
        assert load.entry_limit_reached == limited
        successful_calls = charged(load)
        if limited:
            weather.limits(2500, 10000)
            weather.reconcile()
        weather.answer = lambda _: httpx.Response(503)
        next_start = weather.clock.now
        weather.slice(load.pk)
        load.refresh_from_db()
        assert (load.failures, charged(load), load.next_attempt_at) == (
            1,
            successful_calls + 1,
            next_start + 60 * SECOND,
        )
    assert allowance_used(AS_OF) == len(weather.requests) == charged(load)


@pytest.mark.usefixtures("paid_road_only")
def test_weather_retry_after_503_delays_only_its_load(weather: WeatherScenario) -> None:
    failing = plant_without_weather(weather, name="Rate limited plant")
    load = new_load(weather, failing)
    weather.answer = lambda _: httpx.Response(503)
    weather.slice(load.pk)
    weather.clock.advance(60 * SECOND)
    weather.answer = lambda _: httpx.Response(503, headers={"Retry-After": "75"})
    started = weather.clock.now
    weather.slice(load.pk)
    load.refresh_from_db()
    assert (load.failures, charged(load), load.next_attempt_at) == (2, 2, started + 75 * SECOND)
    key = request_key(weather.requests[-1][1])
    quote = quote_history(failing, started)
    assert quote.deferred_until == started + 75 * SECOND
    assert not quote_has(quote, key)
    assert quote_has(quote_history(failing, started + 75 * SECOND), key)
    neighbor = new_load(weather, plant_without_weather(weather, name="Other plant", longitude=36))
    weather.answer = weather_answer
    weather.slice(neighbor.pk)
    assert allowance_used(AS_OF) == 22
    assert load.next_attempt_at is not None
    assert load.next_attempt_at > weather.clock.now


@pytest.mark.usefixtures("paid_road_only")
def test_weather_429_holds_existing_and_new_loads_until_retry_after(
    weather: WeatherScenario,
) -> None:
    first = new_load(weather, plant_without_weather(weather, name="First plant"))
    second = new_load(weather, plant_without_weather(weather, name="Existing plant", longitude=36))
    weather.answer = lambda _: httpx.Response(429, headers={"Retry-After": "120"})
    weather.slice(first.pk)
    third = new_load(weather, plant_without_weather(weather, name="Later plant", longitude=37))
    assert WeatherService.objects.get(mode="paid").rate_limited_until == AS_OF + 120 * SECOND
    weather.clock.now += 119 * SECOND
    assert weather.publish() == []
    assert len(weather.requests) == allowance_used(AS_OF) == 1
    assert history_rows("WeatherFeed").filter(pk__in=(second.pk, third.pk), failures=0).count() == 2
    assert charged(second) == charged(third) == 0
    weather.clock.now += SECOND

    def shorter_limit(_: httpx.Request) -> httpx.Response:
        committed_elsewhere(
            lambda: WeatherService.objects.filter(mode="paid").update(
                rate_limited_until=AS_OF + 300 * SECOND
            )
        )
        return httpx.Response(429, headers={"Retry-After": "15"})

    weather.answer = shorter_limit
    dispatch_slice(weather)
    assert WeatherService.objects.get(mode="paid").rate_limited_until == AS_OF + 300 * SECOND
    assert allowance_used(AS_OF) == 2


@pytest.mark.usefixtures("paid_road_only")
@pytest.mark.parametrize("status", [400, 401, 403])
def test_weather_refused_access_holds_new_loads_until_an_authorized_retry(
    weather: WeatherScenario,
    status: int,
) -> None:
    from pyracast.metering.market_admission import shared_provider_pause_until
    from pyracast.metering.models import (
        EpiasConnectionRevision,
        MarketAccount,
        ScheduleDiscoveryJob,
    )
    from pyracast.method_forecasts.models import MethodSlotJob

    plant = plant_without_weather(weather, name="First plant")
    first = new_load(weather, plant)
    new_load(weather, plant_without_weather(weather, name="Existing plant", longitude=36))
    morning = MethodSlotJob.objects.create(
        plant=plant,
        slot_at=GATE_DAY - DAY + 5 * HOUR + timedelta(minutes=40),
        available_at=GATE_DAY + 2 * DAY,
        requests_blocked_until=GATE_DAY + DAY,
    )
    revision = EpiasConnectionRevision.objects.get(connection__plant=plant)
    pause_until = AS_OF + DAY
    ScheduleDiscoveryJob.objects.update_or_create(
        connection_revision=revision,
        defaults={"available_at": pause_until, "provider_pause_until": pause_until},
    )
    MarketAccount.objects.update_or_create(pk=1, defaults={"provider_pause_until": pause_until})
    weather.answer = lambda _: key_refusal(status)
    weather.slice(first.pk)
    first.refresh_from_db()
    assert first.status != "stopped"
    new_load(weather, plant_without_weather(weather, name="Later plant", longitude=37))
    assert alarm_count("weather_history_stopped", AS_OF) == 1
    assert weather.publish() == []
    assert allowance_used(AS_OF) == 1
    url = reverse("admin:workspace_settings")
    action = "resolve_weather_incident"
    payload = (
        form_fields(weather.client.get(url).content, action)
        | {"action": action}
        | proof(auth=status != 403)
    )
    for _ in range(2):
        response = weather.client.post(url, payload)
        assert response.status_code == 302
        assert response.headers["Location"].endswith("#weather-history")
        assert not refused()
        assert allowance_used(AS_OF) == 1
    weather.limits(2, 2)
    weather.answer = weather_answer
    dispatch_slice(weather)
    morning.refresh_from_db()
    assert morning.requests_blocked_until == GATE_DAY + DAY
    assert shared_provider_pause_until(AS_OF) == pause_until
    assert allowance_used(AS_OF) == len(weather.requests) == 2


@pytest.mark.parametrize(
    ("debug", "key"),
    [(True, ""), (True, "bad key"), (False, "bad key")],
    ids=["free-mode", "invalid-key-debug", "invalid-key-prod"],
)
def test_weather_local_access_failure_holds_paid_history_without_spending(
    weather: WeatherScenario, debug: bool, key: str
) -> None:
    plant = plant_without_weather(weather)
    with override_settings(DEBUG=debug, PYRACAST_OPENMETEO_API_KEY=key):
        assert quote_history(plant, AS_OF).planned == 268
        load = new_load(weather, plant)
        assert weather.publish() == []
        weather.deliver(load.pk)
    load.refresh_from_db()
    assert not refused()
    assert (charged(load), allowance_used(AS_OF)) == (0, 0)
    assert weather.requests == []
    assert not HostedRun.objects.exists()
    assert len(weather.publish()) == 1


@pytest.mark.usefixtures("paid_road_only")
@pytest.mark.parametrize("mode", ["503", "unhinted-429", "delivery-failed"])
def test_weather_feed_retries_add_boundary_jitter(
    weather: WeatherScenario,
    monkeypatch: pytest.MonkeyPatch,
    retry_jitter: Callable[[int], None],
    mode: str,
) -> None:
    from pyracast.method_forecasts import weather_history_delivery as delivery

    retry_jitter(30)
    if mode == "delivery-failed":
        key = WeatherKey(Model.ICON_GLOBAL, midnight(ENTRY_START))
        load = new_load(weather, missing_keys(weather, {key}))
        monkeypatch.setattr(
            delivery, "reserve_weather_call", lambda *args, **kwargs: ReservationDecision.SKIP
        )
    else:
        load = new_load(weather, plant_without_weather(weather))
        status = 503 if mode == "503" else 429
        weather.answer = lambda _: httpx.Response(status)
    started = weather.clock.now
    weather.slice(load.pk)
    load.refresh_from_db()
    assert (load.status, load.failures, load.next_attempt_at) == (
        "active",
        1,
        started + timedelta(minutes=1, seconds=30),
    )


@pytest.mark.parametrize("code", [429, 503])
def test_weather_progress_resets_the_streak_before_a_transient_cooldown(
    weather: WeatherScenario, code: int
) -> None:
    keys = {
        WeatherKey(model, midnight(ENTRY_START)) for model in (Model.ICON_GLOBAL, Model.GFS_GLOBAL)
    }
    load = new_load(weather, missing_keys(weather, keys))
    WeatherFeed.objects.filter(pk=load.pk).update(failures=5)

    def respond(request: httpx.Request) -> httpx.Response:
        if len(weather.requests) == 1:
            return weather_answer(request)
        return httpx.Response(code, headers={"Retry-After": "75"})

    weather.answer = respond
    weather.slice(load.pk)
    load.refresh_from_db()
    assert (load.status, load.failures, charged(load)) == ("active", 0, 2)
    assert load.next_attempt_at == weather.clock.now + 75 * SECOND
    health = delivery_health(weather.clock.now)
    assert "weather_history_stopped" not in health.alarms
    assert health.counts["weather_history_stopped"] == 0


@pytest.mark.usefixtures("paid_road_only")
@pytest.mark.parametrize(("fault", "attempts"), [(IntegrityError, 1), (RuntimeError, 6)])
def test_weather_storage_faults_consume_the_bounded_failure_budget(
    weather: WeatherScenario,
    caplog: pytest.LogCaptureFixture,
    fault: type[Exception],
    attempts: int,
) -> None:
    key = WeatherKey(Model.ICON_GLOBAL, midnight(ENTRY_START))
    load = new_load(weather, missing_keys(weather, {key}))

    def fail_to_store(*args: object, **kwargs: object) -> None:
        raise fault("weather storage invariant details")

    weather.monkeypatch.setattr("pyracast.hosted_weather.answers.insert_run", fail_to_store)
    for count in range(1, attempts + 1):
        weather.slice(load.pk)
        load.refresh_from_db()
        assert (charged(load), allowance_used(AS_OF)) == (count, count)
        if count < attempts:
            assert load.status == "active"
            assert load.failures == count
            assert load.next_attempt_at is not None
            assert load.next_attempt_at is not None
            weather.clock.now = load.next_attempt_at
    assert (load.status, load.stop_reason) == ("stopped", "processing_failed")
    assert alarm_count("weather_history_stopped", weather.clock.now) == 1
    assert len(weather.requests) == attempts
    assert any(
        isinstance(r.msg, dict) and r.msg.get("error_type") == fault.__name__
        for r in caplog.records
    )
    assert "weather storage invariant details" not in caplog.text


@pytest.mark.usefixtures("paid_road_only")
@pytest.mark.parametrize("outcome", ["success", "timeout", "refusal", "pre-send-crash", "rollback"])
def test_only_validated_recovery_suppresses_another_delivery(
    weather: WeatherScenario, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    from pyracast.openmeteo import fetch

    first = TODAY - 10 * DAY
    partial = WeatherKey(Model.ICON_GLOBAL, GATE_DAY - 3 * DAY)
    other = WeatherKey(Model.ICON_GLOBAL, GATE_DAY - 4 * DAY)
    plant = missing_keys(weather, {partial, other}, first=first)
    seed_held(plant, {partial}, fetched_at=partial.first_hour + 6 * HOUR, missing_hour=12)
    load = new_load(weather, plant)
    assert len(delivery_items(load, weather.clock.now)) == 2

    def response(request: httpx.Request) -> httpx.Response:
        if request_key(request) == partial:
            observation = committed_elsewhere(
                lambda: (
                    allowance_used(AS_OF),
                    charged(weather.feeds(plant).get()),
                    int(weather.feeds(plant).get().pending_attempt_token is not None),
                )
            )
            assert observation == (1, 1, 1)
            if outcome == "timeout":
                raise httpx.ReadTimeout("The recorder simulated a read timeout.", request=request)
            if outcome == "refusal":
                return httpx.Response(501)
        return weather_answer(request)

    def before_send(_: httpx.BaseTransport | None, **hooks: Any) -> httpx.Client:
        committed = committed_elsewhere(
            lambda: (
                allowance_used(AS_OF),
                charged(weather.feeds(plant).get()),
                int(weather.feeds(plant).get().pending_attempt_token is not None),
            )
        )
        assert committed == (1, 1, 1)
        assert weather.requests == []
        raise InterruptedDeliveryError

    allowance_table = history_usage().model._meta.db_table

    def interrupt_reservation(
        execute: Callable[..., Any], sql: str, params: Any, many: bool, context: dict[str, Any]
    ) -> Any:
        result = execute(sql, params, many, context)
        if sql.startswith("UPDATE") and allowance_table in sql:
            raise InterruptedDeliveryError
        return result

    weather.answer = response
    if outcome == "pre-send-crash":
        with monkeypatch.context() as crash:
            crash.setattr(fetch, "open_client", before_send)
            with pytest.raises(InterruptedDeliveryError):
                weather.slice(load.pk)
        weather.deliver(load.pk)
        assert weather.requests == []
    elif outcome == "rollback":
        with (
            database.execute_wrapper(interrupt_reservation),
            pytest.raises(InterruptedDeliveryError),
        ):
            weather.slice(load.pk)
        load.refresh_from_db()
        assert (charged(load), allowance_used(AS_OF)) == (0, 0)
        assert load.pending_attempt_token is None
        assert weather.requests == []
    else:
        weather.slice(load.pk)

    load.refresh_from_db()
    if outcome != "success":
        if outcome == "refusal":
            _retry(weather, plant)
        elif outcome == "timeout":
            assert load.next_attempt_at is not None
            weather.clock.now = load.next_attempt_at
        else:
            weather.clock.advance(301 * SECOND)
        connections.close_all()
        weather.answer = weather_answer
        weather.slice(load.pk)
    load.refresh_from_db()
    sent = [request_key(request) for _, request in weather.requests]
    expected = 2 if outcome in {"timeout", "refusal"} else 1
    assert sent.count(partial) == expected
    assert sent.count(other) == 1
    assert load.entry_complete_at is not None
    assert (load.status, charged(load), allowance_used(AS_OF)) == (
        "active",
        expected + 1,
        expected + 1,
    )
    assert HostedRunRecheck.objects.filter(recovery_observed_at__isnull=False).count() == 1
    assert not HostedRunRecheck.objects.filter(due_at__isnull=False).exists()
    versions = HostedRun.objects.filter(model=partial.model, first_hour=partial.first_hour).count()
    assert versions == 2
    weather.reconcile()
    assert weather.publish() == []
    assert weather.feeds(plant).count() == 1


def test_retry_requires_the_displayed_feed_and_generation_after_suspension(
    weather: WeatherScenario,
) -> None:
    from django.contrib.admin.models import LogEntry

    from pyracast.method_forecasts.weather_history_operations import retry_weather_feed

    plant = plant_without_weather(weather)
    feed = weather_feed(plant, "stopped", stop_reason="request_refused")
    before = LogEntry.objects.count()
    access = Platform(weather.admin)
    assert not retry_weather_feed(access, feed.pk + 1, expected_generation=1, now=AS_OF)
    assert not retry_weather_feed(access, feed.pk, expected_generation=2, now=AS_OF)
    Region.objects.filter(pk=plant.region_id).update(status=RegionStatus.SUSPENDED)
    assert not retry_weather_feed(access, feed.pk, expected_generation=0, now=AS_OF)
    assert weather.feeds(plant).get().status == "stopped"
    assert LogEntry.objects.count() == before
    assert allowance_used(AS_OF) == 0
    assert retry_weather_feed(access, feed.pk, expected_generation=1, now=AS_OF)
    assert LogEntry.objects.count() == before + 1


@pytest.mark.usefixtures("paid_road_only")
@pytest.mark.parametrize("initial", ["stopped-refusal", "queued-refusal", "stopped-empty"])
def test_weather_load_resumes_through_its_existing_retry_or_queued_schedule(
    weather: WeatherScenario, initial: str
) -> None:
    from django.contrib.admin.models import LogEntry

    if initial == "stopped-empty":
        keys = [WeatherKey(Model.ICON_GLOBAL, midnight(ENTRY_START))]
        plant = missing_keys(weather, set(keys))
    else:
        plant, keys = incident_pair(weather)
    queued = initial == "queued-refusal"
    calls, failures = (6, 3) if queued else (12, 6)
    scheduled = AS_OF + HOUR if queued else None
    reason = {
        "stopped-refusal": "request_refused",
        "queued-refusal": "",
        "stopped-empty": "provider_run_empty",
    }[initial]
    load = weather_feed(
        plant,
        "active" if queued else "stopped",
        calls=calls,
        attempts=failures,
        failures=failures,
        stop_reason=reason,
        next_attempt_at=scheduled,
    )
    other = plant_without_weather(weather, name="Still stopped", longitude=36)
    other_load = weather_feed(other, "stopped", calls=1, stop_reason="request_refused")
    seed_calls(month=AS_OF.date().replace(day=1), calls=20)
    audit = LogEntry.objects.filter(
        user=weather.admin, content_type__model="weatherfeed", object_id=str(load.pk)
    )
    audit_before = audit.count()
    assert weather.publish() == []
    assert allowance_used(AS_OF) == 20
    assert health_count("weather_history_stopped", AS_OF) == (1 if queued else 2)

    form: dict[str, str] | None = None
    url = reverse("admin:workspace_settings")
    if scheduled is not None:
        weather.clock.now = scheduled - timedelta(microseconds=1)
        assert weather.publish() == []
        weather.clock.now = scheduled
    else:
        if initial == "stopped-empty":
            assert "Stopped: The weather service returned no data" in weather.page(plant)
            assert "Durdu: Hava servisi veri döndürmedi" in weather.page(plant, "tr")
        action = "retry_weather_feed"
        assert action in weather.client.get(url).content.decode()
        form = {
            "action": action,
            "feed_id": str(load.pk),
            "expected_generation": str(load.stop_generation),
        }
        result = weather.client.post(url, form, follow=True)
        assert result.redirect_chain == [(f"{url}#weather-history", 302)]
        assert b"Weather collection for this point will try again." in result.content
        load.refresh_from_db()
        assert (load.status, load.failures, load.attempts, charged(load)) == ("active", 0, 6, 12)
        assert load.next_attempt_at == AS_OF
        stale = weather.client.post(url, form, follow=True)
        assert b"Nothing to retry." in stale.content
        assert audit.count() == audit_before + 1
        assert (
            f"Cleared {reason} (stop 1) at {load.latitude}, {load.longitude}."
            == audit.latest("pk").change_message
        )

    assert weather.requests == []
    assert allowance_used(AS_OF) == 20
    if initial == "stopped-empty":
        weather.answer = lambda request: weather_answer(request, empty=True)
    else:
        weather.answer = verified_absence
    weather.slice(load.pk)
    load.refresh_from_db()
    assert load.entry_complete_at is not None
    assert (load.status, charged(load), load.attempts, load.failures, load.stop_reason) == (
        "active",
        calls + len(keys),
        failures + 1,
        0,
        "",
    )
    assert list(weather.feeds(plant).values_list("pk", flat=True)) == [load.pk]
    assert [request_key(request) for _, request in weather.requests] == keys
    assert allowance_used(AS_OF) == 20 + len(keys)
    assert health_count("weather_history_stopped", weather.clock.now) == 1
    other_load.refresh_from_db()
    assert (other_load.status, charged(other_load), other_load.stop_reason) == (
        "stopped",
        1,
        "request_refused",
    )
    if form is not None:
        before = weather.feeds(plant).values().get()
        stale = weather.client.post(url, form, follow=True)
        assert b"Nothing to retry." in stale.content
        assert weather.feeds(plant).values().get() == before
    assert audit.count() == audit_before + int(not queued)
    assert len(weather.requests) == len(keys)
    assert allowance_used(AS_OF) == 20 + len(keys)


def test_mismatched_series_from_the_weather_adapter_cannot_be_stored(
    weather: WeatherScenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dataclasses import replace

    from pyracast.hosted_weather.fetching import fetch_history_item
    from pyracast.openmeteo.series import ModelSeries

    load = new_load(weather, plant_without_weather(weather))

    def mismatched_series(*args: Any, **kwargs: Any) -> ModelSeries:
        series = fetch_history_item(*args, **kwargs)
        return replace(series, run=None)

    monkeypatch.setattr(
        "pyracast.method_forecasts.weather_history_delivery.fetch_history_item", mismatched_series
    )
    weather.slice(load.pk)
    load.refresh_from_db()
    assert (load.status, load.stop_reason, load.failures) == ("active", "", 1)
    assert HostedRunRecheck.objects.get().last_validated_outcome == "malformed_response"
    assert not HostedRun.objects.exists()
    assert allowance_used(AS_OF) == len(weather.requests) == 1
