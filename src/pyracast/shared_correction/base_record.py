from dataclasses import replace
from functools import cached_property

import numpy as np

from pyracast.forecast_method import chain, sun
from pyracast.forecast_method.analog import analog_day, reference_boundary_mw
from pyracast.forecast_method.blend import MIN_MEMBERS, Blend, blend_members
from pyracast.forecast_method.contract import (
    DatedLayout,
    FloatArray,
    Member,
    MemberRun,
    MethodInput,
)
from pyracast.forecast_method.levels import METER_LAG_DAYS, fit_levels, level_gate_counts
from pyracast.forecast_method.method import _member_weather, _validated_inputs
from pyracast.forecast_method.open_blend import (
    _day_hours,
    build_world,
    in_force_on,
    layouts_in_service,
    world_hours,
)

PAST_DAYS = 60


class BaseRecord:
    """What `open-blend-v4` gives on each of the last days, computed again with the weather
    models, capacity and layout of that day and the readings up to two days before it."""

    def __init__(self, inputs: MethodInput) -> None:
        inputs, day_starts = _validated_inputs(inputs)
        self.site = inputs.plant.site
        self._layouts = inputs.plant.layouts_by_date
        hours = world_hours(inputs)
        runs = (*inputs.history, *inputs.runs)
        self.world = replace(
            build_world(
                inputs,
                sun.daylight_hours(self.site, hours),
                sun.hour_mid_elevation(self.site, hours),
            ),
            runs={(run.member, run.day): run.initialised_at for run in runs},
        )
        self._first_target = self.world.days.index(inputs.target_days[0])
        by_member: dict[Member, list[MemberRun]] = {}
        for run in runs:
            by_member.setdefault(run.member, []).append(run)
        self.weather = {
            member: _member_weather(hours, held, day_starts) for member, held in by_member.items()
        }
        layouts = layouts_in_service(self.world, self._layouts)
        self._chains = {
            member: chain.hourly_chain(self.site, layouts, weather)
            for member, weather in self.weather.items()
        }
        # The level of a day rests only on readings two days older, so one fit serves every day.
        self._levels = {
            member: fit_levels(self.world, matrices.power_mw, self.world.meter_mwh)
            for member, matrices in self._chains.items()
        }
        self._blends: dict[tuple[Member, ...], Blend] = {}

    def _in_hand(self, day: int) -> list[Member]:
        return [member for member in Member if (member, self.world.days[day]) in self.world.runs]

    def _levelled(self, day: int) -> tuple[Member, ...]:
        return tuple(m for m in self._in_hand(day) if np.isfinite(self._levels[m][day]))

    def _blend(self, members: tuple[Member, ...]) -> Blend:
        if members not in self._blends:
            self._blends[members] = blend_members(
                self._chains,
                {member: self._levels[member] for member in members},
                self.world.day_index,
                self.world.cap_mw,
            )
        return self._blends[members]

    def layout_on(self, day: int) -> DatedLayout:
        first_days = [layout.first_day for layout in self._layouts]
        return self._layouts[in_force_on(first_days, self.world.days[day])]

    def counted_days(self, day: int) -> int:
        """Days of usable record two days before `day`, for the second-best weather model."""
        counts = sorted(
            level_gate_counts(
                self.world,
                self._chains[member].power_mw,
                self.world.meter_mwh,
                day - METER_LAG_DAYS,
            )[0]
            for member in self._in_hand(day)
        )
        return counts[-MIN_MEMBERS] if len(counts) >= MIN_MEMBERS else 0

    def clear_mw(self, day: int) -> FloatArray:
        blend = self._blend(self._levelled(day))
        clear: FloatArray = blend.clear_mw[self.world.day_index == day].mean(axis=1)
        return clear

    @cached_property
    def past_mw(self) -> FloatArray:
        """MW per hour of the world; NaN on a day v4 would not issue and on days no target needs."""
        power = np.full(len(self.world.starts), np.nan)
        last = len(self.world.days) - METER_LAG_DAYS
        for day in range(max(0, self._first_target - METER_LAG_DAYS - PAST_DAYS + 1), last):
            power[self.world.day_index == day] = self._issued_mw(day)
        return power

    def _issued_mw(self, day: int) -> FloatArray | float:
        members = self._levelled(day)
        if len(members) < MIN_MEMBERS:
            return np.nan
        world, blend = self.world, self._blend(members)
        target = world.day_index == day
        analog = analog_day(
            world,
            blend,
            target,
            np.where(world.day_index <= day - METER_LAG_DAYS, world.meter_mwh, np.nan),
            minimum_reference_mw=reference_boundary_mw(float(world.cap_mw[target][0])),
        )
        if not analog.ready:
            return np.nan
        hours = _day_hours(
            world.starts[target], world.daylight[target], blend.hard_mw[target], analog
        )
        power = np.array([hour.power_mw for hour in hours], np.float64)
        return power if np.isfinite(power).all() else np.nan
