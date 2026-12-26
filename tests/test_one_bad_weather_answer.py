from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import pairwise

import httpx
import pytest
from django.urls import reverse

from pyracast.hosted_weather.models import HostedRunRecheck, WeatherFeed, WeatherHistorySettings
from pyracast.method_forecasts.weather_history_spending import month_start
from pyracast.openmeteo.series import Model
from tests.support.weather_accounts import seed_calls
from tests.support.weather_loads import (
    DAY,
    ENTRY_START,
    HOUR,
    WeatherKey,
    WeatherScenario,
    midnight,
    missing_keys,
    new_load,
    request_key,
    weather_answer,
)
from tests.support.weather_loads import weather as weather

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
    faulty = WeatherKey(Model.ICON_GLOBAL, midnight(ENTRY_START + DAY))
    sibling = WeatherKey(Model.ICON_GLOBAL, midnight(ENTRY_START))
    load = new_load(weather, missing_keys(weather, {faulty, sibling}))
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


def _wrong_light(request: httpx.Request) -> httpx.Response:
    payload = weather_answer(request).json()
    payload["hourly"]["shortwave_radiation"][10] = 360_000
    return httpx.Response(200, json=payload)


@pytest.mark.parametrize(
    "bad",
    [
        pytest.param(lambda _: httpx.Response(200, json={"hourly": ["odd"]}), id="odd-shape"),
        pytest.param(
            lambda request: _short_column(request, "direct_normal_irradiance"), id="short-column"
        ),
        pytest.param(lambda request: _short_column(request, "time"), id="short-time-axis"),
        pytest.param(_wrong_light, id="wrong-light"),
    ],
)
def test_a_span_that_stays_unreadable_is_set_aside_while_the_history_goes_on(
    weather: WeatherScenario, bad: Callable[[httpx.Request], httpx.Response]
) -> None:
    faulty = WeatherKey(Model.ICON_GLOBAL, midnight(ENTRY_START + DAY))
    sibling = WeatherKey(Model.ICON_GLOBAL, midnight(ENTRY_START))
    load = new_load(weather, missing_keys(weather, {faulty, sibling}))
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


def settings_page(weather: WeatherScenario) -> str:
    response = weather.client.get(
        reverse("admin:workspace_settings"), headers={"Accept-Language": "en"}
    )
    return " ".join(response.content.decode().split())


@dataclass(frozen=True)
class SetAside:
    weather: WeatherScenario
    feed: WeatherFeed
    key: WeatherKey

    def turn(self) -> None:
        self.weather.reconcile()
        for message in self.weather.publish_weather():
            self.weather.deliver(message.args[0])

    def asked(self) -> int:
        return sum(request_key(request) == self.key for _, request in self.weather.requests)

    def settings(self) -> str:
        return settings_page(self.weather)


@pytest.fixture
def set_aside(weather: WeatherScenario) -> SetAside:
    """A span asked for once, unreadable, and due again an hour later."""
    weather.clock.now = datetime(2026, 12, 31, 10, tzinfo=UTC)
    key = WeatherKey(Model.ICON_GLOBAL, midnight(ENTRY_START + DAY))
    feed = new_load(weather, missing_keys(weather, {key}))
    weather.answer = lambda _: httpx.Response(200, json={"hourly": ["odd"]})
    span = SetAside(weather, feed, key)
    span.turn()
    assert span.asked() == 1
    return span


def test_a_span_held_back_by_the_repair_limit_stays_listed_until_it_is_answered(
    set_aside: SetAside,
) -> None:
    weather = set_aside.weather
    WeatherHistorySettings.objects.update(calls_per_point_repair_month=1)
    for hours in (2, 7):
        weather.clock.advance(hours * HOUR)
        set_aside.turn()
    assert set_aside.asked() == 2

    page = set_aside.settings()
    assert "Set aside after bad answers" in page
    assert (
        "The response could not be read · Monthly repair limit reached · Resumes 1 Jan 2027" in page
    )
    assert "The plant has nothing to do." in page

    weather.answer = weather_answer
    weather.clock.now = datetime(2027, 1, 1, 1, tzinfo=UTC)
    for _ in range(3):
        set_aside.turn()
        weather.clock.advance(HOUR)
    assert set_aside.asked() == 3
    assert "Set aside after bad answers" not in set_aside.settings()


