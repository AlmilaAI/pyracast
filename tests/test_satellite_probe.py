from datetime import date, datetime
from typing import Any

import httpx
import pytest
from django.urls import reverse
from django.utils import timezone
from dramatiq import Message
from dramatiq.brokers.stub import StubBroker

from pyracast.background.failures import Deferrals
from pyracast.hosted_weather.models import (
    HostedRun,
    SatelliteLightDay,
    WeatherIncident,
    WeatherReceipt,
)
from pyracast.method_forecasts import access_probe
from pyracast.method_forecasts.access_probe import (
    PACE,
    deliver_access_probe,
    dispatch_access_probe,
)
from pyracast.openmeteo.satellite import LIGHT_MODELS
from pyracast.orchestration.delivery_health import delivery_health
from pyracast.orchestration.kinds import WEATHER_ACCESS
from tests.support.api import verified_admin
from tests.support.delivery_health import alarm_count
from tests.support.satellite import (
    HOUR,
    answer_satellite_requests,
    satellite_provider,
    steady,
)
from tests.support.stop_questions import DAY, StandingPlant
from tests.support.weather_accounts import deny_access, refuse_satellite_request

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.usefixtures("paid_road_only"),
]

FIRST = date(2026, 11, 2)
MINUTE = HOUR / 60
REFUSAL = {"error": True, "reason": "Parameter 'models' is unknown"}


@pytest.fixture
def site(monkeypatch: pytest.MonkeyPatch, settings: Any) -> StandingPlant:
    monkeypatch.setattr(access_probe, "SATELLITES_ASKED", Deferrals(PACE))
    built = StandingPlant(monkeypatch, settings)
    built.clock(built.at(FIRST + DAY, 2))
    return built


def _serve(monkeypatch: pytest.MonkeyPatch) -> list[httpx.Request]:
    requests: list[httpx.Request] = []
    answer_satellite_requests(monkeypatch, satellite_provider(steady(400, 400), requests))
    return requests


def _refuse(monkeypatch: pytest.MonkeyPatch) -> None:
    answer_satellite_requests(
        monkeypatch, httpx.MockTransport(lambda _: httpx.Response(400, json=REFUSAL))
    )


def _turn(site: StandingPlant, at: datetime) -> int:
    """One dispatcher turn for the probe, delivered at once; returns the messages sent."""
    site.clock(at)
    broker = StubBroker()
    actor = WEATHER_ACCESS.make_actor(broker)
    count = dispatch_access_probe(actor, now=timezone.now())
    for _ in range(count):
        message = Message.decode(broker.queues[WEATHER_ACCESS.queue].get_nowait())
        deliver_access_probe(message.args[0])
    broker.close()
    return count


def _open() -> list[str]:
    return list(
        WeatherIncident.objects.filter(status="open").order_by("pk").values_list("kind", flat=True)
    )


def test_one_good_request_opens_the_satellites_and_the_missed_days_are_judged(
    site: StandingPlant, monkeypatch: pytest.MonkeyPatch
) -> None:
    refuse_satellite_request(timezone.now())
    for index in range(14):
        site.clock(site.at(FIRST + (index + 1) * DAY, 2))
        site.measure(FIRST + index * DAY, range(10, 13))
        site.judge()
    assert (site.requests, site.verdicts()) == ([], [])

    probed = _serve(monkeypatch)
    now = site.at(FIRST + 14 * DAY, 12)
    assert _turn(site, now) == 1
    [request] = probed
    assert request.url.params["models"] == ",".join(LIGHT_MODELS)
    assert (request.url.params["start_hour"], request.url.params["end_hour"]) == (
        "2026-11-13T01:00",
        "2026-11-14T00:00",
    )
    closed = WeatherIncident.objects.get()
    receipt = WeatherReceipt.objects.latest("pk")
    assert (closed.status, closed.resolution_evidence_kind) == ("resolved", "request_accepted")
    assert closed.resolution_reference == str(receipt.token)
    assert closed.resolution_evidence_at == now
    assert (receipt.usage_class, receipt.settled_at) == ("satellite", None)
    # The answer proves the access and is no weather.
    assert not SatelliteLightDay.objects.exists()
    assert not HostedRun.objects.exists()

    site.judge()
    assert site.verdicts() == [*["asked"] * 5, *["older"] * 2, *["asked"] * 7]
    assert _turn(site, now + 2 * PACE) == 0


