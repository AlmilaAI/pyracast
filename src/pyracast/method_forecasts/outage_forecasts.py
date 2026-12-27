from collections.abc import Sequence
from dataclasses import dataclass

from pyracast.forecast_method.contract import DayForecast, PlantFacts
from pyracast.plants.numerics import PowerInterval
from pyracast.plants.operating_limits import OperatingLimit, affected_power
from pyracast.shared_correction.base_record import InverterAcInService
from pyracast.shared_correction.centre_version import DayPast, DayWeather, WithheldError, apply_day

from .payloads import hourly_power


@dataclass(frozen=True)
class OutageState:
    """Partial losses are already in the plant's DC and inverter AC. Stops apply afterwards."""

    plant: PlantFacts
    inverter_ac: tuple[InverterAcInService, ...] = ()
    limits: tuple[OperatingLimit, ...] = ()


@dataclass(frozen=True)
class OutageForecast:
    day: DayForecast
    intervals: tuple[PowerInterval, ...]


@dataclass(frozen=True)
class Withheld:
    reason: str


def forecast_outage_states(
    past: DayPast, weather: DayWeather, states: Sequence[OutageState]
) -> tuple[OutageForecast | Withheld, ...]:
    answers: list[OutageForecast | Withheld] = []
    for state in states:
        try:
            day = apply_day(past, weather, state.plant, state.inverter_ac)
        except WithheldError as error:
            answers.append(Withheld(str(error)))
            continue
        intervals = affected_power(hourly_power(day), state.limits, normal_limit_mw=None)
        answers.append(OutageForecast(day, intervals))
    return tuple(answers)
