from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import uuid4

import httpx
import pytest
from django.contrib.admin.models import LogEntry
from django.core.exceptions import ValidationError
from django.db import connection, transaction
from django.urls import reverse
from django.utils import timezone

from pyracast.accounts.authorization import Platform
from pyracast.hosted_weather.capacity import (
    admission,
    free_window_usage,
    history_guard,
    item_spec,
    lock_service,
    weather_credential_condition,
)
from pyracast.hosted_weather.incidents import observe_exchange
from pyracast.hosted_weather.models import (
    AttemptBuyer,
    AttemptOutcome,
    AttemptStatus,
    HostedRun,
    HostedRunRecheck,
    MorningOpportunity,
    Usage,
    WeatherArchiveFloor,
    WeatherFeed,
    WeatherIncident,
    WeatherPointSpend,
    WeatherPurchaseAttempt,
    WeatherReceipt,
    WeatherService,
    WeatherTerms,
    WeatherUsage,
)
from pyracast.hosted_weather.rechecks import _faulty_gap
from pyracast.hosted_weather.roads import (
    HISTORY_ENDPOINT,
    next_open_road,
    open_road,
    primary_road,
    weather_refusal,
)
from pyracast.method_forecasts import access_probe, morning_store
from pyracast.method_forecasts.access_probe import deliver_access_probe, dispatch_access_probe
from pyracast.method_forecasts.background_admission import Resource, free_places, weather_allowed
from pyracast.method_forecasts.fetching import Fetches
from pyracast.method_forecasts.management.commands.rehearse_weather_feeds import rehearsal
from pyracast.method_forecasts.morning_opportunities import deliver_morning_opportunity
from pyracast.method_forecasts.morning_schedule import schedule_morning_opportunities
from pyracast.method_forecasts.weather_accounts import set_paid_weather_in_use
from pyracast.method_forecasts.weather_extension_budget import (
    extension_turn_available,
    history_remaining_room,
)
from pyracast.method_forecasts.weather_extension_preview import initial_requests
from pyracast.method_forecasts.weather_feeds import ensure_weather_feed
from pyracast.method_forecasts.weather_history_operations import (
    record_weather_archive_floor,
    set_weather_history_limits,
)
from pyracast.method_forecasts.weather_history_progress import (
    history_budget,
    weather_counts,
    weather_history_progress,
)
from pyracast.method_forecasts.weather_history_reconcile import reconcile_weather_feeds
from pyracast.method_forecasts.weather_history_spending import background_allowance
from pyracast.method_forecasts.weather_requests import fetch_outage_light
from pyracast.openmeteo.access import Mode, Road, access_for, configured_access
from pyracast.openmeteo.client import (
    Endpoint,
    ExchangeKind,
    ExchangeOutcome,
    OpenMeteoError,
    open_client,
)
from pyracast.openmeteo.public_store.child import NOT_READY
from pyracast.openmeteo.satellite import SatelliteRequest
from pyracast.openmeteo.series import (
    Missing,
    Model,
    ModelSeries,
    Point,
    Variable,
)
from pyracast.plants.approval import declarations
from pyracast.plants.models import PlantMethodFacts
from pyracast.weather_centres import collection
from pyracast.weather_centres.models import CentreRun
from pyracast.weather_centres.reading import paid_clouds, weathernext
from pyracast.weather_centres.runs import Source, cloud_run, weathernext_runs
from tests.support.admin_setup import form_fields
from tests.support.api import expired_admin, verified_admin
from tests.support.concurrency import behind_open_transaction
from tests.support.method_issues import open_point_feed
from tests.support.morning import (
    DAY,
    HOUR,
    REFERENCE,
    TICK,
    WINDOW,
    Morning,
    morning_version,
)
from tests.support.morning import morning as morning
from tests.support.morning import weather as morning_answer
from tests.support.openmeteo import DEMO_KEY
from tests.support.satellite import satellite_provider, steady
from tests.support.weather_accounts import deny_access
from tests.support.weather_centres import deliver as deliver_centre
from tests.support.weather_centres import live_point_feed, paid_cloud_answer
from tests.support.weather_loads import (
    ANNUAL_FLOOR,
    AS_OF,
    ENTRY_START,
    MIDNIGHT_MODELS,
    SECOND,
    WeatherKey,
    WeatherScenario,
    midnight,
    missing_keys,
    new_load,
    weather_answer,
    weather_feed,
)
from tests.support.weather_loads import weather as weather
from tests.support.weather_roads import STORE, weather_roads
from tests.support.weathernext import FREE_HOST as WEATHERNEXT_FREE_HOST
from tests.support.weathernext import HOST as WEATHERNEXT_PAID_HOST
from tests.support.weathernext import (
    WeatherNextService,
    note_of,
)
from tests.support.weathernext import serve as serve_weathernext

pytestmark = pytest.mark.django_db(transaction=True)
SETTINGS = reverse("admin:workspace_settings")
CLOUD_DAY = date(2026, 12, 1)
CLOUD_NOW = datetime(2026, 12, 1, 12, tzinfo=UTC)
A, B = (39.0, 41.0), (41.0, 39.0)
DAWN_RUN = weathernext_runs(date(2026, 12, 26))[0]
DAWN = datetime(2026, 12, 25, 4, 10, tzinfo=UTC)


class _MissingCentreStore:
    def __call__(self, *_args: object, **_kwargs: object) -> Any:
        raise OpenMeteoError(NOT_READY, retryable=True)


def _switch_paid(in_use: bool, *, user: Any | None = None) -> None:
    actor = user or verified_admin()[1]
    paid = WeatherService.objects.get(mode="paid")
    set_paid_weather_in_use(Platform(actor), expected_revision=paid.revision, in_use=in_use)


_STORED_RUN_FIELDS = (
    "model",
    "kind",
    "first_hour",
    "mode",
    "evidence__contract_sha256",
    "ghi",
    "dni",
    "dhi",
    "temperature_2m",
    "wind_speed_10m",
)


def _run_morning_snapshot(morning: Morning) -> list[tuple[Any, ...]]:
    morning_version(morning)
    morning.transport(morning_answer)
    for at in WINDOW:
        morning.cycle(at + TICK)
    return list(
        HostedRun.objects.order_by("model", "kind", "first_hour").values_list(*_STORED_RUN_FIELDS)
    )


