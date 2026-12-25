import json
from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest

GOLDEN = json.loads(
    (Path(__file__).parent / "fixtures" / "forecast_method" / "chain_golden.json").read_text(
        "utf-8"
    )
)


def test_solar_position_matches_reference_at_each_temperature() -> None:
    from pyracast.forecast_method import sun
    from pyracast.forecast_method.contract import Site

    for case in GOLDEN["solar_position"]:
        site = Site(**case["site"])
        times = np.array([instant.removesuffix("Z") for instant in case["times"]], "datetime64[s]")
        positions = sun.solar_positions(site, times, case["temperature_c"])
        for field in ("zenith", "azimuth", "apparent_zenith", "apparent_elevation"):
            np.testing.assert_allclose(
                getattr(positions, field), case[field], atol=1e-6, rtol=0, err_msg=field
            )
        at_twelve = sun.solar_positions(site, times, 12.0)
        np.testing.assert_array_equal(positions.shape_zenith, at_twelve.apparent_zenith)
        np.testing.assert_array_equal(positions.zenith, at_twelve.zenith)
        np.testing.assert_array_equal(positions.azimuth, at_twelve.azimuth)


def test_daylight_and_midpoint_elevation_match_reference() -> None:
    from pyracast.forecast_method import sun
    from pyracast.forecast_method.contract import Site

    for case in GOLDEN["daylight"]:
        site = Site(**case["site"])
        starts = np.array(
            [instant.removesuffix("Z") for instant in case["starts"]], "datetime64[s]"
        )
        np.testing.assert_array_equal(sun.daylight_hours(site, starts), case["daylight"])
        np.testing.assert_allclose(
            sun.hour_mid_elevation(site, starts), case["mid_elevation"], atol=1e-6, rtol=0
        )


@pytest.mark.parametrize("function", ["daylight_hours", "hour_mid_elevation"])
@pytest.mark.parametrize("kind", ["unsorted", "duplicate", "off-hour", "wrong-dtype", "matrix"])
def test_sun_calculations_refuse_invalid_hour_starts(function: str, kind: str) -> None:
    from pyracast.forecast_method import sun
    from pyracast.forecast_method.contract import Site

    starts = np.array(["2026-06-21T08:00:00", "2026-06-21T10:00:00"], "datetime64[s]")
    invalid = {
        "unsorted": starts[::-1],
        "duplicate": starts[[0, 0]],
        "off-hour": starts + np.timedelta64(1, "s"),
        "wrong-dtype": starts.astype("datetime64[h]"),
        "matrix": starts[:, None],
    }
    with pytest.raises(ValueError, match="starts"):
        getattr(sun, function)(Site(39, 35, 1000), invalid[kind])


@pytest.mark.parametrize("function", ["daylight_hours", "hour_mid_elevation"])
@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("latitude", 90.01),
        ("longitude", 180.01),
        ("altitude_m", np.nan),
        ("altitude_m", 44331.514),
    ],
)
def test_sun_calculations_refuse_invalid_sites(function: str, field: str, value: float) -> None:
    from pyracast.forecast_method import sun
    from pyracast.forecast_method.contract import Site

    site = replace(Site(39, 35, 1000), **{field: value})
    starts = np.array(["2026-06-21T08:00:00"], "datetime64[s]")
    with pytest.raises(ValueError, match="site"):
        getattr(sun, function)(site, starts)


@pytest.mark.parametrize(
    ("function", "dtype"), [("daylight_hours", np.bool_), ("hour_mid_elevation", np.float64)]
)
def test_sun_calculations_return_typed_empty_arrays(
    function: str, dtype: type[np.bool_ | np.float64]
) -> None:
    from pyracast.forecast_method import sun
    from pyracast.forecast_method.contract import Site

    result = getattr(sun, function)(Site(39, 35, 1000), np.empty(0, dtype="datetime64[s]"))
    assert result.shape == (0,)
    assert result.dtype == np.dtype(dtype)
# Run once beside this change.
