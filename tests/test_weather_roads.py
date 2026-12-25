from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import datetime
from threading import Barrier
from typing import Any

import httpx
import pytest
from django.conf import LazySettings
from django.db import connections, transaction
from django.db.models import Sum
from django.urls import reverse

from pyracast.background.deadlines import LEASE
from pyracast.hosted_weather.capacity import Admission, admission, item_spec
from pyracast.hosted_weather.coordination import ARMED_CLAIM_TTL, sweep_expired_weather_claims
from pyracast.hosted_weather.grid_changes import classify_run_comparability
from pyracast.hosted_weather.models import (
    AttemptOutcome,
    HostedRun,
    MorningOpportunity,
    Usage,
    WeatherAcquisitionConflict,
    WeatherIncident,
    WeatherPurchaseAttempt,
    WeatherService,
    WeatherUsage,
)
from pyracast.hosted_weather.roads import weather_refusal
from pyracast.method_forecasts.access_probe import deliver_access_probe
from pyracast.method_forecasts.fetching import LAST_REQUEST_START
from pyracast.method_forecasts.morning_opportunities import deliver_morning_opportunity
from pyracast.method_forecasts.morning_schedule import schedule_morning_opportunities
from pyracast.method_forecasts.weather_feeds import ensure_weather_feed
from pyracast.method_forecasts.weather_requests import DatabaseExchangeMeter, fetch_outage_light
from pyracast.notifications.preparation import compose
from pyracast.openmeteo.access import Mode, Road, configured_access
from pyracast.openmeteo.client import (
    Endpoint,
    ExchangeKind,
    ExchangeSpec,
    OpenMeteoError,
    get_json,
    open_client,
)
from pyracast.openmeteo.satellite import SatelliteRequest
from pyracast.openmeteo.series import Model
from pyracast.orchestration.delivery_health import delivery_health
from tests.support.api import verified_admin
from tests.support.delivery_health import alarm_count
from tests.support.late_morning import SEND, reminder
from tests.support.morning import (
    CATCH_UP,
    DAY,
    GATE_ICON,
    HOUR,
    ICON,
    REFERENCE,
    TICK,
    TOMORROW,
    WINDOW,
    Morning,
    is_gate,
    morning_version,
    weather,
)
from tests.support.morning import morning as morning
from tests.support.openmeteo import DEMO_KEY, clock
from tests.support.satellite import satellite_provider, steady
from tests.support.weather_accounts import deny_access, key_refusal
from tests.support.weather_loads import (
    ENTRY_START,
    WeatherKey,
    WeatherScenario,
    midnight,
    missing_keys,
    new_load,
    verified_absence,
    weather_answer,
)
from tests.support.weather_loads import weather as scenario

__all__ = ["morning", "scenario"]

pytestmark = pytest.mark.django_db(transaction=True)
QUOTA = {"error": True, "reason": "Your API key is over quota."}
MEMBERS = 4

type Answer = Callable[[httpx.Request], httpx.Response]


def _paid(request: httpx.Request) -> bool:
    return request.url.host.startswith("customer-")


def _by_road(paid: Answer, free: Answer = weather) -> Answer:
    return lambda request: paid(request) if _paid(request) else free(request)


def _timeout(request: httpx.Request) -> httpx.Response:
    raise httpx.ReadTimeout("no answer", request=request)


def _calls(mode: str) -> int:
    rows = WeatherUsage.objects.filter(service__mode=mode)
    return int(rows.aggregate(n=Sum("calls", default=0))["n"])


def _roads(morning: Morning) -> list[str]:
    return ["paid" if _paid(request) else "free" for request in morning.received]


def _open(mode: str) -> list[str]:
    rows = WeatherIncident.objects.filter(service__mode=mode, status="open")
    return list(rows.order_by("pk").values_list("kind", flat=True))


def _probe(mode: str) -> None:
    deliver_access_probe(WeatherService.objects.get(mode=mode).pk)


def _tomorrows_icon_run(morning: Morning, reference: datetime = REFERENCE) -> str:
    row = morning.rows().filter(reference_at=reference, target_date=reference.date() + DAY).get()
    return str(row.inputs["target_runs"][ICON]["initialised_at"])