def test_morning_with_paid_road_off_stores_identical_runs_to_paid_on(
    morning: Morning, monkeypatch: pytest.MonkeyPatch, settings: Any
) -> None:
    from pyracast.plants.models import PlantConfiguration
    from pyracast.regions.models import Region
    from tests.support.method_issues import enroll, neutral_plant
    from tests.support.morning import _scenario

    on_runs = _run_morning_snapshot(morning)
    assert on_runs
    assert {r.url.host.startswith("customer-") for r in morning.received} == {True}

    # Run the exact same morning on a second plant/point with the paid road switched off and no key.
    from allauth.account.models import EmailAddress

    from pyracast.accounts.authorization import Member
    from pyracast.notifications.operations import configure_reminders
    from tests.support.notifications import member_set

    system, plant = neutral_plant(monkeypatch, label="off")
    Region.objects.filter(pk=system.region.pk).update(longitude=Decimal("35.05"))
    PlantConfiguration.objects.filter(plant=plant).update(longitude=Decimal("35.05"))
    system.region.refresh_from_db()
    plant.refresh_from_db()
    facts = enroll(system, plant, monkeypatch, at=REFERENCE - 4 * DAY)
    system.member.email = "forecast-off@example.com"
    system.member.save(update_fields=("email",))
    EmailAddress.objects.create(
        user=system.member, email=system.member.email, primary=True, verified=True
    )
    configure_reminders(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        expected_member_set=member_set(system.tenant.pk),
        language="en",
        enabled=True,
        recipients=["forecast-off@example.com"],
        now=REFERENCE - 4 * DAY,
    )
    second = _scenario(monkeypatch, settings, system, plant, facts)
    _switch_paid(False)
    settings.DEBUG = False
    settings.PYRACAST_OPENMETEO_API_KEY = ""
    morning_version(second)
    second.transport(morning_answer)
    for at in WINDOW:
        second.cycle(at + TICK)
    off_runs = list(
        HostedRun.objects.filter(longitude=Decimal("35.05"))
        .order_by("model", "kind", "first_hour")
        .values_list(*_STORED_RUN_FIELDS)
    )
    assert off_runs == on_runs
    assert all(not r.url.host.startswith("customer-") for r in second.received)
    assert all("apikey" not in r.url.params for r in second.received)
    assert set(
        WeatherReceipt.objects.filter(service__mode="free").values_list("status", flat=True)
    ) == {"settled"}


def test_console_paid_road_switch_passkey_key_requirement_audit_and_free_view(
    weather: WeatherScenario, settings: Any
) -> None:
    scenario = weather
    settings.PYRACAST_OPENMETEO_API_KEY = DEMO_KEY
    page_on = scenario.client.get(SETTINGS, headers={"Accept-Language": "en"}).content.decode()
    assert page_on.index('id="paid-weather"') < page_on.index('id="weather-history"')
    assert '<h2 id="paid-weather-title">Paid weather service</h2>' in page_on
    assert '<span class="badge badge--healthy">On</span>' in page_on
    assert "Switch paid service off" in page_on
    assert "Confirm switching off" in page_on
    assert "Usage details" in page_on
    assert "PYRACAST_OPENMETEO_API_KEY" not in page_on
    assert "save_weather_terms" in page_on

    page_on_tr = scenario.client.get(SETTINGS, headers={"Accept-Language": "tr"}).content.decode()
    assert '<h2 id="paid-weather-title">Ücretli hava servisi</h2>' in page_on_tr
    assert '<span class="badge badge--healthy">A\u00e7\u0131k</span>' in page_on_tr
    assert "\u00dccretli servisi kapat" in page_on_tr
    assert "Kapatmay\u0131 onayla" in page_on_tr
    assert "Kullan\u0131m ayr\u0131nt\u0131lar\u0131" in page_on_tr
    assert "PYRACAST_OPENMETEO_API_KEY" not in page_on_tr

    payload = form_fields(page_on.encode(), "set_paid_weather_road") | {
        "action": "set_paid_weather_road"
    }
    assert verified_admin(enforce_csrf_checks=True)[0].post(SETTINGS, payload).status_code == 403
    stale_auth = expired_admin()[0].post(SETTINGS, payload)
    assert stale_auth.status_code == 403
    assert "X-Console-Confirmation" in stale_auth

    response = scenario.client.post(SETTINGS, payload)
    assert response.status_code == 302
    paid = WeatherService.objects.get(mode="paid")
    assert paid.in_use is False
    assert paid.in_use_changed_at is not None
    assert LogEntry.objects.filter(change_message="Paid weather road switched off.").exists()

    # Stale revision is rejected; matching state is a no-op without extra audit records.
    with pytest.raises(ValidationError):
        set_paid_weather_in_use(
            Platform(scenario.admin), expected_revision=paid.revision - 1, in_use=True
        )
    rev_before = paid.revision
    set_paid_weather_in_use(Platform(scenario.admin), expected_revision=rev_before, in_use=False)
    paid.refresh_from_db()
    assert paid.revision == rev_before

    # Seed free usage to verify free limits & usage render in Settings.
    free = WeatherService.objects.get(mode="free")
    WeatherUsage.objects.create(
        service=free, utc_date=AS_OF.date(), usage_class=Usage.ENTRY, calls=12, billed_weight=12
    )
    settings.PYRACAST_OPENMETEO_API_KEY = ""
    page_off = scenario.client.get(SETTINGS, headers={"Accept-Language": "en"}).content.decode()
    assert '<span class="badge badge--not-configured">Off</span>' in page_off
    assert "Since " in page_off
    assert "Free service limits" in page_off
    assert "limit 480 mornings / 384 history" in page_off
    assert (
        "No paid weather service key is configured. Once a key is added, you can switch it on here."
        in page_off
    )
    assert "PYRACAST_OPENMETEO_API_KEY" not in page_off
    assert "Monthly history weight" not in page_off
    assert "save_weather_terms" not in page_off

    page_off_tr = scenario.client.get(SETTINGS, headers={"Accept-Language": "tr"}).content.decode()
    assert '<span class="badge badge--not-configured">Kapal\u0131</span>' in page_off_tr
    assert (
        "\u00dccretli hava servisi anahtar\u0131 tan\u0131ml\u0131 de\u011fil. "
        "Anahtar eklenince buradan a\u00e7abilirsiniz." in page_off_tr
    )
    assert "PYRACAST_OPENMETEO_API_KEY" not in page_off_tr
    assert "Kullan\u0131m ayr\u0131nt\u0131lar\u0131" in page_off_tr
    assert "a\u011f\u0131rl\u0131k" not in page_off_tr
    assert "\u00e7a\u011fr\u0131" not in page_off_tr
    assert "i\u015fletim" not in page_off_tr

    # Cannot switch on without a key (neither directly nor via POST).
    no_key_post = scenario.client.post(
        SETTINGS,
        {
            "action": "set_paid_weather_road",
            "expected_revision": str(paid.revision),
            "in_use": "on",
        },
    )
    assert no_key_post.status_code == 302
    assert WeatherService.objects.get(mode="paid").in_use is False

    # Invalid key also blocks switching on.
    settings.PYRACAST_OPENMETEO_API_KEY = "bad key"
    with pytest.raises(ValidationError):
        set_paid_weather_in_use(
            Platform(scenario.admin), expected_revision=paid.revision, in_use=True
        )

    # With a valid key, switching back on succeeds and writes an audit record.
    settings.PYRACAST_OPENMETEO_API_KEY = DEMO_KEY
    page_ready = scenario.client.get(SETTINGS, headers={"Accept-Language": "en"}).content.decode()
    on_payload = form_fields(page_ready.encode(), "set_paid_weather_road") | {
        "action": "set_paid_weather_road"
    }
    assert scenario.client.post(SETTINGS, on_payload).status_code == 302
    assert WeatherService.objects.get(mode="paid").in_use is True
    assert LogEntry.objects.filter(change_message="Paid weather road switched on.").exists()


