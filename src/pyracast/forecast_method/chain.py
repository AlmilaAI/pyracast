# Cell temperature derived from pvlib 0.16.1 temperature.py. See LICENSE-pvlib.txt.
from collections.abc import Sequence
from dataclasses import dataclass
from functools import reduce
from typing import Self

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


@dataclass(frozen=True, slots=True)
class _Span:
    hours: slice
    weather: HourlyWeather
    extra: FloatArray
    arrays: tuple[tuple[ArrayInService, irradiance.Plane], ...]

    def power(self, light: Components, missing: BoolArray) -> FloatArray:
        span = _components_on(light, self.hours)
        absent = missing[self.hours, None]
        powers = []
        for active, plane in self.arrays:
            array = active.array
            effective = irradiance.effective_irradiance(plane, span, self.extra)
            cell = cell_temperature(self.weather, effective, array.u_c, array.u_v)
            mw = active.dc_mw[:, None] * effective / 1000 * (1 + array.gamma_pdc * (cell - 25))
            powers.append(np.where(absent, np.nan, np.maximum(mw, 0)))
        return reduce(np.add, powers)


@dataclass(frozen=True, slots=True)
class ArrayPower:
    """The arrays under one sun, at the same air temperature and wind."""

    sky: HourSky
    spans: tuple[_Span, ...]

    @classmethod
    def under(
        cls, layouts: Sequence[LayoutInService], sky: HourSky, weather: HourlyWeather
    ) -> Self:
        spans = []
        for layout in layouts:
            hours = layout.hours
            zenith, azimuth = sky.position.apparent_zenith[hours], sky.position.azimuth[hours]
            arrays = tuple(
                (active, irradiance.mount_plane(active.array.mount, zenith, azimuth))
                for active in layout.arrays
            )
            spans.append(_Span(hours, _weather_on(weather, hours), sky.extra[hours], arrays))
        return cls(sky, tuple(spans))

    def clear(self, missing: BoolArray) -> FloatArray:
        return self.at(self.sky.clear, missing)

    def at(self, light: Components, missing: BoolArray) -> FloatArray:
        if not self.spans:
            return np.empty((0, SUB_STEPS))
        parts = [span.power(light, missing) for span in self.spans]
        return parts[0] if len(parts) == 1 else np.concatenate(parts)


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
    arrays = ArrayPower.under(layouts, sky, weather)
    return ChainMatrices(arrays.at(sky.shaped, missing), arrays.clear(missing))
