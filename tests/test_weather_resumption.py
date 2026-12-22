from collections.abc import Callable
from datetime import datetime
from itertools import pairwise

import httpx
import pytest
from django.urls import reverse

from pyracast.hosted_weather.models import WeatherFeed, WeatherPointSpend
from pyracast.method_forecasts.weather_history_progress import attention_points
from pyracast.openmeteo.series import Model
from pyracast.plants.models import Plant
from tests.support.weather_loads import (
    DAY,
    HOUR,
    SECOND,
    WeatherKey,
    WeatherScenario,
    addressed_to,
    midnight,
    request_key,
    seed_held,
    weather_answer,
    weather_feed,
)
from tests.support.weather_loads import weather as weather
from tests.test_weather_extensions import _facts, _ready, _verified
from tests.test_weather_loads import JUNE, _missing_keys, _new_load

pytestmark = pytest.mark.django_db(transaction=True)

MINUTE = 60 * SECOND


def _advance(weather: WeatherScenario, until: datetime, step: int = 30) -> None:
    while weather.clock.now < until:
        weather.reconcile()
        for message in weather.publish_weather():
            weather.deliver(message.args[0])
        weather.clock.advance(step * MINUTE)


def _plant_missing_one_run(weather: WeatherScenario) -> Plant:
    return _missing_keys(weather, {WeatherKey(Model.ICON_GLOBAL, midnight(JUNE))})


def test_a_service_down_for_a_day_is_asked_seldom_and_finishes_after_its_return(
    weather: WeatherScenario,
) -> None:
    load = _new_load(weather, _plant_missing_one_run(weather))
    began = weather.clock.now
    weather.answer = lambda _: httpx.Response(503)
    _advance(weather, began + DAY)
    assert len(weather.requests) <= 6 + 6

    load.refresh_from_db()
    assert load.stop_reason == "provider_unavailable"
    weather.answer = weather_answer
    _advance(weather, weather.clock.now + 30 * HOUR)
    load.refresh_from_db()
    assert (load.status, load.failures) == ("active", 0)
    assert load.entry_complete_at is not None


def test_ten_points_that_stopped_together_start_again_a_minute_apart(
    weather: WeatherScenario,
) -> None:
    plants = [weather.plant(f"Plant {n}", latitude=37 + n / 2) for n in range(10)]
    for plant in plants:
        weather_feed(plant, "stopped", failures=6)
    healthy = weather.plant("Healthy", latitude=36.5)
    weather_feed(healthy, next_work_at=weather.clock.now, next_work_tier=0)
    weather.clock.advance(5 * MINUTE)

    for message in weather.publish_weather():
        weather.deliver(message.args[0])
    assert all(addressed_to(healthy, request) for _, request in weather.requests)
    weather.reconcile()

    stopped = WeatherFeed.objects.filter(failures=6)
    assert not stopped.filter(status="stopped").exists()
    starts = sorted(at for at in stopped.values_list("next_work_at", flat=True) if at)
    assert len(starts) == 10
    assert all(later - earlier >= MINUTE for earlier, later in pairwise(starts))


def test_only_one_stopped_point_asks_a_service_that_is_still_down(
    weather: WeatherScenario,
) -> None:
    for n in range(10):
        weather_feed(weather.plant(f"Plant {n}", latitude=37 + n / 2), "stopped", failures=6)
    began = weather.clock.now
    weather.answer = lambda _: httpx.Response(503)
    _advance(weather, began + DAY)
    assert 5 <= len(weather.requests) <= 6


@pytest.mark.parametrize("reason", ["request_refused", "processing_failed", "provider_run_empty"])
def test_a_stop_that_does_not_pass_by_itself_waits_for_a_person(
    weather: WeatherScenario, reason: str
) -> None:
    load = weather_feed(_plant_missing_one_run(weather), "stopped", failures=6, stop_reason=reason)
    _advance(weather, weather.clock.now + DAY, step=60)
    load.refresh_from_db()
    assert (load.status, load.stop_reason) == ("stopped", reason)
    assert not weather.requests


def test_a_refused_key_keeps_a_passing_stop_stopped(
    weather: WeatherScenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    load = weather_feed(_plant_missing_one_run(weather), "stopped", failures=6)
    monkeypatch.setattr(
        "pyracast.method_forecasts.weather_resumption.account_refusal",
        lambda _service: "provider_authentication_failed",
    )
    _advance(weather, weather.clock.now + DAY, step=60)
    load.refresh_from_db()
    assert load.status == "stopped"
    assert not weather.requests


def test_the_alarm_and_the_console_keep_a_point_that_is_being_tried_again(
    weather: WeatherScenario,
) -> None:
    load = weather_feed(_plant_missing_one_run(weather), "stopped", failures=6)

    def page() -> str:
        response = weather.client.get(
            reverse("admin:workspace_settings"), headers={"Accept-Language": "en"}
        )
        return response.content.decode()

    assert "Starts again by itself" in page()
    weather.clock.advance(4 * HOUR)
    weather.reconcile()
    load.refresh_from_db()
    assert load.status == "active"
    assert attention_points(weather.clock.now, "weather_history_stopped").get() == load
    assert "Trying the weather service again" in page()


@pytest.mark.parametrize("answer", [httpx.Response, None], ids=["down", "back"])
def test_earlier_history_starts_again_after_hours(
    weather: WeatherScenario, answer: Callable[[int], httpx.Response] | None
) -> None:
    plant = weather.plant()
    _ready(plant)
    _facts(weather, plant)
    _verified(weather)
    weather.reconcile()
    WeatherPointSpend.objects.update(
        extension_status="stopped",
        extension_stop_reason="provider_unavailable",
        extension_stop_generation=1,
        extension_stopped_at=weather.clock.now,
        extension_failures=6,
        extension_next_work_at=None,
        extension_next_attempt_at=None,
    )
    weather.answer = (lambda _: answer(503)) if answer else weather_answer
    weather.clock.advance(4 * HOUR - MINUTE)
    weather.reconcile()
    assert WeatherPointSpend.objects.get().extension_status == "stopped"
    weather.clock.advance(MINUTE)
    weather.reconcile()
    for message in weather.publish_weather():
        weather.deliver(message.args[0])
    spend = WeatherPointSpend.objects.get()
    expected = ("stopped", 7) if answer else ("active", 0)
    assert (spend.extension_status, spend.extension_failures) == expected


def test_a_span_the_working_service_keeps_failing_on_does_not_block_the_others(
    weather: WeatherScenario,
) -> None:
    faulty = WeatherKey(Model.ICON_GLOBAL, midnight(JUNE + DAY))
    sibling = WeatherKey(Model.ICON_GLOBAL, midnight(JUNE))
    load = _new_load(weather, _missing_keys(weather, {faulty, sibling}))
    weather.answer = lambda request: (
        httpx.Response(503) if request_key(request) == faulty else weather_answer(request)
    )
    weather.slice(load.pk)
    weather.clock.advance(MINUTE)
    elsewhere = weather.plant("Elsewhere", latitude=36.5, approved=False)
    seed_held(elsewhere, {sibling}, fetched_at=weather.clock.now)
    _advance(weather, weather.clock.now + 8 * HOUR)
    assert sibling in [request_key(request) for _, request in weather.requests]
    load.refresh_from_db()
    assert load.status == "active"
