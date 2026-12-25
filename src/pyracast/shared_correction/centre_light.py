"""The light of the weather centres' runs at a plant, by the hour."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date

import numpy as np

from pyracast.forecast_method import irradiance, sun
from pyracast.forecast_method.chain import _MIDPOINT_OFFSETS, LINKE_TURBIDITY, sun_path
from pyracast.forecast_method.contract import BoolArray, FloatArray, Site, TimeArray

DAY_HOURS = 24
FIRST_HOUR = 3  # UTC, of both sources
BLOCK_HOURS = 3
_BLOCKS = DAY_HOURS // BLOCK_HOURS
MOST_CLEAR_SHARE = 1.35
# Under less light than this a clear-sky share says nothing; each source as it was learnt.
_LEAST_LIGHT_WM2 = 10.0
_LEAST_LIGHT_OF_WEATHERNEXT_WM2 = 20.0
_SOLAR_CONSTANT_WM2 = 1361.0
_LEAST_SINE = 0.02
_MOST_DNI_WM2 = 1100.0
_SKY_TEMPERATURE_C = 12.0
# Steps of the learnt table of direct light.
_CLEARNESS_STEP, _SINE_STEP = 0.02, 0.05


@dataclass(frozen=True)
class MetOfficeLight:
    """W/m² on a horizontal plane at the stamps from 03 UTC, one an hour."""

    total: FloatArray
    direct: FloatArray
    at_the_stamp: bool  # else the mean of the hour that begins there


@dataclass(frozen=True)
class CentreWeather:
    """By UTC day, the run that each morning before it held; a day without one is left out."""

    ensemble: Mapping[date, FloatArray]  # W/m² by three hours from 03 UTC and member
    met_office: Mapping[date, MetOfficeLight]
    clouds: Mapping[date, FloatArray]  # percent by layer and hour start, from 00 UTC
    # W/m² by hour start, from 00 UTC, NaN where the run says nothing
    weathernext: Mapping[date, FloatArray] = field(default_factory=dict)


@dataclass(frozen=True)
class HourLight:
    """Hour means on a horizontal plane, W/m²; NaN where the source says nothing."""

    total: FloatArray
    direct: FloatArray


@dataclass(frozen=True)
class HourSky:
    """Of whole UTC days, hour by hour."""

    clear: FloatArray  # W/m²
    above_air: FloatArray  # W/m² on a horizontal plane
    sine: FloatArray  # of the mean elevation

    @classmethod
    def over(cls, site: Site, days: TimeArray, path: sun.SunPath | None = None) -> HourSky:
        hours = hours_of(days)
        path = path or sun_path(site, hours)
        clear, above_air, elevation = _sky_at(site, hours[:, None] + _MIDPOINT_OFFSETS, path)
        return cls(
            clear.mean(axis=1),
            above_air.mean(axis=1),
            np.sin(np.radians(elevation.mean(axis=1))),
        )

    def beam_and_diffuse(self, light: HourLight) -> tuple[FloatArray, FloatArray]:
        """DNI and DHI as the chain reads them."""
        sine = self.above_air / _SOLAR_CONSTANT_WM2
        beam = np.divide(
            light.direct, sine, out=np.zeros_like(light.direct), where=sine > _LEAST_SINE
        )
        return np.clip(beam, 0, _MOST_DNI_WM2), np.maximum(light.total - light.direct, 0)


def hours_of(days: TimeArray) -> TimeArray:
    hours: TimeArray = days[:, None] + np.arange(DAY_HOURS) * np.timedelta64(1, "h")
    return hours.ravel()


def _sky_at(
    site: Site, moments: TimeArray, path: sun.SunPath
) -> tuple[FloatArray, FloatArray, FloatArray]:
    """Clear-sky light, light above the air and the true elevation in degrees."""
    position = path.seen_through_air(_SKY_TEMPERATURE_C)
    extra = irradiance.extra_radiation(moments)
    clear = irradiance.clear_sky(
        position.shape_zenith,
        sun.pressure_pa(site.altitude_m),
        site.altitude_m,
        LINKE_TURBIDITY,
        extra,
    )
    above_air = extra * np.maximum(np.cos(np.radians(position.zenith)), 0)
    return np.nan_to_num(clear.ghi), above_air, 90 - position.zenith


def _filled(share: FloatArray) -> FloatArray:
    """Gaps take the value before them in the day, the first ones the value after them."""
    known = np.isfinite(share)
    columns = np.arange(share.shape[1])
    before = np.maximum.accumulate(np.where(known, columns, 0), axis=1)
    held = np.take_along_axis(share, before, axis=1)
    first = np.argmax(known, axis=1)[:, None]
    return np.where(np.isfinite(held), held, np.take_along_axis(share, first, axis=1))


def _over(light: FloatArray, sky: FloatArray, least: float = _LEAST_LIGHT_WM2) -> FloatArray:
    return light / np.where(sky >= least, sky, np.nan)


def _hour_share(
    values: FloatArray, at_the_stamp: BoolArray, over_hour: FloatArray, over_stamp: FloatArray
) -> FloatArray:
    """Share of the reference light by day and hour from the values at the stamps; an hour of
    values at the stamp takes the mean of its two ends."""
    stamps = slice(FIRST_HOUR, FIRST_HOUR + values.shape[1])
    ends = np.full((len(values), DAY_HOURS + 1), np.nan)
    ends[:, stamps] = _over(values, over_stamp)
    ends = _filled(ends)
    hours = np.full((len(values), DAY_HOURS), np.nan)
    hours[:, stamps] = _over(values, over_hour[:, stamps])
    return np.where(at_the_stamp[:, None], (ends[:, 1:] + ends[:, :-1]) / 2, _filled(hours))


def met_office_light(
    site: Site, days: TimeArray, held: list[MetOfficeLight], sky: HourSky
) -> HourLight:
    """The light of `held`, one a day of `days`."""
    count = len(held[0].total)
    stamps = days[:, None] + (FIRST_HOUR + np.arange(count)) * np.timedelta64(1, "h")
    clear, above_air, _ = _sky_at(site, stamps, sun.sun_path(site, stamps))
    at_the_stamp = np.array([light.at_the_stamp for light in held])

    def by_hour(
        values: FloatArray, over_hour: FloatArray, over_stamp: FloatArray, most: float
    ) -> FloatArray:
        reference = over_hour.reshape(-1, DAY_HOURS)
        share = _hour_share(values, at_the_stamp, reference, over_stamp)
        return (np.clip(share, 0, most) * reference).ravel()

    total = by_hour(np.stack([x.total for x in held]), sky.clear, clear, MOST_CLEAR_SHARE)
    direct = by_hour(np.stack([x.direct for x in held]), sky.above_air, above_air, 1.0)
    return HourLight(total, np.clip(direct, 0, total))


def ensemble_shares(held: list[FloatArray], sky: HourSky) -> FloatArray:
    """Each member's share of the clear sky, by hour and member, even through its three hours."""
    clear = sky.clear.reshape(-1, _BLOCKS, BLOCK_HOURS).mean(axis=2)
    light = np.stack(held)
    first = FIRST_HOUR // BLOCK_HOURS
    share = np.full((len(light), _BLOCKS, light.shape[2]), np.nan)
    blocks = slice(first, first + light.shape[1])
    share[:, blocks] = _over(light, clear[:, blocks, None])
    by_member = _filled(share.transpose(0, 2, 1).reshape(-1, _BLOCKS))
    share = by_member.reshape(len(light), -1, _BLOCKS).transpose(0, 2, 1)
    hourly = np.repeat(share, BLOCK_HOURS, axis=1).reshape(-1, light.shape[2])
    return np.clip(hourly, 0, MOST_CLEAR_SHARE)


