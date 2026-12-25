from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import date
from functools import cached_property

import numpy as np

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
from pyracast.forecast_method.contract import BoolArray, ChainMatrices, FloatArray, Member
from pyracast.forecast_method.levels import METER_LAG_DAYS, _eligible_day_counts
from pyracast.forecast_method.open_blend import World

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
    compared: BoolArray  # with similar hours of the record
    low_sun: BoolArray
    similar_hours: int
    levels: Mapping[Member, float]
    recent_from: date | None  # None where the whole record speaks alone


@dataclass(frozen=True)
class _LevelledRecord:
    world: World
    blend: Blend
    power_mw: FloatArray
    clear_mw: FloatArray
    capped_mw: FloatArray
    miss: FloatArray  # share of clear-day power; NaN without a reading
    below_cap: BoolArray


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
        blend,
        power,
        clear,
        _clip_mean(blend.power_mw, world.cap_mw),
        miss,
        world.meter_mwh < PLATEAU_SHARE * world.cap_mw,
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


def _repaired_step(
    record: _LevelledRecord,
    day: int,
    compared_from_mw: float,
    levels: Mapping[Member, float],
) -> BaseDay:
    world, blend = record.world, record.blend
    target = world.day_index == day
    read = np.isfinite(world.meter_mwh) & (world.day_index <= day - METER_LAG_DAYS)
    usable = (
        world.daylight
        & np.isfinite(record.power_mw)
        & np.isfinite(record.clear_mw)
        & (record.clear_mw >= compared_from_mw)
    )
    history = usable & read
    similar_hours = int(np.count_nonzero(history))
    blend_mw = np.where(world.daylight, blend.hard_mw, 0.0)[target]
    if similar_hours < MIN_SIMILAR_HOURS:
        nowhere = np.zeros(len(blend_mw), np.bool_)
        return BaseDay(blend_mw, blend_mw, nowhere, nowhere, similar_hours, levels, None)

    features = _features(world, usable, record.power_mw, record.clear_mw, blend.spread_mw)
    usual = _usual_miss_of_similar_hours(
        features[history[usable]],
        record.miss[history],
        record.below_cap[history],
        features[target[usable]],
        _clear_sky_ceiling(world, history, record.clear_mw, world.meter_mwh),
    )
    low_sun = world.daylight & ~usable & np.isfinite(record.capped_mw)
    residual = (world.meter_mwh - record.capped_mw)[low_sun & read]
    shift = np.quantile(residual, 0.5) if len(residual) >= MIN_LOW_SUN_HOURS else 0.0
    shifted = np.clip(record.capped_mw[target] + shift, 0.0, world.cap_mw[target])
    power = np.where(low_sun[target], shifted, blend_mw)
    here = usable & target
    power[usable[target]] = _clip_mean(
        _corrected_substeps(blend.power_mw[here], blend.clear_mw[here], usual), world.cap_mw[here]
    )
    return BaseDay(power, blend_mw, usable[target], low_sun[target], similar_hours, levels, None)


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


