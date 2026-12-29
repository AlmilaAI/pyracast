from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal, localcontext
from typing import Any, Final, Literal

from pyracast.energy import ENERGY_ROUNDING

type MeterSource = Literal["settlement", "provisional", "unmetered"]
type AdoptionClassification = Literal[
    "contaminated",
    "insufficient_data",
    "converging",
    "independent",
    "inconclusive",
]

WINDOWS: Final[tuple[tuple[int, int], ...]] = (
    (7, 4),
    (14, 7),
    (30, 15),
)

MIN_DAY_HOURS: Final[int] = 6
MIN_DAY_COVERAGE_PERCENT: Final[Decimal] = Decimal("70")
MIN_DAY_INFORMATIVE_HOURS: Final[int] = 4
INFORMATIVE_CAPACITY_SHARE: Final[Decimal] = Decimal("0.05")

TIGHT_BAND_FLOOR_MWH: Final[Decimal] = Decimal("0.001")
TIGHT_BAND_CAPACITY_SHARE: Final[Decimal] = Decimal("0.005")

NEAR_COPY_MIN_INFORMATIVE_HOURS: Final[int] = 6
NEAR_COPY_MIN_TIGHT_SHARE: Final[Decimal] = Decimal("0.95")
NEAR_COPY_MAX_NMAE: Final[Decimal] = Decimal("0.003")

MIN_WINDOW_DAYS: Final[int] = 3
MIN_WINDOW_HOURS: Final[int] = 18
MIN_HALF_DAYS: Final[int] = 2
MIN_HALF_HOURS: Final[int] = 12

CONVERGING_MIN_IMPROVEMENT: Final[Decimal] = Decimal("0.25")
CONVERGING_MIN_NMAE_DROP: Final[Decimal] = Decimal("0.005")
CONVERGING_MIN_TIGHT_GAIN_PP: Final[Decimal] = Decimal("15")

INDEPENDENT_MAX_INFORMATIVE_TIGHT_SHARE: Final[Decimal] = Decimal("0.50")
INDEPENDENT_MIN_NMAE: Final[Decimal] = Decimal("0.015")

_MAE_QUANTUM: Final[Decimal] = Decimal("0.001")
_NMAE_QUANTUM: Final[Decimal] = Decimal("0.0001")
_PERCENT_QUANTUM: Final[Decimal] = Decimal("0.01")
_HUNDRED: Final[Decimal] = Decimal("100")


@dataclass(frozen=True, slots=True)
class AdoptionHour:
    start: datetime
    plan_mwh: Decimal
    forecast_mwh: Decimal
    meter_source: MeterSource


@dataclass(frozen=True, slots=True)
class AdoptionDayInput:
    day: date
    capacity_mwh: Decimal | None
    capacity_is_dc_fallback: bool
    total_daylight_hours: int
    hours: tuple[AdoptionHour, ...]
    exact_morning_match: bool = False
    exact_other_prefiling_match: bool = False
    excluded_reason: str | None = None


@dataclass(frozen=True, slots=True)
class MeterHoursSummary:
    settlement: int
    provisional: int
    unmetered: int

    def as_dict(self) -> dict[str, int]:
        return {
            "settlement": self.settlement,
            "provisional": self.provisional,
            "unmetered": self.unmetered,
        }


@dataclass(frozen=True, slots=True)
class ConvergenceTrend:
    prior_mae_mwh: float
    recent_mae_mwh: float
    delta_mae_mwh: float
    normalized_improvement_percent: float | None

    def as_dict(self) -> dict[str, float | None]:
        return {
            "prior_mae_mwh": self.prior_mae_mwh,
            "recent_mae_mwh": self.recent_mae_mwh,
            "delta_mae_mwh": self.delta_mae_mwh,
            "normalized_improvement_percent": self.normalized_improvement_percent,
        }