@pytest.mark.parametrize(
    ("refuse", "incidents"),
    [
        (lambda _: key_refusal(400), ["authentication_failed"]),
        (lambda _: key_refusal(401), ["authentication_failed"]),
        (lambda _: httpx.Response(402), ["unknown_denial"]),
        (lambda _: httpx.Response(403), ["unknown_denial"]),
        (lambda _: httpx.Response(403, json=QUOTA), ["quota_exceeded"]),
        (lambda _: httpx.Response(503, headers={"Retry-After": "3600"}), []),
        (_timeout, []),
    ],
    ids=["unknown-key", "401", "402", "403", "quota", "503", "timeout"],
)
def test_a_paid_service_that_does_not_serve_leaves_the_morning_whole(
    morning: Morning, refuse: Answer, incidents: list[str]
) -> None:
    morning_version(morning)
    morning.transport(_by_road(refuse))
    morning.cycle(REFERENCE + TICK)

    assert _roads(morning) == ["paid", *["free"] * MEMBERS]
    assert all("apikey" not in r.url.params for r in morning.received if not _paid(r))
    job = morning.job()
    assert (job.status, job.requests_blocked_until) == ("succeeded", None)
    rows = list(morning.rows())
    assert [row.status for row in rows] == ["issued"] * 3
    assert all("access" not in row.inputs["provider_outcomes"] for row in rows)
    assert _tomorrows_icon_run(morning) == GATE_ICON.isoformat()
    runs = HostedRun.objects.all()
    assert {(run.mode, run.version, run.request["host"]) for run in runs} == {
        ("paid", 1, "single-runs-api.open-meteo.com")
    }
    assert {classify_run_comparability(run, run.evidence) for run in runs} == {"comparable"}
    assert (_open("paid"), _open("free")) == (incidents, [])
    assert (_calls("paid"), _calls("free")) == (1, MEMBERS)


def test_a_refusal_in_the_middle_asks_only_for_the_runs_still_missing(morning: Morning) -> None:
    morning_version(morning)

    def paid(request: httpx.Request) -> httpx.Response:
        return weather(request) if len(morning.received) <= 2 else key_refusal(401)

    morning.transport(_by_road(paid))
    morning.cycle(REFERENCE + TICK)

    assert _roads(morning) == ["paid"] * 3 + ["free"] * 2
    runs = [run for run in HostedRun.objects.all() if run.request["host"].startswith("customer-")]
    assert (len(runs), HostedRun.objects.count()) == (2, MEMBERS)
    assert set(HostedRun.objects.values_list("version", flat=True)) == {1}


def test_a_key_refused_after_the_window_still_brings_the_newest_run_into_a_later_mail(
    morning: Morning,
) -> None:
    morning.hold_previous()
    morning_version(morning)
    morning.transport(
        lambda request: verified_absence(request) if is_gate(request, ICON) else weather(request)
    )
    for at in WINDOW:
        morning.cycle(at + TICK)
    assert _tomorrows_icon_run(morning) < GATE_ICON.isoformat()

    morning.transport(_by_road(lambda _: key_refusal(403)))
    for at in (SEND, CATCH_UP[0]):
        morning.cycle(at + TICK)
    assert _roads(morning) == ["paid", "free"]
    issue = compose(reminder(), CATCH_UP[0] + TICK).issue
    assert issue
    assert issue.target_date == TOMORROW
    assert issue.inputs["target_runs"][ICON]["initialised_at"] == GATE_ICON.isoformat()


def test_a_run_published_late_comes_by_the_free_road_while_the_paid_service_asks_to_wait(
    morning: Morning,
) -> None:
    schedule_morning_opportunities(REFERENCE)
    busy = httpx.Response(503, headers={"Retry-After": "3600"})
    morning.transport(
        _by_road(
            lambda _: busy,
            lambda r: verified_absence(r) if is_gate(r, ICON) else weather(r),
        )
    )
    first = MorningOpportunity.objects.get()
    deliver_morning_opportunity(first.pk)
    first.refresh_from_db()
    assert (first.all_gates_settled, first.blocked_until) == (False, None)

    morning.transport(_by_road(lambda _: busy))
    morning.now = WINDOW[1]
    deliver_morning_opportunity(MorningOpportunity.objects.get(check_at=WINDOW[1]).pk)
    assert _roads(morning) == ["free"]
    assert MorningOpportunity.objects.get(check_at=WINDOW[1]).all_gates_settled


