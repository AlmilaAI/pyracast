from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from statistics import fmean
from typing import cast

import numpy as np

from pyracast.forecast_method.contract import (
    BoolArray,
    DayDiagnostics,
    DayForecast,
    FloatArray,
    HourForecast,
    HourSource,
    MethodOutput,
)
from pyracast.forecast_method.levels import METER_LAG_DAYS
from pyracast.forecast_method.open_blend import issue_day

from .base_record import BaseRecord
from .correction_file import SharedCorrection, shared_correction
from .hourly_inputs import mostly_tracking, part_of_day, usual_miss
from .repaired_base import PAST_DAYS, BaseDay, RepairedBase

OPEN_BLEND_V5 = "open-blend-v5"
OPEN_BLEND_V5_SHARED = "open-blend-v5-shared"
LONG_RECORD = "long"
_RECENT_MISS_DAYS = 14
_MOST_METER_SHARE = 1.05
_MOST_CLEAR_SHARE = 3.0
# From it on a power, direction, unit or meter point is wrong by a multiple: the fit ends at 1.60.
# There is no lower bound: standstills in a short record push a sound plant to a third.
MAX_MEAN_LEVEL = 1.55


@dataclass(frozen=True)
class NewBaseDiagnostics(DayDiagnostics):
    model: str | None = None  # of the correction file; None where the day is not corrected
    record_days: int = 0
    recent_from: date | None = None  # first of the last 30 counted days, once there are more
    lowest_cap_mw: float | None = None
    uncorrected_hours: int = 0  # daylight hours of a corrected day that keep the base

    @property
    def mean_level(self) -> float | None:
        return fmean(self.levels.values()) if self.levels else None

    @property
    def is_above_level(self) -> bool:
        return self.mean_level is not None and self.mean_level >= MAX_MEAN_LEVEL


def _source(*, compared: bool, low_sun: bool) -> HourSource:
    if compared:
        return "analog"
    return "low_sun" if low_sun else "blend"


def _hours(record: BaseRecord, target: BoolArray, base: BaseDay) -> tuple[HourForecast, ...]:
    hours = []
    for start, power, compared, low_sun in zip(
        record.world.starts[target], base.power_mw, base.compared, base.low_sun, strict=True
    ):
        instant = cast(datetime, start.item()).replace(tzinfo=UTC)
        if np.isfinite(power):
            source = _source(compared=bool(compared), low_sun=bool(low_sun))
            hours.append(HourForecast(instant, float(power), source))
        else:
            hours.append(HourForecast(instant, None, "missing"))
    return tuple(hours)


def base_forecast(
    record: BaseRecord, day: date, other_base: RepairedBase | None = None
) -> DayForecast:
    """`other_base` holds further weather models beside those of the record."""
    world, repaired = record.world, other_base or record.base
    index = world.days.index(day)
    target = world.day_index == index
    record_days = record.base.counted_days(index)
    lowest_cap_mw = float(world.cap_mw[target].min())
    base = repaired.on(index)
    if base is None:
        refused = issue_day(world, record.chains, day)
        diagnostics = NewBaseDiagnostics(
            **vars(refused.diagnostics), record_days=record_days, lowest_cap_mw=lowest_cap_mw
        )
        return replace(refused, diagnostics=diagnostics)

    hours = _hours(record, target, base)
    blend = base.blend_mw[world.daylight[target] & np.isfinite(base.blend_mw)]
    read = np.isfinite(world.meter_mwh) & (world.day_index <= index - METER_LAG_DAYS)
    diagnostics = NewBaseDiagnostics(
        levels=base.levels,
        runs={member: world.runs.get((member, day)) for member in base.levels},
        blend_mwh=float(blend.sum()) if len(blend) else None,
        analog_history_hours=base.similar_hours,
        meter_days=len(np.unique(world.day_index[read])),
        record_days=record_days,
        recent_from=base.recent_from,
        lowest_cap_mw=lowest_cap_mw,
    )
    complete = all(hour.power_mw is not None for hour in hours)
    return DayForecast(
        day,
        "issued" if complete else "missing_hours",
        tuple(base.levels),
        hours,
        diagnostics,
        stages=None,
    )


