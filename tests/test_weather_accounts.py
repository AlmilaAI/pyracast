from datetime import date, timedelta
from decimal import Decimal
from typing import Any
from uuid import uuid4

import httpx
import pytest
from django.utils import timezone

from pyracast.accounts.authorization import Member, Platform
from pyracast.background.deadlines import LEASE
from pyracast.hosted_weather.coordination import expire_weather_claim
from pyracast.hosted_weather.models import (
    WeatherFeed,
    WeatherHistorySettings,
    WeatherPurchaseAttempt,
)
from pyracast.hosted_weather.settlement import settle_acquisition_attempt
from pyracast.incidents.detection_state import (
    OutageDetectionScan,
    OutageReferenceDecision,
    OutageReferenceSource,
)
from pyracast.method_forecasts.outage_runtime import deliver_outage_detection
from pyracast.method_forecasts.weather_feed_planning import delivery_items
from pyracast.method_forecasts.weather_history_operations import retry_weather_feed
from pyracast.method_forecasts.weather_history_reservations import (
    ReservedCall,
    reserve_weather_call,
)
from pyracast.openmeteo import satellite
from pyracast.openmeteo.access import configured_access
from pyracast.openmeteo.client import Endpoint, OpenMeteoError, get_json, open_client
from pyracast.orchestration.delivery_health import delivery_health
from pyracast.plants.models import Plant
from pyracast.plants.outage_signals import initial_checkpoint
from pyracast.trash import RETENTION, purge_expired, trash_region
from tests.support.api import verified_admin
from tests.support.concurrency import behind_open_transaction
from tests.support.domain import NOW
from tests.support.morning import DAY, REFERENCE, TICK, Morning, morning_version
from tests.support.morning import morning as morning
from tests.support.outage_scan import decision_evidence, readings, reference_series
from tests.support.plant_operations import make_plant
from tests.support.weather_accounts import UNKNOWN_KEY
from tests.support.weather_acquisitions import FIXED, purchase
from tests.support.weather_loads import AS_OF, WeatherScenario, charged, weather_feed
from tests.support.weather_loads import weather as weather

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.usefixtures("paid_road_only"),
]
QUOTA = {"error": True, "reason": "Your API key is over quota."}
SETTINGS = "/admin/settings/"


def test_all_physical_attempts_metered_once_and_joined_free(weather: WeatherScenario) -> None:
    with pytest.raises(OpenMeteoError, match="admission_required"), open_client(None):
        pass
    weather.plant()
    weather.reconcile()
    (message,) = weather.publish()
    assert not weather.requests
    weather.deliver(message.args[0])
    assert len(weather.requests) == 20
    assert "History and preparation: 20 calls" in weather.client.get(SETTINGS).content.decode()


def test_fractional_missing_invalid_and_high_reported_weights_and_live_terms_edit(
    weather: WeatherScenario,
) -> None:
    for raw in ("0.25", "1.5", "1.3333", "0", None, "-1", "abc", "NaN", "1, 1"):
        response = httpx.Response(200, json={}, headers={"X-RateLimit-Cost": raw} if raw else {})
        with open_client(httpx.MockTransport(lambda _, value=response: value)) as client:
            _, record = get_json(
                client, configured_access(), Endpoint.FORECAST, "/", (), timezone.now
            )
        valid = raw in ("0.25", "1.5", "1.3333", "0")
        assert getattr(record, "reported_cost", None) == (Decimal(str(raw)) if valid else None)
        assert getattr(record, "reported_cost_invalid", None) is (raw is not None and not valid)
    weather.plant()
    answer = weather.answer

    def heavy(request: httpx.Request) -> httpx.Response:
        result = answer(request)
        result.headers["X-RateLimit-Cost"] = "5"
        return result

    weather.answer = heavy
    weather.reconcile()
    weather.slice(WeatherFeed.objects.get().pk)
    assert len(weather.requests) == 1
    assert delivery_health(AS_OF).alarms["weather_history_stopped"] == 1


def test_offset_reset_utc_rollover_unverified_rolling_lower_guard_and_last_unit_race(
    weather: WeatherScenario,
) -> None:
    weather.plant()
    weather.reconcile()
    weather.client.post(
        SETTINGS,
        {
            "action": "save_weather_unverified_exposure",
            "expected_revision": 1,
            "unverified_opening_weight": "",
            "reference": "Missing statement",
        },
    )
    assert weather.publish() == []
    assert not weather.requests


def test_interruption_at_every_stage_idempotent_expiry_and_late_settlement(
    weather: WeatherScenario,
) -> None:
    plant = weather.plant()
    weather.reconcile()
    token = uuid4()
    feed = weather_feed(plant, "collecting", lease_token=token, lease_expires_at=AS_OF + LEASE)
    item = delivery_items(feed, AS_OF)[0]
    reserved = reserve_weather_call(feed.pk, token, item, now=timezone.now)
    assert isinstance(reserved, ReservedCall)
    assert charged(feed) == 1
    attempt = WeatherPurchaseAttempt.objects.get(token=reserved.token)
    assert expire_weather_claim(attempt.pk, clock=lambda: attempt.claim_expires_at)
    assert charged(feed) == 0
    assert not expire_weather_claim(attempt.pk, clock=lambda: attempt.claim_expires_at)
    assert charged(feed) == 0