def test_a_key_paused_during_a_check_leaves_the_rest_to_the_free_road(morning: Morning) -> None:
    schedule_morning_opportunities(REFERENCE)

    def pause_after_the_first(request: httpx.Request) -> httpx.Response:
        WeatherService.objects.filter(mode="paid").update(admission_paused=True)
        return weather(request)

    morning.transport(_by_road(pause_after_the_first))
    row = MorningOpportunity.objects.get()
    deliver_morning_opportunity(row.pk)
    row.refresh_from_db()
    assert _roads(morning) == ["paid", *["free"] * (MEMBERS - 1)]
    assert (row.all_gates_settled, row.outcomes) == (True, {})


def test_a_paused_key_and_a_refused_free_road_leave_only_the_store(morning: Morning) -> None:
    morning_version(morning)
    WeatherService.objects.filter(mode="paid").update(admission_paused=True)
    morning.transport(lambda _: key_refusal(403))
    morning.cycle(REFERENCE + TICK)
    assert _roads(morning) == ["free"]
    assert weather_refusal(Mode.PAID)
    assert alarm_count("weather_without_access", morning.now) == 1


def test_both_roads_refused_forecast_from_held_weather_and_raise_a_second_alarm(
    morning: Morning,
) -> None:
    morning.hold_previous()
    morning_version(morning)
    morning.transport(_by_road(lambda _: key_refusal(401)))
    morning.cycle(REFERENCE + TICK)
    alarms = delivery_health(morning.now).alarms
    assert alarms["weather_history_stopped"] == 1
    assert "weather_without_access" not in alarms
    client, _ = verified_admin()
    page = reverse("admin:workspace_settings")
    text = client.get(page).content.decode()
    assert "The last weather came from the free access on 3 Dec 2026, 08:40." in text
    assert "Morning forecast of 3 Dec 2026 · with that morning's weather: 1 of 1" in text
    assert "Check the payment or the key." in text

    morning.transport(lambda _: key_refusal(403))
    for at in WINDOW:
        morning.cycle(at + DAY + TICK)
    assert _roads(morning) == ["free"]
    alarms = delivery_health(morning.now).alarms
    assert (alarms["weather_history_stopped"], alarms["weather_without_access"]) == (1, 1)
    held = _tomorrows_icon_run(morning, REFERENCE + DAY)
    assert held == GATE_ICON.isoformat()
    text = client.get(f"{page}?issue=weather_without_access").content.decode()
    assert "Paid and free weather access refused" in text
    assert "The last weather came from the free access on 3 Dec 2026, 08:40." in text
    assert "Morning forecast of 4 Dec 2026 · with that morning's weather: 0 of 1" in text
    assert "partly or wholly with older weather: 1" in text

    morning.transport(_by_road(lambda _: key_refusal(401)))
    morning.now += 2 * HOUR
    _probe("paid")
    _probe("free")
    assert (_open("paid"), _open("free")) == (["authentication_failed"], [])
    assert "weather_without_access" not in delivery_health(morning.now).alarms


def test_the_console_does_not_promise_new_weather_while_every_road_asks_to_wait(
    morning: Morning,
) -> None:
    morning.hold_previous()
    morning_version(morning)
    busy = httpx.Response(429, headers={"Retry-After": "7200"})
    morning.transport(_by_road(lambda _: key_refusal(401), lambda _: busy))
    client, _ = verified_admin()
    page = reverse("admin:workspace_settings")
    morning.cycle(REFERENCE + TICK)
    assert "with that morning's weather: 0 of 1 plants · no forecast: 1" in (
        client.get(page).content.decode()
    )
    for at in WINDOW[1:]:
        morning.cycle(at + TICK)

    alarms = delivery_health(morning.now).alarms
    assert "weather_history_stopped" in alarms
    assert "forecasts go on" not in client.get(reverse("admin:index")).content.decode()
    text = client.get(page).content.decode()
    assert "The last weather came" not in text
    assert "with that morning's weather: 0 of 1 plants · partly or wholly with older" in text
    assert "Check the payment or the key." in text


