import json
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import patch

import numpy as np
import numpy.typing as npt
import pytest

from pyracast.forecast_method import sun
from tests.support.open_blend import base_output, fixed_weather_inputs, one_layout, with_layouts

if TYPE_CHECKING:
    from pyracast.forecast_method.chain import LayoutInService
    from pyracast.forecast_method.contract import (
        BoolArray,
        ChainMatrices,
        FloatArray,
        HourlyWeather,
        MethodInput,
        MethodOutput,
        PanelArray,
        Site,
    )

    type ChainCall = tuple[tuple[LayoutInService, ...], HourlyWeather, ChainMatrices]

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


def _select(weather: HourlyWeather, rows: slice | BoolArray) -> HourlyWeather:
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


def _golden_site(case: dict[str, Any]) -> Site:
    from pyracast.forecast_method.contract import Site

    return Site(**case["site"])


def _golden_tracker(case: dict[str, Any]) -> PanelArray:
    from pyracast.forecast_method.contract import PanelArray, SingleAxisMount

    tracker = case["tracker"]
    mount = SingleAxisMount(tracker["axis_azimuth"], tracker["gcr"], tracker["max_angle"], True)
    return PanelArray(1.0, mount, tracker["gamma_pdc"], tracker["u_c"], tracker["u_v"])


def _live_tracker() -> PanelArray:
    from pyracast.forecast_method.method import DEFAULT_TRACKER

    return DEFAULT_TRACKER


@pytest.mark.parametrize("case", GOLDEN["chain"], ids=lambda case: case["name"])
def test_power_and_clear_sky_match_the_reference(case: dict[str, Any]) -> None:
    from pyracast.forecast_method.chain import hourly_chain
    from pyracast.forecast_method.contract import Site

    result = hourly_chain(
        Site(**case["site"]),
        one_layout((_golden_tracker(case), np.array(case["dc_mw"], dtype=float))),
        _weather(case["hours"]),
    )
    _compare(result, np.array(case["power_mw"], float), np.array(case["clear_mw"], float), 1e-6)
    for values in (result.power_mw, result.clear_mw):
        assert np.all(values[~np.isnan(values)] >= 0)


@pytest.mark.parametrize("case", GOLDEN["chain"], ids=lambda case: case["name"])
def test_hours_agree_alone_and_in_disjoint_batches(case: dict[str, Any]) -> None:
    from pyracast.forecast_method.chain import hourly_chain
    from pyracast.forecast_method.contract import Site

    site, tracker = Site(**case["site"]), _golden_tracker(case)
    weather, dc = _weather(case["hours"]), np.array(case["dc_mw"], dtype=float)
    all_hours = hourly_chain(site, one_layout((tracker, dc)), weather)
    selections = [slice(row, row + 1) for row in reversed(range(dc.size))]
    selections.extend((slice(0, None, 2), slice(1, None, 2)))
    for rows in selections:
        result = hourly_chain(site, one_layout((tracker, dc[rows])), _select(weather, rows))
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
    from pyracast.forecast_method.contract import Site

    site, layouts = Site(39, 35, 1000), one_layout((_live_tracker(), np.full(2, 100.0)))
    complete = hourly_chain(site, layouts, daytime_weather)
    column = getattr(daytime_weather, field).copy()
    column[0] = np.nan
    result = hourly_chain(site, layouts, replace(daytime_weather, **{field: column}))
    assert np.isnan(result.power_mw[0]).all()
    assert np.isnan(result.clear_mw[0]).all()
    np.testing.assert_array_equal(result.power_mw[1], complete.power_mw[1])
    np.testing.assert_array_equal(result.clear_mw[1], complete.clear_mw[1])