def test_switched_off_mid_purchase_refunds_paid_claim_and_serves_on_free_without_incident(
    morning: Morning, monkeypatch: pytest.MonkeyPatch
) -> None:
    morning_version(morning)
    morning.transport(morning_answer)
    original_arm = Fetches._arm
    switched = False

    def switch_before_arm(self: Fetches, *args: Any, **kwargs: Any) -> Any:
        nonlocal switched
        if not switched and self.road.road == Road.PAID:
            switched = True
            _switch_paid(False)
        return original_arm(self, *args, **kwargs)

    monkeypatch.setattr(Fetches, "_arm", switch_before_arm)
    morning.cycle(WINDOW[0] + TICK)

    assert switched
    assert all(not r.url.host.startswith("customer-") for r in morning.received)
    cancelled = WeatherReceipt.objects.filter(service__mode="paid")
    assert cancelled.exists()
    assert set(cancelled.values_list("status", "charge_refunded")) == {
        (AttemptStatus.CANCELLED_UNSENT, True)
    }
    assert WeatherReceipt.objects.filter(service__mode="free", status="settled").exists()
    assert not WeatherIncident.objects.exists()

    # An in-flight paid exchange settling with 401/403 after switch-off opens no incident.
    paid = WeatherService.objects.get(mode="paid")
    receipt = cancelled.first()
    assert receipt is not None
    observe_exchange(
        paid,
        receipt,
        ExchangeOutcome(401, error_code="provider_authentication_failed"),
        morning.now,
        None,
    )
    assert not WeatherIncident.objects.exists()


def test_switched_on_again_with_old_incidents_reengages_alarms_and_probes(
    morning: Morning,
) -> None:
    morning_version(morning)
    morning.transport(morning_answer)
    morning.cycle(WINDOW[0] + TICK)
    deny_access(morning.now)
    assert weather_counts({}, morning.now)["weather_history_stopped"] == 1

    # Switching paid off silences paid alarms, hides paid incidents, and stops paid probes.
    _switch_paid(False)
    assert weather_counts({}, morning.now)["weather_history_stopped"] == 0
    assert weather_counts({}, morning.now)["weather_without_access"] == 0
    assert open_road(Mode.PAID, HISTORY_ENDPOINT, morning.now) == Road.FREE

    sent_probes: list[int] = []

    class FakeActor:
        broker = None

        def send(self, pk: int) -> None:
            sent_probes.append(pk)

    later = morning.now + 2 * HOUR
    assert dispatch_access_probe(FakeActor(), now=later) == 0  # type: ignore[arg-type]
    morning.received.clear()
    deliver_access_probe(WeatherService.objects.get(mode="paid").pk)
    assert not morning.received

    # Switching paid back on immediately restores the old open incident's alarm, UI step, and probe.
    _switch_paid(True)
    assert weather_counts({}, later)["weather_history_stopped"] == 1
    assert dispatch_access_probe(FakeActor(), now=later) == 1  # type: ignore[arg-type]
    assert sent_probes == [WeatherService.objects.get(mode="paid").pk]
    client, _ = verified_admin()
    page = client.get(SETTINGS, headers={"Accept-Language": "en"}).content.decode()
    assert "Check the payment or the key." in page


def test_processing_slots_drop_from_two_to_one_when_paid_road_is_off(settings: Any) -> None:
    settings.PYRACAST_OPENMETEO_API_KEY = DEMO_KEY
    assert free_places(AS_OF, Resource.WEATHER) == 2
    _switch_paid(False)
    assert free_places(AS_OF, Resource.WEATHER) == 1


