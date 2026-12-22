from dataclasses import dataclass
from datetime import date
from typing import Literal

from pyracast.forecast_method.contract import DayDiagnostics, DayForecast, HourForecast, Member


@dataclass(frozen=True)
class RefusedDay:
    """A day the method computed and the product withholds: the plant's facts contradict it."""

    day: date
    members_used: tuple[Member, ...]
    diagnostics: DayDiagnostics
    status: Literal["facts_incomplete"] = "facts_incomplete"
    hours: tuple[HourForecast, ...] = ()


type ComputedDay = DayForecast | RefusedDay
