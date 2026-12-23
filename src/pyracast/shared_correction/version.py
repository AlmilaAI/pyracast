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
    MethodInput,
    MethodOutput,
)
from pyracast.forecast_method.levels import METER_LAG_DAYS
from pyracast.forecast_method.open_blend import issue_day

from .base_record import PAST_DAYS, BaseRecord, InverterAcInService
from .correction_file import SharedCorrection, shared_correction
from .hourly_inputs import mostly_tracking, part_of_day, usual_miss, weather_inputs
from .repaired_base import BaseDay

OPEN_BLEND_V5 = "open-blend-v5"
OPEN_BLEND_V5_SHARED = "open-blend-v5-shared"
# These lower the cap in a recorded partial outage; the others take the method input alone.
NEW_BASE_VERSIONS = frozenset({OPEN_BLEND_V5, OPEN_BLEND_V5_SHARED})
LONG_RECORD = "long"
_RECENT_MISS_DAYS = 14
_MOST_METER_SHARE = 1.05
_MOST_CLEAR_SHARE = 3.0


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


def _base_forecast(record: BaseRecord, day: date) -> DayForecast:
    world = record.world
    index = world.days.index(day)
    target = world.day_index == index
    record_days = record.base.counted_days(index)
    lowest_cap_mw = float(world.cap_mw[target].min())
    base = record.base.on(index)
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
        runs={member: world.runs[member, day] for member in base.levels},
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
    record: BaseRecord, day: int, from_noon: FloatArray
) -> tuple[FloatArray, FloatArray]:
    """Meter less the base as a share of AC over the last 14 and 60 days, per hour of the day."""
    world = record.world
    miss = np.minimum(world.meter_mwh / world.cap_mw, _MOST_METER_SHARE)
    miss = np.where(world.daylight, miss - record.past_mw / world.cap_mw, np.nan)
    part = part_of_day(from_noon)
    last = day - METER_LAG_DAYS

    def over(days: int) -> FloatArray:
        held = (world.day_index > last - days) & (world.day_index <= last)
        return usual_miss(miss[held], part[held], part[world.day_index == day])

    return over(_RECENT_MISS_DAYS), over(PAST_DAYS)


def _hourly_inputs(
    record: BaseRecord, weather: Mapping[str, FloatArray], day: int, base_mw: FloatArray
) -> dict[str, FloatArray]:
    world = record.world
    target = world.day_index == day
    cap_mw = world.cap_mw[target]
    recent, long = _own_misses(record, day, weather["noon"])
    tracking = mostly_tracking(record.layout_on(day).arrays)
    return {
        **{name: values[target] for name, values in weather.items()},
        "base": base_mw / cap_mw,
        "clear": np.minimum(record.base.clear_mw(day) / cap_mw, _MOST_CLEAR_SHARE),
        "dcac": world.dc_mw[target] / cap_mw,
        "tracker": np.full(len(cap_mw), float(tracking)),
        "m1": recent,
        "m2": long,
    }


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

    target = world.day_index == day
    base_mw = np.array([hour.power_mw for hour in base.hours], np.float64)
    cap_mw = world.cap_mw[target]
    share = correction.share(LONG_RECORD, _hourly_inputs(record, weather, day, base_mw))
    corrected_mw = np.clip(base_mw + share * cap_mw, 0.0, cap_mw)
    corrected = np.isfinite(share)
    diagnostics = replace(
        known,
        model=LONG_RECORD,
        uncorrected_hours=int(np.count_nonzero(world.daylight[target] & ~corrected)),
    )
    hours = tuple(
        replace(hour, power_mw=float(power)) if changed else hour
        for hour, power, changed in zip(base.hours, corrected_mw, corrected, strict=True)
    )
    return replace(base, hours=hours, diagnostics=diagnostics)


def record_days(inputs: MethodInput) -> dict[date, int]:
    """Counted days of the plant's own record behind each target day."""
    record = BaseRecord(inputs)
    return {
        day: record.base.record_days(record.world.days.index(day)) for day in inputs.target_days
    }


def open_blend_v5(
    inputs: MethodInput, inverter_ac: Sequence[InverterAcInService] = ()
) -> MethodOutput:
    """Similar hours of the whole record and of its last 30 counted days, weighed alike. A
    recorded partial outage lowers the power cap to the inverter AC left in service."""
    record = BaseRecord(inputs, inverter_ac)
    return MethodOutput(
        OPEN_BLEND_V5, tuple(_base_forecast(record, day) for day in record.target_days)
    )


def open_blend_v5_shared(
    inputs: MethodInput, inverter_ac: Sequence[InverterAcInService] = ()
) -> MethodOutput:
    """`open-blend-v5`, corrected by what other solar plants show where the plant's own record
    is long enough."""
    correction = shared_correction()
    record = BaseRecord(inputs, inverter_ac)
    weather = weather_inputs(record.site, record.world.starts, record.weather)
    return MethodOutput(
        OPEN_BLEND_V5_SHARED,
        tuple(
            _corrected_day(correction, record, weather, _base_forecast(record, day))
            for day in record.target_days
        ),
    )
