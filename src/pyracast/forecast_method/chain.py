# Cell temperature derived from pvlib 0.16.1 temperature.py. See LICENSE-pvlib.txt.
from collections.abc import Sequence
from dataclasses import dataclass
from functools import reduce

import numpy as np

from . import irradiance, sun
from .contract import (
    SUB_STEPS,
    BoolArray,
    ChainMatrices,
    FloatArray,
    HourlyWeather,
    PanelArray,
    Site,
    TimeArray,
)
from .irradiance import Components

LINKE_TURBIDITY = 3.0
_MIDPOINT_OFFSETS = (5 + 10 * np.arange(SUB_STEPS)) * np.timedelta64(1, "m")


@dataclass(frozen=True)
class HourSky:
    position: sun.SolarPositions
    extra: FloatArray
    clear: Components
    shaped: Components


def sun_path(site: Site, starts: TimeArray) -> sun.SunPath:
    """At the sub-hour midpoints of the hours, as `hour_sky` and `hourly_chain` take it."""
    return sun.sun_path(site, starts[:, None] + _MIDPOINT_OFFSETS)


def hour_sky(site: Site, weather: HourlyWeather, path: sun.SunPath | None = None) -> HourSky:
    midpoints = weather.starts[:, None] + _MIDPOINT_OFFSETS
    path = path or sun_path(site, weather.starts)
    position = path.seen_through_air(weather.temperature_c[:, None])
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


@dataclass(frozen=True)
class ArrayInService:
    array: PanelArray
    dc_mw: FloatArray  # one value per hour of its layout's span


@dataclass(frozen=True)
class LayoutInService:
    hours: slice  # contiguous; the layouts of one chain tile its hours in order
    arrays: tuple[ArrayInService, ...]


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


def _components_on(light: Components, hours: slice) -> Components:
    return Components(light.ghi[hours], light.dni[hours], light.dhi[hours])


def _sky_on(sky: HourSky, hours: slice) -> HourSky:
    position = sky.position
    return HourSky(
        sun.SolarPositions(
            position.zenith[hours],
            position.azimuth[hours],
            position.apparent_zenith[hours],
            position.apparent_elevation[hours],
            position.shape_zenith[hours],
        ),
        sky.extra[hours],
        _components_on(sky.clear, hours),
        _components_on(sky.shaped, hours),
    )


def _weather_on(weather: HourlyWeather, hours: slice) -> HourlyWeather:
    return HourlyWeather(
        weather.starts[hours],
        weather.ghi[hours],
        weather.dni[hours],
        weather.dhi[hours],
        weather.temperature_c[hours],
        weather.wind_ms[hours],
    )


def _validate_layouts(layouts: Sequence[LayoutInService], hours: int) -> None:
    stop = 0
    for layout in layouts:
        span = layout.hours
        if (
            span.step is not None
            or span.start != stop
            or span.stop is None
            or not stop < span.stop <= hours
        ):
            raise ValueError("Layout spans must tile the hours in order")
        if not layout.arrays:
            raise ValueError("A layout in service must have at least one array")
        stop = span.stop
        for in_service in layout.arrays:
            if in_service.dc_mw.shape != (span.stop - span.start,):
                raise ValueError("Every array's DC must have one value per hour of its span")
            if np.any(~np.isfinite(in_service.dc_mw) | (in_service.dc_mw <= 0)):
                raise ValueError("DC capacity must be finite and positive")
    if stop != hours:
        raise ValueError("Layout spans must tile the hours in order")


def _array_power(
    in_service: ArrayInService, sky: HourSky, weather: HourlyWeather, missing: BoolArray
) -> ChainMatrices:
    array = in_service.array
    plane = irradiance.mount_plane(array.mount, sky.position.apparent_zenith, sky.position.azimuth)

    def power(light: Components) -> FloatArray:
        effective = irradiance.effective_irradiance(plane, light, sky.extra)
        cell = cell_temperature(weather, effective, array.u_c, array.u_v)
        mw = in_service.dc_mw[:, None] * effective / 1000 * (1 + array.gamma_pdc * (cell - 25))
        return np.where(missing[:, None], np.nan, np.maximum(mw, 0))

    return ChainMatrices(power(sky.shaped), power(sky.clear))


def _layout_power(
    layout: LayoutInService, sky: HourSky, weather: HourlyWeather, missing: BoolArray
) -> ChainMatrices:
    hours = layout.hours
    span_sky, span_weather = _sky_on(sky, hours), _weather_on(weather, hours)
    arrays = [
        _array_power(array, span_sky, span_weather, missing[hours]) for array in layout.arrays
    ]
    return ChainMatrices(
        reduce(np.add, (matrices.power_mw for matrices in arrays)),
        reduce(np.add, (matrices.clear_mw for matrices in arrays)),
    )


def _joined(spans: list[ChainMatrices]) -> ChainMatrices:
    if len(spans) == 1:
        return spans[0]
    if not spans:
        return ChainMatrices(np.empty((0, SUB_STEPS)), np.empty((0, SUB_STEPS)))
    return ChainMatrices(
        np.concatenate([matrices.power_mw for matrices in spans]),
        np.concatenate([matrices.clear_mw for matrices in spans]),
    )


def hourly_chain(
    site: Site,
    layouts: Sequence[LayoutInService],
    weather: HourlyWeather,
    path: sun.SunPath | None = None,
) -> ChainMatrices:
    sun.validate_hour_starts(weather.starts)
    for values in (
        weather.ghi,
        weather.dni,
        weather.dhi,
        weather.temperature_c,
        weather.wind_ms,
    ):
        if values.shape != weather.starts.shape:
            raise ValueError("Every weather array must have one value per hour")
    _validate_layouts(layouts, len(weather.starts))

    missing = (
        np.isnan(weather.ghi)
        | np.isnan(weather.dni)
        | np.isnan(weather.dhi)
        | np.isnan(weather.temperature_c)
    )
    sky = hour_sky(site, weather, path)
    return _joined([_layout_power(layout, sky, weather, missing) for layout in layouts])
