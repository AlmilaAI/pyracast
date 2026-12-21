from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal, localcontext
from itertools import pairwise
from math import fsum, isfinite
from typing import TYPE_CHECKING, Any, overload

from pyracast.energy import ENERGY_ROUNDING
from pyracast.plants.intervals import require_forecast_interval, sum_tiled_energy, tile_exact

if TYPE_CHECKING:
    from pyracast.plants.production import NativeProductionDay, NativeSlot


@dataclass(frozen=True, slots=True)
class ComparedHour:
    start: datetime
    end: datetime
    measured_energy_mwh: float | None
    predicted_energy_mwh: float | None
    provisional_production: bool
    scored: bool = True

    @property
    def exact_error_mwh(self) -> Decimal | None:
        if not self.scored:
            return None
        actual, forecast = self.measured_energy_mwh, self.predicted_energy_mwh
        if actual is None or forecast is None:
            return None
        return as_decimal(forecast) - as_decimal(actual)

    @property
    def error_mwh(self) -> float | None:
        exact = self.exact_error_mwh
        return float(exact) if exact is not None else None

    @property
    def exact_power_error_mw(self) -> Decimal | None:
        error = self.exact_error_mwh
        if error is None:
            return None
        duration = self.end - self.start
        if duration == timedelta(hours=1):
            return error
        return error * Decimal(3600) / Decimal(int(duration.total_seconds()))

    @property
    def power_error_mw(self) -> float | None:
        exact = self.exact_power_error_mw
        return float(exact) if exact is not None else None


@dataclass(frozen=True, slots=True)
class DisplayedComparedHour:
    start: datetime
    end: datetime
    measured_energy_mwh: float | None
    predicted_energy_mwh: float | None
    error_mwh: float | None
    provisional_production: bool
    scored: bool = True


_HUNDREDTH = Decimal("0.01")
_LARGE_DECIMAL = Decimal("1e15")


def as_decimal(value: float | Decimal) -> Decimal:
    return value if isinstance(value, Decimal) else Decimal(repr(value))


def _is_large(value: float | Decimal) -> bool:
    return abs(value) >= _LARGE_DECIMAL if isinstance(value, Decimal) else abs(value) >= 1e15


@overload
def rounded_mwh(value: float | Decimal, *, quantum: Decimal = _HUNDREDTH) -> float: ...


@overload
def rounded_mwh(value: None, *, quantum: Decimal = _HUNDREDTH) -> None: ...


def rounded_mwh(value: float | Decimal | None, *, quantum: Decimal = _HUNDREDTH) -> float | None:
    if value is None:
        return None
    if not isinstance(value, Decimal):
        if abs(value) >= 1e15:
            return value
        value = Decimal(repr(value))
    elif abs(value) >= _LARGE_DECIMAL:
        return float(value)
    rounded = value.quantize(quantum, rounding=ENERGY_ROUNDING)
    return float(rounded) if rounded else 0.0


def display_compared_hour(hour: ComparedHour, *, quantum: Decimal) -> DisplayedComparedHour:
    return DisplayedComparedHour(
        start=hour.start,
        end=hour.end,
        measured_energy_mwh=rounded_mwh(hour.measured_energy_mwh, quantum=quantum),
        predicted_energy_mwh=rounded_mwh(hour.predicted_energy_mwh, quantum=quantum),
        error_mwh=rounded_mwh(hour.exact_error_mwh, quantum=quantum),
        provisional_production=hour.provisional_production,
        scored=hour.scored,
    )


def energy_difference(
    value: float | Decimal | None, actual: float | Decimal | None
) -> float | None:
    if value is None or actual is None:
        return None
    return known_energy_difference(value, actual)


def known_energy_difference(value: float | Decimal, actual: float | Decimal) -> float:
    return float(as_decimal(value) - as_decimal(actual))


