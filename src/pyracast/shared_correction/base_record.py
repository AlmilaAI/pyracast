from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime
from functools import cached_property
from itertools import pairwise
from math import fsum, isfinite

import numpy as np
import numpy.typing as npt

from pyracast.forecast_method import chain, sun
from pyracast.forecast_method.contract import (
    SUB_STEPS,
    ChainMatrices,
    DatedLayout,
    FloatArray,
    HourlyWeather,
    Member,
    MemberRun,
    MethodInput,
    TimeArray,
)
from pyracast.forecast_method.levels import METER_LAG_DAYS
from pyracast.forecast_method.method import _member_weather, _utc, _validated_inputs
from pyracast.forecast_method.open_blend import (
    World,
    _utc_second,
    build_world,
    in_force_on,
    layouts_in_service,
    world_hours,
)

from .alike_hours import AlikeHours, Arrays, Read, by_hour
from .hourly_inputs import weather_inputs
from .repaired_base import RepairedBase, SharedBase, _span


@dataclass(frozen=True)
class InverterAcInService:
    """Holds until the next entry; None where no recorded outage says what is left."""

    starts_at: datetime
    ac_mw: float | None


@dataclass(frozen=True)
class PanelDcInService:
    """Holds until the next entry; None leaves the day's whole panel capacity."""

    starts_at: datetime
    dc_mw: float | None


def _validate_series(
    starts_at: Sequence[datetime], values: Sequence[float | None], label: str
) -> None:
    starts = [_utc(moment, f"{label} start") for moment in starts_at]
    if any(left >= right for left, right in pairwise(starts)):
        raise ValueError(f"{label} entries must be strictly increasing in time")
    if any(value is not None and not (isfinite(value) and value > 0) for value in values):
        raise ValueError(f"{label} must be finite and positive")


def _hourly_series(
    base_mw: FloatArray,
    starts: TimeArray,
    change_times: Sequence[datetime],
    change_values: Sequence[float | None],
    *,
    cap: bool,
) -> FloatArray:
    """Apply time-stamped overrides across each hour `[start, start+1h)`, weighting any hour
    that a change splits by elapsed seconds."""
    if not change_times:
        return base_mw
    changes = np.array([_utc_second(moment) for moment in change_times], "datetime64[s]")
    values = np.array([np.nan, *(np.nan if v is None else v for v in change_values)], np.float64)
    start_idx = changes.searchsorted(starts, side="right")
    out: FloatArray = (
        np.fmin(base_mw, values[start_idx])
        if cap
        else np.where(np.isfinite(values[start_idx]), values[start_idx], base_mw)
    )
    ends = starts + np.timedelta64(3600, "s")
    end_idx = changes.searchsorted(ends, side="left")
    split = np.flatnonzero(end_idx > start_idx)
    if not len(split):
        return out
    out = out.copy()
    for pos in split:
        hour_start, hour_end = starts[pos], ends[pos]
        base = float(base_mw[pos])
        cursor = hour_start
        weighted: list[float] = []
        for idx in range(int(start_idx[pos]), int(end_idx[pos]) + 1):
            edge = changes[idx] if idx < int(end_idx[pos]) else hour_end
            seconds = float((edge - cursor) / np.timedelta64(1, "s"))
            raw = float(values[idx])
            piece = (min(base, raw) if cap else raw) if isfinite(raw) else base
            weighted.append(seconds * piece)
            cursor = edge
        out[pos] = fsum(weighted) / 3600.0
    return out


def cap_in_service(
    cap_mw: FloatArray, starts: TimeArray, entries: Sequence[InverterAcInService]
) -> FloatArray:
    """The power cap of each hour, lowered to the inverter AC an outage leaves, by the minute."""
    return _hourly_series(
        cap_mw,
        starts,
        [entry.starts_at for entry in entries],
        [entry.ac_mw for entry in entries],
        cap=True,
    )


def dc_in_service(
    dc_mw: FloatArray, starts: TimeArray, entries: Sequence[PanelDcInService]
) -> FloatArray:
    """The panel DC of each hour in service, weighted by time where a loss starts or ends."""
    return _hourly_series(
        dc_mw,
        starts,
        [entry.starts_at for entry in entries],
        [entry.dc_mw for entry in entries],
        cap=False,
    )


