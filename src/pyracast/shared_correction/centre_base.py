"""The base of a plant with the weather centres' runs beside the weather models."""

from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import date
from enum import StrEnum
from functools import cached_property
from typing import cast

import numpy as np

from pyracast.forecast_method import chain
from pyracast.forecast_method.contract import (
    BoolArray,
    ChainMatrices,
    FloatArray,
    HourlyWeather,
    Member,
    TimeArray,
)
from pyracast.forecast_method.open_blend import World, layouts_in_service

from .base_record import BaseRecord
from .centre_light import (
    DAY_HOURS,
    MOST_CLEAR_SHARE,
    CentreWeather,
    HourLight,
    HourSky,
    ensemble_shares,
    hours_of,
    light_of_share,
    met_office_light,
    weathernext_share,
)
from .repaired_base import RepairedBase, _carried_back, _span


class CentreModel(StrEnum):
    """Weather models of a base beside the four of `Member`."""

    ENSEMBLE = "ecmwf_ensemble"
    MET_OFFICE = "ukmo_global"
    WEATHERNEXT = "google_weathernext3"


# The version learnt from members read off these steps.
_SHARES = np.linspace(0, MOST_CLEAR_SHARE, 28)
# The method's functions only use a model as a key.
ENSEMBLE, MET_OFFICE, WEATHERNEXT = (cast(Member, model) for model in CentreModel)


@dataclass(frozen=True)
class _Recent:
    """The hours from the first day with a run on, where alone the runs are computed."""

    record: BaseRecord
    first: int

    @cached_property
    def world(self) -> World:
        whole = self.record.world
        return _span(whole, {}, self.first, len(whole.days) - 1)[0]

    @cached_property
    def _hours(self) -> slice:
        whole = self.record.world.starts
        return slice(len(whole) - len(self.world.starts), len(whole))

    @cached_property
    def _air(self) -> tuple[FloatArray, FloatArray]:
        """Temperature and wind of ECMWF's single run, of the other models where it has none."""
        weather = self.record.weather

        def filled(values: Mapping[Member, FloatArray]) -> FloatArray:
            every = np.stack(list(values.values()))
            known = np.isfinite(every).sum(axis=0)
            mean = np.divide(
                np.nansum(every, axis=0), known, out=np.full(len(known), np.nan), where=known > 0
            )
            own = values.get(Member.IFS025, mean)
            whole: FloatArray = np.where(np.isfinite(own), own, mean)
            return whole[self._hours]

        return (
            filled({member: run.temperature_c for member, run in weather.items()}),
            filled({member: run.wind_ms for member, run in weather.items()}),
        )

    @cached_property
    def _arrays(self) -> chain.ArrayPower:
        temperature, wind = self._air
        dark = np.zeros(len(temperature))
        weather = HourlyWeather(self.world.starts, dark, dark, dark, temperature, wind)
        sky = chain.hour_sky(self.record.site, weather, self.record.sun_path.over(self._hours))
        return chain.ArrayPower.under(
            layouts_in_service(self.world, self.record.layouts), sky, weather
        )

    def placed(self, days: TimeArray, values: FloatArray) -> FloatArray:
        """Values of whole UTC days at the hours of `world`, NaN on the other days."""
        starts = self.world.starts
        at = ((hours_of(days) - starts[0]) / np.timedelta64(1, "h")).astype(np.intp)
        inside = (at >= 0) & (at < len(starts))
        out = np.full((len(starts), *values.shape[1:]), np.nan)
        out[at[inside]] = values[inside]
        return out

    def _power_and_missing(
        self, days: TimeArray, light: HourLight, sky: HourSky
    ) -> tuple[FloatArray, BoolArray]:
        dni, dhi = sky.beam_and_diffuse(light)
        weather = HourlyWeather(
            self.world.starts,
            self.placed(days, light.total),
            self.placed(days, dni),
            self.placed(days, dhi),
            *self._air,
        )
        missing = np.isnan(weather.ghi + weather.dni + weather.dhi + weather.temperature_c)
        sun = self._arrays.sky
        shaped = chain.disaggregate_radiation(
            weather, sun.clear, np.cos(np.radians(sun.position.zenith))
        )
        return self._arrays.at(shaped, missing), missing

    def power(self, days: TimeArray, light: HourLight, sky: HourSky) -> ChainMatrices:
        power, missing = self._power_and_missing(days, light, sky)
        return ChainMatrices(power, self._arrays.clear(missing))

    def power_by_share(
        self, days: TimeArray, sky: HourSky, direct_share: FloatArray
    ) -> tuple[FloatArray, FloatArray]:
        """Power at each of `_SHARES` of the clear sky, and the power of the clear sky."""
        steps = [
            self._power_and_missing(
                days, light_of_share(np.full(len(sky.clear), share), sky, direct_share), sky
            )
            for share in _SHARES
        ]
        _, missing = steps[0]
        return np.stack([power for power, _ in steps]), self._arrays.clear(missing)

    def on_record(self, values: FloatArray) -> FloatArray:
        """At every hour of the record, NaN before the first run."""
        return np.concatenate([np.full((self._hours.start, *values.shape[1:]), np.nan), values])


