from datetime import UTC, datetime, timedelta

import numpy as np
import pytest
from django.utils import timezone

from pyracast.forecast_method.chain import cell_temperature
from pyracast.forecast_method.contract import HourlyWeather, Member, Site
from pyracast.forecast_method.weather_selection import daylight_starts
from pyracast.hosted_weather.plan import HistoryItem
from pyracast.hosted_weather.selection import evaluate_held_weather
from pyracast.method_forecasts.fetching import Fetches, RunOutcome
from pyracast.method_forecasts.inputs import WeatherSite, prepare
from pyracast.method_forecasts.issue import compute_rows
from pyracast.method_forecasts.operator import store_facts
from pyracast.method_forecasts.retrospective_runtime import past_weather_site
from pyracast.openmeteo.access import Mode, configured_access
from pyracast.openmeteo.series import HourWindow, Model
from tests.support.hosted_weather import seed_hosted_run
from tests.support.method_issues import capacity_of
from tests.support.weather_loads import DAY, HOUR, WeatherScenario
from tests.support.weather_loads import weather as weather

pytestmark = pytest.mark.django_db(transaction=True)
SLOT = datetime(2026, 4, 18, 5, 40, tzinfo=UTC)
RUN = SLOT.replace(hour=0, minute=0)


def _site(weather: WeatherScenario, longitude: float, altitude: float) -> WeatherSite:
    weather.clock.now = SLOT - DAY
    plant = weather.plant(longitude=longitude)
    facts = store_facts(
        weather.admin,
        plant,
        altitude,
        RUN.date() - DAY,
        "Survey",
        expected_revision=0,
        region_revision=plant.region.revision,
    )
    weather.clock.now = SLOT
    return past_weather_site(plant, facts, capacity_of(plant), SLOT, Mode.PAID, "net_export")


def _forecast(member: Member, elevation: float, *, missing: int | None = None) -> None:
    ghi: list[float | None] = [300.0] * 72
    if missing is not None:
        ghi[missing] = None
    seed_hosted_run(
        model=member.value,
        kind="single_run",
        run_time=RUN,
        first_hour=RUN,
        hour_count=72,
        latitude=39,
        longitude=35,
        mode="paid",
        cell_latitude=39.1,
        cell_longitude=35.1,
        elevation_m=elevation,
        ghi=ghi,
        dni=[300.0] * 72,
        dhi=[75.0] * 72,
        temperature_2m=[15.0] * 72,
        wind_speed_10m=[2.0] * 72,
        request={},
        fetched_at=SLOT - timedelta(seconds=1),
        sha256="a" * 64,
    )


def test_site_height_controls_geometry_and_the_strict_mismatch_without_rescaling_temperature(
    weather: WeatherScenario,
) -> None:
    _forecast(Member.ICON_GLOBAL, 500)
    _forecast(Member.GFS, 520)
    layouts = []
    for longitude, altitude, mismatch in (
        (35.001, 600.0, False),
        (35.002, 600.1, True),
        (35.004, 1800.0, True),
    ):
        site = _site(weather, longitude, altitude)
        prepared = prepare(site, SLOT, {}, target_days=(SLOT.date(),))
        inputs = prepared.inputs
        assert inputs.plant.site == Site(39, longitude, altitude)
        layouts.append(inputs.plant.layouts_by_date)
        config = site.facts.plant.current_configuration
        assert config is not None
        (issue,) = compute_rows(site, config, prepared, lambda: 0)
        assert issue.diagnostics["elevations_m"] == {"icon_global": 500, "gfs_global": 520}
        assert issue.diagnostics["elevation_mismatch"] is mismatch
        sample = inputs.runs[0].hours[12]
        assert sample.temperature_c == 15
        hourly = HourlyWeather(
            np.array([int(sample.start.timestamp())], dtype="datetime64[s]"),
            np.array([sample.ghi_wm2]),
            np.array([sample.dni_wm2]),
            np.array([sample.dhi_wm2]),
            np.array([sample.temperature_c]),
            np.array([sample.wind_speed_ms]),
        )
        assert cell_temperature(hourly, np.array([[0.0, 500.0]]), 25.0, 1.0)[
            0
        ].tolist() == pytest.approx([15, 30])
    assert layouts[0] == layouts[1] == layouts[2]


def test_private_sunrise_gap_never_requests_a_shared_repair(weather: WeatherScenario) -> None:
    site = _site(weather, 35.004, 1800)
    edge = RUN + 2 * HOUR
    _forecast(Member.ICON_GLOBAL, 2200, missing=2)
    assert edge not in daylight_starts(Site(39, 35, 2200), (edge,))
    assert edge in daylight_starts(site.plant.site, (edge,))
    assert not prepare(site, SLOT, {}, target_days=(SLOT.date(),)).inputs.runs
    item = HistoryItem(Model.ICON_GLOBAL, "single_run", RUN, HourWindow(RUN, RUN + 3 * DAY))
    held = evaluate_held_weather(
        site.point, Mode.PAID, {item: (SLOT.date(),)}, cutoff=SLOT, zone=site.plant.timezone
    )[item]
    assert held.ready
    assert not held.buyable(SLOT + DAY)
    fetches = Fetches(
        configured_access(),
        site.point,
        site.plant.timezone,
        site.slot,
        site.slot,
        None,
        lambda: 0,
        lease_deadline=lambda: timezone.now() + DAY,
        clock=timezone.now,
        wait=lambda _: None,
        read_store=lambda *_: pytest.fail("A held run cannot open the store"),
    )
    (check,) = fetches._member(Member.ICON_GLOBAL, RUN, (SLOT.date(),))
    assert check.outcome == RunOutcome.HELD
    assert not check.requested
    assert weather.requests == []