def test_the_console_asks_for_nothing_on_a_good_morning(morning: Morning) -> None:
    morning_version(morning)
    morning.cycle(REFERENCE + TICK)
    client, _ = verified_admin()
    text = client.get(reverse("admin:workspace_settings")).content.decode()
    assert "The last weather came from the paid access on" in text
    assert "with that morning's weather: 1 of 1 plants</p>" in text
    assert "Weather access: nothing to do." in text


def test_the_console_names_no_source_for_weather_that_no_forecast_could_use(
    morning: Morning,
) -> None:
    def without_direct_light(request: httpx.Request) -> httpx.Response:
        data = weather(request).json()
        hourly = data["hourly"]
        hourly["direct_normal_irradiance"] = [None] * len(hourly["time"])
        return httpx.Response(200, json=data)

    morning_version(morning)
    morning.transport(without_direct_light)
    morning.cycle(REFERENCE + TICK)
    stored = WeatherPurchaseAttempt.objects.filter(buyer="morning", stored_run__isnull=False)
    assert set(stored.values_list("outcome", flat=True)) == {AttemptOutcome.STORED_UNUSABLE}
    client, _ = verified_admin()
    page = client.get(reverse("admin:workspace_settings"))
    assert page.status_code == 200
    assert "The last weather came" not in page.content.decode()


def test_a_slow_morning_leaves_the_free_request_to_the_next_check(morning: Morning) -> None:
    schedule_morning_opportunities(REFERENCE)
    passed = 0.0

    def refuse_late(_: httpx.Request) -> httpx.Response:
        nonlocal passed
        passed = LAST_REQUEST_START
        return key_refusal(401)

    morning.transport(_by_road(refuse_late))
    first = MorningOpportunity.objects.get()
    deliver_morning_opportunity(first.pk, monotonic=lambda: passed)
    first.refresh_from_db()
    assert (first.status, _roads(morning)) == ("sealed", ["paid"])

    morning.now = WINDOW[1]
    deliver_morning_opportunity(MorningOpportunity.objects.get(check_at=WINDOW[1]).pk)
    assert _roads(morning) == ["paid", *["free"] * MEMBERS]
    assert MorningOpportunity.objects.get(check_at=WINDOW[1]).all_gates_settled


def test_two_workers_that_meet_the_refusal_together_buy_every_run_once(morning: Morning) -> None:
    with transaction.atomic():
        ensure_weather_feed(39, 37, "Europe/Istanbul", REFERENCE - DAY)
    schedule_morning_opportunities(REFERENCE)
    together = Barrier(2)

    def refuse(_: httpx.Request) -> httpx.Response:
        together.wait(timeout=10)
        return key_refusal(401)

    morning.transport(_by_road(refuse))

    def deliver(pk: int) -> None:
        try:
            deliver_morning_opportunity(pk)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as workers:
        list(workers.map(deliver, MorningOpportunity.objects.values_list("pk", flat=True)))
    assert sorted(_roads(morning)) == ["free"] * 2 * MEMBERS + ["paid"] * 2
    assert HostedRun.objects.count() == 2 * MEMBERS
    assert _open("paid") == ["authentication_failed"]
    assert all(MorningOpportunity.objects.values_list("all_gates_settled", flat=True))


def test_the_paid_service_returns_between_two_requests_of_one_forecast(morning: Morning) -> None:
    morning.hold_previous()
    morning_version(morning)
    refused = True

    def paid(request: httpx.Request) -> httpx.Response:
        return key_refusal(401) if refused else weather(request)

    def free(request: httpx.Request) -> httpx.Response:
        nonlocal refused
        if refused:
            refused = False
            _probe("paid")
        return weather(request)

    morning.transport(_by_road(paid, free))
    morning.cycle(REFERENCE + TICK)
    assert _roads(morning) == ["paid", "free", "paid", *["free"] * (MEMBERS - 1)]
    assert _open("paid") == []
    assert _tomorrows_icon_run(morning) == GATE_ICON.isoformat()
    assert set(HostedRun.objects.values_list("version", flat=True)) == {1}

    morning.received.clear()
    morning.cycle(REFERENCE + DAY + TICK)
    assert _roads(morning) == ["paid"] * MEMBERS