class RepairedBase:
    """The mean of the similar-hours step on the whole record and of the same step, levels
    included, as if the plant had only its last 30 counted days."""

    def __init__(
        self,
        world: World,
        chains: Chains,
        whole_cap_mw: FloatArray,
        fitted: Mapping[Member, LevelFits] | None = None,
    ) -> None:
        self._world = world
        self._chains = chains
        self._models = (*Member, *(model for model in chains if model not in Member))
        self._whole_cap_mw = whole_cap_mw
        self._fitted = fitted or {}
        self._counted = {
            member: _eligible_day_counts(world, matrices.power_mw, world.meter_mwh)[2]
            for member, matrices in chains.items()
        }
        self._records: dict[tuple[Member, ...], _LevelledRecord] = {}

    @cached_property
    def _fits(self) -> Mapping[Member, LevelFits]:
        return {
            member: self._fitted.get(member) or LevelFits.of(self._world, matrices.power_mw)
            for member, matrices in self._chains.items()
        }

    def with_models(self, world: World, chains: Chains) -> RepairedBase:
        """The same record with further weather models; `world` says which are in hand on a day."""
        return RepairedBase(world, {**self._chains, **chains}, self._whole_cap_mw, self._fits)

    @cached_property
    def _levels(self) -> Mapping[Member, FloatArray]:
        # The level of a day rests only on readings two days older, so one fit serves every day.
        last = len(self._world.days) - 1
        return {member: fits.levels(0, last) for member, fits in self._fits.items()}

    def _in_hand(self, day: int) -> tuple[Member, ...]:
        return tuple(m for m in self._models if (m, self._world.days[day]) in self._world.runs)

    def levelled(self, day: int) -> tuple[Member, ...]:
        return tuple(m for m in self._in_hand(day) if np.isfinite(self._levels[m][day]))

    def _record(self, members: tuple[Member, ...]) -> _LevelledRecord:
        if members not in self._records:
            levels = {member: self._levels[member] for member in members}
            self._records[members] = _levelled_record(self._world, self._chains, levels)
        return self._records[members]

    def _counted_by_model(self, day: int, members: Iterable[Member]) -> BoolArray:
        known = max(0, day - METER_LAG_DAYS + 1)
        return np.array([self._counted[member][:known] for member in members])

    def counted_days(self, day: int) -> int:
        """Days of usable record two days before `day`, for the second-best weather model in
        hand."""
        return _second_best(self._counted_by_model(day, self._in_hand(day)))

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

    def past_mw(self, first_target: int, last_target: int) -> FloatArray:
        """MW per hour of the record as the base gave them for the days the misses before the
        targets rest on; NaN on a day without a whole forecast and on all other days."""
        power = np.full(len(self._world.starts), np.nan)
        first = max(0, first_target - METER_LAG_DAYS - PAST_DAYS + 1)
        for day in range(first, last_target - METER_LAG_DAYS + 1):
            base = self.on(day)
            if base is not None and np.isfinite(base.power_mw).all():
                power[self._world.day_index == day] = base.power_mw
        return power

    def on(self, day: int) -> BaseDay | None:
        """None where fewer than two weather models are in hand and have a level."""
        members = self.levelled(day)
        if len(members) < MIN_MEMBERS:
            return None
        whole_cap = float(self._whole_cap_mw[self._world.day_index == day][0])
        compared_from = reference_boundary_mw(whole_cap)
        levels = {member: float(self._levels[member][day]) for member in members}
        whole = _repaired_step(self._record(members), day, compared_from, levels)
        recent = self._recent(day, compared_from)
        if recent is None:
            return whole
        # An hour the recent run cannot give keeps the figure of the whole record.
        mean = (whole.power_mw + recent.power_mw) / 2
        return replace(
            whole,
            power_mw=np.where(np.isfinite(mean), mean, whole.power_mw),
            recent_from=recent.recent_from,
        )

    def _recent(self, day: int, compared_from_mw: float) -> BaseDay | None:
        counted = np.flatnonzero(
            self._counted_by_model(day, self._in_hand(day)).sum(axis=0) >= MIN_MEMBERS
        )
        if len(counted) <= RECENT_DAYS:
            return None
        first = int(counted[-RECENT_DAYS])
        world, chains = _span(self._world, self._chains, first, day)
        last = day - first
        fitted = {member: self._fits[member].levels(first, day) for member in self._in_hand(day)}
        levels = {member: level for member, level in fitted.items() if np.isfinite(level[last])}
        if len(levels) < MIN_MEMBERS:
            return None
        today = {member: float(level[last]) for member, level in levels.items()}
        recent = _repaired_step(
            _levelled_record(world, chains, levels), last, compared_from_mw, today
        )
        return replace(recent, recent_from=world.days[0])


class YearBase(RepairedBase):
    """The similar-hours step on the whole record alone, for one day at the level usual in the
    year before the last reading instead of the newest one."""

    def __init__(self, base: RepairedBase, day: int, last_read: int) -> None:
        super().__init__(base._world, base._chains, base._whole_cap_mw, base._fits)
        self._newest = base._levels
        self._day = day
        self._last_read = last_read

    @cached_property
    def _levels(self) -> Mapping[Member, FloatArray]:
        known = self._last_read + METER_LAG_DAYS + 1
        year = slice(max(0, known - YEAR_DAYS), known)
        levels = {}
        for member, newest in self._newest.items():
            levels[member] = level = newest.copy()
            if np.isfinite(newest[self._day]):
                level[self._day] = np.nanmedian(newest[year])
        return levels

    def _recent(self, day: int, compared_from_mw: float) -> BaseDay | None:
        return None
