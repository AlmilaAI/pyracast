from datetime import datetime
from itertools import pairwise

import httpx
import pytest
from django.urls import reverse

from pyracast.hosted_weather.models import WeatherFeed
from pyracast.method_forecasts.weather_history_progress import attention_points
from pyracast.openmeteo.series import Model
from pyracast.plants.models import Plant
from tests.support.weather_loads import (
    DAY,
    ENTRY_START,
    HOUR,
    SECOND,
    WeatherKey,
    WeatherScenario,
    addressed_to,
    midnight,
    missing_keys,
    missing_weather,
    new_load,
    request_key,
    seed_held,
    shorten_history,
    weather_answer,
    weather_feed,
)
from tests.support.weather_loads import weather as weather

pytestmark = pytest.mark.django_db(transaction=True)

MINUTE = 60 * SECOND


def _advance(weather: WeatherScenario, until: datetime, step: int = 60) -> None:
    while weather.clock.now < until:
        weather.reconcile()
        for message in weather.publish_weather():
            weather.deliver(message.args[0])
        weather.clock.advance(step * MINUTE)


def _plant_missing_one_run(weather: WeatherScenario) -> Plant:
    return missing_keys(weather, {WeatherKey(Model.ICON_GLOBAL, midnight(ENTRY_START))})


def test_a_service_down_for_a_day_is_asked_seldom_and_finishes_after_its_return(
    weather: WeatherScenario,
) -> None:
    shorten_history(weather)
    load = new_load(weather, _plant_missing_one_run(weather))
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
    shorten_history(weather)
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

    weather_feed(weather.plant("In vain", latitude=36.8), "stopped", failures=7)
    in_vain = WeatherFeed.objects.get(failures=7)
    WeatherFeed.objects.filter(pk=in_vain.pk).update(stopped_at=weather.clock.now - DAY)
    weather.clock.advance(starts[0] - weather.clock.now + SECOND)
    WeatherFeed.objects.filter(failures=6, next_work_at=starts[0]).update(failures=0)
    weather.reconcile()
    assert attention_points(weather.clock.now, "weather_history_stopped").count() == 10
    in_vain.refresh_from_db()
    assert in_vain.status == "stopped"


def test_an_answer_without_data_ends_the_trial_of_a_stopped_point(
    weather: WeatherScenario,
) -> None:
    keys = {WeatherKey(Model.ICON_GLOBAL, midnight(ENTRY_START + n * DAY)) for n in range(21)}
    load = weather_feed(missing_keys(weather, keys), "stopped", failures=6)
    weather.answer = missing_weather
    weather.clock.advance(4 * HOUR)
    weather.reconcile()
    for message in weather.publish_weather():
        weather.deliver(message.args[0])
    assert weather.requests
    load.refresh_from_db()
    assert (load.status, load.failures, load.entry_complete_at) == ("active", 0, None)
    assert not attention_points(weather.clock.now, "weather_history_stopped").exists()


def test_only_one_stopped_point_asks_a_service_that_is_still_down(
    weather: WeatherScenario,
) -> None:
    shorten_history(weather)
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
    shorten_history(weather)
    load = weather_feed(_plant_missing_one_run(weather), "stopped", failures=6, stop_reason=reason)
    _advance(weather, weather.clock.now + DAY)
    load.refresh_from_db()
    assert (load.status, load.stop_reason) == ("stopped", reason)
    assert not weather.requests


def test_a_refused_key_keeps_a_passing_stop_stopped(
    weather: WeatherScenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    shorten_history(weather)
    load = weather_feed(_plant_missing_one_run(weather), "stopped", failures=6)
    monkeypatch.setattr(
        "pyracast.method_forecasts.weather_resumption.account_refusal",
        lambda _service: "provider_authentication_failed",
    )
    _advance(weather, weather.clock.now + DAY)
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


def test_a_span_the_working_service_keeps_failing_on_does_not_block_the_others(
    weather: WeatherScenario,
) -> None:
    faulty = WeatherKey(Model.ICON_GLOBAL, midnight(ENTRY_START + DAY))
    sibling = WeatherKey(Model.ICON_GLOBAL, midnight(ENTRY_START))
    load = new_load(weather, missing_keys(weather, {faulty, sibling}))
    weather.answer = lambda request: (
        httpx.Response(503) if request_key(request) == faulty else weather_answer(request)
    )
    weather.slice(load.pk)
    weather.clock.advance(MINUTE)
    elsewhere = weather.plant("Elsewhere", latitude=36.5, approved=False)
    seed_held(elsewhere, {sibling}, fetched_at=weather.clock.now)
    _advance(weather, weather.clock.now + 8 * HOUR, step=30)
    assert sibling in [request_key(request) for _, request in weather.requests]
    load.refresh_from_db()
    assert load.status == "active"