def test_free_road_guards_bind_slots_monthly_limit_turns_and_alarms(
    weather: WeatherScenario, settings: Any
) -> None:
    scenario = weather
    settings.PYRACAST_OPENMETEO_API_KEY = DEMO_KEY
    _switch_paid(False)
    assert primary_road(Mode.PAID) == Road.FREE

    free = WeatherService.objects.select_related("active_terms").get(mode="free")
    assert free.active_terms is not None
    assert history_guard(free.active_terms) == 198400
    assert history_remaining_room(free, AS_OF) > 0
    # Guard handles terms without monthly or daily limits cleanly.
    blank_terms = WeatherTerms(service=free, version=99, reset_kind="fixed_window")
    assert history_guard(blank_terms) == 0
    free.active_terms = blank_terms
    assert history_remaining_room(free, AS_OF) == 0
    free.refresh_from_db()

    # Settings monthly limit validates against free road's guard and counts free usage.
    budget = history_budget(AS_OF)
    set_weather_history_limits(
        Platform(scenario.admin),
        50,
        50,
        50,
        expected=(
            budget.calls_per_point_entry,
            budget.calls_per_point_repair_month,
            budget.calls_per_month,
        ),
    )
    WeatherUsage.objects.create(
        service=free, utc_date=AS_OF.date(), usage_class=Usage.ENTRY, calls=50, billed_weight=50
    )
    assert history_budget(AS_OF).calls_used == 50
    assert history_budget(AS_OF).remaining == 0

    # Admission on free enforces monthly_limit when history calls reach guard.
    access = configured_access().by(Road.FREE)
    assert admission(free, access, item_spec("single_run"), Usage.ENTRY, AS_OF) == "monthly_limit"
    assert not extension_turn_available(AS_OF)

    # Preview on free does not falsely treat free as protected-fifth rolling.
    WeatherUsage.objects.filter(service=free).delete()
    plant = scenario.plant()
    estimate = initial_requests(declarations(plant.region_id), AS_OF)
    assert estimate is not None
    assert not estimate.rolling
    assert not estimate.protected

    # Rehearsal ignores paid incidents and checks free terms cleanly.
    deny_access(AS_OF)
    report: dict[str, Any] = rehearsal(AS_OF)
    assert "open weather incidents" not in report["stops"]
    assert "missing monthly allowance" not in report["stops"]
    assert "no operational capacity" not in report["stops"]

    # Free refusal triggers alarms, Settings FREE_RESTORE, and a probe without a paid key.
    WeatherIncident.objects.create(
        service=free,
        kind="unknown_denial",
        scope="account",
        scope_key="account",
        generation=1,
        opened_at=AS_OF,
        last_observed_at=AS_OF,
        credential_generation=free.credential_generation,
    )
    assert weather_refusal(Mode.PAID) == "provider_access_denied"
    counts = weather_counts({}, AS_OF)
    assert counts["weather_history_stopped"] == 1
    assert counts["weather_without_access"] == 1
    assert weather_history_progress(plant, AS_OF).state == "stopped"

    settings.DEBUG = False
    settings.PYRACAST_OPENMETEO_API_KEY = ""
    page = scenario.client.get(SETTINGS, headers={"Accept-Language": "en"}).content.decode()
    assert "Check the free host access." in page

    # Edge cases: invalid key, missing key, unused roads, missing service row.
    paid = WeatherService.objects.get(mode="paid")
    assert weather_credential_condition(paid) == ""
    WeatherService.objects.filter(mode="paid").update(in_use=True)
    paid.refresh_from_db()
    assert weather_credential_condition(paid) == "paid_mode_required"
    missing_page = scenario.client.get(SETTINGS, headers={"Accept-Language": "en"}).content.decode()
    assert "Add the paid weather service key or switch the paid service off." in missing_page
    assert "The paid weather service is on, but its key is missing." in missing_page
    assert "PYRACAST_OPENMETEO_API_KEY" not in missing_page
    assert (
        admission(
            paid,
            access_for("", production=True).by(Road.PAID),
            item_spec("single_run"),
            Usage.MORNING,
            AS_OF,
        )
        == "paid_mode_required"
    )
    WeatherService.objects.filter(mode="free").update(in_use=False)
    assert next_open_road(Mode.PAID, Road.PAID, HISTORY_ENDPOINT, AS_OF) is None
    settings.PYRACAST_OPENMETEO_API_KEY = "bad key"
    assert weather_credential_condition(paid) == "invalid_api_key"
    invalid_page = scenario.client.get(SETTINGS, headers={"Accept-Language": "en"}).content.decode()
    assert "The paid weather service key is invalid." in invalid_page
    assert "PYRACAST_OPENMETEO_API_KEY" not in invalid_page
    assert weather_refusal(Mode.PAID) == "invalid_api_key"
    WeatherService.objects.update(in_use=False)
    assert weather_refusal(Mode.PAID) == "road_not_in_use"
    assert open_road(Mode.PAID, HISTORY_ENDPOINT, AS_OF) == Road.PAID
    with transaction.atomic():
        assert lock_service("paid", access) is not None


def test_429_on_paid_road_falls_back_to_free_for_history_satellite_clouds_and_weathernext(
    weather: WeatherScenario,
    monkeypatch: pytest.MonkeyPatch,
    settings: Any,
) -> None:
    scenario = weather
    monkeypatch.setattr(collection, "read_apart", _MissingCentreStore())
    # 1. History 429 on paid -> free serves next turn with 0 failures.
    missing = {WeatherKey(Model.ICON_GLOBAL, midnight(ENTRY_START))}
    load = new_load(scenario, missing_keys(scenario, missing))

    def paid_429_else_ok(request: httpx.Request) -> httpx.Response:
        if request.url.host.startswith("customer-"):
            return httpx.Response(429, headers={"Retry-After": "120"})
        return weather_answer(request)

    scenario.answer = paid_429_else_ok
    scenario.slice(load.pk)
    load.refresh_from_db()
    assert (load.status, load.failures, load.next_attempt_at) == ("active", 0, None)
    scenario.slice(load.pk)
    assert [req.url.host.startswith("customer-") for _, req in scenario.requests] == [True, False]
    assert WeatherUsage.objects.filter(service__mode="free", calls=1).exists()

    # 2. Satellite 429 on paid -> free serves in same call, weight == 1.
    WeatherService.objects.filter(mode="paid").update(rate_limited_until=None)
    sat_hosts: list[str] = []
    sat_provider = satellite_provider(steady(400, 400))

    def sat_429(request: httpx.Request) -> httpx.Response:
        sat_hosts.append(request.url.host)
        if request.url.host.startswith("customer-"):
            return httpx.Response(429, headers={"Retry-After": "120"})
        return sat_provider.handler(request)  # type: ignore[return-value]

    start = AS_OF.replace(hour=0, minute=0, second=0, microsecond=0) - DAY
    light = fetch_outage_light(
        SatelliteRequest(39.0, 35.0, start, start + DAY),
        configured_access(),
        now=lambda: scenario.clock.now,
        usage=Usage.SATELLITE,
        transport=httpx.MockTransport(sat_429),
    )
    assert sat_hosts == ["customer-satellite-api.open-meteo.com", "satellite-api.open-meteo.com"]
    assert {v for hours in light.ghi_wm2.values() for v in hours} == {400}
    sat_receipts = list(WeatherReceipt.objects.filter(usage_class=Usage.SATELLITE).order_by("pk"))
    assert [r.estimated_weight for r in sat_receipts] == [Decimal(3), Decimal(1)]

    # 3. Clouds (>94d) 429 on paid -> free host serves without apikey.
    WeatherService.objects.filter(mode="paid").update(rate_limited_until=None)
    monkeypatch.setattr(timezone, "now", lambda: CLOUD_NOW)
    open_point_feed(*A, "Europe/Istanbul", CLOUD_NOW)
    open_point_feed(*B, "Europe/Istanbul", CLOUD_NOW)
    run = cloud_run(CLOUD_DAY - timedelta(days=1))
    cloud_hosts: list[tuple[str, bool]] = []

    def clouds_429(request: httpx.Request) -> httpx.Response:
        cloud_hosts.append((request.url.host, "apikey" in request.url.params))
        if request.url.host.startswith("customer-"):
            return httpx.Response(429, headers={"Retry-After": "120"})
        asked = [
            (float(lat), float(lon))
            for lat, lon in zip(
                request.url.params["latitude"].split(","),
                request.url.params["longitude"].split(","),
                strict=True,
            )
        ]
        return paid_cloud_answer(run, asked)

    monkeypatch.setattr(
        paid_clouds,
        "open_client",
        lambda _, **hooks: open_client(httpx.MockTransport(clouds_429), **hooks),
    )
    deliver_centre(run)
    assert cloud_hosts == [
        ("customer-single-runs-api.open-meteo.com", True),
        ("single-runs-api.open-meteo.com", False),
    ]
    assert CentreRun.objects.filter(source=Source.CLOUD_LAYERS, gap="").count() == 1
    assert WeatherReceipt.objects.filter(service__mode="free", outcome="success").exists()

    # 4. WeatherNext reserve 429 on paid -> free ensemble host serves without apikey.
    WeatherService.objects.filter(mode="paid").update(rate_limited_until=None)
    monkeypatch.setattr(timezone, "now", lambda: DAWN)
    WeatherFeed.objects.all().delete()
    live_point_feed(39.05, 35.05, "Europe/Istanbul", DAWN)
    wn = serve_weathernext(monkeypatch, WeatherNextService([note_of(DAWN_RUN)]))
    original_call = wn.__call__

    def wn_429(request: httpx.Request) -> httpx.Response:
        if request.url.host == WEATHERNEXT_PAID_HOST:
            wn.requests.append(request)
            return httpx.Response(429, headers={"Retry-After": "120"})
        return original_call(request)

    monkeypatch.setattr(
        weathernext,
        "open_client",
        lambda _, **hooks: open_client(httpx.MockTransport(wn_429), **hooks),
    )
    deliver_centre(DAWN_RUN)
    assert [r.url.host for r in wn.requests] == [
        WEATHERNEXT_PAID_HOST,
        WEATHERNEXT_FREE_HOST,
        WEATHERNEXT_FREE_HOST,
        WEATHERNEXT_FREE_HOST,
    ]
    assert all("apikey" not in r.url.params for r in wn.requests[1:])
    assert CentreRun.objects.filter(source=Source.WEATHERNEXT, gap="").count() == 1


