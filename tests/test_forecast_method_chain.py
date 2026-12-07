import json
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

import numpy as np
import pytest

if TYPE_CHECKING:
    from pyracast.forecast_method.contract import ChainMatrices, FloatArray, HourlyWeather

GOLDEN = json.loads(
    (Path(__file__).parent / "fixtures" / "forecast_method" / "chain_golden.json").read_text(
        "utf-8"
    )
)


def _weather(hours: dict[str, Any]) -> HourlyWeather:
    from pyracast.forecast_method.contract import HourlyWeather

    return HourlyWeather(
        starts=np.array(
            [instant.removesuffix("Z") for instant in hours["starts"]], "datetime64[s]"
        ),
        **{
            field: np.array(values, dtype=float)
            for field, values in hours.items()
            if field != "starts"
        },
    )


def _select(weather: HourlyWeather, rows: slice) -> HourlyWeather:
    return type(weather)(
        weather.starts[rows],
        weather.ghi[rows],
        weather.dni[rows],
        weather.dhi[rows],
        weather.temperature_c[rows],
        weather.wind_ms[rows],
    )


def _compare(actual: ChainMatrices, power: FloatArray, clear: FloatArray, atol: float = 0) -> None:
    np.testing.assert_allclose(actual.power_mw, power, atol=atol, rtol=0)
    np.testing.assert_allclose(actual.clear_mw, clear, atol=atol, rtol=0)


@pytest.mark.parametrize("case", GOLDEN["chain"], ids=lambda case: case["name"])
def test_power_and_clear_sky_match_the_reference(case: dict[str, Any]) -> None:
    from pyracast.forecast_method.chain import hourly_chain
    from pyracast.forecast_method.contract import Site, TrackerParams

    result = hourly_chain(
        Site(**case["site"]),
        TrackerParams(**case["tracker"]),
        _weather(case["hours"]),
        np.array(case["dc_mw"], dtype=float),
    )
    _compare(result, np.array(case["power_mw"], float), np.array(case["clear_mw"], float), 1e-6)
    for values in (result.power_mw, result.clear_mw):
        assert np.all(values[~np.isnan(values)] >= 0)


@pytest.mark.parametrize("case", GOLDEN["chain"], ids=lambda case: case["name"])
def test_hours_agree_alone_and_in_disjoint_batches(case: dict[str, Any]) -> None:
    from pyracast.forecast_method.chain import hourly_chain
    from pyracast.forecast_method.contract import Site, TrackerParams

    site, tracker = Site(**case["site"]), TrackerParams(**case["tracker"])
    weather, dc = _weather(case["hours"]), np.array(case["dc_mw"], dtype=float)
    all_hours = hourly_chain(site, tracker, weather, dc)
    selections = [slice(row, row + 1) for row in reversed(range(dc.size))]
    selections.extend((slice(0, None, 2), slice(1, None, 2)))
    for rows in selections:
        result = hourly_chain(site, tracker, _select(weather, rows), dc[rows])
        _compare(result, all_hours.power_mw[rows], all_hours.clear_mw[rows], 1e-12)


@pytest.fixture
def daytime_weather() -> HourlyWeather:
    return _weather(
        {
            "starts": ["2026-06-21T08:00:00Z", "2026-06-21T10:00:00Z"],
            "ghi": [700.0, 600.0],
            "dni": [600.0, 550.0],
            "dhi": [100.0, 110.0],
            "temperature_c": [25.0, 30.0],
            "wind_ms": [2.0, 3.0],
        }
    )


def test_shaped_irradiance_conserves_means_and_removes_night_beam(
    daytime_weather: HourlyWeather,
) -> None:
    from pyracast.forecast_method.chain import disaggregate_radiation
    from pyracast.forecast_method.irradiance import Components

    clear = np.array([[30, 60, 90, 120, 150, 180], [0, 0, 0, 0, 0, 30]], float)
    cosine = np.array([[0.7] * 6, [0, 0, 0, 0, 0, 0.1]])
    result = disaggregate_radiation(daytime_weather, Components(clear, clear, clear), cosine)
    np.testing.assert_allclose(result.ghi.mean(axis=1), daytime_weather.ghi, rtol=1e-9, atol=0)
    np.testing.assert_allclose(result.dni[0].mean(), daytime_weather.dni[0], rtol=1e-9, atol=0)
    np.testing.assert_array_equal(result.dni[cosine <= 0], 0)
    np.testing.assert_array_equal(result.dni[1], [0, 0, 0, 0, 0, daytime_weather.dni[1]])
    np.testing.assert_allclose(result.dhi, np.maximum(result.ghi - result.dni * cosine, 0))


