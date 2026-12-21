from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal, localcontext
from itertools import pairwise
from math import fsum, isfinite
from typing import TYPE_CHECKING, Any

from pyracast.energy import ENERGY_ROUNDING
from pyracast.plants.intervals import require_forecast_interval, tile_exact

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


def rounded_mwh(value: float | Decimal | None, *, quantum: Decimal = _HUNDREDTH) -> float | None:
    if value is None:
        return None
    if isinstance(value, Decimal):
        if not value.is_finite():
            return None
        if abs(value) >= _LARGE_DECIMAL:
            out = float(value)
            return out if isfinite(out) else None
        numeric = value
    else:
        if not isfinite(value):
            return None
        if abs(value) >= 1e15:
            return float(value)
        numeric = Decimal(repr(value))
    exponent = quantum.as_tuple().exponent
    places = -exponent if isinstance(exponent, int) and exponent < 0 else 0
    with localcontext() as context:
        context.prec = max(context.prec, 20 + places)
        rounded = numeric.quantize(quantum, rounding=ENERGY_ROUNDING)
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


def actual_interval_decimal(
    slots: Sequence[NativeSlot], start: datetime, end: datetime
) -> tuple[Decimal | None, bool]:
    group = tile_exact(
        (slot for slot in slots if slot.ends_at > start and slot.starts_at < end), start, end
    )
    if group is None:
        return None, False
    total = Decimal(0)
    provisional = False
    for slot in group:
        value = slot.effective
        if value is None or value["quality"] == "invalid" or value["energy_mwh"] is None:
            return None, False
        total += as_decimal(value["energy_mwh"])
        provisional |= bool(value.get("provisional", False))
    return total, provisional


def _actual(
    slots: Sequence[NativeSlot], start: datetime, end: datetime
) -> tuple[float | None, bool]:
    total, provisional = actual_interval_decimal(slots, start, end)
    return (float(total) if total is not None else None), provisional


def _forecast(value: object) -> float | None:
    if isinstance(value, int | float) and not isinstance(value, bool):
        try:
            numeric = float(value)
        except OverflowError:
            return None
        return numeric if isfinite(numeric) else None
    return None


def decimal_interval_values(
    intervals: object,
    *,
    resolution_minutes: int = 60,
) -> dict[tuple[datetime, datetime], Decimal] | None:
    if not isinstance(intervals, Sequence) or isinstance(intervals, str | bytes):
        return None
    expected = timedelta(minutes=resolution_minutes)
    entries: list[tuple[datetime, datetime, Decimal | None]] = []
    for interval in intervals:
        if not isinstance(interval, Mapping):
            return None
        raw_start, raw_end = interval.get("start"), interval.get("end")
        if not isinstance(raw_start, str) or not isinstance(raw_end, str):
            return None
        try:
            parsed_start = datetime.fromisoformat(raw_start)
            parsed_end = datetime.fromisoformat(raw_end)
        except ValueError:
            return None
        if parsed_start.tzinfo is None or parsed_end.tzinfo is None:
            return None
        start = parsed_start.astimezone(UTC)
        end = parsed_end.astimezone(UTC)
        if end - start == expected:
            raw_energy = _forecast(interval.get("energy_mwh"))
            value = as_decimal(raw_energy) if raw_energy is not None and raw_energy >= 0 else None
            entries.append((start, end, value))
    entries.sort(key=lambda entry: entry[0])
    for (_, previous_end, _), (start, _, _) in pairwise(entries):
        if start < previous_end:
            return None
    return {(start, end): value for start, end, value in entries if value is not None}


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


@dataclass(frozen=True, slots=True)
class _DecimalForecastStep:
    starts_at: datetime
    ends_at: datetime
    energy_mwh: Decimal | None


def _sum_decimal_bucket(
    group: Sequence[_DecimalForecastStep], start: datetime, end: datetime
) -> Decimal | None:
    tiled = tile_exact(group, start, end)
    if tiled is None:
        return None
    total = Decimal(0)
    for item in tiled:
        if item.energy_mwh is None:
            return None
        total += item.energy_mwh
    return total


def aggregate_decimal_intervals(
    values: Mapping[tuple[datetime, datetime], Decimal | None],
    source_minutes: int,
    target_minutes: int,
) -> dict[tuple[datetime, datetime], Decimal | None]:
    if source_minutes == target_minutes:
        return dict(values)
    step = timedelta(minutes=target_minutes)
    buckets: dict[tuple[datetime, datetime], list[_DecimalForecastStep]] = {}
    for (start, end), energy in values.items():
        bucket_start = start.replace(
            minute=(start.minute // target_minutes) * target_minutes,
            second=0,
            microsecond=0,
        )
        bucket_end = bucket_start + step
        buckets.setdefault((bucket_start, bucket_end), []).append(
            _DecimalForecastStep(start, end, energy)
        )
    return {
        bounds: _sum_decimal_bucket(group, bounds[0], bounds[1])
        for bounds, group in buckets.items()
    }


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