def test_a_request_refused_again_leaves_the_refusal_and_is_repeated_after_an_hour(
    site: StandingPlant, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO")
    refuse_satellite_request(timezone.now())
    _refuse(monkeypatch)
    start = site.at(FIRST + DAY, 13)
    turns = [_turn(site, start + 10 * index * MINUTE) for index in range(13)]
    assert turns == [1, *[0] * 5, 1, *[0] * 5, 1]
    assert _open() == ["endpoint_refused"]
    assert (
        "weather_access_probe_ended code=provider_refused status=400 "
        "reason=Parameter 'models' is unknown"
    ) in caplog.text

    _serve(monkeypatch)
    assert _turn(site, start + 3 * PACE) == 1
    assert _open() == []


def test_a_refusal_that_keeps_coming_back_raises_the_alarm_for_a_day(
    site: StandingPlant, monkeypatch: pytest.MonkeyPatch
) -> None:
    _serve(monkeypatch)
    start = site.at(FIRST + DAY, 12)
    alarms = []
    for index in range(3):
        site.clock(start + index * PACE)
        refuse_satellite_request(timezone.now())
        assert _turn(site, timezone.now()) == 1
        assert _open() == []
        alarms.append(alarm_count("weather_history_stopped", timezone.now()))
    assert alarms == [0, 0, 1]
    client, _ = verified_admin()
    page = client.get(reverse("admin:workspace_settings")).content.decode()
    assert "refused and accepted again 3 times in the last 24 hours" in page

    later = delivery_health(start + DAY)
    assert later.alarms.get("weather_history_stopped", 0) == 0


def test_the_light_waits_for_the_morning(
    site: StandingPlant, monkeypatch: pytest.MonkeyPatch
) -> None:
    refuse_satellite_request(timezone.now())
    requests = _serve(monkeypatch)
    with monkeypatch.context() as busy:
        busy.setattr(access_probe, "morning_forecast_active", lambda *_args: True)
        assert _turn(site, site.at(FIRST + DAY, 9)) == 0
        deliver_access_probe(WeatherIncident.objects.get().service_id)
    assert requests == []
    assert _turn(site, site.at(FIRST + DAY, 13)) == 1
    assert _open() == []


def test_other_refusals_stay_for_a_person(
    site: StandingPlant, monkeypatch: pytest.MonkeyPatch
) -> None:
    endpoint = refuse_satellite_request(timezone.now())
    price = WeatherIncident.objects.create(
        service=endpoint.service,
        kind="pricing_underestimated",
        scope="endpoint",
        scope_key="endpoint:satellite:satellite",
        endpoint="satellite",
        exchange_kind="satellite",
        generation=endpoint.generation + 1,
        opened_at=endpoint.opened_at,
        last_observed_at=endpoint.last_observed_at,
        site_scoped_origin=True,
        observed_weight=9,
    )
    _serve(monkeypatch)
    assert _turn(site, site.at(FIRST + DAY, 13)) == 1
    price.refresh_from_db()
    assert (_open(), price.status) == (["pricing_underestimated"], "open")


def test_satellites_are_not_asked_while_the_whole_access_is_refused(
    site: StandingPlant, monkeypatch: pytest.MonkeyPatch
) -> None:
    refuse_satellite_request(timezone.now())
    deny_access(timezone.now())
    requests = _serve(monkeypatch)
    assert _turn(site, site.at(FIRST + DAY, 13)) == 0
    assert (requests, _open()) == ([], ["endpoint_refused", "unknown_denial"])


def test_nothing_is_asked_without_a_plant_that_the_satellites_see(
    site: StandingPlant, monkeypatch: pytest.MonkeyPatch
) -> None:
    refuse_satellite_request(timezone.now())
    requests = _serve(monkeypatch)
    monkeypatch.setattr(access_probe, "satellite_area_supported", lambda *_place: False)
    assert _turn(site, site.at(FIRST + DAY, 13)) == 0
    deliver_access_probe(WeatherIncident.objects.get().service_id)
    assert (requests, _open()) == ([], ["endpoint_refused"])
# Run once beside this change.
