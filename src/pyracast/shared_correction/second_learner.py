"""Trees that read what the mean of the four weather models missed, not what the base missed."""

from collections.abc import Mapping
from dataclasses import dataclass

import numpy as np
import numpy.typing as npt

from pyracast.forecast_method.contract import BoolArray, FloatArray

from .correction_file import SharedCorrection
from .hourly_inputs import WEATHER_MODELS, mean_of_known
from .last_days import OLDEST_NEWEST_MISS_DAYS, LastDays

type Hours = npt.NDArray[np.intp]

SECOND = "second"
SECOND_SHARE = 0.3
# With fewer days of the plant's own readings it did worse, with none far worse than not asked.
LEAST_READ_DAYS = 5
_LEAST_CLEAR = 0.05
_LEAST_CLEAR_OF_RATIO = 0.03
# A plant that gave nothing under weather that gives this much stood; that teaches nothing.
_STOOD = 0.02
_LIT = 0.10
_LEAST_HOURS_OF_MIDDLE = 3
_DIFFUSE_FLOOR_WM2 = 20.0


@dataclass(frozen=True)
class OwnWeeks:
    """From the newest day on which the plant was read producing, by day back and UTC hour."""

    ratio: FloatArray  # reading over clear-sky power
    miss: FloatArray  # reading less the weather models' mean, over clear-sky power

    @classmethod
    def of(cls, last_days: LastDays) -> OwnWeeks | None:
        """None where too few days were read, or the newest is too old."""
        models, clear = last_days.models, last_days.clear
        lit = models >= _LIT
        read = np.where((last_days.read <= _STOOD) & lit, np.nan, last_days.read)
        miss = (read - models) / np.maximum(clear, _LEAST_CLEAR)
        days = np.flatnonzero((lit & np.isfinite(miss)).any(axis=1))
        if len(days) < LEAST_READ_DAYS or days[0] + last_days.lag > OLDEST_NEWEST_MISS_DAYS:
            return None
        ratio = np.divide(
            read, clear, out=np.full(read.shape, np.nan), where=clear > _LEAST_CLEAR_OF_RATIO
        )
        # Counted from the newest reading: asked with the gap in front of it, as when readings come
        # late, it did harm.
        return cls(ratio[days[0] :], miss[days[0] :])

    def inputs(self, hours: Hours) -> dict[str, FloatArray]:
        ratio, miss = self.ratio[:, hours], self.miss[:, hours]
        middle = np.full(len(hours), np.nan)
        enough = np.isfinite(miss).sum(axis=0) >= _LEAST_HOURS_OF_MIDDLE
        middle[enough] = np.nanmedian(miss[:, enough], axis=0)
        whole_days = mean_of_known(self.miss.T)

        def of_the_day(days: FloatArray) -> FloatArray:
            return np.repeat(mean_of_known(days[:, None]), len(hours))

        return {
            "own_ratio_newest": ratio[0],
            "own_ratio_28": mean_of_known(ratio),
            "own_top_28": np.fmax.reduce(ratio, axis=0),
            "models_miss_newest": miss[0],
            "models_miss_5": mean_of_known(miss[:5]),
            "models_miss_28": middle,
            "models_day_miss_5": of_the_day(whole_days[:5]),
            "models_day_miss_28": of_the_day(whole_days),
        }


def second_forecast(
    trees: SharedCorrection,
    weeks: OwnWeeks,
    inputs: Mapping[str, FloatArray],
    hours: Hours,
    light: BoolArray,
    cap_mw: FloatArray,
) -> FloatArray:
    """Shares of the cap; NaN at night and where an input is missing or beyond what was learnt."""
    clear = np.maximum(inputs["clear"], _LEAST_CLEAR)
    powers = {name: inputs[f"{name}_power"] for name in WEATHER_MODELS}
    models = mean_of_known(np.stack(list(powers.values())))
    told = {
        **inputs,
        **weeks.inputs(hours),
        "log_ac": np.log(cap_mw),
        "models_sky": models / clear,
        **{f"{name}_sky": power / clear for name, power in powers.items()},
        **{f"{name}_beam": _beam(inputs, name) for name in WEATHER_MODELS},
    }
    answer = np.full(len(hours), np.nan)
    share = trees.share(SECOND, {name: values[light] for name, values in told.items()})
    answer[light] = np.clip(share * clear[light] + models[light], 0, 1)
    return answer


def _beam(inputs: Mapping[str, FloatArray], name: str) -> FloatArray:
    beam, diffuse = inputs[f"{name}_dni"], inputs[f"{name}_dhi"]
    share: FloatArray = beam / (beam + diffuse + _DIFFUSE_FLOOR_WM2)
    return share
