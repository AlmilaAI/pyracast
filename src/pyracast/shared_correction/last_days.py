"""What a base missed at the plant hour by hour over its last days, as decision trees read it."""

from dataclasses import dataclass

import numpy as np
import numpy.typing as npt

from pyracast.forecast_method.blend import MIN_MEMBERS
from pyracast.forecast_method.contract import BoolArray, FloatArray
from pyracast.forecast_method.levels import METER_LAG_DAYS

from .base_record import BaseRecord
from .centre_light import DAY_HOURS
from .hourly_inputs import WEATHER_MODELS, mean_of_known

DAYS = 28
# Trees told of an older newest miss, or of none, did worse than those that never read the days.
OLDEST_NEWEST_MISS_DAYS = 16
_SINGLE_DAYS = 5
_HALF_LIVES_DAYS = (1, 3, 10)
_MOST_METER_SHARE = 1.05
_MOST_SKY = 1.6
_ALIKE_SKY = 0.15
_LEAST_CLEAR_OF_RATIO = 0.03
_LEAST_CLEAR = 0.05


@dataclass(frozen=True)
class LastDays:
    """Shares of the cap by day, from the newest that may have readings back, and by UTC hour. At
    night each but `models` is zero; NaN is a gap, as are the days before the record."""

    read: FloatArray
    expected: FloatArray
    clear: FloatArray  # power under a clear sky
    models: FloatArray  # mean of the weather models, each at the level of its day; NaN at night
    missed_by_day: BoolArray  # whether a miss is known at any daylight hour
    lag: int  # days from the newest until the day of the forecast

    @classmethod
    def before(
        cls, record: BaseRecord, day: int, past_mw: FloatArray, lag: int = METER_LAG_DAYS
    ) -> LastDays:
        """`past_mw` is what the base gave for those days."""
        world = record.world
        read, expected, clear, models = np.full((4, DAYS, DAY_HOURS), np.nan)
        missed = np.zeros(DAYS, np.bool_)
        newest = day - lag
        for back in range(min(DAYS, newest + 1)):
            held = newest - back
            here = world.day_index == held
            hours, light, cap_mw = record.utc_hours(held), world.daylight[here], world.cap_mw[here]
            read_there = np.minimum(world.meter_mwh[here] / cap_mw, _MOST_METER_SHARE)
            expected_there = past_mw[here] / cap_mw
            read[back, hours] = np.where(light, read_there, 0)
            expected[back, hours] = np.where(light, expected_there, 0)
            known = len(record.base.levelled(held)) >= MIN_MEMBERS
            clear_there = record.base.clear_mw(held) / cap_mw if known else np.nan
            clear[back, hours] = np.where(light, clear_there, 0)
            models[back, hours] = np.where(light, _models_share(record, held), np.nan)
            missed[back] = (light & np.isfinite(read_there - expected_there)).any()
        return cls(read, expected, clear, models, missed, lag)

    @property
    def fresh(self) -> bool:
        """Whether the newest known miss is young enough to be learnt from."""
        return bool(self.missed_by_day[: OLDEST_NEWEST_MISS_DAYS - self.lag + 1].any())

    def inputs(
        self, hours: npt.NDArray[np.intp], base: FloatArray, clear: FloatArray
    ) -> dict[str, FloatArray]:
        """For the day's hours, with its own base and clear-sky power as shares of the cap."""
        read, expected, full = (grid[:, hours] for grid in (self.read, self.expected, self.clear))
        miss = read - expected
        ratio = np.divide(
            read, full, out=np.full(read.shape, np.nan), where=full > _LEAST_CLEAR_OF_RATIO
        )
        # A gap counts as no miss here.
        whole_days = np.nansum(self.read - self.expected, axis=1) / DAY_HOURS

        full = np.maximum(full, _LEAST_CLEAR)
        miss_of_clear, sky = miss / full, np.clip(expected / full, 0, _MOST_SKY)
        sky_now = np.clip(base / np.maximum(clear, _LEAST_CLEAR), 0, _MOST_SKY)
        out = {
            "miss_7": mean_of_known(miss[:7]),
            "miss_28": mean_of_known(miss),
            "ratio_2": ratio[0],
            "ratio_28": mean_of_known(ratio),
            "top_28": np.fmax.reduce(ratio, axis=0),
            **{
                f"day_miss_{days}": np.full(len(hours), whole_days[:span].mean())
                for days, span in ((2, 1), (7, 7), (28, DAYS))
            },
            "sky_now": sky_now,
        }
        # The fits know the newest day by the lag that they were learnt with.
        for back in range(_SINGLE_DAYS):
            out[f"miss_d{back + METER_LAG_DAYS}"] = miss_of_clear[back]
            out[f"sky_d{back + METER_LAG_DAYS}"] = sky[back]

        known, missed = np.isfinite(miss_of_clear), np.nan_to_num(miss_of_clear)
        alike = np.exp(-(((np.nan_to_num(sky) - sky_now) / _ALIKE_SKY) ** 2))
        for half_life in _HALF_LIVES_DAYS:
            faded = 0.5 ** (np.arange(DAYS) / half_life)[:, None] * known
            for name, weight in (("", faded), ("_like", faded * alike)):
                seen = weight.sum(axis=0)
                usual = (weight * missed).sum(axis=0) / np.maximum(seen, 1e-6)
                out[f"seen{name}_{half_life}"] = seen
                # Drawn towards zero as if half a day more had been exact.
                out[f"faded{name}_{half_life}"] = usual * seen / (seen + 0.5)
        return out


def _models_share(record: BaseRecord, day: int) -> FloatArray:
    levels = record.base.levels_for(day, tuple(WEATHER_MODELS.values()))
    if not levels:
        return np.full(int((record.world.day_index == day).sum()), np.nan)
    given = [record.power_share(member, day, level) for member, level in levels.items()]
    return mean_of_known(np.stack(given))
