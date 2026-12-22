from datetime import timedelta

import httpx
import pytest
from django.utils import timezone

from pyracast.background.clock import Clock
from pyracast.epias import AUTH_URL, EpiasClient
from pyracast.hosted_weather.models import WeatherService
from pyracast.metering import official_schedules
from pyracast.metering.market_admission import reserve
from pyracast.metering.models import MarketAccount, OfficialScheduleJob
from pyracast.metering.official_schedule_runtime import run_official_schedule_job
from pyracast.openmeteo.series import Model
from tests.support.domain import NOW
from tests.support.official_schedule_jobs import TODAY, JobProvider, manual_mapping
from tests.support.plant_operations import make_plant
from tests.support.weather_loads import (
    DAY,
    SECOND,
    WeatherKey,
    WeatherScenario,
    midnight,
    weather_answer,
)
from tests.support.weather_loads import weather as weather
from tests.test_weather_loads import JUNE, _missing_keys, _new_load

pytestmark = pytest.mark.django_db(transaction=True)


def test_one_odd_refusal_does_not_stop_the_market_account_for_years(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(Clock, "elapsed", lambda _clock: 0.0)
    system, plant = make_plant(monkeypatch)
    monkeypatch.setattr(official_schedules, "get_epias_client", JobProvider)
    mapping = manual_mapping(system, plant)
    job = OfficialScheduleJob.objects.create(
        mapping=mapping, target_date=TODAY, available_at=NOW, retry_until=NOW + timedelta(days=1)
    )
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    epoch = str(int(NOW.timestamp()) + 60)

    def answer(request: httpx.Request) -> httpx.Response:
        if str(request.url) == AUTH_URL:
            return httpx.Response(201, text="TGT-1-test")
        return httpx.Response(429, headers={"Retry-After": epoch})

    with httpx.Client(transport=httpx.MockTransport(answer)) as http:
        client = EpiasClient(http, username="u-test", password="p-test")  # noqa: S106
        monkeypatch.setattr(official_schedules, "get_epias_client", lambda: client)
        assert not run_official_schedule_job(job.pk, now=NOW)
    OfficialScheduleJob.objects.create(
        mapping=mapping, target_date=TODAY - timedelta(days=1), available_at=NOW
    )
    later = NOW + timedelta(days=2)
    monkeypatch.setattr(timezone, "now", lambda: later)
    pause = MarketAccount.objects.get().provider_pause_until
    assert reserve(later) is not None, f"market account paused until {pause}"


def test_one_odd_refusal_does_not_stop_weather_for_years(
    weather: WeatherScenario, caplog: pytest.LogCaptureFixture
) -> None:
    key = WeatherKey(Model.ICON_GLOBAL, midnight(JUNE))
    load = _new_load(weather, _missing_keys(weather, {key}))
    epoch = str(int(weather.clock.now.timestamp()) + 60)
    weather.answer = lambda _: httpx.Response(429, headers={"Retry-After": epoch})
    weather.slice(load.pk)
    until = WeatherService.objects.get(mode="paid").rate_limited_until
    assert until is not None
    assert until <= weather.clock.now + DAY + 60 * SECOND
    assert caplog.text.count("retry_after_shortened service=weather") == 1
    weather.answer = weather_answer
    weather.clock.now += 2 * DAY
    weather.reconcile()
    assert weather.publish(), f"weather purchases paused until {until}"