def _power_for_first_hour(
    daytime_weather: HourlyWeather, overrides: dict[str, float]
) -> FloatArray:
    from pyracast.forecast_method.chain import hourly_chain
    from pyracast.forecast_method.contract import Site

    columns = {
        "ghi": daytime_weather.ghi.copy(),
        "dni": daytime_weather.dni.copy(),
        "dhi": daytime_weather.dhi.copy(),
    }
    for field, value in overrides.items():
        columns[field][0] = value
    weather = replace(daytime_weather, ghi=columns["ghi"], dni=columns["dni"], dhi=columns["dhi"])

    layouts = one_layout((_live_tracker(), np.full(2, 100.0)))
    result = hourly_chain(Site(39, 35, 1000), layouts, weather)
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
    from pyracast.forecast_method.contract import Site

    site = Site(39, 35, 1000)
    layouts = one_layout((replace(_live_tracker(), u_v=3.0), np.full(2, 100.0)))
    weather = replace(daytime_weather, wind_ms=np.array([1.0, 3.0]))
    one = hourly_chain(site, layouts, weather)
    missing = hourly_chain(site, layouts, replace(weather, wind_ms=np.array([np.nan, 3.0])))
    _compare(missing, one.power_mw, one.clear_mw)
    two = hourly_chain(site, layouts, daytime_weather)
    assert np.all(two.power_mw[0] > one.power_mw[0])
    assert np.all(two.clear_mw[0] > one.clear_mw[0])


def test_each_hours_capacity_scales_power_and_present_dhi_does_not(
    daytime_weather: HourlyWeather,
) -> None:
    from pyracast.forecast_method.chain import hourly_chain
    from pyracast.forecast_method.contract import Site

    site, tracker, dc = Site(39, 35, 1000), _live_tracker(), np.full(2, 100.0)
    baseline = hourly_chain(site, one_layout((tracker, dc)), daytime_weather)
    changed_dhi = hourly_chain(
        site, one_layout((tracker, dc)), replace(daytime_weather, dhi=np.zeros(2))
    )
    _compare(changed_dhi, baseline.power_mw, baseline.clear_mw)
    factors = np.array([[0.5], [1.25]])
    scaled = hourly_chain(site, one_layout((tracker, dc * factors[:, 0])), daytime_weather)
    _compare(scaled, baseline.power_mw * factors, baseline.clear_mw * factors, 1e-12)


def test_empty_hours_return_two_empty_six_step_matrices(daytime_weather: HourlyWeather) -> None:
    from pyracast.forecast_method.chain import hourly_chain
    from pyracast.forecast_method.contract import Site

    result = hourly_chain(Site(0, 0, 0), (), _select(daytime_weather, slice(0)))
    assert result.power_mw.shape == result.clear_mw.shape == (0, 6)


@pytest.mark.parametrize(
    "kind", ["unsorted", "duplicate", "off-hour", "wrong-dtype", "nat", "matrix"]
)
def test_invalid_hour_starts_are_refused(daytime_weather: HourlyWeather, kind: str) -> None:
    from pyracast.forecast_method.chain import hourly_chain
    from pyracast.forecast_method.contract import Site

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
            one_layout((_live_tracker(), np.ones(2))),
            replace(daytime_weather, starts=invalid[kind]),
        )


@pytest.mark.parametrize("field", ["ghi", "dni", "dhi", "temperature_c", "wind_ms", "dc_mw"])
def test_unequal_lengths_are_refused(daytime_weather: HourlyWeather, field: str) -> None:
    from pyracast.forecast_method.chain import ArrayInService, LayoutInService, hourly_chain
    from pyracast.forecast_method.contract import Site

    fields: dict[str, Any] = {field: np.ones(1)}
    weather = daytime_weather if field == "dc_mw" else replace(daytime_weather, **fields)
    dc = np.ones(1 if field == "dc_mw" else 2)
    layouts = (LayoutInService(slice(0, 2), (ArrayInService(_live_tracker(), dc),)),)
    with pytest.raises(ValueError, match="one value per hour"):
        hourly_chain(Site(39, 35, 1000), layouts, weather)