def _read_off(table: FloatArray, share: FloatArray) -> FloatArray:
    """Power of each hour at its share of the clear sky, NaN without one."""
    known = np.isfinite(share)
    at = np.where(known, share, 0) / _SHARES[1]
    low = np.minimum(at.astype(np.intp), len(table) - 2)
    part, hours = (at - low)[:, None], np.arange(len(share))
    power: FloatArray = table[low, hours] * (1 - part) + table[low + 1, hours] * part
    return np.where(known[:, None], power, np.nan)


@dataclass(frozen=True)
class _Ensemble:
    power: ChainMatrices
    spread: FloatArray  # by hour of the record: how far the members' clear-sky shares lie apart


def _utc_days(days: Mapping[date, object]) -> TimeArray:
    return np.array(sorted(days), "datetime64[D]").astype("datetime64[s]")


class CentreBase:
    """The base for one day of the record with every source of light in it. The Met Office's run
    stands in for the American model on the days it is held."""

    def __init__(
        self,
        record: BaseRecord,
        centre: CentreWeather,
        direct_share: FloatArray,
        day: int,
        *,
        day_levels: Mapping[Member, float] | None = None,
    ) -> None:
        self._record = record
        self._centre = centre
        self._direct_share = direct_share
        self._day = day
        self._day_levels = day_levels

    @property
    def _held_days(self) -> dict[date, object]:
        """Every day that any source holds."""
        centre = self._centre
        return {**centre.ensemble, **centre.met_office, **centre.weathernext}

    @cached_property
    def _recent(self) -> _Recent:
        world = self._record.world
        first = min(self._held_days, default=world.days[-1])
        return _Recent(self._record, max((first - world.days[0]).days, 0))

    @cached_property
    def _sky(self) -> tuple[TimeArray, HourSky]:
        days = _utc_days(self._held_days)
        return days, HourSky.over(self._record.site, days, self._record.sun_path_at(hours_of(days)))

    def _sky_on(self, days: TimeArray) -> HourSky:
        every_day, sky = self._sky
        hours = np.isin(every_day, days).repeat(DAY_HOURS)
        return HourSky(sky.clear[hours], sky.above_air[hours], sky.sine[hours])

    @cached_property
    def _power_by_share(self) -> tuple[FloatArray, FloatArray]:
        """On the days of the sources whose light is read off as a share of the clear sky."""
        days = _utc_days({**self._centre.ensemble, **self._centre.weathernext})
        return self._recent.power_by_share(days, self._sky_on(days), self._direct_share)

    def _mean_power(self, days: TimeArray, shares: FloatArray) -> ChainMatrices | None:
        """The mean power of the runs in `shares`, each at the level of ECMWF's single run and cut
        at the cap as the plant would be, and back at level one; None without that level."""
        if self._day_levels is None:
            level = self._record.base.level(Member.IFS025, self._day)
        else:
            value = self._day_levels.get(Member.IFS025)
            level = None if value is None else np.array([value])
        if level is None:
            return None
        recent = self._recent
        in_service = _carried_back(level)[-len(recent.world.days) :][recent.world.day_index, None]
        cap = recent.world.cap_mw[:, None]
        table, clear = self._power_by_share
        power = np.zeros_like(clear)
        for share in shares.T:
            member_mw = _read_off(table, recent.placed(days, share)) * in_service
            power += np.minimum(member_mw, cap)
        return ChainMatrices(
            recent.on_record(power / shares.shape[1] / in_service), recent.on_record(clear)
        )

    @cached_property
    def _ensemble(self) -> _Ensemble | None:
        held = self._centre.ensemble
        if not held:
            return None
        days = _utc_days(held)
        shares = ensemble_shares([held[day] for day in sorted(held)], self._sky_on(days))
        power = self._mean_power(days, shares)
        if power is None:
            return None
        spread = self._recent.placed(days, shares.std(axis=1, ddof=1))
        return _Ensemble(power, self._recent.on_record(spread))

    @cached_property
    def _weathernext_share(self) -> tuple[TimeArray, FloatArray] | None:
        held = self._centre.weathernext
        if not held:
            return None
        days = _utc_days(held)
        return days, weathernext_share([held[day] for day in sorted(held)], self._sky_on(days))

    @cached_property
    def _weathernext(self) -> ChainMatrices | None:
        if self._weathernext_share is None:
            return None
        days, share = self._weathernext_share
        return self._mean_power(days, share[:, None])

    @cached_property
    def _met_office(self) -> ChainMatrices | None:
        held = self._centre.met_office
        if not held:
            return None
        recent, days = self._recent, _utc_days(held)
        sky = self._sky_on(days)
        light = met_office_light(self._record.site, days, [held[day] for day in sorted(held)], sky)
        power = recent.power(days, light, sky)
        return ChainMatrices(recent.on_record(power.power_mw), recent.on_record(power.clear_mw))

    @cached_property
    def _chains(self) -> dict[Member, ChainMatrices]:
        found = {
            ENSEMBLE: None if self._ensemble is None else self._ensemble.power,
            MET_OFFICE: self._met_office,
            WEATHERNEXT: self._weathernext,
        }
        return {model: matrices for model, matrices in found.items() if matrices is not None}

    def _days_with(self, model: Member) -> set[date]:
        world = self._record.world
        known = np.isfinite(self._chains[model].power_mw).all(axis=1) & world.daylight
        return {world.days[day] for day in np.unique(world.day_index[known])}

    @cached_property
    def base(self) -> RepairedBase:
        world = self._record.world
        days = {model: self._days_with(model) for model in self._chains}
        replaced = days.get(MET_OFFICE, set())
        runs = {
            (member, day): run
            for (member, day), run in world.runs.items()
            if member is not Member.GFS or day not in replaced
        }
        runs |= {(model, day): None for model, held in days.items() for day in held}
        return self._record.base.with_models(replace(world, runs=runs), self._chains)

    @property
    def spread(self) -> FloatArray:
        if self._ensemble is None:
            return np.full(len(self._record.world.starts), np.nan)
        return self._ensemble.spread

    @property
    def clear_share_of_weathernext(self) -> FloatArray:
        """By hour of the record; NaN where no run speaks."""
        if self._weathernext_share is None:
            return np.full(len(self._record.world.starts), np.nan)
        return self._recent.on_record(self._recent.placed(*self._weathernext_share))

    def rests_on_a_run(self, levelled: tuple[Member, ...] | None) -> bool:
        """Of the ensemble or the Met Office."""
        held = self._record.world.days[self._day]
        if held not in self._centre.ensemble and held not in self._centre.met_office:
            return False
        if levelled is None:
            levelled = self.base.levelled(self._day)
        return bool({ENSEMBLE, MET_OFFICE} & set(levelled))