def test_a_renewed_quota_brings_the_paid_service_back_by_itself(morning: Morning) -> None:
    morning.hold_previous()
    morning_version(morning)
    morning.transport(_by_road(lambda _: httpx.Response(403, json=QUOTA)))
    morning.cycle(REFERENCE + TICK)
    morning.now += 2 * HOUR
    _probe("paid")
    assert _open("paid") == ["quota_exceeded"]

    morning.now = datetime(2027, 1, 1, 0, 30, tzinfo=REFERENCE.tzinfo)
    morning.transport()
    _probe("paid")
    assert (_open("paid"), _roads(morning)) == ([], ["paid"])


def test_a_restart_goes_on_where_the_free_road_stopped(morning: Morning) -> None:
    schedule_morning_opportunities(REFERENCE)

    def stop_at_second(request: httpx.Request) -> httpx.Response:
        if _roads(morning).count("free") == 2:
            raise SystemExit
        return weather(request)

    morning.transport(_by_road(lambda _: key_refusal(401), stop_at_second))
    first = MorningOpportunity.objects.get()
    with pytest.raises(SystemExit):
        deliver_morning_opportunity(first.pk)
    held = HostedRun.objects.get()

    morning.now = max(WINDOW[1], morning.now + max(LEASE, ARMED_CLAIM_TTL)) + TICK
    sweep_expired_weather_claims()
    morning.transport(_by_road(lambda _: key_refusal(401)))
    schedule_morning_opportunities(morning.now)
    deliver_morning_opportunity(MorningOpportunity.objects.latest("check_at").pk)
    assert _roads(morning) == ["free"] * (MEMBERS - 1)
    assert HostedRun.objects.filter(pk=held.pk).exists()
    assert set(HostedRun.objects.values_list("version", flat=True)) == {1}


def test_a_new_key_waits_for_its_confirmation_on_the_free_road(
    morning: Morning, settings: LazySettings
) -> None:
    morning.hold_previous()
    morning_version(morning)
    morning.transport(_by_road(lambda _: key_refusal(401)))
    morning.cycle(REFERENCE + TICK)

    settings.PYRACAST_OPENMETEO_API_KEY = "another-key"
    morning.transport()
    morning.cycle(REFERENCE + DAY + TICK)
    assert _roads(morning) == ["free"] * MEMBERS
    assert not [r for r in morning.received if "another-key" in str(r.url)]
    assert morning.rows().filter(reference_at=REFERENCE + DAY, status="issued").count() == 3


def test_a_late_paid_answer_does_not_replace_what_the_free_road_brought(morning: Morning) -> None:
    schedule_morning_opportunities(REFERENCE)
    first = MorningOpportunity.objects.get()

    def answer_after_its_replacement(request: httpx.Request) -> httpx.Response:
        morning.now = WINDOW[1] + TICK
        sweep_expired_weather_claims()
        deny_access(morning.now)
        schedule_morning_opportunities(morning.now)
        deliver_morning_opportunity(MorningOpportunity.objects.get(check_at=WINDOW[1]).pk)
        body: dict[str, Any] = weather(request).json()
        dni = body["hourly"]["direct_normal_irradiance"]
        body["hourly"]["direct_normal_irradiance"] = [value + 1 for value in dni]
        return httpx.Response(200, json=body)

    morning.transport(_by_road(answer_after_its_replacement))
    deliver_morning_opportunity(first.pk)
    assert _roads(morning) == ["paid", *["free"] * MEMBERS]
    assert HostedRun.objects.count() == MEMBERS
    assert set(HostedRun.objects.values_list("version", flat=True)) == {1}
    assert WeatherAcquisitionConflict.objects.get().request["host"].startswith("customer-")