def test_extension_429_on_paid_road_releases_without_failure_so_free_serves(
    weather: WeatherScenario,
) -> None:
    scenario = weather
    plant = scenario.plant()
    feed = weather_feed(
        plant,
        recent_entry_complete_at=AS_OF,
        entry_complete_at=AS_OF,
        next_work_at=AS_OF + DAY,
    )
    PlantMethodFacts.objects.create(
        plant=plant,
        revision=PlantMethodFacts.objects.filter(plant=plant).count() + 1,
        altitude_m=1000,
        latitude=plant.region.latitude,
        longitude=plant.region.longitude,
        history_from=ANNUAL_FLOOR - 2 * DAY,
        recorded_at=AS_OF,
        actor=scenario.admin,
        reason="Verified earlier records",
    )
    for model in MIDNIGHT_MODELS:
        floor, _ = WeatherArchiveFloor.objects.get_or_create(
            mode="paid", model=model, kind="fixed_24h"
        )
        record_weather_archive_floor(
            Platform(scenario.admin),
            "paid",
            model,
            "fixed_24h",
            date(2025, 1, 1),
            "archive_audit",
            "verified-archive",
            expected_revision=floor.revision,
            now=AS_OF,
        )
    scenario.reconcile()

    def paid_429_else_ok(request: httpx.Request) -> httpx.Response:
        if request.url.host.startswith("customer-"):
            return httpx.Response(429, headers={"Retry-After": "120"})
        return weather_answer(request)

    scenario.answer = paid_429_else_ok
    scenario.slice(feed.pk)
    spend = WeatherPointSpend.objects.get()
    assert (spend.extension_failures, spend.extension_next_attempt_at) == (0, None)
    scenario.slice(feed.pk)
    assert any(not req.url.host.startswith("customer-") for _, req in scenario.requests)


def test_free_probe_reopens_free_road_in_production_without_paid_key(
    morning: Morning, settings: Any
) -> None:
    morning_version(morning)
    _switch_paid(False)
    settings.DEBUG = False
    settings.PYRACAST_OPENMETEO_API_KEY = ""
    morning.transport(morning_answer)
    morning.cycle(WINDOW[0] + TICK)

    free = WeatherService.objects.get(mode="free")
    WeatherIncident.objects.create(
        service=free,
        kind="unknown_denial",
        scope="account",
        scope_key="account",
        generation=1,
        opened_at=morning.now,
        last_observed_at=morning.now,
        credential_generation=free.credential_generation,
    )
    later = morning.now + 2 * HOUR
    morning.now = later

    dispatched: list[int] = []

    class FakeActor:
        broker = None

        def send(self, pk: int) -> None:
            dispatched.append(pk)

    assert dispatch_access_probe(FakeActor(), now=later) == 1  # type: ignore[arg-type]
    assert dispatched == [free.pk]
    morning.received.clear()
    deliver_access_probe(free.pk)
    assert len(morning.received) == 1
    assert not morning.received[0].url.host.startswith("customer-")
    assert not WeatherIncident.objects.filter(service=free, status="open").exists()
    # Paid probe does not run in production without a key even if paid is on.
    WeatherService.objects.filter(mode="paid").update(in_use=True)
    deny_access(later)
    morning.received.clear()
    deliver_access_probe(WeatherService.objects.get(mode="paid").pk)
    assert not morning.received
    assert access_probe is not None


def test_history_turn_stays_on_paid_when_free_hits_monthly_limit(
    weather: WeatherScenario,
) -> None:
    missing = {WeatherKey(Model.ICON_GLOBAL, midnight(ENTRY_START))}
    load = new_load(weather, missing_keys(weather, missing))

    def timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timeout", request=request)

    weather.answer = timeout
    weather.slice(load.pk)
    weather.clock.advance(HOUR)
    weather.reconcile()
    free = WeatherService.objects.select_related("active_terms").get(mode="free")
    assert free.active_terms is not None
    limit = history_guard(free.active_terms)
    WeatherUsage.objects.create(
        service=free,
        utc_date=weather.clock.now.date(),
        usage_class=Usage.ENTRY,
        calls=limit,
        billed_weight=limit,
    )
    weather.answer = weather_answer
    weather.slice(load.pk)
    assert [req.url.host.startswith("customer-") for _, req in weather.requests] == [True, True]