@pytest.mark.parametrize("capacity", [0, -1, np.nan, np.inf, -np.inf])
def test_invalid_dc_capacity_is_refused(daytime_weather: HourlyWeather, capacity: float) -> None:
    from pyracast.forecast_method.chain import hourly_chain
    from pyracast.forecast_method.contract import Site

    layouts = one_layout((_live_tracker(), np.array([100.0, capacity])))
    with pytest.raises(ValueError, match="DC capacity"):
        hourly_chain(Site(39, 35, 1000), layouts, daytime_weather)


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
    from pyracast.forecast_method.contract import Site

    site = replace(Site(39, 35, 1000), **{field: value})
    with pytest.raises(ValueError, match="site"):
        hourly_chain(site, one_layout((_live_tracker(), np.ones(2))), daytime_weather)


def _fixed(tilt: float, azimuth: float, *, u_c: float = 15.0, u_v: float = 0.0) -> PanelArray:
    from pyracast.forecast_method.contract import FixedMount, PanelArray

    return PanelArray(1.0, FixedMount(tilt, azimuth), -0.004, u_c, u_v)


def _alone(
    site: Site, array: PanelArray, dc_mw: FloatArray, weather: HourlyWeather
) -> ChainMatrices:
    from pyracast.forecast_method.chain import hourly_chain

    return hourly_chain(site, one_layout((array, dc_mw)), weather)


def _assert_sum(actual: ChainMatrices, *parts: ChainMatrices) -> None:
    np.testing.assert_allclose(actual.power_mw, sum(part.power_mw for part in parts), rtol=1e-12)
    np.testing.assert_allclose(actual.clear_mw, sum(part.clear_mw for part in parts), rtol=1e-12)


@pytest.mark.parametrize("case", GOLDEN["chain"], ids=lambda case: case["name"])
def test_arrays_combine_as_the_sum_of_their_own_power_per_sub_step(case: dict[str, Any]) -> None:
    from pyracast.forecast_method.chain import hourly_chain
    from pyracast.forecast_method.contract import Site

    site, weather = Site(**case["site"]), _weather(case["hours"])
    dc, share = np.array(case["dc_mw"], dtype=float), 0.3
    roof, tracker = _fixed(25, 135, u_c=25, u_v=1.2), _golden_tracker(case)

    plant = hourly_chain(site, one_layout((roof, dc * share), (tracker, dc * (1 - share))), weather)

    _assert_sum(
        plant,
        _alone(site, roof, dc * share, weather),
        _alone(site, tracker, dc * (1 - share), weather),
    )
    assert np.nanmax(plant.power_mw) > 0


@pytest.mark.parametrize("case", GOLDEN["chain"], ids=lambda case: case["name"])
def test_two_identical_halves_give_the_power_of_one_whole_array(case: dict[str, Any]) -> None:
    from pyracast.forecast_method.chain import hourly_chain
    from pyracast.forecast_method.contract import Site

    site, weather = Site(**case["site"]), _weather(case["hours"])
    dc, tracker = np.array(case["dc_mw"], dtype=float), _golden_tracker(case)
    half = replace(tracker, dc_share=0.5)

    halves = hourly_chain(site, one_layout((half, dc * 0.5), (half, dc * 0.5)), weather)

    _assert_sum(halves, _alone(site, tracker, dc, weather))


def test_an_insulated_array_produces_less_in_a_sunny_hour(daytime_weather: HourlyWeather) -> None:
    from pyracast.forecast_method.contract import Site

    site, dc = Site(39, 35, 1000), np.full(2, 100.0)
    open_rack = _alone(site, _fixed(30, 180, u_c=29), dc, daytime_weather)
    insulated = _alone(site, _fixed(30, 180, u_c=15), dc, daytime_weather)

    assert np.all(insulated.power_mw[0] < open_rack.power_mw[0])
    assert np.all(insulated.clear_mw[0] < open_rack.clear_mw[0])