def test_a_rate_limit_on_the_free_road_waits_and_leaves_the_paid_account_alone(
    morning: Morning,
) -> None:
    schedule_morning_opportunities(REFERENCE)
    busy = httpx.Response(429, headers={"Retry-After": "60"})
    morning.transport(_by_road(lambda _: key_refusal(401), lambda _: busy))
    deliver_morning_opportunity(MorningOpportunity.objects.get().pk)
    limits = dict(WeatherService.objects.values_list("mode", "rate_limited_until"))
    assert limits == {
        "paid": None,
        "dwd": None,
        "store": None,
        "free": REFERENCE + HOUR / 60,
    }
    assert (_open("paid"), _open("free")) == (["authentication_failed"], [])
    assert _roads(morning) == ["paid", "free"]

    morning.transport(_by_road(lambda _: key_refusal(401)))
    morning.now = WINDOW[1]
    deliver_morning_opportunity(MorningOpportunity.objects.get(check_at=WINDOW[1]).pk)
    assert _roads(morning) == ["free"] * MEMBERS


@pytest.mark.parametrize(
    ("used", "allowed"),
    [(6399, {"morning", "history"}), (6400, {"morning"}), (7999, {"morning"}), (8000, set())],
)
def test_the_free_day_ends_first_for_history_and_last_for_the_morning(
    morning: Morning, used: int, allowed: set[str]
) -> None:
    service = WeatherService.objects.select_related("active_terms").get(mode="free")
    WeatherUsage.objects.create(
        service=service,
        utc_date=REFERENCE.date(),
        usage_class=Usage.SATELLITE_BACKFILL,
        calls=used,
        billed_weight=used,
    )
    road = configured_access().by(Road.FREE)
    decisions = {
        "morning": admission(service, road, item_spec("single_run"), Usage.MORNING, REFERENCE),
        "history": admission(service, road, item_spec("single_run"), Usage.ENTRY, REFERENCE),
    }
    granted = {name for name, given in decisions.items() if isinstance(given, Admission)}
    assert granted == allowed


def test_a_satellite_request_under_way_counts_once_against_the_free_day(morning: Morning) -> None:
    road = configured_access().by(Road.FREE)
    service = WeatherService.objects.select_related("active_terms").get(mode="free")
    WeatherUsage.objects.create(
        service=service,
        utc_date=REFERENCE.date(),
        usage_class=Usage.MORNING,
        calls=1,
        billed_weight=1,
    )
    WeatherUsage.objects.create(
        service=service,
        utc_date=REFERENCE.date(),
        usage_class=Usage.SATELLITE,
        calls=7998,
        billed_weight=7998,
    )
    spec = ExchangeSpec(Mode.PAID, Endpoint.SATELLITE, ExchangeKind.SATELLITE, "/v1/archive", 1, 24)
    DatabaseExchangeMeter(road, Usage.SATELLITE, lambda: REFERENCE).prepare(spec, REFERENCE)
    decision = admission(service, road, item_spec("single_run"), Usage.MORNING, REFERENCE)
    assert isinstance(decision, Admission)


@pytest.mark.parametrize("refusal", ["satellites", "account"])
def test_satellite_light_takes_the_free_road_by_itself(morning: Morning, refusal: str) -> None:
    morning_version(morning)
    received: list[str] = []
    provider = satellite_provider(steady(400, 400))

    def answer(request: httpx.Request) -> httpx.Response:
        received.append(request.url.host)
        if _paid(request):
            unknown = {"error": True, "reason": "Parameter 'models' is unknown"}
            return (
                httpx.Response(400, json=unknown) if refusal == "satellites" else key_refusal(401)
            )
        return provider.handler(request)  # type: ignore[return-value]

    start = REFERENCE.replace(hour=0, minute=0) - DAY
    request = SatelliteRequest(39.0, 35.0, start, start + DAY)
    for _ in range(2):
        light = fetch_outage_light(
            request,
            configured_access(),
            now=lambda: morning.now,
            usage=Usage.SATELLITE,
            transport=httpx.MockTransport(answer),
        )
        assert {value for hours in light.ghi_wm2.values() for value in hours} == {400}
    free = "satellite-api.open-meteo.com"
    assert received == [f"customer-{free}", free, free]
    assert (_calls("paid"), _calls("free")) == (1, 2)

    morning.transport()
    morning.cycle(REFERENCE + TICK)
    assert set(_roads(morning)) == {"paid" if refusal == "satellites" else "free"}


