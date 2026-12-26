import numpy as np
import pytest

from pyracast.openmeteo.light import light_refusals


def test_only_a_whole_local_day_can_be_refused_for_low_energy() -> None:
    # A local day starts at 21 UTC. One W/m² for all its hours is below the March energy floor.
    first = int(np.datetime64("2026-03-19T21:00:00", "s").astype(int))
    starts = first + np.arange(24, dtype=np.int64) * 3600
    light = np.ones(24)
    site = (np.array(39.0), np.array(35.0))
    assert light_refusals(light, starts, *site) == "dark_day"
    assert light_refusals(light[1:], starts[1:], *site) == ""
    gap = light.copy()
    gap[10] = np.nan
    assert light_refusals(gap, starts, *site) == ""
    assert light_refusals(light, starts + 3 * 3600, *site) == ""


@pytest.mark.parametrize(
    ("radiation", "noon", "other", "cloud", "reason"),
    [
        (0.0, False, 0.0, 100, ""),
        (0.0, True, 0.0, 0, "daylight_zero"),
        (300.0, True, 0.0, 0, ""),
        (1500.0, True, 0.0, 0, "above_atmosphere"),
        (-0.01, False, 0.0, 0, "negative_light"),
        (300.0, True, -0.01, 0, "negative_light"),
        (300.0, True, 0.0, -0.01, "cloud_range"),
        (300.0, True, 0.0, 100.01, "cloud_range"),
    ],
)
def test_impossible_values_use_only_the_point_and_its_sun(
    radiation: float, noon: bool, other: float, cloud: float, reason: str
) -> None:
    first = int(np.datetime64("2026-03-20T00:00:00", "s").astype(int))
    assert (
        light_refusals(
            np.array([radiation]),
            np.array([first + (36000 if noon else 0)]),
            np.array(39.0),
            np.array(35.0),
            other_light=np.array([[other]]),
            clouds=np.array([[cloud]]),
        )
        == reason
    )


def test_january_slope_can_be_brighter_than_the_horizontal_sky_for_one_hour() -> None:
    first = int(np.datetime64("2026-01-15T05:00:00", "s").astype(int))
    starts = first + np.arange(10, dtype=np.int64) * 3600
    site = (np.array(38.5), np.array(35.0))
    light = np.array([180.0, 180, 280, 360, 410, 380, 310, 220, 130, 40])

    assert light_refusals(light, starts, *site) == ""
    assert light_refusals(light + 400, starts, *site) == "bright_day"
    partial = np.full_like(light, np.nan)
    partial[1] = 650
    assert light_refusals(partial, starts, *site) == "bright_day"
    light[0] = 1500
    assert light_refusals(light, starts, *site) == "above_atmosphere"
