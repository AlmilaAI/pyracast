from collections.abc import Callable
from datetime import date, datetime
from decimal import Decimal
from typing import Any

import httpx
import pytest

from pyracast.hosted_weather.models import (
    HostedRun,
    HostedRunRecheck,
    MorningOpportunity,
    Usage,
    WeatherIncident,
    WeatherReceipt,
    WeatherService,
    WeatherUsage,
)
from pyracast.hosted_weather.plan import HistoryItem
from pyracast.hosted_weather.settlement import settle_acquisition_attempt
from pyracast.method_forecasts.fetching import LAST_REQUEST_START
from pyracast.method_forecasts.morning_opportunities import deliver_morning_opportunity
from pyracast.method_forecasts.morning_schedule import schedule_morning_opportunities
from pyracast.openmeteo import fetch
from pyracast.openmeteo.access import Road, configured_access
from pyracast.openmeteo.client import FORECAST_PATH, OpenMeteoError
from pyracast.openmeteo.series import HourWindow, Model, Point
from tests.support.morning import (
    AFTER,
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
from tests.support.openmeteo import empty_run
from tests.support.weather_accounts import key_refusal
from tests.support.weather_acquisitions import purchase
from tests.support.weather_loads import (
    JUNE,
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
STORE = "openmeteo.s3.amazonaws.com"
KEYLESS = "single-runs-api.open-meteo.com"

type Answer = Callable[[httpx.Request], httpx.Response]


def _refused(_: httpx.Request) -> httpx.Response:
    return key_refusal(401)


def _roads(morning: Morning, store: Answer, *, paid: Answer = _refused, free: Answer) -> None:
    """Every road writes into morning.received; the store refuses with 404 what it lacks."""

    def by_host(request: httpx.Request) -> httpx.Response:
        return (paid if request.url.host.startswith("customer-") else free)(request)

    morning.transport(by_host)
    received = morning.received

    def read(model: Model, point: Point, run: datetime, hours: int, seconds: float) -> object:
        _, params = fetch.weather_parameters(
            model, point, HourWindow(run, run + (hours - 1) * HOUR), suffix="", run=run
        )
        request = httpx.Request("GET", f"https://{STORE}{FORECAST_PATH}", params=params)
        received.append(request)
        answer = store(request)
        if answer.status_code == 200:
            return answer.json()
        code = "run_not_ready" if answer.status_code == 404 else "request_failed"
        raise OpenMeteoError(f"provider_{code}", retryable=True)

    morning.monkeypatch.setattr(fetch, "read_run_apart", read)


def _lacks_icon(request: httpx.Request) -> httpx.Response:
    return httpx.Response(404) if is_gate(request, ICON) else weather(request)


def _lacks_icon_verified(request: httpx.Request) -> httpx.Response:
    return verified_absence(request) if is_gate(request, ICON) else weather(request)


def _icon_is_empty(request: httpx.Request) -> httpx.Response:
    if is_gate(request, ICON):
        return httpx.Response(200, json=empty_run(weather(request).json()))
    return weather(request)


def _icon_is_damaged(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={}) if is_gate(request, ICON) else weather(request)


def _never(request: httpx.Request) -> httpx.Response:
    raise AssertionError(f"{request.url.host} was asked")


def _asked(morning: Morning) -> list[tuple[str, str]]:
    names = {STORE: "store", KEYLESS: "free"}
    return [
        (names.get(request.url.host, "paid"), str(request.url.params["models"]))
        for request in morning.received
    ]


def _icon_run(morning: Morning, day: date = TOMORROW) -> str:
    row = morning.rows().get(reference_at=REFERENCE, target_date=day)
    return str(row.inputs["target_runs"][ICON]["initialised_at"])


def test_the_store_carries_the_morning_when_the_paid_key_is_refused(morning: Morning) -> None:
    morning_version(morning)
    _roads(morning, weather, free=_never)
    morning.cycle(REFERENCE + TICK)

    assert [road for road, _ in _asked(morning)] == ["paid", *["store"] * len(Model)]
    assert morning.job().status == "succeeded"
    assert _icon_run(morning) == GATE_ICON.isoformat()
    runs = HostedRun.objects.all()
    assert {(run.mode, run.version, run.request["host"]) for run in runs} == {("paid", 1, STORE)}
    receipts = WeatherReceipt.objects.filter(service__mode="store")
    assert set(receipts.values_list("outcome", "billed_weight", "status")) == {
        ("success", Decimal(0), "settled")
    }
    usage = WeatherUsage.objects.get(service__mode="store")
    assert (usage.calls, usage.billed_weight) == (len(Model), Decimal(0))
    assert STORE not in str(list(morning.rows().values("inputs", "payloads")))


def test_a_run_that_the_store_lacks_is_asked_at_the_keyless_service_at_once(
    morning: Morning,
) -> None:
    morning_version(morning)
    _roads(morning, _lacks_icon, free=weather)
    morning.cycle(REFERENCE + TICK)

    asked = _asked(morning)
    assert [model for road, model in asked if road == "free"] == [ICON]
    assert [road for road, _ in asked].count("store") == len(Model)
    assert asked.index(("free", ICON)) == asked.index(("store", ICON)) + 1
    assert _icon_run(morning) == GATE_ICON.isoformat()
    late = WeatherReceipt.objects.get(service__mode="store", outcome="provider_run_not_ready")
    assert late.attempt
    assert (late.attempt.outcome, late.attempt.item.model) == ("transient_failure", ICON)
    assert set(HostedRunRecheck.objects.values_list("cause", flat=True)) == {""}


def test_the_store_goes_on_with_the_other_models_when_it_alone_is_left(morning: Morning) -> None:
    morning_version(morning)
    _roads(morning, _lacks_icon, free=_refused)
    morning.cycle(REFERENCE + TICK)

    first = MorningOpportunity.objects.get(check_at=REFERENCE)
    assert [road for road, _ in _asked(morning)].count("free") == 1
    assert HostedRun.objects.count() == len(Model) - 1
    assert (first.status, first.all_gates_settled, first.key_refused) == ("sealed", False, False)
    assert not morning.rows().exists()

    _roads(morning, weather, free=_never)
    morning.cycle(WINDOW[1] + TICK)
    assert _asked(morning) == [("store", ICON)]
    assert _icon_run(morning) == GATE_ICON.isoformat()
    assert HostedRun.objects.count() == len(Model)


def test_the_earlier_icon_run_serves_only_when_no_road_has_the_new_one(morning: Morning) -> None:
    morning_version(morning)

    def keyless(request: httpx.Request) -> httpx.Response:
        return verified_absence(request) if is_gate(request, ICON) else weather(request)

    _roads(morning, _lacks_icon, free=keyless)
    for at in WINDOW[:-1]:
        morning.cycle(at + TICK)
    assert not morning.rows().exists()
    assert not HostedRun.objects.filter(model=ICON).exists()

    morning.cycle(WINDOW[-1] + TICK)
    assert _asked(morning)[-3:] == [("store", ICON), ("free", ICON), ("store", ICON)]
    assert _icon_run(morning, AFTER) == (GATE_ICON - 6 * HOUR).isoformat()
    assert HostedRun.objects.get(model=ICON).request["host"] == STORE


@pytest.mark.parametrize(
    "paid",
    [
        lambda _: httpx.Response(503, headers={"Retry-After": "3600"}),
        lambda _: httpx.Response(429, headers={"Retry-After": "3600"}),
    ],
    ids=["503", "429"],
)
def test_a_paid_service_that_asks_for_an_hour_does_not_stop_the_next_check(
    morning: Morning, paid: Answer
) -> None:
    morning_version(morning)
    _roads(morning, _lacks_icon, paid=paid, free=_lacks_icon_verified)
    morning.cycle(REFERENCE + TICK)
    assert HostedRun.objects.count() == len(Model) - 1

    _roads(morning, weather, paid=_never, free=_never)
    morning.cycle(WINDOW[1] + TICK)
    assert _asked(morning) == [("store", ICON)]
    assert _icon_run(morning) == GATE_ICON.isoformat()


@pytest.mark.parametrize("lacking", [_lacks_icon_verified, _icon_is_empty, _icon_is_damaged])
def test_a_run_that_the_paid_service_lacks_is_asked_on_the_other_roads(
    morning: Morning, lacking: Answer
) -> None:
    morning_version(morning)
    _roads(morning, _lacks_icon, paid=lacking, free=weather)
    morning.cycle(REFERENCE + TICK)

    asked = _asked(morning)
    assert [road for road, model in asked if model == ICON] == ["paid", "store", "free"]
    assert {road for road, model in asked if model != ICON} == {"paid"}
    assert _icon_run(morning) == GATE_ICON.isoformat()


def test_a_run_that_no_road_has_stays_late_when_the_last_road_is_busy(morning: Morning) -> None:
    morning.hold_previous()
    morning_version(morning)
    busy = httpx.Response(429, headers={"Retry-After": "3600"})
    _roads(morning, _lacks_icon, paid=_lacks_icon_verified, free=lambda _: busy)
    for at in WINDOW:
        morning.cycle(at + TICK)

    final = morning.checks().get(check_at=WINDOW[-1])
    assert {
        (run["outcome"], run["requested"])
        for run in final.runs
        if run["member"] == ICON and run["run"] == GATE_ICON.isoformat()
    } == {("refused_400", True)}
    assert final.late_days


def test_an_answer_of_the_store_without_any_usable_hour_is_not_kept(morning: Morning) -> None:
    morning_version(morning)

    def no_temperature(request: httpx.Request) -> httpx.Response:
        answer = weather(request).json()
        if is_gate(request, ICON):
            answer["hourly"]["temperature_2m"] = [None] * len(answer["hourly"]["time"])
        return httpx.Response(200, json=answer)

    _roads(morning, no_temperature, free=weather)
    morning.cycle(REFERENCE + TICK)

    assert [road for road, model in _asked(morning) if model == ICON][-2:] == ["store", "free"]
    run = HostedRun.objects.get(model=ICON)
    assert (run.version, run.request["host"]) == (1, KEYLESS)


def test_a_silent_store_leaves_half_of_the_time_to_the_keyless_service(morning: Morning) -> None:
    schedule_morning_opportunities(REFERENCE)
    elapsed = 0.0
    limits = []

    def silent(*order: Any) -> object:
        nonlocal elapsed
        limits.append(order[-1])
        elapsed += order[-1]
        raise OpenMeteoError("provider_request_failed", retryable=True)

    _roads(morning, _never, free=weather)
    morning.monkeypatch.setattr(fetch, "read_run_apart", silent)
    row = MorningOpportunity.objects.get()
    deliver_morning_opportunity(row.pk, monotonic=lambda: elapsed)

    assert limits == [LAST_REQUEST_START / 2]
    assert [road for road, _ in _asked(morning)] == ["paid", *["free"] * len(Model)]
    row.refresh_from_db()
    assert row.all_gates_settled


def test_an_answer_of_another_road_does_not_close_the_road_that_waited_for_it(
    morning: Morning,
) -> None:
    schedule_morning_opportunities(REFERENCE)
    _roads(morning, _never, paid=weather, free=_never)
    item = HistoryItem(
        Model.ICON_GLOBAL, "single_run", GATE_ICON, HourWindow(GATE_ICON, GATE_ICON + 3 * DAY)
    )
    held = purchase(item, morning.now, road="free")

    def settle(_: float) -> None:
        settle_acquisition_attempt(
            held.token,
            OpenMeteoError("provider_request_failed", retryable=True),
            clock=lambda: morning.now,
        )

    row = MorningOpportunity.objects.get()
    deliver_morning_opportunity(row.pk, wait=settle)

    assert sorted(_asked(morning)) == sorted(("paid", str(model)) for model in Model)


def test_a_paid_allowance_that_is_used_up_does_not_stop_the_morning(morning: Morning) -> None:
    morning_version(morning)
    WeatherUsage.objects.create(
        service=WeatherService.objects.get(mode="paid"),
        utc_date=REFERENCE.date(),
        usage_class=Usage.MORNING,
        calls=1,
        billed_weight=5_000_000,
    )
    _roads(morning, weather, paid=_never, free=_never)
    morning.cycle(REFERENCE + TICK)

    assert [road for road, _ in _asked(morning)] == ["store"] * len(Model)
    assert _icon_run(morning) == GATE_ICON.isoformat()


def test_a_lost_store_is_left_out_of_the_rest_of_the_check(morning: Morning) -> None:
    morning_version(morning)
    _roads(morning, lambda _: httpx.Response(503), free=weather)
    morning.cycle(REFERENCE + TICK)

    assert [road for road, _ in _asked(morning)] == ["paid", "store", *["free"] * len(Model)]
    assert _icon_run(morning) == GATE_ICON.isoformat()
    assert not WeatherIncident.objects.filter(service__mode="store").exists()


def test_every_road_down_leaves_the_morning_to_its_next_check(morning: Morning) -> None:
    morning.hold_previous()
    morning_version(morning)
    down = httpx.Response(503)
    _roads(morning, lambda _: down, paid=lambda _: down, free=lambda _: down)
    for at in WINDOW[:-1]:
        morning.cycle(at + TICK)
    assert not morning.rows().exists()

    morning.cycle(WINDOW[-1] + TICK)
    assert morning.rows().filter(status="issued").exists()
    assert _icon_run(morning) < GATE_ICON.isoformat()

    _roads(morning, weather, paid=lambda _: down, free=lambda _: down)
    morning.cycle(CATCH_UP[0] + TICK)
    assert [road for road, _ in _asked(morning)] == ["paid", *["store"] * len(Model)]


def test_past_days_never_take_the_store(
    scenario: WeatherScenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    def read(*_: object) -> object:
        raise AssertionError("the store was asked")

    monkeypatch.setattr(fetch, "read_run_apart", read)
    load = new_load(
        scenario, missing_keys(scenario, {WeatherKey(Model.ICON_GLOBAL, midnight(JUNE))})
    )
    scenario.answer = lambda request: (
        key_refusal(401) if request.url.host.startswith("customer-") else weather_answer(request)
    )
    scenario.slice(load.pk)
    scenario.clock.advance(HOUR)
    scenario.reconcile()
    scenario.slice(load.pk)

    assert [request.url.host.startswith("customer-") for _, request in scenario.requests] == [
        True,
        False,
    ]


@pytest.mark.parametrize("damage", [{"hourly": {}}, {"latitude": None}])
def test_an_answer_of_the_store_that_cannot_be_used_is_no_evidence(
    morning: Morning, damage: dict[str, Any]
) -> None:
    window = HourWindow(GATE_ICON, GATE_ICON + 3 * DAY)
    _roads(
        morning,
        lambda request: httpx.Response(200, json={**weather(request).json(), **damage}),
        free=_never,
    )

    with pytest.raises(OpenMeteoError) as caught:
        fetch.fetch_run(
            configured_access().by(Road.STORE),
            Model.ICON_GLOBAL,
            Point(39, 35),
            GATE_ICON,
            window,
            now=lambda: REFERENCE,
        )
    assert (caught.value.code, caught.value.retryable) == ("invalid_provider_schema", True)
