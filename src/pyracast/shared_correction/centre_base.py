"""The base of a plant with the weather centres' runs beside the weather models."""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date
from enum import StrEnum
from functools import cached_property
from threading import Lock
from typing import Any, cast
from weakref import WeakKeyDictionary

import numpy as np
import numpy.typing as npt

from pyracast.forecast_method import chain, sun
from pyracast.forecast_method.contract import (
    BoolArray,
    ChainMatrices,
    DatedLayout,
    FloatArray,
    HourlyWeather,
    Member,
    Site,
    TimeArray,
)
from pyracast.forecast_method.open_blend import World, layouts_in_service

from .alike_hours import AlikeHours, Arrays, Read, by_hour
from .base_record import BaseRecord
from .centre_light import (
    DAY_HOURS,
    MOST_CLEAR_SHARE,
    CentreWeather,
    HourLight,
    HourSky,
    MetOfficeLight,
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
_SHARES.flags.writeable = False
# The method's functions only use a model as a key.
ENSEMBLE, MET_OFFICE, WEATHERNEXT = (cast(Member, model) for model in CentreModel)

type _Air = tuple[FloatArray, FloatArray]
type _ArrayKey = tuple[str, tuple[int, ...], bytes]
type _ShareKey = tuple[int, bytes, str, tuple[int, ...], bytes]
type _MetOfficeDayKey = tuple[_ArrayKey, _ArrayKey, bool]
type _MetOfficeKey = tuple[int, bytes, Site, tuple[_MetOfficeDayKey, ...]]


def _freeze(*arrays: npt.NDArray[Any]) -> None:
    for array in arrays:
        array.flags.writeable = False


def _snapshot[T: np.generic](values: npt.NDArray[T]) -> npt.NDArray[T]:
    """An independent C-contiguous read-only array when `values` or its base can still change."""
    root: npt.NDArray[Any] = values
    while isinstance(root.base, np.ndarray):
        root = root.base
    if not root.flags.writeable and values.flags.c_contiguous:
        return values
    copied: npt.NDArray[T] = np.array(values, order="C", copy=True)
    copied.flags.writeable = False
    return copied


def _array_key(values: npt.NDArray[Any]) -> _ArrayKey:
    return values.dtype.str, values.shape, values.tobytes()


def _freeze_world(world: World) -> None:
    _freeze(
        world.starts,
        world.day_index,
        world.daylight,
        world.mid_elevation,
        world.dc_mw,
        world.cap_mw,
        world.meter_mwh,
    )


def _freeze_power(arrays: chain.ArrayPower) -> None:
    pos = arrays.sky.position
    _freeze(
        pos.zenith,
        pos.azimuth,
        pos.apparent_zenith,
        pos.apparent_elevation,
        pos.shape_zenith,
        arrays.sky.extra,
        arrays.sky.clear.ghi,
        arrays.sky.clear.dni,
        arrays.sky.clear.dhi,
        arrays.sky.shaped.ghi,
        arrays.sky.shaped.dni,
        arrays.sky.shaped.dhi,
    )
    for span in arrays.spans:
        weather = span.weather
        _freeze(
            weather.starts,
            weather.ghi,
            weather.dni,
            weather.dhi,
            weather.temperature_c,
            weather.wind_ms,
            span.extra,
        )
        for active, plane in span.arrays:
            _freeze(
                active.dc_mw,
                plane.tilt,
                plane.azimuth,
                plane.aoi,
                plane.projection,
                plane.zenith,
                plane.airmass,
                plane.zenith_rad,
                plane.zenith_term,
                plane.horizontal,
                plane.cos_tilt,
                plane.sin_tilt,
                plane.beam_iam,
            )


def _filled_air(
    weather: Mapping[Member, HourlyWeather],
    field: Callable[[HourlyWeather], FloatArray],
    hours: slice,
) -> FloatArray:
    """ECMWF's single run where finite, else the mean of the available weather models."""
    values = {member: field(run) for member, run in weather.items()}
    every = np.stack(list(values.values()))
    known = np.isfinite(every).sum(axis=0)
    mean = np.divide(
        np.nansum(every, axis=0), known, out=np.full(len(known), np.nan), where=known > 0
    )
    own = values.get(Member.IFS025, mean)
    whole: FloatArray = np.where(np.isfinite(own), own, mean)
    return whole[hours].copy()


@dataclass(frozen=True)
class _RecentHours:
    """Holds no reference to its `BaseRecord`, whose `WeakKeyDictionary` entry keeps it."""

    first: int
    world: World
    hours: slice
    air: _Air
    site: Site
    layouts: tuple[DatedLayout, ...]
    path: sun.SunPath

    @classmethod
    def of(cls, record: BaseRecord, first: int) -> _RecentHours:
        whole = record.world
        spanned = _span(whole, {}, first, len(whole.days) - 1)[0]
        world = replace(
            spanned,
            starts=spanned.starts.copy(),
            daylight=spanned.daylight.copy(),
            mid_elevation=spanned.mid_elevation.copy(),
            dc_mw=spanned.dc_mw.copy(),
            cap_mw=spanned.cap_mw.copy(),
            meter_mwh=spanned.meter_mwh.copy(),
        )
        hours = slice(len(whole.starts) - len(world.starts), len(whole.starts))
        air = (
            _filled_air(record.weather, lambda run: run.temperature_c, hours),
            _filled_air(record.weather, lambda run: run.wind_ms, hours),
        )
        _freeze_world(world)
        _freeze(*air)
        path = record.sun_path.over(hours)
        return cls(first, world, hours, air, record.site, record.layouts, path)

    def since(self, day: int) -> _RecentHours:
        """The same hours from a day of `world` on."""
        world = _span(self.world, {}, day, len(self.world.days) - 1)[0]
        later = slice(len(self.world.starts) - len(world.starts), len(self.world.starts))
        temperature, wind = self.air
        return _RecentHours(
            self.first + day,
            world,
            slice(self.hours.start + later.start, self.hours.stop),
            (temperature[later], wind[later]),
            self.site,
            self.layouts,
            self.path.over(later),
        )

    @cached_property
    def arrays(self) -> chain.ArrayPower:
        dark = np.zeros(len(self.world.starts))
        _freeze(dark)
        weather = HourlyWeather(self.world.starts, dark, dark, dark, *self.air)
        sky = chain.hour_sky(self.site, weather, self.path)
        layouts = layouts_in_service(self.world, self.layouts)
        arrays = chain.ArrayPower.under(layouts, sky, weather)
        _freeze_power(arrays)
        return arrays


def _by_utc_day(
    alike: AlikeHours | None,
    name: str,
    rests_on: object,
    days: TimeArray,
    held: Arrays,
    since: Callable[[int], Arrays],
) -> Arrays:
    """As `by_hour` for whole UTC days, with a row of `held` and of the results for each."""
    rows = np.arange(len(days))
    return by_hour(alike, name, rests_on, rows, lambda: Read(days, held), since)


def _sky_over(record: BaseRecord, days: TimeArray) -> HourSky:
    def since(first: int) -> Arrays:
        later = days[first:]
        sky = HourSky.over(record.site, later, record.sun_path_at(hours_of(later)))
        return tuple(_in_days(values) for values in (sky.clear, sky.above_air, sky.sine))

    made = _by_utc_day(record.alike, "sky", record.site, days, (), since)
    return HourSky(*(values.ravel() for values in made))


def _in_days(values: FloatArray) -> FloatArray:
    _freeze(values)
    return values.reshape(-1, DAY_HOURS, *values.shape[1:])


@dataclass(slots=True, weakref_slot=True)
class _RecordPhysics:
    # Scoped to one immutable `BaseRecord` instance; holds no reference to `BaseRecord` or
    # `_Recent` so `WeakKeyDictionary` never forms a cycle.
    recent: _RecentHours | None = None
    sky: tuple[bytes, HourSky] | None = None
    power_by_share: tuple[_ShareKey, tuple[FloatArray, FloatArray]] | None = None
    met_office: tuple[_MetOfficeKey, ChainMatrices] | None = None

    def recent_at(self, record: BaseRecord, first: int) -> _RecentHours:
        with _PHYSICS_LOCK:
            cached = self.recent
        if cached is not None and cached.first == first:
            return cached
        built = _RecentHours.of(record, first)
        with _PHYSICS_LOCK:
            self.recent = built
        return built

    def sky_at(self, record: BaseRecord, days: TimeArray) -> HourSky:
        key = days.tobytes()
        with _PHYSICS_LOCK:
            cached = self.sky
        if cached is not None and cached[0] == key:
            return cached[1]
        sky = _sky_over(record, days)
        _freeze(sky.clear, sky.above_air, sky.sine)
        with _PHYSICS_LOCK:
            self.sky = (key, sky)
        return sky

    def power_by_share_at(
        self,
        first: int,
        days: TimeArray,
        direct_share: FloatArray,
        compute: Callable[[FloatArray], tuple[FloatArray, FloatArray]],
    ) -> tuple[FloatArray, FloatArray]:
        frozen_share = _snapshot(direct_share)
        key: _ShareKey = (
            first,
            days.tobytes(),
            frozen_share.dtype.str,
            frozen_share.shape,
            frozen_share.tobytes(),
        )
        with _PHYSICS_LOCK:
            cached = self.power_by_share
        if cached is not None and cached[0] == key:
            return cached[1]
        table, clear = compute(frozen_share)
        _freeze(table, clear)
        result = (table, clear)
        with _PHYSICS_LOCK:
            self.power_by_share = (key, result)
        return result

    def met_office_at(
        self,
        first: int,
        site: Site,
        days: TimeArray,
        held: Sequence[MetOfficeLight],
        compute: Callable[[list[MetOfficeLight]], ChainMatrices],
    ) -> ChainMatrices:
        frozen_held = [
            MetOfficeLight(_snapshot(item.total), _snapshot(item.direct), bool(item.at_the_stamp))
            for item in held
        ]
        key: _MetOfficeKey = (
            first,
            days.tobytes(),
            site,
            tuple(
                (_array_key(item.total), _array_key(item.direct), item.at_the_stamp)
                for item in frozen_held
            ),
        )
        with _PHYSICS_LOCK:
            cached = self.met_office
        if cached is not None and cached[0] == key:
            return cached[1]
        matrices = compute(frozen_held)
        _freeze(matrices.power_mw, matrices.clear_mw)
        with _PHYSICS_LOCK:
            self.met_office = (key, matrices)
        return matrices


_PHYSICS_LOCK = Lock()
_RECORD_PHYSICS: WeakKeyDictionary[BaseRecord, _RecordPhysics] = WeakKeyDictionary()


def _physics_of(record: BaseRecord) -> _RecordPhysics:
    with _PHYSICS_LOCK:
        physics = _RECORD_PHYSICS.get(record)
        if physics is None:
            physics = _RecordPhysics()
            _RECORD_PHYSICS[record] = physics
        return physics


@dataclass(frozen=True)
class _Recent:
    """The hours from the first day with a run on, where alone the runs are computed."""

    record: BaseRecord
    first: int
    later: _RecentHours | None = None

    @cached_property
    def _state(self) -> _RecentHours:
        return self.later or _physics_of(self.record).recent_at(self.record, self.first)

    @property
    def world(self) -> World:
        return self._state.world

    @property
    def _hours(self) -> slice:
        return self._state.hours

    @property
    def _air(self) -> _Air:
        return self._state.air

    @property
    def _arrays(self) -> chain.ArrayPower:
        return self._state.arrays

    def since(self, day: int) -> _Recent:
        """The same hours from a day of `world` on."""
        return _Recent(self.record, self.first + day, self._state.since(day))

    def reached_by(self, days: TimeArray) -> TimeArray:
        """Those of the whole UTC days with an hour in or after these."""
        reaching: TimeArray = days[days + np.timedelta64(DAY_HOURS, "h") > self.world.starts[0]]
        return reaching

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
        self._later: _Recent | None = None

    @property
    def _held_days(self) -> dict[date, object]:
        """Every day that any source holds."""
        centre = self._centre
        return {**centre.ensemble, **centre.met_office, **centre.weathernext}

    @property
    def _first_day(self) -> int:
        world = self._record.world
        first = min(self._held_days, default=world.days[-1])
        return max((first - world.days[0]).days, 0)

    @cached_property
    def _recent(self) -> _Recent:
        return _Recent(self._record, self._first_day)

    @cached_property
    def _sky(self) -> tuple[TimeArray, HourSky]:
        days = _utc_days(self._held_days)
        _freeze(days)
        return days, _physics_of(self._record).sky_at(self._record, days)

    def _sky_on(self, days: TimeArray) -> HourSky:
        every_day, sky = self._sky
        hours = np.isin(every_day, days).repeat(DAY_HOURS)
        sliced = HourSky(sky.clear[hours], sky.above_air[hours], sky.sine[hours])
        _freeze(sliced.clear, sliced.above_air, sliced.sine)
        return sliced

    def _recent_since(self, day: int) -> _Recent:
        """`_recent` from one of its days on, under one sun for all sources."""
        if not day:
            return self._recent
        if self._later is None or self._later.first != self._first_day + day:
            self._later = self._recent.since(day)
        return self._later

    @cached_property
    def _days_by_share(self) -> TimeArray:
        """Of the sources whose light is read off as a share of the clear sky."""
        return _utc_days({**self._centre.ensemble, **self._centre.weathernext})

    @cached_property
    def _power_by_share(self) -> tuple[FloatArray, FloatArray]:
        return _physics_of(self._record).power_by_share_at(
            self._first_day, self._days_by_share, self._direct_share, self._compute_by_share
        )

    def _compute_by_share(self, direct_share: FloatArray) -> tuple[FloatArray, FloatArray]:
        def on(recent: _Recent, days: TimeArray) -> tuple[FloatArray, FloatArray]:
            return recent.power_by_share(days, self._sky_on(days), direct_share)

        if self._record.alike is None:
            return on(self._recent, self._days_by_share)

        def since(day: int) -> Arrays:
            recent = self._recent_since(day)
            table, clear = on(recent, recent.reached_by(self._days_by_share))
            return np.ascontiguousarray(np.moveaxis(table, 0, 1)), clear

        by_share, clear = self._by_hour(
            "power_by_share", direct_share.tobytes(), lambda: self._read_by_share, since
        )
        return np.moveaxis(by_share, 0, 1), clear

    @cached_property
    def _read_by_share(self) -> Arrays:
        """What `_power_by_share` takes from each hour beside the sun."""
        recent, days = self._recent, self._days_by_share
        lit = recent.placed(days, np.ones(len(days) * DAY_HOURS))
        return recent.world.dc_mw, *recent._air, lit

    def _by_hour(
        self,
        name: str,
        rests_on: object,
        read: Callable[[], Arrays],
        since: Callable[[int], Arrays],
    ) -> Arrays:
        """Of the hours of `_recent`."""
        record, world = self._record, self._recent.world
        return by_hour(
            record.alike,
            name,
            (record.site, record.layouts, rests_on),
            world.day_index,
            lambda: Read(world.starts, read()),
            since,
        )

    def _mean_power(
        self, model: Member, days: TimeArray, shares: FloatArray
    ) -> ChainMatrices | None:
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
        by_run = recent.placed(days, shares)

        def since(day: int) -> Arrays:
            hours = slice(int(recent.world.day_index.searchsorted(day)), None)
            power = np.zeros_like(clear[hours])
            for share in by_run[hours].T:
                member_mw = _read_off(table[:, hours], share) * in_service[hours]
                power += np.minimum(member_mw, cap[hours])
            return (power / shares.shape[1] / in_service[hours],)

        (power,) = self._by_hour(
            model,
            self._direct_share.tobytes(),
            lambda: (*self._read_by_share, by_run, in_service, cap),
            since,
        )
        return ChainMatrices(recent.on_record(power), recent.on_record(clear))

    @cached_property
    def _ensemble(self) -> _Ensemble | None:
        held = self._centre.ensemble
        if not held:
            return None
        days = _utc_days(held)
        light = np.stack([held[day] for day in sorted(held)])

        def since(first: int) -> Arrays:
            shares = ensemble_shares(list(light[first:]), self._sky_on(days[first:]))
            return _in_days(shares), _in_days(shares.std(axis=1, ddof=1))

        shares, spread = self._by_utc_day("ensemble_shares", days, (light,), since)
        power = self._mean_power(ENSEMBLE, days, shares.reshape(-1, shares.shape[2]))
        if power is None:
            return None
        return _Ensemble(power, self._recent.on_record(self._recent.placed(days, spread.ravel())))

    def _by_utc_day(
        self, name: str, days: TimeArray, held: Arrays, since: Callable[[int], Arrays]
    ) -> Arrays:
        return _by_utc_day(self._record.alike, name, self._record.site, days, held, since)

    @cached_property
    def _weathernext_share(self) -> tuple[TimeArray, FloatArray] | None:
        held = self._centre.weathernext
        if not held:
            return None
        days = _utc_days(held)
        light = np.stack([held[day] for day in sorted(held)])

        def since(first: int) -> Arrays:
            sky = self._sky_on(days[first:])
            return (_in_days(weathernext_share(list(light[first:]), sky)),)

        (share,) = self._by_utc_day("weathernext_share", days, (light,), since)
        return days, share.ravel()

    @cached_property
    def _weathernext(self) -> ChainMatrices | None:
        if self._weathernext_share is None:
            return None
        days, share = self._weathernext_share
        return self._mean_power(WEATHERNEXT, days, share[:, None])

    @cached_property
    def _met_office(self) -> ChainMatrices | None:
        held = self._centre.met_office
        if not held:
            return None
        days = _utc_days(held)
        ordered = [held[day] for day in sorted(held)]
        return _physics_of(self._record).met_office_at(
            self._first_day,
            self._record.site,
            days,
            ordered,
            lambda snapshot: self._compute_met_office(days, snapshot),
        )

    def _met_office_light(self, days: TimeArray, ordered: list[MetOfficeLight]) -> HourLight:
        def since(first: int) -> Arrays:
            sky = self._sky_on(days[first:])
            light = met_office_light(self._record.site, days[first:], ordered[first:], sky)
            return _in_days(light.total), _in_days(light.direct)

        held = (
            np.stack([item.total for item in ordered]),
            np.stack([item.direct for item in ordered]),
            np.array([item.at_the_stamp for item in ordered]),
        )
        total, direct = self._by_utc_day("met_office_light", days, held, since)
        return HourLight(total.ravel(), direct.ravel())

    def _compute_met_office(self, days: TimeArray, ordered: list[MetOfficeLight]) -> ChainMatrices:
        whole = self._recent
        light = self._met_office_light(days, ordered)

        def since(day: int) -> Arrays:
            recent = self._recent_since(day)
            reaching = recent.reached_by(days)
            hours = np.isin(days, reaching).repeat(DAY_HOURS)
            own = HourLight(light.total[hours], light.direct[hours])
            power = recent.power(reaching, own, self._sky_on(reaching))
            return power.power_mw, power.clear_mw

        def read() -> Arrays:
            placed = (whole.placed(days, light.total), whole.placed(days, light.direct))
            return whole.world.dc_mw, *whole._air, *placed

        power, clear = self._by_hour(MET_OFFICE, None, read, since)
        return ChainMatrices(whole.on_record(power), whole.on_record(clear))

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