@pytest.mark.parametrize("field", ["ghi", "dni", "dhi", "temperature_c"])
def test_missing_input_blanks_only_its_hour(daytime_weather: HourlyWeather, field: str) -> None:
    from pyracast.forecast_method.chain import hourly_chain
    from pyracast.forecast_method.contract import Site, TrackerParams

    site, tracker, dc = Site(39, 35, 1000), TrackerParams(), np.full(2, 100.0)
    complete = hourly_chain(site, tracker, daytime_weather, dc)
    column = getattr(daytime_weather, field).copy()
    column[0] = np.nan
    result = hourly_chain(site, tracker, replace(daytime_weather, **{field: column}), dc)
    assert np.isnan(result.power_mw[0]).all()
    assert np.isnan(result.clear_mw[0]).all()
    np.testing.assert_array_equal(result.power_mw[1], complete.power_mw[1])
    np.testing.assert_array_equal(result.clear_mw[1], complete.clear_mw[1])


def _power_for_first_hour(
    daytime_weather: HourlyWeather, overrides: dict[str, float]
) -> FloatArray:
    from pyracast.forecast_method.chain import hourly_chain
    from pyracast.forecast_method.contract import Site, TrackerParams

    columns = {
        "ghi": daytime_weather.ghi.copy(),
        "dni": daytime_weather.dni.copy(),
        "dhi": daytime_weather.dhi.copy(),
    }
    for field, value in overrides.items():
        columns[field][0] = value
    weather = replace(daytime_weather, ghi=columns["ghi"], dni=columns["dni"], dhi=columns["dhi"])

    result = hourly_chain(Site(39, 35, 1000), TrackerParams(), weather, np.full(2, 100.0))
    power: FloatArray = result.power_mw[0]
    return power


@pytest.mark.parametrize(
    "overrides",
    [
        pytest.param({"ghi": -12.0}, id="ghi"),
        pytest.param({"dni": -12.0}, id="dni"),
        pytest.param({"dhi": -12.0}, id="dhi"),
        pytest.param({"ghi": 50.0, "dni": -200.0}, id="negative-clearness"),
    ],
)
def test_negative_irradiance_yields_finite_nonnegative_power(
    daytime_weather: HourlyWeather, overrides: dict[str, float]
) -> None:
    power = _power_for_first_hour(daytime_weather, overrides)

    assert np.isfinite(power).all()
    assert (power >= 0).all()


def test_all_negative_irradiance_yields_zero_power(daytime_weather: HourlyWeather) -> None:
    power = _power_for_first_hour(daytime_weather, {"ghi": -12.0, "dni": -12.0, "dhi": -12.0})

    assert np.isfinite(power).all()
    np.testing.assert_array_equal(power, np.zeros(6))


def test_missing_wind_uses_one_metre_per_second(daytime_weather: HourlyWeather) -> None:
    from pyracast.forecast_method.chain import hourly_chain
    from pyracast.forecast_method.contract import Site, TrackerParams

    site, tracker, dc = Site(39, 35, 1000), TrackerParams(u_v=3.0), np.full(2, 100.0)
    weather = replace(daytime_weather, wind_ms=np.array([1.0, 3.0]))
    one = hourly_chain(site, tracker, weather, dc)
    missing = hourly_chain(site, tracker, replace(weather, wind_ms=np.array([np.nan, 3.0])), dc)
    _compare(missing, one.power_mw, one.clear_mw)
    two = hourly_chain(site, tracker, daytime_weather, dc)
    assert np.all(two.power_mw[0] > one.power_mw[0])
    assert np.all(two.clear_mw[0] > one.clear_mw[0])


