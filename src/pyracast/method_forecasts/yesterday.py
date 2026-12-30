"""Whether the forecast of today may learn from the readings of yesterday, as a whole day or not."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from enum import StrEnum
from typing import cast

import numpy as np

from pyracast.epias import TIMEZONE
from pyracast.forecast_method.contract import FloatArray
from pyracast.plants import present_version
from pyracast.plants.capacity import capacity_rows
from pyracast.shared_correction.centre_light import DAY_HOURS
from pyracast.shared_correction.centre_version import OPEN_BLEND_V7, DayPast, WithheldError
from pyracast.shared_correction.last_days import LastDays

from .calculation import shared_fit_applies
from .clock_evidence import excluded_starts
from .gate import slot_day
from .inputs import Prepared, PreparedCall, WeatherSite

# Shares of the AC power of the hour.
_COUNTED_CLEAR = 0.05
_NOTHING = 0.002 + 1e-9  # with the rounding of a share that is exactly that
_CLEAR_OF_A_ZERO = 0.10
_FORECAST_OF_A_ZERO = 0.05


class Refusal(StrEnum):
    MISSING = "missing"
    INCOMPLETE = "incomplete"
    ZERO = "zero"
    CLOCK = "clock"
    NO_FORECAST = "no_forecast"
    # The correction itself had no answer for today, or a fault stopped it.
    WITHHELD = "withheld"
    FAILED = "failed"


class YesterdayRefusedError(WithheldError):
    def __init__(self, why: Refusal) -> None:
        super().__init__(f"yesterday_{why}")
        self.why = why


@dataclass(frozen=True)
class Yesterday:
    """What a round of today recorded about the day before."""

    day: date
    why: Refusal | None = None

    def record(self) -> dict[str, object]:
        return {
            "day": self.day.isoformat(),
            "used": self.why is None,
            "why": self.why and self.why.value,
        }


def may_teach(site: WeatherSite, day: date, now: datetime) -> date | None:
    """Yesterday, for a round that renews the forecast of the day it runs on."""
    zone = site.plant.timezone
    if (
        present_version.PRESENT_VERSION != OPEN_BLEND_V7
        or zone != TIMEZONE.key
        or day != slot_day(now, zone)
        or not shared_fit_applies(capacity_rows(site.capacity), day)
    ):
        return None
    return day - timedelta(days=1)


def teaches(site: WeatherSite, day: date, now: datetime) -> date | None:
    return may_teach(site, day, now) if present_version.TODAY_KNOWS_YESTERDAY else None


def unreadable(prepared: PreparedCall) -> Refusal | None:
    """What the readings say by themselves, before any forecast is calculated."""
    if not prepared.filed:
        return Refusal.MISSING
    if not excluded_starts(prepared.manifest).isdisjoint(prepared.filed):
        return Refusal.CLOCK
    return None


def _refusal(last_days: LastDays, filed: FloatArray) -> Refusal | None:
    """Of the newest of the last days, by UTC hour; `filed` in shares of the cap, NaN for a gap."""
    forecast, clear = last_days.expected[0], last_days.clear[0]
    if np.isnan(forecast + clear).any():
        return Refusal.NO_FORECAST
    if np.isnan(filed[clear >= _COUNTED_CLEAR]).any():
        return Refusal.INCOMPLETE
    stood = (filed <= _NOTHING) & (clear >= _CLEAR_OF_A_ZERO) & (forecast >= _FORECAST_OF_A_ZERO)
    return Refusal.ZERO if stood.any() else None


def _filed_shares(prepared: Prepared, day: date) -> FloatArray:
    record = prepared.record_for(day)
    world, index = record.world, record.world.days.index(day) - 1
    here = world.day_index == index
    mwh = {
        np.datetime64(hour.replace(tzinfo=None), "s"): energy
        for hour, energy in (prepared.filed or {}).items()
    }
    shares = np.full(DAY_HOURS, np.nan)
    shares[record.utc_hours(index)] = [
        mwh.get(start, np.nan) for start in world.starts[here]
    ] / world.cap_mw[here]
    return shares


def judgement(prepared: Prepared, day: date) -> Callable[[DayPast], None] | None:
    """Refuses a past that rests on yesterday; None where the prepared readings do not ask for it,
    as those of a recorded issue, which was judged when it was made."""
    if prepared.filed is None:
        return None

    def accept(past: DayPast) -> None:
        last_days = cast(LastDays, past.last_days)  # `may_teach` asks no version without them
        if why := _refusal(last_days, _filed_shares(prepared, day)):
            raise YesterdayRefusedError(why)

    return accept