def _own_misses(
    record: BaseRecord, day: int, from_noon: FloatArray, past_mw: FloatArray | None = None
) -> tuple[FloatArray, FloatArray]:
    """Meter less the base as a share of AC over the last 14 and 60 days, per hour of the day.
    `past_mw` is what another base than the record's own gave for those days."""
    world = record.world
    past_mw = record.past_mw if past_mw is None else past_mw
    miss = np.minimum(world.meter_mwh / world.cap_mw, _MOST_METER_SHARE)
    miss = np.where(world.daylight, miss - past_mw / world.cap_mw, np.nan)
    part = part_of_day(from_noon)
    last = day - METER_LAG_DAYS

    def over(days: int) -> FloatArray:
        held = (world.day_index > last - days) & (world.day_index <= last)
        return usual_miss(miss[held], part[held], part[world.day_index == day])

    return over(_RECENT_MISS_DAYS), over(PAST_DAYS)


def plant_inputs(
    record: BaseRecord,
    weather: Mapping[str, FloatArray],
    day: int,
    base_mw: FloatArray,
    past_mw: FloatArray | None = None,
    clear_mw: FloatArray | None = None,
) -> dict[str, FloatArray]:
    """Of the hours of the day, with its base from the record or, with `past_mw`, another one;
    `clear_mw` is the clear-sky power at other levels than the record's."""
    world = record.world
    target = world.day_index == day
    cap_mw = world.cap_mw[target]
    clear_mw = record.base.clear_mw(day) if clear_mw is None else clear_mw
    recent, long = _own_misses(record, day, weather["noon"], past_mw)
    tracking = mostly_tracking(record.layout_on(day).arrays)
    return {
        **{name: values[target] for name, values in weather.items()},
        "base": base_mw / cap_mw,
        "clear": np.minimum(clear_mw / cap_mw, _MOST_CLEAR_SHARE),
        "dcac": world.dc_mw[target] / cap_mw,
        "tracker": np.full(len(cap_mw), float(tracking)),
        "m1": recent,
        "m2": long,
    }


def with_misses(day: DayForecast, miss_mw: FloatArray, record: BaseRecord) -> DayForecast:
    """The day with the expected miss added, inside the cap; an hour without one stays."""
    world = record.world
    target = world.day_index == world.days.index(day.day)
    base_mw = np.array([hour.power_mw for hour in day.hours], np.float64)
    corrected_mw = np.clip(base_mw + miss_mw, 0.0, world.cap_mw[target])
    corrected = np.isfinite(miss_mw)
    diagnostics = replace(
        cast(NewBaseDiagnostics, day.diagnostics),
        uncorrected_hours=int(np.count_nonzero(world.daylight[target] & ~corrected)),
    )
    hours = tuple(
        replace(hour, power_mw=float(power)) if changed else hour
        for hour, power, changed in zip(day.hours, corrected_mw, corrected, strict=True)
    )
    return replace(day, hours=hours, diagnostics=diagnostics)


def _corrected_day(
    correction: SharedCorrection,
    record: BaseRecord,
    weather: Mapping[str, FloatArray],
    base: DayForecast,
) -> DayForecast:
    world = record.world
    day = world.days.index(base.day)
    known = cast(NewBaseDiagnostics, base.diagnostics)
    if base.status != "issued" or known.record_days < correction.models[LONG_RECORD].record_days:
        return base

    base_mw = np.array([hour.power_mw for hour in base.hours], np.float64)
    inputs = plant_inputs(record, weather, day, base_mw)
    share = correction.share(LONG_RECORD, inputs)
    named = replace(base, diagnostics=replace(known, model=LONG_RECORD))
    return with_misses(named, share * world.cap_mw[world.day_index == day], record)


def record_days(record: BaseRecord) -> dict[date, int]:
    """Counted days of the plant's own record behind each target day."""
    return {
        day: record.base.record_days(record.world.days.index(day)) for day in record.target_days
    }


def open_blend_v5(record: BaseRecord, days: Sequence[date] | None = None) -> MethodOutput:
    """Similar hours of the whole record and of its last 30 counted days, weighed alike. A
    recorded partial outage lowers the power cap to the inverter AC left in service. `days` are
    some of the record's target days, all by default."""
    asked = record.target_days if days is None else days
    return MethodOutput(OPEN_BLEND_V5, tuple(base_forecast(record, day) for day in asked))


def open_blend_v5_shared(record: BaseRecord, days: Sequence[date] | None = None) -> MethodOutput:
    """`open-blend-v5`, corrected by what other solar plants show where the plant's own record
    is long enough."""
    correction = shared_correction()
    weather = record.weather_inputs
    return MethodOutput(
        OPEN_BLEND_V5_SHARED,
        tuple(
            _corrected_day(correction, record, weather, base_forecast(record, day))
            for day in (record.target_days if days is None else days)
        ),
    )
