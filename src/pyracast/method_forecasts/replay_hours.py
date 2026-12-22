from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from math import isfinite
from typing import Literal

from .as_issued_scores import VARIANTS, DayEvidence, Variant
from .hourly_errors import HourlyErrors, round4

type Group = Literal["recorded", "stand_in"]

GROUPS: tuple[Group, ...] = ("recorded", "stand_in")
_HUNDRED = Decimal("100")


@dataclass(slots=True)
class PairedHours:
    a: HourlyErrors = field(default_factory=HourlyErrors)
    b: HourlyErrors = field(default_factory=HourlyErrors)
    missing: int = 0


type PairedVariants = Mapping[str, PairedHours]


@dataclass(frozen=True, slots=True)
class ReplayedHours:
    """`variants` is None on a day whose two arms may not be compared."""

    day: date
    kind: Group
    variants: PairedVariants | None


@dataclass(frozen=True, slots=True)
class HourlyFigures:
    mean_absolute_error_mw: float
    mean_error_mw: float
    beyond_tolerance_mwh: float


@dataclass(frozen=True, slots=True)
class HourlyComparison:
    paired_hours: int
    missing_hours: int
    a: HourlyFigures | None
    b: HourlyFigures | None
    b_less_a: HourlyFigures | None


@dataclass(frozen=True, slots=True)
class HourlyDay:
    day: date
    variants: Mapping[str, HourlyComparison] | None


@dataclass(frozen=True, slots=True)
class HourlyGroup:
    unpaired_days: tuple[date, ...]
    variants: Mapping[str, HourlyComparison]


@dataclass(frozen=True, slots=True)
class HourlyReport:
    tolerance_percent: float
    days: tuple[HourlyDay, ...]
    summary: Mapping[Group, HourlyGroup]


def _pair_variant(
    a: DayEvidence, b: DayEvidence, variant: Variant, tolerance_share: Decimal
) -> PairedHours:
    paired = PairedHours()
    metered = a.meter(variant)
    for hour in a.hours(variant):
        values = (a.forecast.get(hour), b.forecast.get(hour), metered.get(hour))
        known = [Decimal(str(value)) for value in values if value is not None and isfinite(value)]
        if len(known) != len(values):
            paired.missing += 1
            continue
        forecast_a, forecast_b, meter = known
        paired.a.add(forecast_a, meter, tolerance_share)
        paired.b.add(forecast_b, meter, tolerance_share)
    return paired


def pair_hours(a: DayEvidence, b: DayEvidence, tolerance_percent: Decimal) -> PairedVariants:
    share = tolerance_percent / _HUNDRED
    return {variant.key: _pair_variant(a, b, variant, share) for variant in VARIANTS}


def _figures(errors: HourlyErrors) -> HourlyFigures:
    return HourlyFigures(
        round4(errors.mean_absolute), round4(errors.mean_signed), round4(errors.beyond_tolerance)
    )


def _comparison(paired: PairedHours) -> HourlyComparison:
    a, b = paired.a, paired.b
    if not a.hours:
        return HourlyComparison(0, paired.missing, None, None, None)
    return HourlyComparison(
        paired_hours=a.hours,
        missing_hours=paired.missing,
        a=_figures(a),
        b=_figures(b),
        b_less_a=HourlyFigures(
            round4(b.mean_absolute - a.mean_absolute),
            round4(b.mean_signed - a.mean_signed),
            round4(b.beyond_tolerance - a.beyond_tolerance),
        ),
    )


def _sum(paired: Sequence[PairedHours]) -> PairedHours:
    total = PairedHours()
    for day in paired:
        total.a.include(day.a)
        total.b.include(day.b)
        total.missing += day.missing
    return total


def _group(days: Sequence[ReplayedHours]) -> HourlyGroup:
    paired = [day.variants for day in days if day.variants is not None]
    return HourlyGroup(
        unpaired_days=tuple(day.day for day in days if day.variants is None),
        variants={
            variant.key: _comparison(_sum([day[variant.key] for day in paired]))
            for variant in VARIANTS
        },
    )


def _day(day: ReplayedHours) -> HourlyDay:
    if day.variants is None:
        return HourlyDay(day.day, None)
    return HourlyDay(day.day, {key: _comparison(paired) for key, paired in day.variants.items()})


def hourly_report(days: Sequence[ReplayedHours], tolerance_percent: Decimal) -> HourlyReport:
    return HourlyReport(
        tolerance_percent=float(tolerance_percent),
        days=tuple(_day(day) for day in days),
        summary={group: _group([day for day in days if day.kind == group]) for group in GROUPS},
    )
