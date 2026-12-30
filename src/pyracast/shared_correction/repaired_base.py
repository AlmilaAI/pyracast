from collections.abc import Buffer, Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import date, datetime
from functools import cached_property
from hashlib import sha256
from typing import Any

import numpy as np
import numpy.typing as npt

from pyracast.forecast_method import chain, sun
from pyracast.forecast_method.analog import (
    MIN_LOW_SUN_HOURS,
    PLATEAU_SHARE,
    _clear_sky_ceiling,
    _clip_mean,
    _corrected_substeps,
    _features,
    _invert_power,
    _median_error,
    reference_boundary_mw,
)
from pyracast.forecast_method.blend import MIN_MEMBERS, Blend, blend_members
from pyracast.forecast_method.contract import (
    BoolArray,
    ChainMatrices,
    FloatArray,
    HourlyWeather,
    Member,
    MemberRun,
    MethodInput,
    Site,
    TimeArray,
)
from pyracast.forecast_method.levels import METER_LAG_DAYS, _eligible_day_counts
from pyracast.forecast_method.method import _member_weather, _validated_inputs
from pyracast.forecast_method.open_blend import World

from .alike_hours import AlikeHours, Arrays, Read
from .level_fits import LevelFits

RECENT_DAYS = 30
YEAR_DAYS = 365
MIN_SIMILAR_HOURS = 40
PAST_DAYS = 60
_HOURS_A_NEIGHBOUR = 8
_FEWEST_NEIGHBOURS, _MOST_NEIGHBOURS = 30, 300

type Chains = Mapping[Member, ChainMatrices]


@dataclass(frozen=True)
class BaseDay:
    """Per hour of the day; NaN where the weather models do not allow a figure."""

    power_mw: FloatArray
    blend_mw: FloatArray
    # Steps within each hour before the cap, first of the whole record, then of the recent one.
    uncapped_mw: FloatArray
    compared: BoolArray  # with similar hours of the record
    low_sun: BoolArray
    similar_hours: int
    levels: Mapping[Member, float]
    recent_from: date | None  # None where the whole record speaks alone


@dataclass(frozen=True)
class _LevelledRecord:
    world: World
    spread_mw: FloatArray
    power_mw: FloatArray
    clear_mw: FloatArray
    capped_mw: FloatArray
    miss: FloatArray  # share of clear-day power; NaN without a reading
    below_cap: BoolArray

    @property
    def by_hour(self) -> Arrays:
        return (
            self.spread_mw,
            self.power_mw,
            self.clear_mw,
            self.capped_mw,
            self.miss,
            self.below_cap,
        )


def _carried_back(level: FloatArray) -> FloatArray:
    """The first level also holds for the days before it, so a record's first days can be
    compared too."""
    first = np.flatnonzero(np.isfinite(level))[0]
    return np.where(np.arange(len(level)) < first, level[first], level)


def _levelled_record(
    world: World, chains: Chains, levels: Mapping[Member, FloatArray]
) -> _LevelledRecord:
    carried = {member: _carried_back(level) for member, level in levels.items()}
    blend = blend_members(chains, carried, world.day_index, world.cap_mw)
    power, clear = blend.power_mw.mean(axis=1), blend.clear_mw.mean(axis=1)
    read = world.daylight & np.isfinite(power) & np.isfinite(clear) & np.isfinite(world.meter_mwh)
    miss = np.full(len(power), np.nan)
    miss[read] = _invert_power(
        blend.power_mw[read], blend.clear_mw[read], world.cap_mw[read], world.meter_mwh[read]
    )
    return _LevelledRecord(
        world,
        blend.spread_mw,
        power,
        clear,
        _clip_mean(blend.power_mw, world.cap_mw),
        miss,
        world.meter_mwh < PLATEAU_SHARE * world.cap_mw,
    )


def _levelled_by_hour(
    alike: AlikeHours | None, world: World, chains: Chains, levels: Mapping[Member, FloatArray]
) -> _LevelledRecord:
    if alike is None:
        return _levelled_record(world, chains, levels)
    held = {member: chains[member] for member in levels}
    carried = {member: _carried_back(level) for member, level in levels.items()}

    def since(day: int) -> Arrays:
        later, their = _span(world, held, day, len(world.days) - 1)
        made = _levelled_record(later, their, {m: level[day:] for m, level in carried.items()})
        return made.by_hour

    read = (
        world.daylight,
        world.cap_mw,
        world.meter_mwh,
        *(level[world.day_index] for level in carried.values()),
        *(matrix for run in held.values() for matrix in (run.power_mw, run.clear_mw)),
    )
    name = ("levelled", tuple(levels))
    return _LevelledRecord(
        world, *alike.made(name, None, world.day_index, Read(world.starts, read), since)
    )


