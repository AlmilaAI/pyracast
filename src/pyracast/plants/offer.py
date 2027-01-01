from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any, TypedDict

from pyracast.energy import ENERGY_ROUNDING
from pyracast.epias import TIMEZONE
from pyracast.plants.compared_hours import aggregate_decimal_intervals, decimal_interval_values
from pyracast.plants.models import Plant

TICK = Decimal("0.01")
LOT = Decimal("0.1")


class HourlyOffer(TypedDict):
    upload: bool
    grid_unknown: bool
    minimum: float
    levels: list[float]
    lots: list[list[int]]


@dataclass(frozen=True, slots=True)
class SaleCurve:
    minimum: Decimal
    levels: tuple[Decimal, ...]

    def matched(self, mwh: Decimal, price: Decimal) -> Decimal:
        return mwh if price >= self.minimum else Decimal(0)

    def row(self, mwh: Decimal) -> list[int]:
        lots = -int(mwh.quantize(LOT, rounding=ENERGY_ROUNDING) / LOT)
        return [lots if price >= self.minimum else 0 for price in self.levels]

    def offer(
        self,
        day: date,
        result: Mapping[str, Any],
        *,
        upload: bool = False,
        grid_unknown: bool = False,
    ) -> HourlyOffer | None:
        minutes = result["resolution_minutes"]
        intervals = decimal_interval_values(result["intervals"], resolution_minutes=minutes)
        daylight = result["daylight"]
        if not intervals or daylight.get("energy_mwh") is None or not daylight.get("windows"):
            return None
        hours = aggregate_decimal_intervals(intervals, minutes, 60)
        start = datetime.combine(day, datetime.min.time(), TIMEZONE)
        lots = []
        for _ in range(24):
            end = start + timedelta(hours=1)
            energy = hours.get((start, end))
            if energy is None:
                return None
            lots.append(self.row(energy))
            start = end
        return HourlyOffer(
            upload=upload,
            grid_unknown=grid_unknown,
            minimum=float(self.minimum),
            levels=list(map(float, self.levels)),
            lots=lots,
        )


@dataclass(frozen=True, slots=True)
class Sale:
    curve: SaleCurve
    prices: Mapping[datetime, Decimal]
    aggregated: bool
    grid_unknown: bool


type SalesReader = Callable[
    [Plant, Collection[date], datetime, Collection[date]], Mapping[date, Sale]
]