class BaseRecord:
    """The plant's hours and the base on any of its days, with the weather models, capacity
    and layout of that day and the readings up to two days before it."""

    def __init__(
        self,
        inputs: MethodInput,
        inverter_ac: Sequence[InverterAcInService] = (),
        *,
        panel_dc: Sequence[PanelDcInService] = (),
        shared: SharedBase | None = None,
    ) -> None:
        self.inputs = inputs
        self.target_days = inputs.target_days
        self.site = inputs.plant.site
        self.layouts = inputs.plant.layouts_by_date
        self.inverter_ac = inverter_ac
        self.panel_dc = panel_dc
        self._shared = shared

    @cached_property
    def _valid(self) -> tuple[MethodInput, dict[date, datetime]]:
        _validate_series(
            [e.starts_at for e in self.inverter_ac],
            [e.ac_mw for e in self.inverter_ac],
            "Inverter capacity",
        )
        _validate_series(
            [e.starts_at for e in self.panel_dc],
            [e.dc_mw for e in self.panel_dc],
            "Panel capacity",
        )
        if self._shared is None:
            return _validated_inputs(self.inputs)
        return self._shared.validated(self.inputs)

    @cached_property
    def _whole_world(self) -> World:
        """With the whole power cap on every day."""
        inputs, _ = self._valid
        hours = world_hours(inputs)
        daylight, mid_elevation = (
            (sun.daylight_hours(self.site, hours), sun.hour_mid_elevation(self.site, hours))
            if self._shared is None
            else self._shared.hour_sun(self.site, hours)
        )
        world = build_world(inputs, daylight, mid_elevation)
        runs = {(run.member, run.day): run.initialised_at for run in self._runs}
        return replace(world, runs=runs)

    @property
    def _runs(self) -> tuple[MemberRun, ...]:
        inputs, _ = self._valid
        return (*inputs.history, *inputs.runs)

    @cached_property
    def world(self) -> World:
        whole = self._whole_world
        return replace(
            whole,
            dc_mw=dc_in_service(whole.dc_mw, whole.starts, self.panel_dc),
            cap_mw=cap_in_service(whole.cap_mw, whole.starts, self.inverter_ac),
        )

    @cached_property
    def weather(self) -> dict[Member, HourlyWeather]:
        _, day_starts = self._valid
        by_member: dict[Member, list[MemberRun]] = {}
        for run in self._runs:
            by_member.setdefault(run.member, []).append(run)
        read = _member_weather if self._shared is None else self._shared.member_weather
        return {
            member: read(self.world.starts, held, day_starts) for member, held in by_member.items()
        }

    @property
    def alike(self) -> AlikeHours | None:
        return None if self._shared is None else self._shared.alike

    @cached_property
    def sun_path(self) -> sun.SunPath:
        """One for all weather models and versions: it is the dearest part of a forecast."""
        if self._shared is None:
            return chain.sun_path(self.site, self.world.starts)
        return self._shared.sun_path(self.site, self.world.starts)

    def sun_path_at(self, hours: TimeArray) -> sun.SunPath:
        """`hours` may reach beyond the record; only those that do are computed."""
        recorded = np.isin(hours, self.world.starts)
        within = self.sun_path.over(self.world.starts.searchsorted(hours[recorded]))
        beyond = chain.sun_path(self.site, hours[~recorded])

        def joined(own: FloatArray, computed: FloatArray) -> FloatArray:
            values = np.empty((len(hours), SUB_STEPS))
            values[recorded], values[~recorded] = own, computed
            return values

        return sun.SunPath(
            self.site.altitude_m,
            joined(within.elevation, beyond.elevation),
            joined(within.azimuth, beyond.azimuth),
        )

    @cached_property
    def weather_inputs(self) -> dict[str, FloatArray]:
        return weather_inputs(self.site, self.world.starts, self.weather, self.sun_path)

    @cached_property
    def chains(self) -> dict[Member, ChainMatrices]:
        return {member: self._chain(member, weather) for member, weather in self.weather.items()}

    def _chain(self, member: Member, weather: HourlyWeather) -> ChainMatrices:
        world = self.world

        def since(day: int) -> Arrays:
            later = _span(world, {}, day, len(world.days) - 1)[0]
            hours = slice(len(world.starts) - len(later.starts), len(world.starts))
            matrices = chain.hourly_chain(
                self.site,
                layouts_in_service(later, self.layouts),
                chain._weather_on(weather, hours),
                self.sun_path.over(hours),
            )
            return matrices.power_mw, matrices.clear_mw

        def read() -> Read:
            light = (weather.ghi, weather.dni, weather.dhi)
            return Read(world.starts, (world.dc_mw, *light, weather.temperature_c, weather.wind_ms))

        rests_on = (self.site, self.layouts)
        return ChainMatrices(
            *by_hour(self.alike, ("chain", member), rests_on, world.day_index, read, since)
        )

    @cached_property
    def base(self) -> RepairedBase:
        return RepairedBase(
            self.world, self.chains, whole_cap_mw=self._whole_world.cap_mw, shared=self._shared
        )

    def power_share(self, member: Member, day: int, level: float) -> FloatArray:
        """What a weather model gives at `level`, hour by hour as a share of the cap."""
        here = self.world.day_index == day
        cap_mw = self.world.cap_mw[here]
        power = self.chains[member].power_mw[here] * level
        share: FloatArray = np.minimum(power, cap_mw[:, None]).mean(axis=1) / cap_mw
        return share

    def meter_days(self, day: int, lag: int = METER_LAG_DAYS) -> int:
        world = self.world
        read = np.isfinite(world.meter_mwh) & (world.day_index <= day - lag)
        return len(np.unique(world.day_index[read]))

    def utc_hours(self, day: int) -> npt.NDArray[np.intp]:
        starts = self.world.starts[self.world.day_index == day]
        hours: npt.NDArray[np.intp] = (starts.astype("datetime64[h]").astype(np.int64) % 24).astype(
            np.intp
        )
        return hours

    def layout_on(self, day: int) -> DatedLayout:
        first_days = [layout.first_day for layout in self.layouts]
        return self.layouts[in_force_on(first_days, self.world.days[day])]