def weathernext_share(held: list[FloatArray], sky: HourSky) -> FloatArray:
    """Its share of the clear sky, by hour."""
    clear = sky.clear.reshape(-1, DAY_HOURS)
    share = _filled(_over(np.stack(held), clear, _LEAST_LIGHT_OF_WEATHERNEXT_WM2))
    return np.clip(share, 0, MOST_CLEAR_SHARE).ravel()


def light_of_share(share: FloatArray, sky: HourSky, direct_share: FloatArray) -> HourLight:
    """`direct_share` is learnt, by clearness against the light above the air and sine."""
    total = share * sky.clear
    clearness = np.divide(total, sky.above_air, out=np.zeros_like(total), where=sky.above_air > 0)
    direct = _between(direct_share, clearness / _CLEARNESS_STEP, sky.sine / _SINE_STEP)
    return HourLight(total, total * direct)


def _between(table: FloatArray, row: FloatArray, column: FloatArray) -> FloatArray:
    row, column = np.clip(row, 0, len(table) - 1), np.clip(column, 0, table.shape[1] - 1)
    known = np.isfinite(row)
    upper = np.minimum(np.where(known, row, 0).astype(np.intp), len(table) - 2)
    left = np.minimum(column.astype(np.intp), table.shape[1] - 2)
    down, across = row - upper, column - left
    value: FloatArray = (
        table[upper, left] * (1 - down) * (1 - across)
        + table[upper + 1, left] * down * (1 - across)
        + table[upper, left + 1] * (1 - down) * across
        + table[upper + 1, left + 1] * down * across
    )
    return value
