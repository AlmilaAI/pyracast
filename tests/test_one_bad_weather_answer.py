from collections.abc import Callable
from itertools import pairwise

import httpx
import pytest
from django.urls import reverse

from pyracast.hosted_weather.models import HostedRunRecheck
from pyracast.openmeteo.series import Model
from tests.support.weather_loads import (
    DAY,
    HOUR,
    WeatherKey,
    WeatherScenario,
    midnight,
    request_key,
    weather_answer,
)
from tests.support.weather_loads import weather as weather
from tests.test_weather_loads import JUNE, _missing_keys, _new_load

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.mark.parametrize(
    "bad",
    [
        pytest.param(lambda: httpx.Response(503), id="503"),
        pytest.param(lambda: httpx.Response(200, text="<html>Bad gateway</html>"), id="html-200"),
        pytest.param(lambda: httpx.Response(404, text="<html>Not found</html>"), id="404"),
    ],
)
def test_one_bad_answer_does_not_end_the_history(
    weather: WeatherScenario, bad: Callable[[], httpx.Response]
) -> None:
    faulty = WeatherKey(Model.ICON_GLOBAL, midnight(JUNE + DAY))
    sibling = WeatherKey(Model.ICON_GLOBAL, midnight(JUNE))
    load = _new_load(weather, _missing_keys(weather, {faulty, sibling}))
    sent: list[WeatherKey] = []

    def respond(request: httpx.Request) -> httpx.Response:
        sent.append(request_key(request))
        return bad() if len(sent) == 1 else weather_answer(request)

    weather.answer = respond
    for _ in range(4):
        for message in weather.publish():
            weather.deliver(message.args[0])
        load.refresh_from_db()
        weather.clock.now = max(weather.clock.now, load.next_attempt_at or weather.clock.now)
    assert (load.status, load.stop_reason) == ("active", "")
    assert set(sent) == {faulty, sibling}


def _short_column(request: httpx.Request, column: str) -> httpx.Response:
    payload = weather_answer(request, empty=True).json()
    payload["hourly"][column].pop()
    return httpx.Response(200, json=payload)


@pytest.mark.parametrize(
    "bad",
    [
        pytest.param(lambda _: httpx.Response(200, json={"hourly": ["odd"]}), id="odd-shape"),
        pytest.param(
            lambda request: _short_column(request, "direct_normal_irradiance"), id="short-column"
        ),
        pytest.param(lambda request: _short_column(request, "time"), id="short-time-axis"),
    ],
)
def test_a_span_that_stays_unreadable_is_set_aside_while_the_history_goes_on(
    weather: WeatherScenario, bad: Callable[[httpx.Request], httpx.Response]
) -> None:
    faulty = WeatherKey(Model.ICON_GLOBAL, midnight(JUNE + DAY))
    sibling = WeatherKey(Model.ICON_GLOBAL, midnight(JUNE))
    load = _new_load(weather, _missing_keys(weather, {faulty, sibling}))
    began = weather.clock.now
    weather.answer = lambda request: (
        bad(request) if request_key(request) == faulty else weather_answer(request)
    )
    while weather.clock.now < began + 33 * HOUR:
        weather.reconcile()
        for message in weather.publish_weather():
            weather.deliver(message.args[0])
        weather.clock.advance(HOUR)

    asked = [at - began for at, request in weather.requests if request_key(request) == faulty]
    gaps = [later - earlier for earlier, later in pairwise(asked)]
    assert [round(gap / HOUR) for gap in gaps] == [1, 6, 24]
    assert sum(request_key(request) == sibling for _, request in weather.requests) == 1
    load.refresh_from_db()
    assert (load.status, load.stop_reason) == ("active", "")
    item = HostedRunRecheck.objects.get(last_validated_outcome="malformed_response")
    assert item.due_at is not None
    assert item.due_at > weather.clock.now + 25 * DAY

    page = weather.client.get(
        reverse("admin:workspace_settings"), headers={"Accept-Language": "en"}
    ).content.decode()
    assert "Set aside after bad answers" in page
    assert "The response could not be read" in page


def test_a_service_that_answers_nothing_readable_stops_the_feed(weather: WeatherScenario) -> None:
    keys = {WeatherKey(Model.ICON_GLOBAL, midnight(JUNE + n * DAY)) for n in range(12)}
    load = _new_load(weather, _missing_keys(weather, keys))
    weather.answer = lambda _: httpx.Response(200, text="<html>Maintenance</html>")
    for _ in range(6):
        weather.slice(load.pk)
        load.refresh_from_db()
        weather.clock.now = load.next_attempt_at or weather.clock.now
    assert (load.status, load.stop_reason) == ("stopped", "unreadable_response")
    assert len(weather.requests) == 6