@dataclass(frozen=True, slots=True)
class WindowAdoption:
    window_days: int
    first_day: date
    last_day: date
    eligible_days: int
    paired_hours: int
    informative_hours: int
    mae_mwh: float | None
    normalized_mae: float | None
    tight_band_percent: float | None
    informative_tight_band_percent: float | None
    meter_hours: MeterHoursSummary
    trend: ConvergenceTrend | None
    exact_morning_match_days: int
    exact_other_prefiling_match_days: int
    near_copy_days: int
    possible_contamination: bool
    independent_baseline_usable: bool
    classification: AdoptionClassification
    excluded_days: dict[str, int]
    capacity_fallback_days: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "first_day": self.first_day.isoformat(),
            "last_day": self.last_day.isoformat(),
            "eligible_days": self.eligible_days,
            "paired_hours": self.paired_hours,
            "informative_hours": self.informative_hours,
            "mae_mwh": self.mae_mwh,
            "normalized_mae": self.normalized_mae,
            "tight_band_percent": self.tight_band_percent,
            "informative_tight_band_percent": self.informative_tight_band_percent,
            "meter_hours": self.meter_hours.as_dict(),
            "trend": None if self.trend is None else self.trend.as_dict(),
            "exact_morning_match_days": self.exact_morning_match_days,
            "exact_other_prefiling_match_days": self.exact_other_prefiling_match_days,
            "near_copy_days": self.near_copy_days,
            "possible_contamination": self.possible_contamination,
            "independent_baseline_usable": self.independent_baseline_usable,
            "classification": self.classification,
            "excluded_days": dict(sorted(self.excluded_days.items())),
            "capacity_fallback_days": self.capacity_fallback_days,
        }


@dataclass(frozen=True, slots=True)
class _EvaluatedDay:
    day: date
    paired_hours: int
    informative_hours: int
    error_sum_mwh: Decimal
    norm_error_sum: Decimal
    tight_hours: int
    informative_tight_hours: int
    settlement_hours: int
    provisional_hours: int
    unmetered_hours: int
    exact_morning_match: bool
    exact_other_prefiling_match: bool
    near_copy: bool
    capacity_is_dc_fallback: bool


@dataclass(frozen=True, slots=True)
class _HalfStats:
    days: int
    paired_hours: int
    mae: Decimal
    nmae: Decimal
    informative_tight_percent: Decimal


def _round(value: Decimal, quantum: Decimal) -> float:
    with localcontext() as ctx:
        ctx.prec = max(ctx.prec, 28)
        rounded = value.quantize(quantum, rounding=ENERGY_ROUNDING)
    return float(rounded) if rounded else 0.0


def _evaluate_day(item: AdoptionDayInput) -> _EvaluatedDay | str:
    if item.excluded_reason is not None:
        return item.excluded_reason
    capacity = item.capacity_mwh
    if capacity is None or not capacity.is_finite() or capacity <= 0:
        return "missing_capacity"
    paired = len(item.hours)
    if paired < MIN_DAY_HOURS:
        return "low_hour_coverage"
    if (
        item.total_daylight_hours > 0
        and Decimal(paired) * _HUNDRED
        < Decimal(item.total_daylight_hours) * MIN_DAY_COVERAGE_PERCENT
    ):
        return "low_hour_coverage"

    informative_floor = INFORMATIVE_CAPACITY_SHARE * capacity
    tight_band = max(TIGHT_BAND_FLOOR_MWH, TIGHT_BAND_CAPACITY_SHARE * capacity)

    error_sum = Decimal(0)
    norm_error_sum = Decimal(0)
    tight_hours = 0
    informative_hours = 0
    informative_tight_hours = 0
    settlement_hours = 0
    provisional_hours = 0
    unmetered_hours = 0

    for hour in item.hours:
        error = abs(hour.plan_mwh - hour.forecast_mwh)
        error_sum += error
        norm_error_sum += error / capacity
        in_tight = error <= tight_band
        if in_tight:
            tight_hours += 1
        if max(hour.plan_mwh, hour.forecast_mwh) >= informative_floor:
            informative_hours += 1
            if in_tight:
                informative_tight_hours += 1
        if hour.meter_source == "settlement":
            settlement_hours += 1
        elif hour.meter_source == "provisional":
            provisional_hours += 1
        else:
            unmetered_hours += 1

    if informative_hours < MIN_DAY_INFORMATIVE_HOURS:
        return "low_generation"

    day_nmae = norm_error_sum / Decimal(paired)
    informative_tight_share = Decimal(informative_tight_hours) / Decimal(informative_hours)
    near_copy = (
        informative_hours >= NEAR_COPY_MIN_INFORMATIVE_HOURS
        and informative_tight_share >= NEAR_COPY_MIN_TIGHT_SHARE
        and day_nmae <= NEAR_COPY_MAX_NMAE
    )
    return _EvaluatedDay(
        day=item.day,
        paired_hours=paired,
        informative_hours=informative_hours,
        error_sum_mwh=error_sum,
        norm_error_sum=norm_error_sum,
        tight_hours=tight_hours,
        informative_tight_hours=informative_tight_hours,
        settlement_hours=settlement_hours,
        provisional_hours=provisional_hours,
        unmetered_hours=unmetered_hours,
        exact_morning_match=item.exact_morning_match,
        exact_other_prefiling_match=not item.exact_morning_match
        and item.exact_other_prefiling_match,
        near_copy=near_copy,
        capacity_is_dc_fallback=item.capacity_is_dc_fallback,
    )