def _two_golden_days() -> tuple[Site, HourlyWeather]:
    from pyracast.forecast_method.contract import HourlyWeather, Site

    march, june = (
        _weather(case["hours"])
        for case in GOLDEN["chain"]
        if case["name"] in ("neutral_2026-03-20", "neutral_2026-06-21")
    )
    joined = HourlyWeather(
        *(
            np.concatenate((getattr(march, name), getattr(june, name)))
            for name in ("starts", "ghi", "dni", "dhi", "temperature_c", "wind_ms")
        )
    )
    return Site(39, 35, 1000), joined


def test_each_layout_gives_its_own_arrays_power_on_its_own_hours() -> None:
    from pyracast.forecast_method.chain import ArrayInService, LayoutInService, hourly_chain

    site, weather = _two_golden_days()
    east, west = _fixed(10, 90), _fixed(10, 270, u_c=20, u_v=1.5)
    tracker = _live_tracker()
    first, second = slice(0, 24), slice(24, 48)
    dc = np.full(48, 100.0)
    layouts = (
        LayoutInService(
            first, (ArrayInService(east, dc[first] * 0.4), ArrayInService(west, dc[first] * 0.6))
        ),
        LayoutInService(second, (ArrayInService(tracker, dc[second] * 0.8),)),
    )

    plant = hourly_chain(site, layouts, weather)

    early, late = _select(weather, first), _select(weather, second)
    np.testing.assert_allclose(
        plant.power_mw[first],
        _alone(site, east, dc[first] * 0.4, early).power_mw
        + _alone(site, west, dc[first] * 0.6, early).power_mw,
        rtol=1e-12,
    )
    np.testing.assert_allclose(
        plant.clear_mw[second], _alone(site, tracker, dc[second] * 0.8, late).clear_mw, rtol=1e-12
    )
    np.testing.assert_allclose(
        plant.power_mw[second], _alone(site, tracker, dc[second] * 0.8, late).power_mw, rtol=1e-12
    )


@pytest.mark.parametrize(
    "spans",
    [
        pytest.param((slice(0, 10), slice(12, 24)), id="gap"),
        pytest.param((slice(0, 12), slice(10, 24)), id="overlap"),
        pytest.param((slice(0, 0), slice(0, 24)), id="empty"),
        pytest.param((slice(0, 20),), id="short"),
        pytest.param((slice(0, 30),), id="long"),
        pytest.param((slice(12, 24), slice(0, 12)), id="unordered"),
        pytest.param((slice(0, None),), id="open"),
        pytest.param((), id="none"),
    ],
)
def test_layout_spans_must_tile_the_hours_in_order(spans: tuple[slice, ...]) -> None:
    from pyracast.forecast_method.chain import ArrayInService, LayoutInService, hourly_chain

    case = GOLDEN["chain"][0]
    dc = np.full(30, 50.0)
    layouts = tuple(
        LayoutInService(span, (ArrayInService(_live_tracker(), dc[span]),)) for span in spans
    )
    with pytest.raises(ValueError, match="Layout spans must tile the hours in order"):
        hourly_chain(_golden_site(case), layouts, _weather(case["hours"]))


def test_a_layout_in_service_without_arrays_is_refused() -> None:
    from pyracast.forecast_method.chain import LayoutInService, hourly_chain

    case = GOLDEN["chain"][0]
    with pytest.raises(ValueError, match="at least one array"):
        hourly_chain(
            _golden_site(case), (LayoutInService(slice(0, 24), ()),), _weather(case["hours"])
        )


def _sun_eastward(case: dict[str, Any]) -> FloatArray:
    from pyracast.forecast_method.chain import hour_sky

    position = hour_sky(_golden_site(case), _weather(case["hours"])).position
    eastward: FloatArray = np.where(
        position.apparent_zenith < 80, np.sin(np.radians(position.azimuth)), np.nan
    )
    return eastward