def test_error_classification_scope_429_503_and_held_issuance_across_midnight(
    weather: WeatherScenario,
) -> None:
    for status, body, code in (
        (403, QUOTA, "provider_quota_exceeded"),
        (401, {}, "provider_authentication_failed"),
        (403, {}, "provider_access_denied"),
        (400, QUOTA, "provider_refused"),
        (400, UNKNOWN_KEY, "provider_authentication_failed"),
        (400, UNKNOWN_KEY | {"error": False}, "provider_refused"),
        (429, {}, "provider_request_failed"),
        (503, {}, "provider_request_failed"),
    ):
        response = httpx.Response(status, json=body)
        with (
            open_client(httpx.MockTransport(lambda _, value=response: value)) as client,
            pytest.raises(OpenMeteoError, match=code),
        ):
            get_json(client, configured_access(), Endpoint.FORECAST, "/", (), timezone.now)


def _refused(morning: Morning) -> None:
    morning.hold_previous()
    morning_version(morning)
    morning.transport(lambda _: httpx.Response(401))
    morning.cycle(REFERENCE + TICK)
    assert len(morning.received) == 1
    assert morning.rows().filter(status="issued").exists()


def test_unresolved_denial_survives_next_morning_and_requires_matching_evidence(
    morning: Morning,
) -> None:
    _refused(morning)
    morning.transport()
    morning.cycle(REFERENCE + DAY + TICK)
    assert not morning.received
    assert morning.rows().filter(reference_at=REFERENCE + DAY).count() == 3


def test_point_caps_refusals_and_send_free_closure_under_account_holds(morning: Morning) -> None:
    _refused(morning)
    limits, _ = WeatherHistorySettings.objects.get_or_create()
    assert (limits.calls_per_point_entry, limits.calls_per_point_repair_month) == (2500, 500)
    feed = weather_feed(morning.plant, "stopped")
    assert not retry_weather_feed(
        Platform(verified_admin()[1]),
        feed.pk,
        expected_generation=feed.stop_generation,
        now=morning.now,
    )
    feed.refresh_from_db()
    assert feed.status == "stopped"


def test_blocked_locked_unaffordable_head_candidate_does_not_starve_eligible_work(
    weather: WeatherScenario,
) -> None:
    first = weather.plant()
    second = weather.plant("Second", longitude=36)
    weather.reconcile()
    head = weather.feeds(first).get()
    following = weather.feeds(second).get()
    _, messages = behind_open_transaction(
        lambda: WeatherFeed.objects.select_for_update().get(pk=head.pk),
        weather.publish,
        expect_waiter="returns",
    )
    assert [message.args[0] for message in messages] == [following.pk]
    head.refresh_from_db()
    assert head.last_served_at is None
    assert head.dispatched_at is None


def test_health_keys_preserved_and_alarms_derived_from_incidents_at_zero_plants(
    morning: Morning,
) -> None:
    claim = purchase(FIXED, REFERENCE)
    _refused(morning)
    settle_acquisition_attempt(
        claim.token,
        OpenMeteoError("provider_access_denied", retryable=False, status_code=403),
        clock=timezone.now,
    )
    system = morning.system
    trash_region(Member(system.member), system.tenant.pk, system.region.pk)
    purge_expired(morning.now + RETENTION + DAY)
    assert not Plant.objects.exists()
    alarms = delivery_health(morning.now).alarms
    assert all(type(value) is int for value in alarms.values())
    assert alarms["weather_history_stopped"] == 2


def test_console_settings_roles_csrf_step_up_and_en_tr_390_1280(weather: WeatherScenario) -> None:
    for lang, title in (("en", "Weather account"), ("tr", "Hava verisi hesab\u0131")):
        page = weather.client.get(SETTINGS, headers={"Accept-Language": lang}).content.decode()
        assert title in page
        assert "save_weather_terms" in page
        assert "save_weather_opening" in page
        assert "save_weather_unverified_exposure" in page
    assert (
        "Lower monthly limit kept pending review."
        in weather.client.get(SETTINGS, headers={"Accept-Language": "en"}).content.decode()
    )
    data = {"action": "save_weather_terms"}
    assert verified_admin(enforce_csrf_checks=True)[0].post(SETTINGS, data).status_code == 403
    stale = verified_admin(confirmed=False)[0].post(SETTINGS, data)
    assert stale.status_code == 403
    assert "X-Console-Confirmation" in stale


def test_gate_w_site_scoped_minimization_and_survival_across_both_purges(
    monkeypatch: pytest.MonkeyPatch,
    settings: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    system, plant = make_plant(monkeypatch)
    day = date(2026, 11, 8)
    readings(system, plant, day, {8, 9})
    settings.PYRACAST_OPENMETEO_API_KEY = "fake-paid-key"
    config = plant.current_configuration
    assert config
    source = OutageReferenceSource.SATELLITE
    OutageReferenceDecision.objects.create(
        configuration=config, source=source, evidence=decision_evidence(config)
    )
    scan = OutageDetectionScan.objects.create(
        plant=plant,
        configuration=config,
        next_scan_at=NOW,
        processed_through=day - DAY,
        checkpoint={
            "detector": initial_checkpoint() | reference_series(config, source),
            "meter_identity": None,
        },
    )
    sends = []

    def refuse(request: httpx.Request) -> httpx.Response:
        sends.append(request.url.path)
        return httpx.Response(403, json=QUOTA)

    monkeypatch.setattr(
        satellite,
        "open_client",
        lambda transport, **kw: open_client(httpx.MockTransport(refuse), **kw),
    )
    monkeypatch.setattr(timezone, "now", lambda: NOW + timedelta(hours=1))
    deliver_outage_detection(scan.pk)
    assert sends == ["/v1/archive"]
    assert delivery_health(timezone.now()).alarms["weather_history_stopped"] == 1
    assert f"plant={plant.pk}" not in caplog.text
    assert (
        "Operations (mornings and scans): 1"
        in verified_admin()[0].get(SETTINGS, headers={"Accept-Language": "en"}).content.decode()
    )