def test_the_database_starts_free_satellite_charges_as_an_empty_list() -> None:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT column_default FROM information_schema.columns "
            "WHERE table_name = %s AND column_name = 'free_satellite_charges'",
            [WeatherService._meta.db_table],
        )
        assert cursor.fetchone() == ("'[]'::jsonb",)


def test_free_satellite_charges_count_for_full_rolling_windows_and_prune_after_24h(
    weather: WeatherScenario,
) -> None:
    _switch_paid(False, user=weather.admin)
    start = datetime(2026, 11, 10, 23, 59, 30, tzinfo=UTC)
    weather.clock.now = start
    sat_provider = satellite_provider(steady(400, 400))

    def reported_two(request: httpx.Request) -> httpx.Response:
        response = sat_provider.handler(request)
        assert isinstance(response, httpx.Response)
        response.headers["X-RateLimit-Cost"] = "2"
        return response

    day_start = datetime(2026, 11, 9, 0, 0, tzinfo=UTC)
    fetch_outage_light(
        SatelliteRequest(39.0, 35.0, day_start, day_start + DAY),
        configured_access(),
        now=lambda: weather.clock.now,
        usage=Usage.SATELLITE,
        transport=httpx.MockTransport(reported_two),
    )
    free = WeatherService.objects.select_related("active_terms").get(mode="free")
    assert free.active_terms is not None
    # Across UTC midnight (40s later): still counts in minute, hour and day windows.
    at_40s = start + timedelta(seconds=40)
    assert dict(
        (name, used) for name, used, _ in free_window_usage(free, free.active_terms, at_40s)
    ) == {"minute": Decimal(2), "hour": Decimal(2), "day": Decimal(2)}
    # After 61s: leaves minute window, stays in hour and day.
    at_61s = start + timedelta(seconds=61)
    assert dict(
        (name, used) for name, used, _ in free_window_usage(free, free.active_terms, at_61s)
    ) == {"minute": Decimal(0), "hour": Decimal(2), "day": Decimal(2)}
    # After 61m: leaves hour window, stays in day.
    at_61m = start + timedelta(minutes=61)
    assert dict(
        (name, used) for name, used, _ in free_window_usage(free, free.active_terms, at_61m)
    ) == {"minute": Decimal(0), "hour": Decimal(0), "day": Decimal(2)}
    # After 24h + 1s: reconcile prunes stale charges leaving zero timestamps in DB.
    after_day = start + DAY + SECOND
    weather.clock.now = after_day
    reconcile_weather_feeds(after_day)
    free.refresh_from_db()
    assert free.free_satellite_charges == []


def _fake_store_series(item: Any, point: Point, *, hole_offset: int | None = None) -> ModelSeries:
    from dataclasses import replace

    from pyracast.hosted_weather import fetching as hw_fetching

    series = hw_fetching.fetch_history_item(
        item,
        configured_access().by(Road.FREE),
        point,
        now=lambda: AS_OF,
        transport=httpx.MockTransport(weather_answer),
    )
    if hole_offset is None:
        return series
    hours = list(series.hours)
    target = hours[hole_offset]
    hours[hole_offset] = replace(
        target, values={**target.values, Variable.SHORTWAVE_RADIATION: None}
    )
    return replace(
        series,
        hours=tuple(hours),
        missing=(*series.missing, Missing(Variable.SHORTWAVE_RADIATION, target.start)),
    )


