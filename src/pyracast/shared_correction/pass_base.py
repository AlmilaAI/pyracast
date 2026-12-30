"""The base calculations shared by a pass over many days of one plant, newest day first."""

from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import date, datetime

import numpy as np

from pyracast.forecast_method.contract import (
    DatedLayout,
    FloatArray,
    HourlyWeather,
    Member,
    MemberRun,
    MethodInput,
    TimeArray,
)
from pyracast.forecast_method.method import _validated_inputs
from pyracast.forecast_method.open_blend import World

from .alike_hours import AlikeHours, Arrays, Read
from .level_fits import LevelFits, levels_tried
from .repaired_base import BaseDay, SharedBase, _span

# A target asks for the 60 days before it, and few of them change from one target to the next.
_MOST_BASE_DAYS = 256


@dataclass(frozen=True)
class _CheckedRun:
    asked: MemberRun
    valid: MemberRun


class PassBase(SharedBase):
    """Grows with the days of the plant's record, not with the days computed: every day computed
    drops what it did not ask for."""

    def __init__(self) -> None:
        self._alike_hours = AlikeHours()
        super().__init__(self._alike_hours)
        self._checked_for: tuple[str, tuple[DatedLayout, ...]] | None = None
        self._checked: dict[tuple[Member, date], _CheckedRun] = {}
        self._values: dict[tuple[Member, date], tuple[MemberRun, FloatArray]] = {}
        self._base_days: OrderedDict[bytes, BaseDay | None] = OrderedDict()

    def validated(self, inputs: MethodInput) -> tuple[MethodInput, dict[date, datetime]]:
        """Checks each history run once; the earliest day's again, as the record begins with it."""
        checked_for = (inputs.plant.timezone, inputs.plant.layouts_by_date)
        if checked_for != self._checked_for:
            self._checked_for, self._checked = checked_for, {}
        history = {(run.member, run.day): run for run in inputs.history}
        if not history or len(history) < len(inputs.history):
            return _validated_inputs(inputs)
        first = min(day for _, day in history)

        def is_checked(key: tuple[Member, date], run: MemberRun) -> bool:
            held = self._checked.get(key)
            return held is not None and held.asked is run and run.day > first

        unchecked = tuple(run for key, run in history.items() if not is_checked(key, run))
        valid, starts = _validated_inputs(replace(inputs, history=unchecked))
        new = {(run.member, run.day): run for run in valid.history}
        self._checked = {
            key: _CheckedRun(run, new[key]) if key in new else self._checked[key]
            for key, run in history.items()
        }
        runs = tuple(self._checked[key].valid for key in sorted(history))
        return replace(valid, history=runs), starts

    def member_weather(
        self, starts: TimeArray, runs: list[MemberRun], day_starts: Mapping[date, datetime]
    ) -> HourlyWeather:
        values = np.full((5, len(starts)), np.nan)
        for run in runs:
            first = starts.searchsorted(
                np.datetime64(day_starts[run.day].replace(tzinfo=None), "s")
            )
            by_hour = self._values_of(run)
            values[:, first : first + by_hour.shape[1]] = by_hour
        return HourlyWeather(starts, *values)

    def _values_of(self, run: MemberRun) -> FloatArray:
        key = (run.member, run.day)
        held = self._values.get(key)
        if held is None or held[0] is not run:
            rows = [
                (hour.ghi_wm2, hour.dni_wm2, hour.dhi_wm2, hour.temperature_c, hour.wind_speed_ms)
                for hour in run.hours
            ]
            held = (run, np.asarray(rows, np.float64).reshape(-1, 5).T)
            self._values[key] = held
        return held[1]

    def level_fits(self, world: World, power: FloatArray, model: str = "") -> LevelFits:
        """What a level loses on a day rests on the hours of that day alone."""
        days = len(world.days)

        def since(day: int) -> Arrays:
            later, _ = _span(world, {}, day, days - 1)
            fit = LevelFits.of(later, power[len(power) - len(later.starts) :])
            return fit.loss, fit.hours, fit.counted

        read = Read(world.starts, (world.cap_mw, world.daylight, world.meter_mwh, power))
        loss, hours, counted = self._alike_hours.made(
            ("level_fits", model), world.days[0], world.day_index, read, since, days=days
        )
        return LevelFits(levels_tried(), loss, hours, counted)

    def day_result(self, key: bytes, compute: Callable[[], BaseDay | None]) -> BaseDay | None:
        if key in self._base_days:
            self._base_days.move_to_end(key)
            return self._base_days[key]
        self._base_days[key] = day = compute()
        while len(self._base_days) > _MOST_BASE_DAYS:
            self._base_days.popitem(last=False)
        return day