def rounded_mean(
    values: Sequence[float | Decimal], *, quantum: Decimal = _HUNDREDTH
) -> float | None:
    if not values or any(_is_large(value) for value in values):
        return rounded_mwh(finite_mean([float(value) for value in values]), quantum=quantum)
    with localcontext() as context:
        context.rounding = ENERGY_ROUNDING
        mean = sum((as_decimal(value) for value in values), Decimal(0)) / Decimal(len(values))
        rounded = mean.quantize(quantum)
        return float(rounded) if rounded else 0.0


def rounded_sum(
    values: Sequence[float | Decimal], *, quantum: Decimal = _HUNDREDTH
) -> float | None:
    if not values or any(_is_large(value) for value in values):
        return None
    total = sum((as_decimal(value) for value in values), Decimal(0))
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
    return sum_tiled_energy(values), provisional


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


@dataclass(frozen=True, slots=True)
class _ForecastStep:
    starts_at: datetime
    ends_at: datetime
    energy_mwh: float | None


def _sum_forecast_bucket(
    group: Sequence[_ForecastStep], start: datetime, end: datetime
) -> float | None:
    tiled = tile_exact(group, start, end)
    if tiled is None:
        return None
    energies: list[float] = []
    for item in tiled:
        if item.energy_mwh is None:
            return None
        energies.append(item.energy_mwh)
    total = fsum(energies)
    return total if isfinite(total) else None


def _aggregate_forecast(
    values: Mapping[tuple[datetime, datetime], float | None],
    source_minutes: int,
    target_minutes: int,
) -> dict[tuple[datetime, datetime], float | None]:
    if source_minutes == target_minutes:
        return dict(values)
    step = timedelta(minutes=target_minutes)
    buckets: dict[tuple[datetime, datetime], list[_ForecastStep]] = {}
    for (start, end), energy in values.items():
        bucket_start = start.replace(
            minute=(start.minute // target_minutes) * target_minutes,
            second=0,
            microsecond=0,
        )
        bucket_end = bucket_start + step
        buckets.setdefault((bucket_start, bucket_end), []).append(_ForecastStep(start, end, energy))
    return {
        bounds: _sum_forecast_bucket(group, bounds[0], bounds[1])
        for bounds, group in buckets.items()
    }


def common_interval_minutes(forecast_minutes: int, slots: Sequence[NativeSlot]) -> int:
    if forecast_minutes != 15:
        return 60
    durations = {slot.ends_at - slot.starts_at for slot in slots if slot.effective is not None}
    return 15 if durations == {timedelta(minutes=15)} else 60


def _overlaps_span(
    start: datetime, end: datetime, spans: Sequence[tuple[datetime, datetime | None]]
) -> bool:
    return any(s_start < end and (s_end is None or s_end > start) for s_start, s_end in spans)


def compared_hours(
    intervals: Sequence[Mapping[str, Any]],
    production: NativeProductionDay,
    *,
    daylight_only: bool = True,
    resolution_minutes: int = 60,
    target_minutes: int | None = None,
    excluded_spans: Sequence[tuple[datetime, datetime | None]] = (),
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
    normalized_spans = tuple(
        (s_start.astimezone(UTC), s_end.astimezone(UTC) if s_end is not None else None)
        for s_start, s_end in excluded_spans
    )
    values = forecast_interval_values(intervals, resolution_minutes=resolution_minutes)
    target = common_interval_minutes(resolution_minutes, slots)
    if target_minutes is not None:
        target = max(target, require_forecast_interval(target_minutes))
    aggregated = _aggregate_forecast(values, resolution_minutes, target)
    hours = []
    for (start, end), forecast in aggregated.items():
        if not daylight_only or any(begin < end and finish > start for begin, finish in windows):
            actual, provisional = _actual(slots, start, end)
            scored = not _overlaps_span(start, end, normalized_spans) if normalized_spans else True
            hours.append(ComparedHour(start, end, actual, forecast, provisional, scored=scored))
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
    errors = [abs(error) for hour in hours if (error := hour.exact_power_error_mw) is not None]
    return {
        "matched_intervals": len(errors),
        "interval_mae_mw": rounded_mean(errors, quantum=quantum),
    }
