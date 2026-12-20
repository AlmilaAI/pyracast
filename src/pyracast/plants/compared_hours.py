from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, localcontext
from itertools import pairwise
from math import fsum, isfinite
from typing import TYPE_CHECKING, Any, overload

from pyracast.plants.intervals import sum_tiled_energy, tile_exact

if TYPE_CHECKING:
    from pyracast.plants.production import NativeProductionDay, NativeSlot


@dataclass(frozen=True, slots=True)
class ComparedHour:
    start: datetime
    end: datetime
    measured_energy_mwh: float | None
    predicted_energy_mwh: float | None
    provisional_production: bool

    @property
    def error_mwh(self) -> float | None:
        actual, forecast = self.measured_energy_mwh, self.predicted_energy_mwh
        return energy_difference(forecast, actual)


_HUNDREDTH = Decimal("0.01")


@overload
def rounded_mwh(value: float | Decimal, *, quantum: Decimal = _HUNDREDTH) -> float: ...


@overload
def rounded_mwh(value: None, *, quantum: Decimal = _HUNDREDTH) -> None: ...


def rounded_mwh(value: float | Decimal | None, *, quantum: Decimal = _HUNDREDTH) -> float | None:
    # Comparison shows, scores and exports energy rounded to the same display quantum.
    if value is None:
        return None
    if not isinstance(value, Decimal):
        if abs(value) >= 1e15:
            return value
        value = Decimal(repr(value))
    rounded = value.quantize(quantum, rounding=ROUND_HALF_UP)
    return float(rounded) if rounded else 0.0


def energy_difference(value: float | None, actual: float | None) -> float | None:
    if value is None or actual is None:
        return None
    return known_energy_difference(value, actual)


def known_energy_difference(value: float, actual: float) -> float:
    return float(Decimal(repr(value)) - Decimal(repr(actual)))


def rounded_mean(values: Sequence[float], *, quantum: Decimal = _HUNDREDTH) -> float | None:
    if not values or any(abs(value) >= 1e15 for value in values):
        return rounded_mwh(finite_mean(values), quantum=quantum)
    with localcontext() as context:
        context.rounding = ROUND_HALF_UP
        mean = sum(Decimal(repr(value)) for value in values) / Decimal(len(values))
        rounded = mean.quantize(quantum)
        return float(rounded) if rounded else 0.0


def rounded_sum(values: Sequence[float], *, quantum: Decimal = _HUNDREDTH) -> float | None:
    if not values or any(abs(value) >= 1e15 for value in values):
        return None
    total = sum((Decimal(repr(value)) for value in values), Decimal(0))
    # Comparison subtracts displayed totals in exact display quanta below 1e13.
    return rounded_mwh(total, quantum=quantum) if abs(total) < Decimal("1e13") else None


def _actual(
    slots: Sequence[NativeSlot], start: datetime, end: datetime
) -> tuple[float | None, bool]:
    group = tile_exact(
        (slot for slot in slots if slot.ends_at > start and slot.starts_at < end), start, end
    )
    if group is None:
        return None, False
    values = []
    provisional = False
    for slot in group:
        value = slot.effective
        if value is None or value["quality"] == "invalid":
            return None, False
        values.append(value["energy_mwh"])
        provisional |= bool(value["provisional"])
    energy = sum_tiled_energy(values)
    return energy, energy is not None and provisional


def _forecast(value: object) -> float | None:
    if isinstance(value, int | float) and not isinstance(value, bool) and isfinite(value):
        return float(value)
    return None


def forecast_interval_values(
    intervals: Sequence[Mapping[str, Any]],
    *,
    resolution_minutes: int = 60,
) -> dict[tuple[datetime, datetime], float | None]:
    expected = timedelta(minutes=resolution_minutes)
    entries = []
    for interval in intervals:
        start = datetime.fromisoformat(interval["start"]).astimezone(UTC)
        end = datetime.fromisoformat(interval["end"]).astimezone(UTC)
        if end - start == expected:
            entries.append((start, end, _forecast(interval.get("energy_mwh"))))
    entries.sort(key=lambda entry: entry[0])
    for (_, previous_end, _), (start, _, _) in pairwise(entries):
        if start < previous_end:
            raise ValueError("Compared forecast intervals overlap.")
    return {(start, end): value for start, end, value in entries}


def hourly_forecast_values(
    intervals: Sequence[Mapping[str, Any]],
) -> dict[tuple[datetime, datetime], float | None]:
    return forecast_interval_values(intervals, resolution_minutes=60)


def compared_hours(
    intervals: Sequence[Mapping[str, Any]],
    production: NativeProductionDay,
    *,
    daylight_only: bool = True,
) -> tuple[ComparedHour, ...]:
    windows = tuple(
        (begin.astimezone(UTC), finish.astimezone(UTC))
        for begin, finish in production.daylight_windows
    )
    slots = tuple(
        replace(
            slot, starts_at=slot.starts_at.astimezone(UTC), ends_at=slot.ends_at.astimezone(UTC)
        )
        for slot in production.slots
    )
    hours = []
    for (start, end), forecast in hourly_forecast_values(intervals).items():
        if not daylight_only or any(begin < end and finish > start for begin, finish in windows):
            actual, provisional = _actual(slots, start, end)
            hours.append(ComparedHour(start, end, actual, forecast, provisional))
    return tuple(hours)


def finite_mean(values: Sequence[float]) -> float | None:
    if not values:
        return None
    try:
        return fsum(values) / len(values)
    except OverflowError:
        largest = max(map(abs, values))
        return largest * (fsum(value / largest for value in values) / len(values))


def hourly_accuracy(
    hours: Iterable[ComparedHour], *, quantum: Decimal = _HUNDREDTH
) -> dict[str, int | float | None]:
    errors = [abs(error) for hour in hours if (error := hour.error_mwh) is not None]
    return {"matched_hours": len(errors), "hourly_mae_mwh": rounded_mean(errors, quantum=quantum)}