def _clear_sky_power(case: dict[str, Any], array: PanelArray) -> FloatArray:
    dc = np.array(case["dc_mw"], dtype=float)
    return _alone(_golden_site(case), array, dc, _weather(case["hours"])).clear_mw


@pytest.mark.parametrize("case", GOLDEN["chain"], ids=lambda case: case["name"])
def test_an_east_roof_leads_before_solar_noon_and_a_west_roof_after_it(
    case: dict[str, Any],
) -> None:
    east = _clear_sky_power(case, _fixed(10, 90))
    west = _clear_sky_power(case, _fixed(10, 270))
    eastward = np.where(np.isfinite(east), _sun_eastward(case), np.nan)
    morning, afternoon = eastward > 0.3, eastward < -0.3

    assert morning.any()
    assert afternoon.any()
    assert np.all(east[morning] > west[morning])
    assert np.all(west[afternoon] > east[afternoon])


@pytest.mark.parametrize(
    ("name", "equator_azimuth"),
    [("neutral_2026-12-21", 180.0), ("south_2026-06-21", 0.0)],
    ids=["northern-winter", "southern-winter"],
)
def test_a_plane_facing_the_equator_leads_at_winter_noon(name: str, equator_azimuth: float) -> None:
    case = next(case for case in GOLDEN["chain"] if case["name"] == name)
    equator = _clear_sky_power(case, _fixed(30, equator_azimuth))
    pole = _clear_sky_power(case, _fixed(30, (equator_azimuth + 180) % 360))
    noon = np.isfinite(equator) & (np.abs(_sun_eastward(case)) < 0.3)

    assert noon.any()
    assert np.all(equator[noon] > pole[noon])


def _chain_calls(inputs: MethodInput) -> tuple[MethodOutput, list[ChainCall]]:
    from pyracast.forecast_method import chain

    calls: list[ChainCall] = []
    original = chain.hourly_chain

    def recording(
        site: Site, layouts: tuple[LayoutInService, ...], weather: HourlyWeather, path: sun.SunPath
    ) -> ChainMatrices:
        result = original(site, layouts, weather, path)
        calls.append((tuple(layouts), weather, result))
        return result

    with patch.object(chain, "hourly_chain", recording):
        output = base_output(inputs)
    assert calls
    return output, calls


def _local_days(weather: HourlyWeather) -> npt.NDArray[np.datetime64]:
    return weather.starts.astype("datetime64[D]")


def _rows(matrices: ChainMatrices, rows: BoolArray) -> ChainMatrices:
    return type(matrices)(matrices.power_mw[rows], matrices.clear_mw[rows])


def _arrays_alone(
    site: Site, arrays: tuple[PanelArray, ...], dc_mw: FloatArray, weather: HourlyWeather
) -> list[ChainMatrices]:
    return [_alone(site, array, dc_mw * array.dc_share, weather) for array in arrays]


