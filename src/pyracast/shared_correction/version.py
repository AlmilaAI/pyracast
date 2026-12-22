from collections.abc import Mapping
from dataclasses import dataclass, replace

import numpy as np

from pyracast.forecast_method.contract import (
    DayDiagnostics,
    DayForecast,
    FloatArray,
    MethodInput,
    MethodOutput,
)
from pyracast.forecast_method.levels import METER_LAG_DAYS
from pyracast.forecast_method.method import open_blend_v4

from .base_record import PAST_DAYS, BaseRecord
from .correction_file import SharedCorrection, shared_correction
from .hourly_inputs import mostly_tracking, part_of_day, usual_miss, weather_inputs

OPEN_BLEND_V5 = "open-blend-v5"
LONG_RECORD = "long"
_RECENT_DAYS = 14
_MOST_METER_SHARE = 1.05
_MOST_CLEAR_SHARE = 3.0


@dataclass(frozen=True)
class CorrectedDayDiagnostics(DayDiagnostics):
    model: str | None = None  # of the correction file; None where the day keeps v4's figures
    record_days: int = 0
    uncorrected_hours: int = 0  # daylight hours of a corrected day that keep v4's figure


def _own_misses(
    record: BaseRecord, day: int, from_noon: FloatArray
) -> tuple[FloatArray, FloatArray]:
    """Meter less v4 as a share of AC over the last 14 and 60 days, per hour of the day."""
    world = record.world
    miss = np.minimum(world.meter_mwh / world.cap_mw, _MOST_METER_SHARE)
    miss = np.where(world.daylight, miss - record.past_mw / world.cap_mw, np.nan)
    part = part_of_day(from_noon)
    last = day - METER_LAG_DAYS

    def over(days: int) -> FloatArray:
        held = (world.day_index > last - days) & (world.day_index <= last)
        return usual_miss(miss[held], part[held], part[world.day_index == day])

    return over(_RECENT_DAYS), over(PAST_DAYS)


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
        "clear": np.minimum(record.clear_mw(day) / cap_mw, _MOST_CLEAR_SHARE),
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
    record_days = record.counted_days(day)
    known = {**vars(base.diagnostics), "record_days": record_days}
    if base.status != "issued" or record_days < correction.models[LONG_RECORD].record_days:
        return replace(base, diagnostics=CorrectedDayDiagnostics(**known))

    target = world.day_index == day
    base_mw = np.array([hour.power_mw for hour in base.hours], np.float64)
    cap_mw = world.cap_mw[target]
    share = correction.share(LONG_RECORD, _hourly_inputs(record, weather, day, base_mw))
    corrected_mw = np.clip(base_mw + share * cap_mw, 0.0, cap_mw)
    corrected = np.isfinite(share)
    diagnostics = CorrectedDayDiagnostics(
        **known,
        model=LONG_RECORD,
        uncorrected_hours=int(np.count_nonzero(world.daylight[target] & ~corrected)),
    )
    hours = tuple(
        replace(hour, power_mw=float(power)) if changed else hour
        for hour, power, changed in zip(base.hours, corrected_mw, corrected, strict=True)
    )
    return replace(base, hours=hours, diagnostics=diagnostics)


def open_blend_v5(inputs: MethodInput) -> MethodOutput:
    """`open-blend-v4`, corrected by what other solar plants show where the plant's own record
    is long enough."""
    correction = shared_correction()
    base = open_blend_v4(inputs)
    record = BaseRecord(inputs)
    weather = weather_inputs(record.site, record.world.starts, record.weather)
    days = tuple(_corrected_day(correction, record, weather, day) for day in base.days)
    return MethodOutput(OPEN_BLEND_V5, days)