def _half_stats(days: Sequence[_EvaluatedDay]) -> _HalfStats | None:
    paired = sum(day.paired_hours for day in days)
    if len(days) < MIN_HALF_DAYS or paired < MIN_HALF_HOURS:
        return None
    informative = sum(day.informative_hours for day in days)
    info_tight = sum(day.informative_tight_hours for day in days)
    return _HalfStats(
        days=len(days),
        paired_hours=paired,
        mae=sum((day.error_sum_mwh for day in days), Decimal(0)) / Decimal(paired),
        nmae=sum((day.norm_error_sum for day in days), Decimal(0)) / Decimal(paired),
        informative_tight_percent=Decimal(info_tight) * _HUNDRED / Decimal(informative),
    )


def score_window(
    day_inputs: Sequence[AdoptionDayInput],
    *,
    last_day: date,
    window_days: int,
    prior_days_count: int,
) -> WindowAdoption:
    first_day = last_day - timedelta(days=window_days - 1)
    prior_end = first_day + timedelta(days=prior_days_count - 1)
    by_day = {item.day: item for item in day_inputs if first_day <= item.day <= last_day}

    evaluated: list[_EvaluatedDay] = []
    excluded: Counter[str] = Counter()
    for offset in range(window_days):
        day = first_day + timedelta(days=offset)
        item = by_day.get(day)
        if item is None:
            excluded["missing_day"] += 1
            continue
        outcome = _evaluate_day(item)
        if isinstance(outcome, str):
            excluded[outcome] += 1
        else:
            evaluated.append(outcome)

    eligible_days = len(evaluated)
    paired_hours = sum(day.paired_hours for day in evaluated)
    informative_hours = sum(day.informative_hours for day in evaluated)
    exact_morning_days = sum(1 for day in evaluated if day.exact_morning_match)
    exact_other_days = sum(1 for day in evaluated if day.exact_other_prefiling_match)
    near_copy_days = sum(1 for day in evaluated if day.near_copy)
    capacity_fallback_days = sum(1 for day in evaluated if day.capacity_is_dc_fallback)
    meter_hours = MeterHoursSummary(
        settlement=sum(day.settlement_hours for day in evaluated),
        provisional=sum(day.provisional_hours for day in evaluated),
        unmetered=sum(day.unmetered_hours for day in evaluated),
    )

    mae_dec: Decimal | None = None
    nmae_dec: Decimal | None = None
    tight_pct_dec: Decimal | None = None
    info_tight_share: Decimal | None = None
    if paired_hours > 0:
        mae_dec = sum((day.error_sum_mwh for day in evaluated), Decimal(0)) / Decimal(paired_hours)
        nmae_dec = sum((day.norm_error_sum for day in evaluated), Decimal(0)) / Decimal(
            paired_hours
        )
        tight_pct_dec = (
            Decimal(sum(day.tight_hours for day in evaluated)) * _HUNDRED / Decimal(paired_hours)
        )
    if informative_hours > 0:
        info_tight_share = Decimal(sum(day.informative_tight_hours for day in evaluated)) / Decimal(
            informative_hours
        )

    prior = _half_stats([day for day in evaluated if day.day <= prior_end])
    recent = _half_stats([day for day in evaluated if day.day > prior_end])
    trend: ConvergenceTrend | None = None
    improvement: Decimal | None = None
    nmae_drop: Decimal | None = None
    info_tight_gain_pp: Decimal | None = None
    if prior is not None and recent is not None:
        nmae_drop = prior.nmae - recent.nmae
        if prior.nmae > 0:
            improvement = Decimal(1) - (recent.nmae / prior.nmae)
        info_tight_gain_pp = recent.informative_tight_percent - prior.informative_tight_percent
        trend = ConvergenceTrend(
            prior_mae_mwh=_round(prior.mae, _MAE_QUANTUM),
            recent_mae_mwh=_round(recent.mae, _MAE_QUANTUM),
            delta_mae_mwh=_round(recent.mae - prior.mae, _MAE_QUANTUM),
            normalized_improvement_percent=(
                None if improvement is None else _round(improvement * _HUNDRED, _PERCENT_QUANTUM)
            ),
        )

    exact_match_days = exact_morning_days + exact_other_days
    contaminated = exact_match_days >= 2 or (
        near_copy_days >= 3 and near_copy_days * 2 >= eligible_days
    )
    possible_contamination = contaminated or exact_match_days >= 1 or near_copy_days >= 1
    sufficient = eligible_days >= MIN_WINDOW_DAYS and paired_hours >= MIN_WINDOW_HOURS
    independent_baseline_usable = sufficient and not possible_contamination

    classification: AdoptionClassification
    if contaminated:
        classification = "contaminated"
    elif not sufficient:
        classification = "insufficient_data"
    elif (
        improvement is not None
        and nmae_drop is not None
        and info_tight_gain_pp is not None
        and improvement >= CONVERGING_MIN_IMPROVEMENT
        and nmae_drop >= CONVERGING_MIN_NMAE_DROP
        and info_tight_gain_pp >= CONVERGING_MIN_TIGHT_GAIN_PP
    ):
        classification = "converging"
    elif (
        not possible_contamination
        and info_tight_share is not None
        and nmae_dec is not None
        and info_tight_share < INDEPENDENT_MAX_INFORMATIVE_TIGHT_SHARE
        and nmae_dec >= INDEPENDENT_MIN_NMAE
    ):
        classification = "independent"
    else:
        classification = "inconclusive"

    return WindowAdoption(
        window_days=window_days,
        first_day=first_day,
        last_day=last_day,
        eligible_days=eligible_days,
        paired_hours=paired_hours,
        informative_hours=informative_hours,
        mae_mwh=None if mae_dec is None else _round(mae_dec, _MAE_QUANTUM),
        normalized_mae=None if nmae_dec is None else _round(nmae_dec, _NMAE_QUANTUM),
        tight_band_percent=(
            None if tight_pct_dec is None else _round(tight_pct_dec, _PERCENT_QUANTUM)
        ),
        informative_tight_band_percent=(
            None
            if info_tight_share is None
            else _round(info_tight_share * _HUNDRED, _PERCENT_QUANTUM)
        ),
        meter_hours=meter_hours,
        trend=trend,
        exact_morning_match_days=exact_morning_days,
        exact_other_prefiling_match_days=exact_other_days,
        near_copy_days=near_copy_days,
        possible_contamination=possible_contamination,
        independent_baseline_usable=independent_baseline_usable,
        classification=classification,
        excluded_days=dict(sorted(excluded.items())),
        capacity_fallback_days=capacity_fallback_days,
    )


def score_adoption_windows(
    day_inputs: Sequence[AdoptionDayInput], *, last_day: date
) -> dict[str, WindowAdoption]:
    return {
        str(window_days): score_window(
            day_inputs,
            last_day=last_day,
            window_days=window_days,
            prior_days_count=prior_days_count,
        )
        for window_days, prior_days_count in WINDOWS
    }