def test_each_dated_layout_is_computed_alone_on_its_days_with_its_share_of_the_dated_dc() -> None:
    from pyracast.forecast_method.contract import DatedFacts, DatedLayout, Site

    site = Site(39, 35, 1000)
    inputs = fixed_weather_inputs((date(2026, 6, 12),), 8, site, "UTC")
    first = inputs.plant.facts_by_date[0].first_day
    derated, mixed_from = first + timedelta(days=4), first + timedelta(days=2)
    east, west = replace(_fixed(10, 90), dc_share=0.5), replace(_fixed(10, 270), dc_share=0.5)
    roof = replace(_fixed(15, 200, u_c=25, u_v=1.2), dc_share=0.4)
    tracker = replace(_live_tracker(), dc_share=0.6)
    superseded = DatedLayout(first - timedelta(days=5), (_live_tracker(),))
    early = DatedLayout(first - timedelta(days=1), (east, west))
    mixed = DatedLayout(mixed_from, (roof, tracker))
    late = DatedLayout(date(2026, 6, 13), (_fixed(45, 45),))
    facts = (DatedFacts(first, 100, 70), DatedFacts(derated, 80, 70))
    dated = with_layouts(inputs, superseded, early, mixed, late)

    _, calls = _chain_calls(replace(dated, plant=replace(dated.plant, facts_by_date=facts)))

    for layouts, weather, result in calls:
        days = _local_days(weather)
        dc = np.where(days < np.datetime64(derated), 100.0, 80.0)
        boundary = int(np.count_nonzero(days < np.datetime64(mixed_from)))
        assert [layout.hours for layout in layouts] == [
            slice(0, boundary),
            slice(boundary, len(days)),
        ]
        for layout, declared in zip(layouts, (early, mixed), strict=True):
            hours = layout.hours
            assert tuple(array.array for array in layout.arrays) == declared.arrays
            in_service = sum(array.dc_mw for array in layout.arrays)
            np.testing.assert_allclose(in_service, dc[hours], rtol=1e-12)
            alone = _arrays_alone(site, declared.arrays, dc[hours], _select(weather, hours))
            np.testing.assert_allclose(
                result.power_mw[hours], sum(part.power_mw for part in alone), rtol=1e-12
            )
            np.testing.assert_allclose(
                result.clear_mw[hours], sum(part.clear_mw for part in alone), rtol=1e-12
            )


def test_an_array_out_of_service_is_a_layout_of_the_arrays_still_in_service() -> None:
    from pyracast.forecast_method.contract import DatedFacts, DatedLayout, Site

    site = Site(39, 35, 1000)
    inputs = fixed_weather_inputs((date(2026, 6, 12),), 8, site, "UTC")
    first = inputs.plant.facts_by_date[0].first_day
    stopped, restored = first + timedelta(days=3), first + timedelta(days=6)
    east, west = replace(_fixed(10, 90), dc_share=0.5), replace(_fixed(10, 270), dc_share=0.5)
    west_alone = replace(west, dc_share=1.0)
    pair = DatedLayout(first, (east, west))
    facts = (DatedFacts(first, 100, 70), DatedFacts(stopped, 50, 70), DatedFacts(restored, 100, 70))
    dated = with_layouts(
        inputs, pair, DatedLayout(stopped, (west_alone,)), replace(pair, first_day=restored)
    )

    _, calls = _chain_calls(replace(dated, plant=replace(dated.plant, facts_by_date=facts)))

    for _, weather, result in calls:
        days = _local_days(weather)
        out = (days >= np.datetime64(stopped)) & (days < np.datetime64(restored))
        assert out.any()
        assert (~out).any()
        halved, full = np.full(out.sum(), 50.0), np.full((~out).sum(), 100.0)
        alone = _arrays_alone(site, (west_alone,), halved, _select(weather, out))
        both = _arrays_alone(site, (east, west), full, _select(weather, ~out))
        _assert_sum(_rows(result, out), *alone)
        _assert_sum(_rows(result, ~out), *both)


def _year_of_history(export_limit_mw: float, *arrays: PanelArray) -> MethodInput:
    from pyracast.forecast_method.contract import DatedLayout, Site

    targets = (date(2026, 11, 30), date(2026, 12, 1))
    inputs = fixed_weather_inputs(targets, 395, Site(39, 35, 1000), "Europe/Istanbul")
    (facts,) = inputs.plant.facts_by_date
    limited = replace(facts, export_limit_mw=export_limit_mw)
    plant = replace(inputs.plant, facts_by_date=(limited,))
    return with_layouts(replace(inputs, plant=plant), DatedLayout(facts.first_day, arrays))


def test_an_east_west_plant_issues_capped_days_from_the_sum_of_its_roofs() -> None:
    export_limit = 50.0
    east, west = replace(_fixed(10, 90), dc_share=0.5), replace(_fixed(10, 270), dc_share=0.5)
    inputs = _year_of_history(export_limit, east, west)

    output, calls = _chain_calls(inputs)

    for day in output.days:
        assert day.status == "issued"
        assert {"analog", "low_sun"} <= {hour.source for hour in day.hours}
    assert any(hour.power_mw == export_limit for day in output.days for hour in day.hours)
    for _, weather, result in calls:
        dc = np.full(len(weather.starts), 100.0)
        _assert_sum(result, *_arrays_alone(inputs.plant.site, (east, west), dc, weather))