@pytest.mark.parametrize(("time_left", "hosts"), [(True, ["paid", "free"]), (False, ["paid"])])
def test_an_unanswered_satellite_request_changes_road_only_within_the_jobs_time(
    morning: Morning, time_left: bool, hosts: list[str]
) -> None:
    received: list[str] = []
    provider = satellite_provider(steady(400, 400))

    def answer(request: httpx.Request) -> httpx.Response:
        received.append("paid" if _paid(request) else "free")
        if _paid(request):
            return _timeout(request)
        return provider.handler(request)  # type: ignore[return-value]

    start = REFERENCE.replace(hour=0, minute=0) - DAY
    with nullcontext() if time_left else pytest.raises(OpenMeteoError):
        fetch_outage_light(
            SatelliteRequest(39.0, 35.0, start, start + DAY),
            configured_access(),
            now=lambda: morning.now,
            usage=Usage.SATELLITE,
            transport=httpx.MockTransport(answer),
            within_time=lambda: time_left,
        )
    assert received == hosts


def test_a_new_plants_history_goes_on_without_the_paid_account(scenario: WeatherScenario) -> None:
    missing = {WeatherKey(Model.ICON_GLOBAL, midnight(ENTRY_START + n * DAY)) for n in range(2)}
    load = new_load(scenario, missing_keys(scenario, missing))
    scenario.answer = _by_road(lambda _: key_refusal(401), weather_answer)
    scenario.slice(load.pk)
    scenario.clock.advance(HOUR)
    scenario.reconcile()
    scenario.slice(load.pk)
    assert [_paid(request) for _, request in scenario.requests] == [True, False, False]
    assert (_calls("paid"), _calls("free")) == (1, 2)
    load.refresh_from_db()
    assert (load.status, load.failures) == ("active", 0)


def test_history_requests_without_an_answer_take_the_roads_in_turn(
    scenario: WeatherScenario,
) -> None:
    missing = {WeatherKey(Model.ICON_GLOBAL, midnight(ENTRY_START))}
    load = new_load(scenario, missing_keys(scenario, missing))
    scenario.answer = _timeout
    for failures in range(1, 3):
        scenario.slice(load.pk)
        load.refresh_from_db()
        assert load.failures == failures
        scenario.clock.advance(HOUR)
        scenario.reconcile()
    scenario.answer = weather_answer
    scenario.slice(load.pk)
    assert [_paid(request) for _, request in scenario.requests] == [True, False, True]
    load.refresh_from_db()
    assert load.failures == 0


def test_history_stays_on_the_paid_road_while_the_free_one_has_no_room(
    scenario: WeatherScenario,
) -> None:
    missing = {WeatherKey(Model.ICON_GLOBAL, midnight(ENTRY_START))}
    load = new_load(scenario, missing_keys(scenario, missing))
    scenario.answer = _timeout
    scenario.slice(load.pk)
    scenario.clock.advance(HOUR)
    scenario.reconcile()
    WeatherService.objects.filter(mode="free").update(rate_limited_until=scenario.clock.now + HOUR)
    scenario.answer = weather_answer
    scenario.slice(load.pk)
    assert [_paid(request) for _, request in scenario.requests] == [True, True]
    load.refresh_from_db()
    assert load.failures == 0


def test_the_key_never_reaches_the_free_road(
    settings: LazySettings, caplog: pytest.LogCaptureFixture
) -> None:
    settings.PYRACAST_OPENMETEO_API_KEY = DEMO_KEY
    caplog.set_level("DEBUG")
    sent: list[httpx.Request] = []

    def redirect(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(302, headers={"Location": "https://customer-api.open-meteo.com/v1"})

    road = configured_access().by(Road.FREE)
    assert (road.key, road.mode, road.road) == ("", "paid", "free")
    with (
        open_client(httpx.MockTransport(redirect), before_send=lambda: None) as client,
        pytest.raises(OpenMeteoError),
    ):
        get_json(client, road, Endpoint.FORECAST, "/v1/forecast", (), clock)
    (request,) = sent
    assert request.url.host == "api.open-meteo.com"
    assert DEMO_KEY not in f"{request.url}{request.headers}{caplog.text}"
    assert "pyracast" not in str(request.headers).lower()
# Run once beside this change.