def _usual_miss_of_similar_hours(
    features: FloatArray,
    miss: FloatArray,
    below_cap: BoolArray,
    wanted: FloatArray,
    ceiling: float,
) -> FloatArray:
    scale = features.std(axis=0) + 1e-9
    count = int(np.clip(len(features) // _HOURS_A_NEIGHBOUR, _FEWEST_NEIGHBOURS, _MOST_NEIGHBOURS))
    usual = np.empty(len(wanted))
    for row, hour in enumerate(wanted):
        distance = (((features - hour) / scale) ** 2).sum(axis=1)
        nearest = np.argpartition(distance, count)[:count]
        room = max(ceiling - hour[0], 0.0)
        usual[row] = _median_error(miss[nearest], below_cap[nearest], room)
    return usual


@dataclass(frozen=True)
class SimilarHours:
    record: _LevelledRecord
    levels: Mapping[Member, float]


@dataclass(frozen=True)
class BasePast:
    whole: SimilarHours
    recent: SimilarHours | None


def _similar_hours(
    record: _LevelledRecord, day: int, levels: Mapping[Member, float], lag: int
) -> SimilarHours:
    # The target's whole cap decides which past hours qualify, including the daily
    # totals in their features. Keep the hours before that decision.
    world = record.world
    stop = max(0, day - lag + 1)
    end = int(world.day_index.searchsorted(stop))

    def past[T: np.generic](values: npt.NDArray[T]) -> npt.NDArray[T]:
        earlier = values[:end].copy()
        earlier.flags.writeable = False
        return earlier

    known = World(
        world.days[:stop],
        past(world.starts),
        past(world.day_index),
        past(world.daylight),
        past(world.mid_elevation),
        past(world.dc_mw),
        past(world.cap_mw),
        past(world.meter_mwh),
        {},
    )
    return SimilarHours(
        _LevelledRecord(
            known,
            past(record.spread_mw),
            past(record.power_mw),
            past(record.clear_mw),
            past(record.capped_mw),
            past(record.miss),
            past(record.below_cap),
        ),
        levels,
    )


def _day_blend(world: World, chains: Chains, levels: Mapping[Member, float]) -> Blend:
    return blend_members(
        chains,
        {member: np.array([level]) for member, level in levels.items()},
        world.day_index,
        world.cap_mw,
    )


def _steps_of_each_model(
    target: World, chains: Chains, levels: Mapping[Member, float], blend: Blend
) -> FloatArray:
    """The steps whose capped mean is the hard blend, which cuts every weather model for itself."""
    models = []
    for member, level in levels.items():
        chain = chains[member]
        whole = np.isfinite(chain.power_mw).all(axis=1) & np.isfinite(chain.clear_mw).all(axis=1)
        counted = whole & np.isfinite(blend.hard_mw)
        models.append(np.where(counted[:, None], chain.power_mw * level, np.nan))
    return np.where(target.daylight[:, None], np.hstack(models), 0.0)


def _usable(world: World, power: FloatArray, clear: FloatArray, boundary: float) -> BoolArray:
    return world.daylight & np.isfinite(power) & np.isfinite(clear) & (clear >= boundary)


def _repaired_step(
    past: SimilarHours, target: World, chains: Chains, compared_from_mw: float
) -> BaseDay:
    record, levels = past.record, dict(past.levels)
    world = record.world
    read = np.isfinite(world.meter_mwh)
    usable = _usable(world, record.power_mw, record.clear_mw, compared_from_mw)
    history = usable & read
    similar_hours = int(np.count_nonzero(history))
    blend = _day_blend(target, chains, levels)
    blend_mw = np.where(target.daylight, blend.hard_mw, 0.0)
    if similar_hours < MIN_SIMILAR_HOURS:
        nowhere = np.zeros(len(blend_mw), np.bool_)
        steps = _steps_of_each_model(target, chains, levels, blend)
        return BaseDay(blend_mw, blend_mw, steps, nowhere, nowhere, similar_hours, levels, None)

    features = _features(world, usable, record.power_mw, record.clear_mw, record.spread_mw)
    power, clear = blend.power_mw.mean(axis=1), blend.clear_mw.mean(axis=1)
    here = _usable(target, power, clear, compared_from_mw)
    usual = _usual_miss_of_similar_hours(
        features[history[usable]],
        record.miss[history],
        record.below_cap[history],
        _features(target, here, power, clear, blend.spread_mw),
        _clear_sky_ceiling(world, history, record.clear_mw, world.meter_mwh),
    )
    low = world.daylight & ~usable & np.isfinite(record.capped_mw)
    residual = (world.meter_mwh - record.capped_mw)[low & read]
    shift = np.quantile(residual, 0.5) if len(residual) >= MIN_LOW_SUN_HOURS else 0.0
    capped = _clip_mean(blend.power_mw, target.cap_mw)
    low_sun = target.daylight & ~here & np.isfinite(capped)
    shifted = np.clip(capped + shift, 0.0, target.cap_mw)
    corrected = np.where(low_sun, shifted, blend_mw)
    uncapped = np.where(target.daylight[:, None], blend.power_mw, 0.0)
    uncapped[low_sun] = shifted[low_sun, None]
    uncapped[here] = _corrected_substeps(blend.power_mw[here], blend.clear_mw[here], usual)
    corrected[here] = _clip_mean(uncapped[here], target.cap_mw[here])
    return BaseDay(corrected, blend_mw, uncapped, here, low_sun, similar_hours, levels, None)


def _side_by_side(whole: FloatArray, recent: FloatArray) -> FloatArray:
    """Each with half of the weight, also where one has more steps than the other."""
    width = np.lcm(whole.shape[1], recent.shape[1])
    return np.hstack([np.repeat(side, width // side.shape[1], axis=1) for side in (whole, recent)])


def _apply_base(past: BasePast, target: World, chains: Chains, whole_cap_mw: float) -> BaseDay:
    boundary = reference_boundary_mw(whole_cap_mw)
    whole = _repaired_step(past.whole, target, chains, boundary)
    if past.recent is None:
        return whole
    recent = _repaired_step(past.recent, target, chains, boundary)
    mean = (whole.power_mw + recent.power_mw) / 2
    return replace(
        whole,
        power_mw=np.where(np.isfinite(mean), mean, whole.power_mw),
        uncapped_mw=_side_by_side(whole.uncapped_mw, recent.uncapped_mw),
        recent_from=past.recent.record.world.days[0],
    )


def _span(world: World, chains: Chains, first: int, last: int) -> tuple[World, Chains]:
    start, stop = np.searchsorted(world.day_index, (first, last + 1))
    hours = slice(int(start), int(stop))
    return replace(
        world,
        days=world.days[first : last + 1],
        starts=world.starts[hours],
        day_index=world.day_index[hours] - first,
        daylight=world.daylight[hours],
        mid_elevation=world.mid_elevation[hours],
        dc_mw=world.dc_mw[hours],
        cap_mw=world.cap_mw[hours],
        meter_mwh=world.meter_mwh[hours],
    ), {
        member: ChainMatrices(matrices.power_mw[hours], matrices.clear_mw[hours])
        for member, matrices in chains.items()
    }


def _second_best(counted: BoolArray) -> int:
    if len(counted) < MIN_MEMBERS:
        return 0
    return int(np.sort(counted.sum(axis=1))[-MIN_MEMBERS])


def _feed(update: Callable[[Buffer], None], array: npt.NDArray[Any]) -> None:
    contiguous = np.ascontiguousarray(array)
    update(f"{contiguous.dtype.str}:{contiguous.shape}:".encode())
    update(memoryview(contiguous.view(np.uint8)))


def _freeze_arrays(*arrays: npt.NDArray[Any]) -> None:
    for array in arrays:
        array.flags.writeable = False


def _fit_key(world: World, power: FloatArray) -> bytes:
    finite = np.flatnonzero(np.isfinite(world.meter_mwh))
    end = 0 if not len(finite) else int(finite[-1]) + 1
    first_day = world.days[0].toordinal() if world.days else -1
    digest = sha256(f"{first_day}:{end}:".encode())
    for array in (power, world.day_index, world.cap_mw, world.daylight, world.meter_mwh):
        _feed(digest.update, array[:end])
    return digest.digest()


def _fit_on_days(known: LevelFits, day_count: int) -> LevelFits:
    extra = day_count - len(known.loss)
    if extra == 0:
        return known
    if extra < 0:
        return LevelFits(
            known.grid, known.loss[:day_count], known.hours[:day_count], known.counted[:day_count]
        )
    return LevelFits(
        known.grid,
        np.pad(known.loss, ((0, extra), (0, 0))),
        np.pad(known.hours, (0, extra)),
        np.pad(known.counted, (0, extra)),
    )


@dataclass(frozen=True)
class _SolarGeometry:
    site: Site
    starts: TimeArray
    daylight: BoolArray
    mid_elevation: FloatArray
    sun_path: sun.SunPath | None = None

    def covers(self, site: Site, starts: TimeArray) -> bool:
        return (
            self.site == site
            and starts.dtype == self.starts.dtype
            and starts.ndim == self.starts.ndim
            and len(starts) <= len(self.starts)
            and np.array_equal(self.starts[: len(starts)], starts)
        )


class SharedBase:
    """Solar geometry, level fits and past-day base forecasts shared within one job."""

    def __init__(self, alike: AlikeHours | None = None) -> None:
        self.alike = alike
        self._solar: _SolarGeometry | None = None
        self._fits: dict[bytes, LevelFits] = {}
        self._days: dict[bytes, BaseDay | None] = {}

    def validated(self, inputs: MethodInput) -> tuple[MethodInput, dict[date, datetime]]:
        return _validated_inputs(inputs)

    def member_weather(
        self, starts: TimeArray, runs: list[MemberRun], day_starts: Mapping[date, datetime]
    ) -> HourlyWeather:
        return _member_weather(starts, runs, day_starts)

    def hour_sun(self, site: Site, starts: TimeArray) -> tuple[BoolArray, FloatArray]:
        stored = self._solar
        if stored is None or not stored.covers(site, starts):
            daylight = sun.daylight_hours(site, starts)
            mid_elevation = sun.hour_mid_elevation(site, starts)
            owned_starts = starts.copy()
            _freeze_arrays(owned_starts, daylight, mid_elevation)
            self._solar = stored = _SolarGeometry(site, owned_starts, daylight, mid_elevation)
        stop = len(starts)
        return stored.daylight[:stop], stored.mid_elevation[:stop]

    def sun_path(self, site: Site, starts: TimeArray) -> sun.SunPath:
        stored = self._solar
        if stored is None or not stored.covers(site, starts):
            sun.validate_hour_starts(starts)
            return chain.sun_path(site, starts)
        stop = len(starts)
        path = stored.sun_path
        if path is None or len(path.elevation) < stop:
            path = chain.sun_path(site, starts)
            _freeze_arrays(path.elevation, path.azimuth)
            self._solar = replace(stored, sun_path=path)
        sliced = path.over(slice(stop))
        return replace(sliced, altitude_m=site.altitude_m)

    def level_fits(self, world: World, power: FloatArray, model: str = "") -> LevelFits:
        key = _fit_key(world, power)
        if key not in self._fits:
            known = LevelFits.of(world, power)
            _freeze_arrays(known.grid, known.loss, known.hours, known.counted)
            self._fits[key] = known
        return _fit_on_days(self._fits[key], len(world.days))

    def day_result(self, key: bytes, compute: Callable[[], BaseDay | None]) -> BaseDay | None:
        if key not in self._days:
            day = compute()
            if day is not None:
                _freeze_arrays(
                    day.power_mw, day.blend_mw, day.uncapped_mw, day.compared, day.low_sun
                )
            self._days[key] = day
        return self._days[key]


class _DayDigests:
    """Incremental SHA-256 prefix over every input that `RepairedBase.on(day)` can read."""

    def __init__(self, base: RepairedBase) -> None:
        world = base._world
        present = tuple(model for model in base._models if model in base._chains)
        self._base = base
        self._bounds = np.searchsorted(world.day_index, np.arange(len(world.days) + 1))
        self._arrays: tuple[npt.NDArray[Any], ...] = (
            world.starts,
            world.daylight,
            world.mid_elevation,
            world.dc_mw,
            world.cap_mw,
            world.meter_mwh,
            base._whole_cap_mw,
            *(
                array
                for model in present
                for array in (base._chains[model].power_mw, base._chains[model].clear_mw)
            ),
        )
        self._digest = sha256(repr(tuple(str(m) for m in present)).encode())
        self._digests: list[bytes] = []

    def at(self, day: int) -> bytes:
        days = self._base._world.days
        for index in range(len(self._digests), day + 1):
            hours = slice(int(self._bounds[index]), int(self._bounds[index + 1]))
            in_hand = tuple(str(m) for m in self._base.in_hand(index))
            self._digest.update(repr((days[index].toordinal(), in_hand)).encode())
            for array in self._arrays:
                _feed(self._digest.update, array[hours])
            self._digests.append(self._digest.digest())
        return self._digests[day]


class RepairedBase:
    """The mean of the similar-hours step on the whole record and of the same step, levels
    included, as if the plant had only its last 30 counted days."""

    def __init__(
        self,
        world: World,
        chains: Chains,
        whole_cap_mw: FloatArray,
        fitted: Mapping[Member, LevelFits] | None = None,
        *,
        shared: SharedBase | None = None,
        lag: int = METER_LAG_DAYS,
    ) -> None:
        self._world = world
        self._chains = chains
        self._models = (*Member, *(model for model in chains if model not in Member))
        self._whole_cap_mw = whole_cap_mw
        self._fitted = fitted or {}
        self._shared = shared
        self._lag = lag
        self._counted = {
            member: _eligible_day_counts(world, matrices.power_mw, world.meter_mwh)[2]
            for member, matrices in chains.items()
        }
        self._records: dict[tuple[Member, ...], _LevelledRecord] = {}

    @cached_property
    def _fits(self) -> Mapping[Member, LevelFits]:
        def fit(member: Member, power: FloatArray) -> LevelFits:
            if self._shared is None:
                return LevelFits.of(self._world, power)
            return self._shared.level_fits(self._world, power, member)

        return {
            member: self._fitted.get(member) or fit(member, matrices.power_mw)
            for member, matrices in self._chains.items()
        }

    def at_lag(self, lag: int) -> RepairedBase:
        """The same record where a day knows the readings of `lag` days before it."""
        if lag == self._lag:
            return self
        return RepairedBase(self._world, self._chains, self._whole_cap_mw, self._fits, lag=lag)

    def with_models(self, world: World, chains: Chains) -> RepairedBase:
        """The same record with further weather models; `world` says which are in hand on a day."""
        fitted = self._fits if len(world.days) > METER_LAG_DAYS else None
        return RepairedBase(
            world, {**self._chains, **chains}, self._whole_cap_mw, fitted, shared=self._shared
        )

    @cached_property
    def _levels(self) -> Mapping[Member, FloatArray]:
        # The level of a day rests only on readings `_lag` days older, so one fit serves every day.
        last = len(self._world.days) - 1
        return {member: fits.levels(0, last, self._lag) for member, fits in self._fits.items()}

    def in_hand(self, day: int) -> tuple[Member, ...]:
        return tuple(m for m in self._models if (m, self._world.days[day]) in self._world.runs)

    def levelled(self, day: int) -> tuple[Member, ...]:
        return tuple(self.levels_for(day, self.in_hand(day)))

    def _record(self, members: tuple[Member, ...]) -> _LevelledRecord:
        if members not in self._records:
            levels = {member: self._levels[member] for member in members}
            alike = None if self._shared is None else self._shared.alike
            self._records[members] = _levelled_by_hour(alike, self._world, self._chains, levels)
        return self._records[members]

    def _counted_by_model(self, day: int, members: Iterable[Member]) -> BoolArray:
        known = max(0, day - self._lag + 1)
        return np.array([self._counted[member][:known] for member in members])

    def counted_days(self, day: int) -> int:
        """Days of usable record that `day` knows, for the second-best weather model in hand."""
        return self.counted_for(day, self.in_hand(day))

    def counted_for(self, day: int, members: tuple[Member, ...]) -> int:
        return _second_best(self._counted_by_model(day, (m for m in members if m in self._counted)))

    def record_days(self, day: int) -> int:
        """As `counted_days`, over every weather model with a history: a model that is late on
        one morning does not shorten the plant's record."""
        return _second_best(self._counted_by_model(day, self._counted))

    def clear_mw(self, day: int) -> FloatArray:
        clear: FloatArray = self._record(self.levelled(day)).clear_mw[self._world.day_index == day]
        return clear

    def level(self, member: Member, day: int) -> FloatArray | None:
        """By day of the record; None where the model has none by `day`: one that comes later rests
        on readings that `day` may not know."""
        level = self._levels.get(member)
        return None if level is None or np.isnan(level[day]) else level

    def past_mw(self, target: int, lag: int = METER_LAG_DAYS) -> FloatArray:
        """Base MW for the target day's error history until `lag` days before it. Other hours and
        days without a full forecast are NaN."""
        power = np.full(len(self._world.starts), np.nan)
        first = max(0, target - lag - PAST_DAYS + 1)
        for day in range(first, target - lag + 1):
            base = self.on(day)
            if base is not None and np.isfinite(base.power_mw).all():
                power[self._world.day_index == day] = base.power_mw
        return power

    @cached_property
    def _digests(self) -> _DayDigests:
        return _DayDigests(self)

    def on(self, day: int) -> BaseDay | None:
        """None where fewer than two weather models are in hand and have a level."""
        if self._shared is None or type(self) is not RepairedBase:
            return self._on(day)
        return self._shared.day_result(self._digests.at(day), lambda: self._on(day))

    def _on(self, day: int) -> BaseDay | None:
        past = self.prepare(day, self.in_hand(day))
        if past is None:
            return None
        return self.apply(past, day)

    def clear_at_levels(self, day: int, levels: Mapping[Member, float]) -> FloatArray:
        target, chains = _span(self._world, self._chains, day, day)
        return _day_blend(target, chains, levels).clear_mw.mean(axis=1)

    def apply(self, past: BasePast, day: int) -> BaseDay:
        target, chains = _span(self._world, self._chains, day, day)
        whole_cap = float(self._whole_cap_mw[self._world.day_index == day][0])
        return _apply_base(past, target, chains, whole_cap)

    def levels_for(self, day: int, members: tuple[Member, ...]) -> dict[Member, float]:
        return {m: float(level[day]) for m in members if (level := self.level(m, day)) is not None}

    def prepare(self, day: int, members: tuple[Member, ...]) -> BasePast | None:
        levels = self.levels_for(day, members)
        if len(levels) < MIN_MEMBERS:
            return None
        whole = _similar_hours(self._record(tuple(levels)), day, levels, self._lag)
        return BasePast(whole, self._recent(day, members))

    def _recent(self, day: int, members: tuple[Member, ...]) -> SimilarHours | None:
        available = tuple(member for member in members if member in self._fits)
        counted = np.flatnonzero(self._counted_by_model(day, available).sum(axis=0) >= MIN_MEMBERS)
        if len(counted) <= RECENT_DAYS:
            return None
        first = int(counted[-RECENT_DAYS])
        world, chains = _span(self._world, self._chains, first, day - self._lag)
        last = day - first
        fitted = {m: self._fits[m].levels(first, day, self._lag) for m in available}
        levels = {member: level for member, level in fitted.items() if np.isfinite(level[last])}
        if len(levels) < MIN_MEMBERS:
            return None
        today = {member: float(level[last]) for member, level in levels.items()}
        return _similar_hours(_levelled_record(world, chains, levels), last, today, self._lag)


class YearBase(RepairedBase):
    """The similar-hours step on the whole record alone, for one day at the level usual in the
    year before the last reading instead of the newest one."""

    def __init__(self, base: RepairedBase, day: int, last_read: int) -> None:
        super().__init__(base._world, base._chains, base._whole_cap_mw, base._fits, lag=base._lag)
        self._newest = base._levels
        self._day = day
        self._last_read = last_read

    @cached_property
    def _levels(self) -> Mapping[Member, FloatArray]:
        known = self._last_read + self._lag + 1
        year = slice(max(0, known - YEAR_DAYS), known)
        levels = {}
        for member, newest in self._newest.items():
            levels[member] = level = newest.copy()
            if np.isfinite(newest[self._day]):
                level[self._day] = np.nanmedian(newest[year])
        return levels

    def _recent(self, day: int, members: tuple[Member, ...]) -> SimilarHours | None:
        return None