def test_two_identical_halves_issue_the_days_of_one_whole_array() -> None:
    whole = _fixed(10, 90)
    half = replace(whole, dc_share=0.5)

    halves = base_output(_year_of_history(70, half, half)).days
    one = base_output(_year_of_history(70, whole)).days

    assert [(day.status, len(day.hours)) for day in halves] == [("issued", 24)] * 2
    assert [(day.status, len(day.hours)) for day in one] == [("issued", 24)] * 2
    for halves_day, one_day in zip(halves, one, strict=True):
        for split, single in zip(halves_day.hours, one_day.hours, strict=True):
            assert (split.start, split.source) == (single.start, single.source)
            assert split.power_mw == pytest.approx(single.power_mw, rel=0, abs=1e-9)


def test_dual_axis_points_through_the_stroke_and_parks_at_the_horizon() -> None:
    from pyracast.forecast_method.contract import DualAxisMount
    from pyracast.forecast_method.irradiance import mount_plane

    eps = 1e-7
    z = np.array([0, eps, 60 - eps, 60, 60 + eps, 90 - eps, 90, 90 + eps, 180])
    sun_az = np.array([180, 360 - eps, eps, 120, 0, 270, 10, 80, 140])
    plane = mount_plane(DualAxisMount(), z, sun_az)
    np.testing.assert_array_equal(plane.tilt, [0, eps, 60 - eps, 60, 60, 60, 0, 0, 0])
    np.testing.assert_array_equal(plane.azimuth, [90, 360 - eps, eps, 120, 0, 270, 90, 90, 90])
    np.testing.assert_allclose(
        plane.projection[:6], np.cos(np.deg2rad(np.maximum(0, z[:6] - 60))), atol=1e-14, rtol=0
    )


def test_dual_axis_keeps_wind_missingness_and_polar_daylight_distinct() -> None:
    from pyracast.forecast_method.contract import DualAxisMount, HourlyWeather, Site

    starts = np.array(["2025-06-21T00", "2025-06-21T12", "2025-12-21T12"], dtype="datetime64[s]")
    climate = HourlyWeather(
        starts,
        np.full(3, 600.0),
        np.full(3, 700.0),
        np.full(3, 100.0),
        np.full(3, 12.0),
        np.ones(3),
    )
    tracker = replace(_live_tracker(), mount=DualAxisMount())
    for latitude, lit in [(79, [True, True, False]), (-79, [False, False, True])]:
        site = Site(latitude, 0, 10)
        powers = _alone(site, tracker, np.ones(3), climate).power_mw
        np.testing.assert_array_equal((powers > 0).all(axis=1), lit)
        np.testing.assert_array_equal(powers[~np.array(lit)], 0.0)
        wind = replace(climate, wind_ms=np.full(3, 40.0))
        np.testing.assert_array_equal(_alone(site, tracker, np.ones(3), wind).power_mw, powers)
        missing = replace(climate, ghi=np.full(3, np.nan))
        assert np.isnan(_alone(site, tracker, np.ones(3), missing).power_mw[lit]).all()


def test_dual_axis_base_learns_from_eligible_readings_only() -> None:
    from pyracast.forecast_method.contract import DualAxisMount

    inputs = _year_of_history(100, replace(_live_tracker(), mount=DualAxisMount()))
    expected = base_output(inputs).days[0]
    assert expected.status == "issued"
    lower = tuple(replace(hour, energy_mwh=hour.energy_mwh * 0.8) for hour in inputs.meter)
    reduced = base_output(replace(inputs, meter=lower)).days[0]
    assert reduced.status == "issued"
    assert reduced.hours != expected.hours

    late = tuple(
        replace(hour, start=hour.start + timedelta(days=1), energy_mwh=0.0)
        for hour in inputs.meter[-24:]
    )
    assert base_output(replace(inputs, meter=inputs.meter + late)).days[0].hours == expected.hours