def test_partial_store_run_with_daylight_hole_falls_back_to_free_host(
    weather: WeatherScenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyracast.hosted_weather import fetching as hw_fetching

    key = WeatherKey(Model.ICON_GLOBAL, midnight(AS_OF.date() - 2 * DAY))
    load = new_load(weather, missing_keys(weather, {key}))
    _switch_paid(False, user=weather.admin)
    store_calls = 0

    def partial_store(item: Any, access: Any, point: Point, **kwargs: Any) -> ModelSeries:
        nonlocal store_calls
        if access.road == Road.STORE:
            store_calls += 1
            if kwargs.get("before_send"):
                kwargs["before_send"]()
            return _fake_store_series(item, point, hole_offset=10)
        return hw_fetching.fetch_history_item(item, access, point, **kwargs)

    from pyracast.method_forecasts import weather_history_delivery

    monkeypatch.setattr(weather_history_delivery, "fetch_history_item", partial_store)
    weather.slice(load.pk)
    assert store_calls == 1
    assert len(weather.requests) == 1
    assert not weather.requests[0][1].url.host.startswith("customer-")
    stored = HostedRun.objects.get(model=Model.ICON_GLOBAL, first_hour=key.first_hour)
    assert stored.ghi[10] is not None

    from dataclasses import replace

    from pyracast.hosted_weather.plan import HistoryItem
    from pyracast.hosted_weather.selection import complete_store_response
    from pyracast.openmeteo.series import HourWindow

    item = HistoryItem(
        Model.ICON_GLOBAL,
        "single_run",
        key.first_hour,
        HourWindow(key.first_hour, key.first_hour + 3 * DAY),
    )
    bad = _fake_store_series(item, Point(39.0, 35.0))
    bad = replace(bad, cell=replace(bad.cell, elevation_m=99999.0))
    assert not complete_store_response(Point(39.0, 35.0), item, bad)


def test_refused_cloud_request_never_becomes_permanent_gap_and_retries_cleanly(
    monkeypatch: pytest.MonkeyPatch, settings: Any
) -> None:
    now = CLOUD_NOW
    monkeypatch.setattr(timezone, "now", lambda: now)
    monkeypatch.setattr(collection, "read_apart", _MissingCentreStore())
    open_point_feed(*A, "Europe/Istanbul", now)
    run = cloud_run(CLOUD_DAY - timedelta(days=1))

    # Malformed key fails before any receipt is sent and leaves no permanent gap.
    original_key = settings.PYRACAST_OPENMETEO_API_KEY
    settings.PYRACAST_OPENMETEO_API_KEY = "bad key"
    deliver_centre(run)
    assert not CentreRun.objects.filter(source=Source.CLOUD_LAYERS).exists()
    settings.PYRACAST_OPENMETEO_API_KEY = original_key

    now = CLOUD_NOW + timedelta(hours=1)
    monkeypatch.setattr(
        paid_clouds,
        "open_client",
        lambda _, **hooks: open_client(
            httpx.MockTransport(lambda _: httpx.Response(429, headers={"Retry-After": "120"})),
            **hooks,
        ),
    )
    deliver_centre(run)
    # Refused on both paid and free: must NOT record a permanent Gap.MISSING.
    assert not CentreRun.objects.filter(source=Source.CLOUD_LAYERS).exists()

    # After cooldown expires, retry succeeds cleanly without purpose collision.
    now = CLOUD_NOW + timedelta(hours=2)
    monkeypatch.setattr(
        paid_clouds,
        "open_client",
        lambda _, **hooks: open_client(
            httpx.MockTransport(lambda _: paid_cloud_answer(run, [A])), **hooks
        ),
    )
    deliver_centre(run)
    assert CentreRun.objects.filter(source=Source.CLOUD_LAYERS, gap="").count() == 1


def test_weathernext_note_failure_after_light_does_not_rebuy_and_fallback_respects_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: DAWN)
    monkeypatch.setattr(collection, "read_apart", _MissingCentreStore())
    live_point_feed(39.05, 35.05, "Europe/Istanbul", DAWN)
    wn = serve_weathernext(monkeypatch, WeatherNextService([note_of(DAWN_RUN)]))
    original_call = wn.__call__
    paid_notes = 0

    def second_note_429(request: httpx.Request) -> httpx.Response:
        nonlocal paid_notes
        if request.url.host == WEATHERNEXT_PAID_HOST and request.url.path.endswith("/meta.json"):
            paid_notes += 1
            if paid_notes == 2:
                wn.requests.append(request)
                return httpx.Response(429, headers={"Retry-After": "120"})
        return original_call(request)

    monkeypatch.setattr(
        weathernext,
        "open_client",
        lambda _, **hooks: open_client(httpx.MockTransport(second_note_429), **hooks),
    )
    deliver_centre(DAWN_RUN)
    # Paid cooldown is recorded, and free host was NEVER asked to buy light a second time.
    assert WeatherService.objects.get(mode="paid").rate_limited_until == DAWN + timedelta(
        seconds=120
    )
    assert all(r.url.host == WEATHERNEXT_PAID_HOST for r in wn.requests)
    assert WeatherReceipt.objects.filter(exchange_kind=ExchangeKind.ENSEMBLE).count() == 1

    # With 5 prior ENSEMBLE receipts, a 6th failing on paid must NOT trigger a 7th on free.
    WeatherService.objects.filter(mode="paid").update(rate_limited_until=None)
    paid = WeatherService.objects.select_related("active_terms").get(mode="paid")
    assert paid.active_terms is not None
    purpose = f"weathernext:{DAWN_RUN.job}"
    for _ in range(collection.PAID_WEATHERNEXT_READ_LIMIT - 2):
        WeatherReceipt.objects.create(
            token=uuid4(),
            service=paid,
            terms=paid.active_terms,
            credential_generation=paid.credential_generation,
            utc_date=DAWN.date(),
            usage_class=Usage.ENTRY,
            purpose=purpose,
            endpoint=Endpoint.ENSEMBLE,
            exchange_kind=ExchangeKind.ENSEMBLE,
            status=AttemptStatus.SETTLED,
            possible_transmission=True,
            processing_released=True,
            outcome="provider_request_failed",
        )
    wn.requests.clear()

    def light_429(request: httpx.Request) -> httpx.Response:
        if request.url.host == WEATHERNEXT_PAID_HOST and not request.url.path.endswith(
            "/meta.json"
        ):
            wn.requests.append(request)
            return httpx.Response(429, headers={"Retry-After": "120"})
        return original_call(request)

    monkeypatch.setattr(
        weathernext,
        "open_client",
        lambda _, **hooks: open_client(httpx.MockTransport(light_429), **hooks),
    )
    monkeypatch.setattr(timezone, "now", lambda: DAWN + timedelta(minutes=5))
    deliver_centre(DAWN_RUN)
    assert (
        WeatherReceipt.objects.filter(
            purpose=purpose, exchange_kind=ExchangeKind.ENSEMBLE, possible_transmission=True
        ).count()
        == collection.PAID_WEATHERNEXT_READ_LIMIT
    )
    assert all(r.url.host == WEATHERNEXT_PAID_HOST for r in wn.requests)


def test_retry_after_zero_enforces_one_minute_cooldown_floor() -> None:
    now = AS_OF
    for mode in ("paid", "free"):
        service = WeatherService.objects.select_related("active_terms").get(mode=mode)
        assert service.active_terms is not None
        receipt = WeatherReceipt.objects.create(
            token=uuid4(),
            service=service,
            terms=service.active_terms,
            credential_generation=service.credential_generation,
            utc_date=now.date(),
            usage_class=Usage.MORNING,
            purpose="diagnostic",
            endpoint=Endpoint.SINGLE_RUNS,
            exchange_kind=ExchangeKind.SINGLE_RUNS,
            status=AttemptStatus.SETTLED,
            possible_transmission=True,
            processing_released=True,
        )
        observe_exchange(service, receipt, ExchangeOutcome(429, retry_after_seconds=0), now, None)
        service.refresh_from_db()
        assert service.rate_limited_until == now + timedelta(seconds=60)


