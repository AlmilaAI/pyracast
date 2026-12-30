"""How far the forecast of a plant whose readings are old leans to its usual level of the year."""

from collections.abc import Collection
from dataclasses import dataclass
from datetime import date, datetime

import numpy as np

from pyracast.forecast_method.levels import METER_LAG_DAYS
from pyracast.forecast_method.open_blend import _utc_second

from .base_record import BaseRecord

LEAST_RECORD_DAYS = 180
HALF_WAY_DAYS = 30


@dataclass(frozen=True)
class OldReadings:
    last_read: date
    days: int  # since then, until the last day that the forecast could have known
    share: float  # of the forecast at the level of the year


def share_of_the_year(days: int) -> float:
    return float(1 - 2 ** (-days / HALF_WAY_DAYS))


def old_readings(
    record: BaseRecord,
    day: date,
    last_readable: date,
    unlearnt_hours: Collection[datetime] = (),
    lag: int = METER_LAG_DAYS,
) -> OldReadings | None:
    """None where the readings are as new as they can be, or the record is too short to know a
    level of the year. The hours not learnt from, such as those of an outage, were read too: a
    plant that is read every night never leans."""
    return at_age(last_reading(record, day, unlearnt_hours, lag=lag), last_readable)


def last_reading(
    record: BaseRecord,
    day: date,
    unlearnt_hours: Collection[datetime],
    lag: int = METER_LAG_DAYS,
) -> date | None:
    world = record.world
    index = world.days.index(day)
    if record.base.record_days(index) < LEAST_RECORD_DAYS:
        return None
    known = world.day_index <= index - lag
    unlearnt = np.isin(
        world.starts, np.array([_utc_second(hour) for hour in unlearnt_hours], "datetime64[s]")
    )
    read = known & world.daylight & (np.isfinite(world.meter_mwh) | unlearnt)
    return world.days[int(world.day_index[read].max())]


def at_age(last_read: date | None, last_readable: date) -> OldReadings | None:
    if last_read is None:
        return None
    days = (last_readable - last_read).days
    return OldReadings(last_read, days, share_of_the_year(days)) if days > 0 else None
