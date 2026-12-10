# Cell temperature derived from pvlib 0.16.1 temperature.py. See LICENSE-pvlib.txt.
from dataclasses import dataclass

import numpy as np

from . import irradiance, sun
from .contract import (
    SUB_STEPS,
    ChainMatrices,
    FloatArray,
    HourlyWeather,
    Site,
    TrackerParams,
)
from .irradiance import Components, Plane

LINKE_TURBIDITY = 3.0
_MIDPOINT_OFFSETS = (5 + 10 * np.arange(SUB_STEPS)) * np.timedelta64(1, "m")


@dataclass(frozen=True)
class HourSky:
    position: sun.SolarPositions
    extra: FloatArray
    clear: Components
    shaped: Components


def hour_sky(site: Site, weather: HourlyWeather) -> HourSky:
    midpoints = weather.starts[:, None] + _MIDPOINT_OFFSETS
    position = sun.solar_positions(site, midpoints, weather.temperature_c[:, None])
    extra = irradiance.extra_radiation(midpoints)
    clear = irradiance.clear_sky(
        position.shape_zenith,
        sun.pressure_pa(site.altitude_m),
        site.altitude_m,
        LINKE_TURBIDITY,
        extra,
    )
    shaped = disaggregate_radiation(weather, clear, np.cos(np.radians(position.zenith)))
    return HourSky(position, extra, clear, shaped)


def tracker_plane(tracker: TrackerParams, position: sun.SolarPositions) -> Plane:
    tilt, azimuth = irradiance.single_axis_orientation(
        tracker.axis_azimuth,
        tracker.gcr,
        tracker.max_angle,
        position.apparent_zenith,
        position.azimuth,
    )
    return irradiance.plane_angles(tilt, azimuth, position.apparent_zenith, position.azimuth)


def _shape(hourly: FloatArray, clear: FloatArray) -> FloatArray:
    means = clear.mean(axis=1, keepdims=True)
    weights = np.divide(clear, means, out=np.ones_like(clear), where=means > 5)
    return hourly[:, None] * weights


def disaggregate_radiation(
    weather: HourlyWeather, clear: Components, cos_true_zenith: FloatArray
) -> Components:
    ghi = _shape(weather.ghi, clear.ghi)
    dni = np.where(cos_true_zenith > 0, _shape(weather.dni, clear.dni), 0)
    dhi = np.maximum(ghi - dni * np.maximum(cos_true_zenith, 0), 0)
    return Components(ghi, dni, dhi)


def cell_temperature(
    weather: HourlyWeather, effective: FloatArray, u_c: float, u_v: float
) -> FloatArray:
    wind = np.where(np.isnan(weather.wind_ms), 1.0, weather.wind_ms)[:, None]
    heat = effective * 0.9 * (1 - 0.1)
    return weather.temperature_c[:, None] + heat / (u_c + u_v * wind)


def hourly_chain(
    site: Site, tracker: TrackerParams, weather: HourlyWeather, dc_mw: FloatArray
) -> ChainMatrices:
    sun.validate_hour_starts(weather.starts)
    for values in (
        weather.ghi,
        weather.dni,
        weather.dhi,
        weather.temperature_c,
        weather.wind_ms,
        dc_mw,
    ):
        if values.shape != weather.starts.shape:
            raise ValueError("Every weather and capacity array must have one value per hour")
    if np.any(~np.isfinite(dc_mw) | (dc_mw <= 0)):
        raise ValueError("DC capacity must be finite and positive")

    missing = (
        np.isnan(weather.ghi)
        | np.isnan(weather.dni)
        | np.isnan(weather.dhi)
        | np.isnan(weather.temperature_c)
    )
    sky = hour_sky(site, weather)
    plane = tracker_plane(tracker, sky.position)

    def power(light: Components) -> FloatArray:
        effective = irradiance.effective_irradiance(plane, light, sky.extra)
        cell = cell_temperature(weather, effective, tracker.u_c, tracker.u_v)
        mw = dc_mw[:, None] * effective / 1000 * (1 + tracker.gamma_pdc * (cell - 25))
        return np.where(missing[:, None], np.nan, np.maximum(mw, 0))

    return ChainMatrices(power(sky.shaped), power(sky.clear))
