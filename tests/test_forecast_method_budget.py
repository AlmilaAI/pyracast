from collections import Counter
from dataclasses import replace
from datetime import date, timedelta
from time import perf_counter
from tracemalloc import get_traced_memory, start, stop
from typing import TYPE_CHECKING, Any

import pytest

from pyracast.forecast_method import chain, irradiance
from pyracast.forecast_method.contract import (
    DatedLayout,
    FixedMount,
    Member,
    MethodInput,
    MethodOutput,
    Mount,
    PanelArray,
    SingleAxisMount,
    Site,
)
from pyracast.forecast_method.method import OPEN_BLEND_V2_TRACKER
from pyracast.forecast_method.open_blend import world_hours
from tests.support.open_blend import fixed_weather_inputs, with_layouts

if TYPE_CHECKING:
    from collections.abc import Callable

TARGETS = (date(2026, 11, 30), date(2026, 12, 1))
FOUR_ARRAYS = (
    PanelArray(0.25, FixedMount(10, 90), -0.004, 15, 0),
    PanelArray(0.25, FixedMount(10, 270), -0.004, 15, 0),
    replace(OPEN_BLEND_V2_TRACKER, dc_share=0.3),
    PanelArray(0.2, FixedMount(25, 200), -0.0035, 25, 1.2),
)


def _year_of_history() -> MethodInput:
    return fixed_weather_inputs(TARGETS, 395, Site(39, 35, 1000), "Europe/Istanbul")


def _within_budget(run: Callable[[], MethodOutput]) -> MethodOutput:
    start()
    started = perf_counter()
    try:
        result = run()
        elapsed = perf_counter() - started
        _, peak = get_traced_memory()
    finally:
        stop()

    print(f"Forecast budget: {elapsed:.3f} s, {peak / 1_000_000:.3f} MB peak traced allocation")
    assert elapsed <= 60
    assert peak <= 300_000_000
    assert tuple(day.day for day in result.days) == TARGETS
    for day in result.days:
        assert day.status == "issued"
        assert day.members_used == tuple(Member)
        assert day.diagnostics.analog_history_hours >= 400
        assert len(day.hours) == 24
    return result


def test_forecast_stays_within_the_time_and_memory_budget() -> None:
    from pyracast.forecast_method.method import forecast

    inputs = _year_of_history()

    _within_budget(lambda: forecast("open-blend-v2", inputs))


def test_four_arrays_stay_within_the_time_and_memory_budget() -> None:
    from pyracast.forecast_method.candidates import replay_forecast

    inputs = _year_of_history()
    first_day = inputs.plant.facts_by_date[0].first_day
    four = with_layouts(inputs, DatedLayout(first_day, FOUR_ARRAYS))

    _within_budget(lambda: replay_forecast("open-blend-v3", four))


def test_the_shared_correction_stays_within_the_time_and_memory_budget() -> None:
    from pyracast.shared_correction.base_record import BaseRecord
    from pyracast.shared_correction.version import open_blend_v5_shared

    inputs = _year_of_history()

    result = _within_budget(lambda: open_blend_v5_shared(BaseRecord(inputs)))

    assert result.version == "open-blend-v5-shared"


def test_monthly_layouts_compute_only_the_arrays_in_force_within_the_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.forecast_method.candidates import replay_forecast

    inputs = _year_of_history()
    first_day = inputs.plant.facts_by_date[0].first_day
    monthly = tuple(
        DatedLayout(first_day + timedelta(days=31 * month), FOUR_ARRAYS) for month in range(13)
    )
    never = PanelArray(1.0, SingleAxisMount(0.0, 0.3, 60.0, False), -0.004, 29, 0)
    late = DatedLayout(TARGETS[-1] + timedelta(days=1), (never,))
    dated = with_layouts(inputs, *monthly, late)
    plane_hours: list[int] = []
    mounts: list[Mount] = []
    skies: list[int] = []
    member_calls: list[tuple[int, int, int]] = []
    plane_angles, mount_plane, hour_sky = (
        irradiance.plane_angles,
        irradiance.mount_plane,
        chain.hour_sky,
    )
    hourly_chain = chain.hourly_chain

    def counted_plane(tilt: Any, *args: Any) -> Any:
        plane_hours.append(len(tilt))
        return plane_angles(tilt, *args)

    def recorded_mount(mount: Mount, *args: Any) -> Any:
        mounts.append(mount)
        return mount_plane(mount, *args)

    def counted_sky(site: Any, weather: Any, *path: Any) -> Any:
        skies.append(len(weather.starts))
        return hour_sky(site, weather, *path)

    def per_member(*args: Any) -> Any:
        before = (len(plane_hours), len(skies))
        result = hourly_chain(*args)
        member_calls.append((sum(plane_hours[before[0] :]), len(skies) - before[1], skies[-1]))
        return result

    monkeypatch.setattr(irradiance, "plane_angles", counted_plane)
    monkeypatch.setattr(irradiance, "mount_plane", recorded_mount)
    monkeypatch.setattr(chain, "hour_sky", counted_sky)
    monkeypatch.setattr(chain, "hourly_chain", per_member)

    _within_budget(lambda: replay_forecast("open-blend-v3", dated))

    hours = len(world_hours(dated))
    assert member_calls == [(4 * hours, 1, hours)] * len(Member)
    assert never.mount not in mounts
    assert Counter(type(mount) for mount in mounts) == {
        FixedMount: 3 * 13 * len(Member),
        SingleAxisMount: 13 * len(Member),
    }
# Run once beside this change.
