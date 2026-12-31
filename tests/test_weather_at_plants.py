from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from threading import Barrier
from unittest.mock import patch

import numpy as np
import pytest
from django.db import connection, connections
from django.test.utils import CaptureQueriesContext

from pyracast.accounts.authorization import Member
from pyracast.forecast_method.contract import FloatArray, Site
from pyracast.method_forecasts import kept_light
from pyracast.method_forecasts.centre_weather import RecordedRuns, read_source
from pyracast.method_forecasts.inputs import Prepared
from pyracast.regions.models import RegionStatus
from pyracast.regions.operations import submit_region
from pyracast.regions.review import set_review_status
from pyracast.shared_correction.centre_light import CentreWeather
from pyracast.stored_data import DamagedStoredDataError
from pyracast.weather_centres import reads
from pyracast.weather_centres.models import CentreRun
from pyracast.weather_centres.runs import (
    Source,
    cloud_run,
    ensemble_run,
    morning_run,
    weathernext_runs,
)
from pyracast.weather_centres.values import MISSING_LIGHT, digest, packed, unpacked
from tests.support.centre_weather import stored_run
from tests.support.domain import make_system
from tests.support.shared_correction import invented_plant

pytestmark = pytest.mark.django_db(transaction=True)

DAY = date(2026, 12, 1)
YESTERDAY = DAY - timedelta(days=1)
NOW = datetime(2026, 12, 1, 12, tzinfo=UTC)
WEST = Site(39, 35.249, 500)
EAST = Site(39, 35.251, 500)
NORTH = Site(39.5, 35.5, 500)


def _store(row: CentreRun, values: FloatArray) -> CentreRun:
    row.layout.update(shape=list(values.shape), per_unit=1)
    row.content = packed(values, 1)
    row.sha256 = digest(row.content)
    row.save()
    return row


def _grid(day: date = DAY, offset: int = 0) -> CentreRun:
    row = stored_run(WEST, ensemble_run(day), 0.5)
    row.layout.update(
        latitudes={"first": 37, "step": 0.5, "count": 9},
        longitudes={"first": 33, "step": 0.5, "count": 9},
    )
    grid = np.arange(81, dtype=float).reshape(9, 9) + offset
    return _store(row, np.broadcast_to(grid, (5, 10, 9, 9)))


def _weather(site: Site) -> CentreWeather:
    inputs = invented_plant((DAY,), 1, site=site)
    prepared = Prepared(inputs, {"as_of": NOW.isoformat()}, {}, {}, 0)
    return prepared.centre(DAY, "open-blend-v7")


def _check(weather: CentreWeather, cell: int, point: int) -> None:
    met = weather.met_office[DAY]
    assert met.at_the_stamp
    for values, expected in (
        (weather.ensemble[DAY], cell),
        (weather.ensemble[YESTERDAY], cell + 1),
        (met.total, cell**2 + 164),
        (met.direct, cell),
        (weather.weathernext[DAY], point),
        (weather.weathernext[YESTERDAY], point + 1),
        (weather.clouds[DAY][:, :21], point),
    ):
        np.testing.assert_array_equal(values, expected)
        assert not values.flags.writeable
    assert np.isnan(weather.clouds[DAY][:, 21:]).all()


def test_one_read_of_each_map_serves_all_approved_plants() -> None:
    # The first approved location is outside the grid and came after the point runs.
    system = make_system(approved=True)
    for name, site in (("West", WEST), ("North", NORTH)):
        region = submit_region(
            Member(system.member),
            system.tenant.pk,
            name=name,
            latitude=site.latitude,
            longitude=site.longitude,
        )
        set_review_status(region, RegionStatus.APPROVED, now=NOW)
    grid = _grid()
    _grid(YESTERDAY, 1)
    met = stored_run(WEST, morning_run(DAY), 0.5)
    met.layout = grid.layout | {"light_is": "at_the_stamp"}
    cells = np.arange(81, dtype=float).reshape(9, 9)
    _store(met, np.repeat(np.stack([cells**2, cells])[:, None], 15, axis=1))
    for run in (cloud_run(DAY), weathernext_runs(DAY)[0], weathernext_runs(YESTERDAY)[0]):
        row = stored_run(WEST, run, 0.5)
        row.layout["points"].append([39.5, 35.5])
        west = np.full(row.layout["shape"], 31.0 if run.day == DAY else 32.0)
        _store(row, np.concatenate([west, west + 42]))

    with patch.object(reads, "unpacked", wraps=unpacked) as unpack:
        with CaptureQueriesContext(connection) as cold:
            west_weather = _weather(WEST)
        assert unpack.call_count == 8
        unpack.reset_mock()
        with CaptureQueriesContext(connection) as warm:
            north_weather = _weather(NORTH)
        unpack.assert_not_called()
    assert len(cold) <= 14
    assert len(warm) == 4
    _check(west_weather, 40, 31)
    _check(north_weather, 50, 73)
    # Across the edge only the three grids need another read.
    with patch.object(reads, "unpacked", wraps=unpacked) as moved:
        _check(_weather(EAST), 41, 31)
        assert moved.call_count == 3