def test_each_hours_capacity_scales_power_and_present_dhi_does_not(
    daytime_weather: HourlyWeather,
) -> None:
    from pyracast.forecast_method.chain import hourly_chain
    from pyracast.forecast_method.contract import Site, TrackerParams

    site, tracker, dc = Site(39, 35, 1000), TrackerParams(), np.full(2, 100.0)
    baseline = hourly_chain(site, tracker, daytime_weather, dc)
    changed_dhi = hourly_chain(site, tracker, replace(daytime_weather, dhi=np.zeros(2)), dc)
    _compare(changed_dhi, baseline.power_mw, baseline.clear_mw)
    factors = np.array([[0.5], [1.25]])
    scaled = hourly_chain(site, tracker, daytime_weather, dc * factors[:, 0])
    _compare(scaled, baseline.power_mw * factors, baseline.clear_mw * factors, 1e-12)


def test_empty_hours_return_two_empty_six_step_matrices(daytime_weather: HourlyWeather) -> None:
    from pyracast.forecast_method.chain import hourly_chain
    from pyracast.forecast_method.contract import Site, TrackerParams

    result = hourly_chain(
        Site(0, 0, 0), TrackerParams(), _select(daytime_weather, slice(0)), np.empty(0)
    )
    assert result.power_mw.shape == result.clear_mw.shape == (0, 6)


@pytest.mark.parametrize(
    "kind", ["unsorted", "duplicate", "off-hour", "wrong-dtype", "nat", "matrix"]
)
def test_invalid_hour_starts_are_refused(daytime_weather: HourlyWeather, kind: str) -> None:
    from pyracast.forecast_method.chain import hourly_chain
    from pyracast.forecast_method.contract import Site, TrackerParams

    starts = daytime_weather.starts
    invalid = {
        "unsorted": starts[::-1],
        "duplicate": starts[[0, 0]],
        "off-hour": starts + np.timedelta64(1, "s"),
        "wrong-dtype": starts.astype("datetime64[h]"),
        "nat": np.array([starts[0], np.datetime64("NaT", "s")], "datetime64[s]"),
        "matrix": starts[:, None],
    }
    with pytest.raises(ValueError, match="starts"):
        hourly_chain(
            Site(39, 35, 1000),
            TrackerParams(),
            replace(daytime_weather, starts=invalid[kind]),
            np.ones(2),
        )


@pytest.mark.parametrize("field", ["ghi", "dni", "dhi", "temperature_c", "wind_ms", "dc_mw"])
def test_unequal_lengths_are_refused(daytime_weather: HourlyWeather, field: str) -> None:
    from pyracast.forecast_method.chain import hourly_chain
    from pyracast.forecast_method.contract import Site, TrackerParams

    fields: dict[str, Any] = {field: np.ones(1)}
    weather = daytime_weather if field == "dc_mw" else replace(daytime_weather, **fields)
    dc = np.ones(1 if field == "dc_mw" else 2)
    with pytest.raises(ValueError, match="hour"):
        hourly_chain(Site(39, 35, 1000), TrackerParams(), weather, dc)


@pytest.mark.parametrize("capacity", [0, -1, np.nan, np.inf, -np.inf])
def test_invalid_dc_capacity_is_refused(daytime_weather: HourlyWeather, capacity: float) -> None:
    from pyracast.forecast_method.chain import hourly_chain
    from pyracast.forecast_method.contract import Site, TrackerParams

    with pytest.raises(ValueError, match="DC capacity"):
        hourly_chain(
            Site(39, 35, 1000), TrackerParams(), daytime_weather, np.array([100.0, capacity])
        )


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("latitude", -90.01),
        ("latitude", 90.01),
        ("latitude", np.nan),
        ("longitude", -180.01),
        ("longitude", 180.01),
        ("longitude", np.inf),
        ("altitude_m", np.nan),
        ("altitude_m", -np.inf),
        ("altitude_m", 44331.514),
    ],
)
def test_invalid_site_is_refused(daytime_weather: HourlyWeather, field: str, value: float) -> None:
    from pyracast.forecast_method.chain import hourly_chain
    from pyracast.forecast_method.contract import Site, TrackerParams

    site = replace(Site(39, 35, 1000), **{field: value})
    with pytest.raises(ValueError, match="site"):
        hourly_chain(site, TrackerParams(), daytime_weather, np.ones(2))