def _spend_the_month(span: SetAside) -> None:
    seed_calls(month_start(span.weather.clock.now), 10_000)


def _stop_the_point(span: SetAside) -> None:
    WeatherFeed.objects.filter(pk=span.feed.pk).update(
        status="stopped",
        stop_reason="request_refused",
        stopped_at=span.weather.clock.now,
        stop_generation=1,
        next_work_at=None,
        next_work_tier=None,
    )


STOPPED = "Stopped: The weather service refused the requests"


@pytest.mark.parametrize(
    ("hold", "hours", "says"),
    [
        pytest.param(_spend_the_month, 0, "Monthly limit reached · Resumes 1 ", id="month-spent"),
        pytest.param(_spend_the_month, 6, "Monthly limit reached · Resumes 1 ", id="due-in-month"),
        pytest.param(_stop_the_point, 0, STOPPED, id="stopped"),
        pytest.param(_stop_the_point, 6, STOPPED, id="due-while-stopped"),
        pytest.param(lambda _: None, 0, "Next attempt: 31 Dec 2026, 14:00", id="not-yet-due"),
        pytest.param(lambda _: None, 6, "Scheduled for weather collection", id="next-in-turn"),
    ],
)
def test_a_set_aside_span_says_what_it_waits_for(
    set_aside: SetAside, hold: Callable[[SetAside], None], hours: int, says: str
) -> None:
    hold(set_aside)
    set_aside.weather.clock.advance(hours * HOUR)

    assert f"The response could not be read · {says}" in set_aside.settings()


def test_a_span_due_after_the_monthly_reset_names_its_own_time(set_aside: SetAside) -> None:
    _spend_the_month(set_aside)
    HostedRunRecheck.objects.filter(last_validated_outcome="malformed_response").update(
        due_at=datetime(2027, 1, 30, 11, tzinfo=UTC)
    )

    assert "The response could not be read · Next attempt: 30 Jan 2027, 14:00" in (
        set_aside.settings()
    )


@pytest.mark.parametrize("hours", [0, 6], ids=["not-yet-due", "due"])
def test_a_span_that_the_point_no_longer_needs_leaves_the_list(
    set_aside: SetAside, hours: int
) -> None:
    set_aside.weather.clock.advance(hours * HOUR)
    WeatherFeed.objects.filter(pk=set_aside.feed.pk).update(
        entry_first_day=set_aside.feed.entry_until_day - DAY
    )

    assert "Set aside after bad answers" not in set_aside.settings()


@pytest.mark.parametrize(
    "answer",
    [
        pytest.param(lambda _: httpx.Response(200, text="<html>Maintenance</html>"), id="html"),
        pytest.param(_wrong_light, id="wrong-light"),
    ],
)
def test_a_service_that_answers_nothing_readable_stops_the_feed(
    weather: WeatherScenario, answer: Callable[[httpx.Request], httpx.Response]
) -> None:
    keys = {WeatherKey(Model.ICON_GLOBAL, midnight(ENTRY_START + n * DAY)) for n in range(12)}
    load = new_load(weather, missing_keys(weather, keys))
    weather.answer = answer
    began = weather.clock.now
    for _ in range(6):
        weather.slice(load.pk)
        load.refresh_from_db()
        weather.clock.now = load.next_attempt_at or weather.clock.now
    assert (load.status, load.stop_reason) == ("stopped", "unreadable_response")
    assert len(weather.requests) == 6
    assert all(at < began + 24 * HOUR for at, _ in weather.requests)

    page = settings_page(weather)
    assert "The response could not be read · Stopped: The response could not be read" in page
    assert "Next attempt" not in page
