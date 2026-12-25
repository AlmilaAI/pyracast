from collections.abc import Mapping
from math import fsum

import numpy as np
import numpy.typing as npt

from pyracast.forecast_method import irradiance, sun
from pyracast.forecast_method.blend import MIN_MEMBERS
from pyracast.forecast_method.chain import _MIDPOINT_OFFSETS, LINKE_TURBIDITY, sun_path
from pyracast.forecast_method.contract import (
    FloatArray,
    HourlyWeather,
    Member,
    PanelArray,
    SingleAxisMount,
    Site,
    TimeArray,
)

type PartOfDay = npt.NDArray[np.int64]

WEATHER_MODELS = {
    "icon": Member.ICON_GLOBAL,
    "gfs": Member.GFS,
    "ifs": Member.IFS025,
    "aifs": Member.AIFS025,
}
_MIN_CLEAR_SKY_WM2 = 20.0
_CLEAR_SKY_TEMPERATURE_C = 12.0
_HOURS_FROM_NOON = 2.0
_HOURS_WITHOUT_MISS = 5  # known misses are drawn towards zero as if this many more were exact


def _sky(site: Site, starts: TimeArray, path: sun.SunPath) -> tuple[FloatArray, FloatArray]:
    """Hour means of the true sun elevation in degrees and of clear-sky GHI in W/m2."""
    moments = starts[:, None] + _MIDPOINT_OFFSETS
    position = path.seen_through_air(_CLEAR_SKY_TEMPERATURE_C)
    clear = irradiance.clear_sky(
        position.shape_zenith,
        sun.pressure_pa(site.altitude_m),
        site.altitude_m,
        LINKE_TURBIDITY,
        irradiance.extra_radiation(moments),
    )
    return (90 - position.zenith).mean(axis=1), np.nan_to_num(clear.ghi).mean(axis=1)


def _hours_from_solar_noon(starts: TimeArray, longitude: float) -> FloatArray:
    days = starts.astype("datetime64[D]")
    day_of_year = (days - starts.astype("datetime64[Y]")).astype(np.float64) + 1
    angle = 2 * np.pi * (day_of_year - 81) / 364
    equation_of_time = 9.87 * np.sin(2 * angle) - 7.53 * np.cos(angle) - 1.5 * np.sin(angle)
    hour = (starts - days) / np.timedelta64(1, "h")
    from_noon: FloatArray = hour + 0.5 + longitude / 15 + equation_of_time / 60 - 12
    return from_noon


def _mean_of_known(values: FloatArray) -> FloatArray:
    known = np.isfinite(values).sum(axis=0)
    mean: FloatArray = np.divide(
        np.nansum(values, axis=0), known, out=np.full(values.shape[1], np.nan), where=known > 0
    )
    return mean


def weather_inputs(
    site: Site,
    starts: TimeArray,
    runs: Mapping[Member, HourlyWeather],
    path: sun.SunPath | None = None,
) -> dict[str, FloatArray]:
    """`starts` has no gaps; a weather model that is not in `runs` counts as missing."""
    absent = np.full(len(starts), np.nan)
    in_order = [runs.get(member) for member in WEATHER_MODELS.values()]
    ghi = np.stack([absent if run is None else run.ghi for run in in_order])
    temperature = np.stack([absent if run is None else run.temperature_c for run in in_order])
    wind = np.stack([absent if run is None else run.wind_ms for run in in_order])

    elevation, clear_sky = _sky(site, starts, path or sun_path(site, starts))
    clearness = ghi / np.where(clear_sky >= _MIN_CLEAR_SKY_WM2, clear_sky, np.nan)
    known = np.isfinite(clearness).sum(axis=0)
    mean = np.where(known >= MIN_MEMBERS, _mean_of_known(clearness), np.nan)
    squares = np.nansum((clearness - mean) ** 2, axis=0)
    spread = np.where(known >= MIN_MEMBERS, np.sqrt(squares / np.maximum(known - 1, 1)), np.nan)
    before, after = absent.copy(), absent.copy()
    before[1:] = mean[:-1] - mean[1:]
    after[:-1] = mean[1:] - mean[:-1]
    return {
        "kb": mean,
        "spread": spread,
        **{f"d_{name}": clearness[i] - mean for i, name in enumerate(WEATHER_MODELS)},
        "sun": np.sin(np.radians(elevation)),
        "noon": _hours_from_solar_noon(starts, site.longitude),
        "before": before,
        "after": after,
        "temp": _mean_of_known(temperature),
        "wind": _mean_of_known(wind),
    }


def mostly_tracking(arrays: tuple[PanelArray, ...]) -> bool:
    return fsum(a.dc_share for a in arrays if isinstance(a.mount, SingleAxisMount)) >= 0.5


def part_of_day(from_noon: FloatArray) -> PartOfDay:
    after_morning = from_noon >= -_HOURS_FROM_NOON
    return after_morning.astype(np.int64) + (from_noon > _HOURS_FROM_NOON)


def usual_miss(miss: FloatArray, part: PartOfDay, target_part: PartOfDay) -> FloatArray:
    """Mean of the known misses in the same part of the day, zero where none is known."""
    known = np.isfinite(miss)
    total = np.bincount(part[known], weights=miss[known], minlength=3)
    hours = np.bincount(part[known], minlength=3)
    usual: FloatArray = (total / (hours + _HOURS_WITHOUT_MISS))[target_part]
    return usual
