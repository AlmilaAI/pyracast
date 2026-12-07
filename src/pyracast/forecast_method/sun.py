# Derived from pvlib 0.16.1 solarposition.py, spa.py and atmosphere.py. See LICENSE-pvlib.txt.
from dataclasses import dataclass
from math import isfinite

import numpy as np

from . import spa
from .contract import BoolArray, FloatArray, Site, TimeArray

_SHAPE_TEMPERATURE_C = 12.0
_HOUR_SECONDS = 3600
_ZERO_PRESSURE_ALTITUDE_M = 44331.514


@dataclass(frozen=True)
class SolarPositions:
    zenith: FloatArray
    azimuth: FloatArray
    apparent_zenith: FloatArray
    apparent_elevation: FloatArray
    shape_zenith: FloatArray


def validate_hour_starts(starts: TimeArray) -> None:
    if starts.ndim != 1 or starts.dtype != np.dtype("datetime64[s]"):
        raise ValueError("Hour starts must be a one-dimensional datetime64[s] array")
    if np.any(np.isnat(starts) | (starts.astype(np.int64) % _HOUR_SECONDS != 0)):
        raise ValueError("Hour starts must be valid UTC hours on the hour")
    if np.any(starts[1:] <= starts[:-1]):
        raise ValueError("Hour starts must be strictly increasing")


def pressure_pa(altitude_m: float) -> float:
    return float(100 * ((_ZERO_PRESSURE_ALTITUDE_M - altitude_m) / 11880.516) ** (1 / 0.1902632))


def _geometric_position(site: Site, times: TimeArray) -> tuple[FloatArray, FloatArray]:
    if not (
        -90 <= site.latitude <= 90
        and -180 <= site.longitude <= 180
        and isfinite(site.altitude_m)
        and site.altitude_m < _ZERO_PRESSURE_ALTITUDE_M
    ):
        raise ValueError("Invalid site coordinates or altitude")
    return spa.geometric_position(
        times.astype(np.float64), site.latitude, site.longitude, site.altitude_m
    )


def _refraction(elevation: FloatArray, pressure: float) -> FloatArray:
    # SPA applies refraction down to the solar radius plus 0.5667 degrees below the horizon.
    above_cutoff = elevation >= -(0.26667 + 0.5667)
    angle = np.where(above_cutoff, elevation, 0.0)
    denominator = 60 * np.tan(np.radians(angle + 10.3 / (angle + 5.11)))
    return np.where(above_cutoff, (pressure / 100 / 1010) * 283.0 * 1.02 / denominator, 0.0)


def solar_positions(
    site: Site, times: TimeArray, temperature_c: FloatArray | float
) -> SolarPositions:
    elevation, azimuth = _geometric_position(site, times)
    correction = _refraction(elevation, pressure_pa(site.altitude_m))
    apparent = elevation + correction / (273 + temperature_c)
    return SolarPositions(
        zenith=90 - elevation,
        azimuth=azimuth,
        apparent_zenith=90 - apparent,
        apparent_elevation=apparent,
        shape_zenith=90 - (elevation + correction / (273 + _SHAPE_TEMPERATURE_C)),
    )


def daylight_hours(site: Site, starts: TimeArray) -> BoolArray:
    validate_hour_starts(starts)
    samples = starts[:, None] + np.arange(0, 61, 15) * np.timedelta64(1, "m")
    position = solar_positions(site, samples, _SHAPE_TEMPERATURE_C)
    return np.any(position.apparent_elevation > -0.27, axis=1)


def hour_mid_elevation(site: Site, starts: TimeArray) -> FloatArray:
    validate_hour_starts(starts)
    elevation, _ = _geometric_position(site, starts + np.timedelta64(30, "m"))
    return elevation