def test_dual_axis_and_fixed_shares_combine_before_the_cap() -> None:
    from pyracast.forecast_method.contract import DualAxisMount

    east = replace(_fixed(35, 90), dc_share=0.6)
    dual = replace(_live_tracker(), mount=DualAxisMount(), dc_share=0.4)
    inputs = _year_of_history(40, east, dual)
    output, calls = _chain_calls(inputs)
    assert all(day.status == "issued" for day in output.days)
    powers = [hour.power_mw for day in output.days for hour in day.hours]
    assert 40 in powers
    assert all(power is not None and 0 <= power <= 40 for power in powers)
    for _, weather, result in calls:
        _assert_sum(
            result,
            *_arrays_alone(
                inputs.plant.site, (east, dual), np.full(len(weather.starts), 100.0), weather
            ),
        )


def test_an_unsupported_mount_never_reaches_a_plane(daytime_weather: HourlyWeather) -> None:
    from pyracast.forecast_method.chain import hourly_chain
    from pyracast.forecast_method.contract import Mount, Site

    unsupported = replace(_live_tracker(), mount=cast(Mount, object()))

    with pytest.raises(AssertionError):
        hourly_chain(
            Site(39, 35, 1000), one_layout((unsupported, np.full(2, 100.0))), daytime_weather
        )


def test_chain_matches_pvlib_golden_for_fixed_and_multi_array_layouts() -> None:
    from pyracast.forecast_method.chain import hourly_chain
    from pyracast.forecast_method.contract import FixedMount, PanelArray, SingleAxisMount, Site

    fixture = Path(__file__).parent / "fixtures" / "forecast_method" / "layout_golden.json"
    golden = json.loads(fixture.read_text(encoding="utf-8"))
    assert golden["pvlib"] == "0.16.1"

    days_by_name = {case["name"]: case for case in GOLDEN["chain"]}
    entries = golden["layouts"]
    expected_layouts = {
        "fixed semi-integrated roof",
        "east-west pair",
        "three-face roof",
        "custom single-axis tracker",
    }
    seen: set[tuple[str, str]] = set()

    for entry in entries:
        day_name = entry["day"]
        layout_name = entry["layout"]
        seen.add((day_name, layout_name))
        day_case = days_by_name[day_name]
        site = Site(**day_case["site"])
        weather = _weather(day_case["hours"])
        dc_mw = np.array(day_case["dc_mw"], dtype=float)
        arrays: list[tuple[PanelArray, FloatArray]] = []
        for spec in entry["arrays"]:
            mount: FixedMount | SingleAxisMount
            if spec["mount"] == "fixed":
                mount = FixedMount(spec["tilt"], spec["azimuth"])
            else:
                mount = SingleAxisMount(
                    spec["axis_azimuth"], spec["gcr"], spec["max_angle"], spec["backtrack"]
                )
            panel = PanelArray(spec["dc_share"], mount, spec["gamma_pdc"], spec["u_c"], spec["u_v"])
            arrays.append((panel, dc_mw * panel.dc_share))
        actual = hourly_chain(site, one_layout(*arrays), weather)
        np.testing.assert_allclose(
            actual.power_mw,
            np.array(entry["power_mw"], dtype=float),
            rtol=0,
            atol=1e-6,
            equal_nan=True,
        )
        np.testing.assert_allclose(
            actual.clear_mw,
            np.array(entry["clear_mw"], dtype=float),
            rtol=0,
            atol=1e-6,
            equal_nan=True,
        )

    assert seen == {
        (day_name, layout_name) for day_name in days_by_name for layout_name in expected_layouts
    }