def _light(site: Site, day: date = DAY, recorded: RecordedRuns | None = None) -> FloatArray:
    reading = read_source(Source.ENSEMBLE, site, day, day, known_at=NOW, recorded=recorded)
    light: FloatArray = reading.by_day[day]
    return light


def test_moving_across_a_grid_edge_inside_one_weather_point_changes_the_light() -> None:
    _grid()
    with patch.object(reads, "unpacked", wraps=unpacked) as unpack:
        np.testing.assert_array_equal(_light(WEST), 40)
        np.testing.assert_array_equal(_light(EAST), 41)
        np.testing.assert_array_equal(_light(Site(39, 35.49, 0)), 41)
        np.testing.assert_array_equal(_light(WEST), 40)
        assert unpack.call_count == 2
    row = CentreRun.objects.get()
    _store(row, np.full(row.layout["shape"], float(MISSING_LIGHT)))
    assert np.isnan(_light(WEST)).all()


@pytest.mark.parametrize("sources", [(Source.ENSEMBLE,), ()])
def test_a_recorded_issue_neither_uses_nor_keeps_shared_light(sources: tuple[Source, ...]) -> None:
    row = _grid()
    recorded = RecordedRuns([row.pk], sources)
    with patch.object(reads, "unpacked", wraps=unpacked) as unpack:
        np.testing.assert_array_equal(_light(WEST), 40)
        np.testing.assert_array_equal(_light(WEST, recorded=recorded), 40)
        np.testing.assert_array_equal(_light(EAST, recorded=recorded), 41)
        np.testing.assert_array_equal(_light(EAST), 41)
        assert unpack.call_count == 4


@pytest.mark.parametrize("recorded", [None, RecordedRuns([], ())])
def test_the_target_point_is_checked_again_even_when_warm(recorded: RecordedRuns | None) -> None:
    row = stored_run(WEST, weathernext_runs(DAY)[0], 0.5)
    row.save()
    source = Source.WEATHERNEXT
    assert DAY in read_source(source, WEST, DAY, DAY, known_at=NOW).by_day
    CentreRun.objects.filter(pk=row.pk).update(content=b"damaged")
    reading = read_source(source, WEST, DAY, DAY, known_at=NOW, recorded=recorded)
    assert not reading.runs


def test_the_least_recently_used_run_leaves_when_the_values_fill_the_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(kept_light, "_MAX_BYTES", 2 * 5 * 10 * 8)
    days = [DAY - timedelta(days=offset) for offset in range(3)]
    for index, day in enumerate(days):
        _grid(day, index)
    with patch.object(reads, "unpacked", wraps=unpacked) as unpack:
        for index in (0, 1, 0, 2, 0, 1):
            np.testing.assert_array_equal(_light(WEST, days[index]), 40 + index)
        assert unpack.call_count == 4


def test_two_plants_reading_one_map_at_once_keep_both_cells() -> None:
    _grid()
    together = Barrier(2, timeout=10)

    def light(site: Site) -> FloatArray:
        try:
            return _light(site)
        finally:
            connections.close_all()

    def at_once(content: bytes, shape: list[int], per_unit: int, *, said: str) -> FloatArray:
        together.wait()
        return unpacked(content, shape, per_unit, said=said)

    with patch.object(reads, "unpacked", at_once), ThreadPoolExecutor(2) as pool:
        west, east = pool.map(light, [WEST, EAST])
    np.testing.assert_array_equal(west, 40)
    np.testing.assert_array_equal(east, 41)
    with patch.object(reads, "unpacked", wraps=unpacked) as again:
        np.testing.assert_array_equal(_light(WEST), west)
        np.testing.assert_array_equal(_light(EAST), east)
        again.assert_not_called()


def test_a_replaced_map_is_read_anew_and_only_with_its_own_digest() -> None:
    row = _grid()
    np.testing.assert_array_equal(_light(WEST), 40)
    replacement = packed(np.full(row.layout["shape"], 25.0), 1)
    CentreRun.objects.filter(pk=row.pk).update(content=replacement)
    with pytest.raises(DamagedStoredDataError):
        _light(WEST)
    CentreRun.objects.filter(pk=row.pk).update(sha256=digest(replacement))
    np.testing.assert_array_equal(_light(WEST), 25)
