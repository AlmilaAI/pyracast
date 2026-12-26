from datetime import timedelta
from decimal import Decimal
from typing import Any

import httpx
import pytest
from django.contrib.admin.models import LogEntry
from django.core.exceptions import ValidationError
from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from pyracast.accounts.authorization import Platform
from pyracast.hosted_weather.capacity import (
    admission,
    history_guard,
    item_spec,
    lock_service,
    weather_credential_condition,
)
from pyracast.hosted_weather.incidents import observe_exchange
from pyracast.hosted_weather.models import (
    AttemptStatus,
    HostedRun,
    Usage,
    WeatherFeed,
    WeatherIncident,
    WeatherPointSpend,
    WeatherReceipt,
    WeatherService,
    WeatherTerms,
    WeatherUsage,
)
from pyracast.hosted_weather.roads import (
    HISTORY_ENDPOINT,
    next_open_road,
    open_road,
    primary_road,
    weather_refusal,
)
from pyracast.method_forecasts import access_probe
from pyracast.method_forecasts.access_probe import deliver_access_probe, dispatch_access_probe
from pyracast.method_forecasts.background_admission import Resource, free_places
from pyracast.method_forecasts.fetching import Fetches
from pyracast.method_forecasts.management.commands.rehearse_weather_feeds import rehearsal
from pyracast.method_forecasts.weather_accounts import set_paid_weather_in_use
from pyracast.method_forecasts.weather_extension_budget import (
    extension_turn_available,
    history_remaining_room,
)
from pyracast.method_forecasts.weather_extension_preview import initial_requests
from pyracast.method_forecasts.weather_history_operations import set_weather_history_limits
from pyracast.method_forecasts.weather_history_progress import (
    history_budget,
    weather_counts,
    weather_history_progress,
)
from pyracast.method_forecasts.weather_requests import fetch_outage_light
from pyracast.openmeteo.access import Mode, Road, access_for, configured_access
from pyracast.openmeteo.client import (
    ExchangeOutcome,
    open_client,
)
from pyracast.openmeteo.public_store.child import NOT_READY
from pyracast.openmeteo.satellite import SatelliteRequest
from pyracast.openmeteo.series import Model
from pyracast.plants.approval import declarations
from pyracast.weather_centres.models import CentreRun
from pyracast.weather_centres.reading import paid_clouds
from pyracast.weather_centres.runs import Source, cloud_run
from tests.support.admin_setup import form_fields
from tests.support.api import expired_admin, verified_admin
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
from tests.support.weather_loads import (
    AS_OF,
    ENTRY_START,
    WeatherKey,
    WeatherScenario,
    midnight,
    missing_keys,
    new_load,
    weather_answer,
)
from tests.support.weather_loads import weather as weather
from tests.support.weathernext import FREE_HOST as WEATHERNEXT_FREE_HOST
from tests.support.weathernext import HOST as WEATHERNEXT_PAID_HOST
from tests.support.weathernext import (
    WeatherNextService,
    note_of,
)
from tests.support.weathernext import serve as serve_weathernext
from tests.test_weather_centre_history import DAY as CLOUD_DAY
from tests.test_weather_centre_history import NOW as CLOUD_NOW
from tests.test_weather_centre_history import (
    A,
    B,
    Store,
    _paid_answer,
)
from tests.test_weather_centre_history import approve as approve_cloud_point
from tests.test_weather_centre_history import store as store
from tests.test_weathernext_collection import DAWN, DAWN_RUN

pytestmark = pytest.mark.django_db(transaction=True)
SETTINGS = reverse("admin:workspace_settings")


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
    assert "Paid weather road: on." in page_on
    assert "save_weather_terms" in page_on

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
    assert "Paid weather road: off." in page_off
    assert "Since " in page_off
    assert "Free host usage and limits" in page_off
    assert "480 operations / 384 history" in page_off
    assert "Cannot switch on without PYRACAST_OPENMETEO_API_KEY." in page_off
    assert "save_weather_terms" not in page_off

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
    assert weather_refusal(Mode.PAID) == "invalid_api_key"
    WeatherService.objects.update(in_use=False)
    assert weather_refusal(Mode.PAID) == "road_not_in_use"
    assert open_road(Mode.PAID, HISTORY_ENDPOINT, AS_OF) == Road.PAID
    with transaction.atomic():
        assert lock_service("paid", access) is not None


def test_429_on_paid_road_falls_back_to_free_for_history_satellite_clouds_and_weathernext(
    weather: WeatherScenario,
    store: Store,
    monkeypatch: pytest.MonkeyPatch,
    settings: Any,
) -> None:
    scenario = weather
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
    assert [r.estimated_weight for r in sat_receipts] == [Decimal(1), Decimal(1)]

    # 3. Clouds (>94d) 429 on paid -> free host serves without apikey.
    WeatherService.objects.filter(mode="paid").update(rate_limited_until=None)
    monkeypatch.setattr(timezone, "now", lambda: CLOUD_NOW)
    approve_cloud_point(A)
    approve_cloud_point(B)
    run = cloud_run(CLOUD_DAY - timedelta(days=1))
    store.gaps[run] = NOT_READY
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
        return _paid_answer(run, asked)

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
    store.gaps[DAWN_RUN] = NOT_READY
    from tests.support.method_issues import open_point_feed

    open_point_feed(39.05, 35.05, "Europe/Istanbul", DAWN)
    wn = serve_weathernext(monkeypatch, WeatherNextService([note_of(DAWN_RUN)]))
    original_call = wn.__call__

    def wn_429(request: httpx.Request) -> httpx.Response:
        if request.url.host == WEATHERNEXT_PAID_HOST:
            wn.requests.append(request)
            return httpx.Response(429, headers={"Retry-After": "120"})
        return original_call(request)

    from pyracast.weather_centres.reading import weathernext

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
    from tests.test_weather_extensions import _facts, _ready, _verified

    plant = scenario.plant()
    feed = _ready(plant)
    _facts(scenario, plant)
    _verified(scenario)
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
