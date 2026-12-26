import numpy as np

from pyracast.openmeteo.light import light_refusals, log_refusal
from pyracast.openmeteo.series import ModelSeries, Variable

from .rows import SeriesMismatchError


def check_light(series: ModelSeries) -> None:
    def values(*fields: Variable) -> np.ndarray:
        return np.array(
            [[hour.values[field] for hour in series.hours] for field in fields], dtype=float
        )

    reason = str(
        light_refusals(
            values(Variable.SHORTWAVE_RADIATION)[0],
            np.array([int(hour.start.timestamp()) for hour in series.hours]),
            np.array(series.cell.latitude),
            np.array(series.cell.longitude),
            other_light=values(Variable.DIRECT_NORMAL_IRRADIANCE, Variable.DIFFUSE_RADIATION),
            clouds=values(*(field for field in Variable if field.unit == "%")),
        )
    )
    if reason:
        log_refusal(series.model, (series.run or series.window.start).isoformat(), 1, reason)
        raise SeriesMismatchError(reason)