def test_store_reads_run_while_free_road_is_in_cooldown_or_out_of_units(
    weather: WeatherScenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyracast.method_forecasts import weather_history_delivery

    key = WeatherKey(Model.ICON_GLOBAL, midnight(AS_OF.date() - 2 * DAY))
    load = new_load(weather, missing_keys(weather, {key}))
    _switch_paid(False, user=weather.admin)
    # Put free road in cooldown.
    WeatherService.objects.filter(mode="free").update(rate_limited_until=AS_OF + HOUR)
    assert background_allowance(AS_OF).open
    assert weather_allowed(AS_OF)
    # When store is also in cooldown, allowance closes cleanly.
    WeatherService.objects.filter(mode="store").update(rate_limited_until=AS_OF + HOUR)
    assert not background_allowance(AS_OF).open
    WeatherService.objects.filter(mode="store").update(rate_limited_until=None)
    assert weather.publish()

    # Store miss while free is in cooldown defers cleanly without touching free or counting
    # failures.
    weather.deliver(load.pk)
    load.refresh_from_db()
    assert not weather.requests
    assert (load.status, load.failures) == ("active", 0)
    assert load.next_attempt_at == AS_OF + timedelta(minutes=5)
    # Expired lease on store-only defer exits without modifying the feed.
    weather_history_delivery._defer_store_only(
        weather_history_delivery.DeliveryLease(load, uuid4()), lambda: AS_OF
    )

    # Store hit while free is in cooldown stores the run without touching free.
    load.next_attempt_at = None
    load.next_work_at = AS_OF
    load.save(update_fields=("next_attempt_at", "next_work_at"))

    def good_store(item: Any, access: Any, point: Point, **kwargs: Any) -> ModelSeries:
        assert access.road == Road.STORE
        if kwargs.get("before_send"):
            kwargs["before_send"]()
        return _fake_store_series(item, point)

    monkeypatch.setattr(weather_history_delivery, "fetch_history_item", good_store)
    weather.slice(load.pk)
    assert not weather.requests
    assert HostedRun.objects.filter(model=Model.ICON_GLOBAL, first_hour=key.first_hour).exists()


def test_morning_with_paid_off_never_locks_paid_service_row(morning: Morning) -> None:
    morning_version(morning)
    _switch_paid(False)
    morning.transport(morning_answer)
    behind_open_transaction(
        lambda: list(WeatherService.objects.select_for_update().filter(mode="paid")),
        lambda: morning.cycle(WINDOW[0] + TICK),
        expect_waiter="returns",
    )
    assert morning.received
    assert all(not r.url.host.startswith("customer-") for r in morning.received)


def test_morning_with_51_points_and_paid_off_uses_one_shared_store_read(
    morning: Morning,
) -> None:
    def _never(_request: httpx.Request) -> httpx.Response:
        raise AssertionError("paid or free host must not be asked")

    _switch_paid(False)
    with transaction.atomic():
        for idx in range(50):
            ensure_weather_feed(
                37.0 + idx * 0.05,
                29.0 + idx * 0.05,
                "Europe/Istanbul",
                REFERENCE - DAY,
            )
    schedule_morning_opportunities(REFERENCE)
    rows = list(MorningOpportunity.objects.order_by("pk"))
    assert len(rows) == 51
    real_read = weather_roads(morning, morning_answer, paid=_never, free=_never)
    batches: list[tuple[Model, int]] = []

    def spy_read(
        model: Model,
        points: Any,
        run: datetime,
        hours: int,
        seconds: float,
    ) -> list[dict[str, object]]:
        batches.append((model, len(points)))
        return real_read(model, points, run, hours, seconds)

    morning.monkeypatch.setattr(morning_store, "read_runs_apart", spy_read)
    for row in rows:
        assert deliver_morning_opportunity(row.pk)

    assert batches == [(model, 51) for model in Model]
    assert MorningOpportunity.objects.filter(all_gates_settled=True).count() == 51
    assert HostedRun.objects.filter(mode="paid", request__host=STORE).count() == 51 * len(Model)
    assert WeatherReceipt.objects.filter(
        service__mode=Road.STORE, billed_weight=0, outcome="success"
    ).count() == 51 * len(Model)
    assert not WeatherReceipt.objects.filter(service__mode__in=(Road.PAID, Road.FREE)).exists()


def test_morning_with_every_road_off_blocks_without_requests(morning: Morning) -> None:
    morning_version(morning)
    WeatherService.objects.update(in_use=False)
    morning.transport(morning_answer)
    morning.cycle(WINDOW[0] + TICK)
    assert not morning.received


def test_store_miss_does_not_count_toward_faulty_gap() -> None:
    store = WeatherService.objects.select_related("active_terms").get(mode="store")
    free = WeatherService.objects.select_related("active_terms").get(mode="free")
    assert store.active_terms is not None
    assert free.active_terms is not None
    item = HostedRunRecheck.objects.create(
        latitude=Decimal("39.00"),
        longitude=Decimal("35.00"),
        mode="paid",
        model=Model.ICON_GLOBAL,
        kind="single_run",
        first_hour=midnight(AS_OF.date() - DAY),
        contract_sha256="a" * 64,
        recorded_at=AS_OF,
    )
    store_attempt = WeatherPurchaseAttempt.objects.create(
        token=uuid4(),
        item=item,
        generation=1,
        buyer=AttemptBuyer.HISTORY,
        purpose="initial",
        target_version=1,
        debit_month=AS_OF.date().replace(day=1),
        opportunity_at=AS_OF,
        reserved_at=AS_OF - timedelta(minutes=3),
        armed_at=AS_OF - timedelta(minutes=3),
        status=AttemptStatus.SETTLED,
        outcome=AttemptOutcome.MALFORMED_RESPONSE,
        settled_at=AS_OF - timedelta(minutes=2),
        claim_expires_at=AS_OF,
    )
    WeatherReceipt.objects.create(
        token=store_attempt.token,
        service=store,
        terms=store.active_terms,
        credential_generation=store.credential_generation,
        attempt=store_attempt,
        utc_date=AS_OF.date(),
        usage_class=Usage.ENTRY,
        purpose="initial",
        endpoint=Endpoint.SINGLE_RUNS,
        exchange_kind=ExchangeKind.SINGLE_RUNS,
        status=AttemptStatus.SETTLED,
        possible_transmission=True,
        processing_released=True,
        outcome="invalid_provider_schema",
    )
    free_attempt = WeatherPurchaseAttempt.objects.create(
        token=uuid4(),
        item=item,
        generation=2,
        buyer=AttemptBuyer.HISTORY,
        purpose="initial",
        target_version=1,
        debit_month=AS_OF.date().replace(day=1),
        opportunity_at=AS_OF,
        reserved_at=AS_OF - timedelta(minutes=2),
        armed_at=AS_OF - timedelta(minutes=2),
        status=AttemptStatus.SETTLED,
        outcome=AttemptOutcome.MALFORMED_RESPONSE,
        settled_at=AS_OF - timedelta(minutes=1),
        claim_expires_at=AS_OF,
    )
    WeatherReceipt.objects.create(
        token=free_attempt.token,
        service=free,
        terms=free.active_terms,
        credential_generation=free.credential_generation,
        attempt=free_attempt,
        utc_date=AS_OF.date(),
        usage_class=Usage.ENTRY,
        purpose="initial",
        endpoint=Endpoint.SINGLE_RUNS,
        exchange_kind=ExchangeKind.SINGLE_RUNS,
        status=AttemptStatus.SETTLED,
        possible_transmission=True,
        processing_released=True,
        outcome="invalid_provider_schema",
    )
    # Without the store miss counted, free_attempt is the 1st failure (gap = FAULTY_ITEM_GAPS[0]),
    # not the 2nd (FAULTY_ITEM_GAPS[1]).
    from pyracast.hosted_weather.rechecks import FAULTY_ITEM_GAPS

    assert _faulty_gap(free_attempt) == FAULTY_ITEM_GAPS[0]
