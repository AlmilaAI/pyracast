from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal
from math import isfinite
from typing import Literal

from pyracast.plants.compared_hours import energy_difference, rounded_mean, rounded_sum

from .hourly_errors import HourlyErrors, round4

type Series = Literal["forecast", "meter", "plan"]
type Meter = Literal["settlement", "provisional"]
type PlanSource = Literal["epias_first_kgup"]
type LeftOutReason = Literal["outage", "curtailed", "false_zero"]

_TENTH = Decimal("0.1")
_LEFT_OUT_NAMES: dict[LeftOutReason, str] = {
    "outage": "outage",
    "curtailed": "curtailed",
    "false_zero": "false zero",
}


@dataclass(frozen=True, slots=True)
class Variant:
    key: str
    meter: Meter
    without_outages: bool
    title: str


VARIANTS = (
    Variant("settlement_all_hours", "settlement", False, "Settlement meter, all daylight hours"),
    Variant(
        "settlement_without_outages",
        "settlement",
        True,
        "Settlement meter, daylight hours without outages",
    ),
    Variant("provisional_all_hours", "provisional", False, "Provisional meter, all daylight hours"),
    Variant(
        "provisional_without_outages",
        "provisional",
        True,
        "Provisional meter, daylight hours without outages",
    ),
)


@dataclass(frozen=True, slots=True, kw_only=True)
class MeteredHours:
    """Hourly MWh keyed by UTC hour start; an absent hour is missing, never zero."""

    scored_hours: tuple[datetime, ...]
    outage_hours: Mapping[Meter, frozenset[datetime]]
    curtailed_hours: frozenset[datetime] = frozenset()
    false_zero_hours: Mapping[Meter, frozenset[datetime]] = field(default_factory=dict)
    provisional: Mapping[datetime, float]
    settlement: Mapping[datetime, float]

    def meter(self, variant: Variant) -> Mapping[datetime, float]:
        return self.settlement if variant.meter == "settlement" else self.provisional

    def hours(self, variant: Variant) -> tuple[datetime, ...]:
        return tuple(hour for hour in self.scored_hours if self.left_out_as(hour, variant) is None)

    def left_out_as(self, hour: datetime, variant: Variant) -> LeftOutReason | None:
        if not variant.without_outages:
            return None
        if hour in self.outage_hours[variant.meter]:
            return "outage"
        if hour in self.curtailed_hours:
            return "curtailed"
        return "false_zero" if hour in self.false_zero_hours.get(variant.meter, ()) else None


@dataclass(frozen=True, slots=True)
class CountedIssue:
    id: int
    slot_at: datetime
    issued_at: datetime


@dataclass(frozen=True, slots=True, kw_only=True)
class DayEvidence(MeteredHours):
    day: date
    issue: CountedIssue | None
    forecast: Mapping[datetime, float]
    plan: Mapping[datetime, float] | None


@dataclass(frozen=True, slots=True)
class VariantScore:
    hours: int
    forecast_mwh: float | None
    meter_mwh: float | None
    plan_mwh: float | None
    forecast_error_mwh: float | None
    forecast_absolute_error_mwh: float | None
    plan_error_mwh: float | None
    plan_absolute_error_mwh: float | None
    missing: tuple[Series, ...]


@dataclass(frozen=True, slots=True)
class DayScore:
    day: date
    issue: CountedIssue | None
    variants: Mapping[str, VariantScore]


@dataclass(frozen=True, slots=True)
class DailyErrors:
    daily_mae_mwh: float | None
    daily_mae_percent: float | None
    daily_bias_mwh: float | None
    daily_bias_percent: float | None


@dataclass(frozen=True, slots=True)
class Sample:
    days: int
    mean_metered_mwh: float | None
    forecast: DailyErrors
    plan: DailyErrors | None


@dataclass(frozen=True, slots=True)
class VariantSummary:
    scored: Sample
    paired: Sample
    days_without_meter: int
    days_without_hours: int


def energy_over(hours: Sequence[datetime], values: Mapping[datetime, float]) -> float | None:
    energies = [values.get(hour) for hour in hours]
    known = [energy for energy in energies if energy is not None and isfinite(energy)]
    if not hours or len(known) != len(energies):
        return None
    return rounded_sum(known)


def _absolute(value: float | None) -> float | None:
    return None if value is None else abs(value)


def _score_variant(evidence: DayEvidence, variant: Variant) -> VariantScore:
    hours = evidence.hours(variant)
    if not hours:
        return VariantScore(0, None, None, None, None, None, None, None, ())
    forecast = energy_over(hours, evidence.forecast)
    meter = energy_over(hours, evidence.meter(variant))
    plan = energy_over(hours, evidence.plan) if evidence.plan is not None else None
    forecast_error = energy_difference(forecast, meter)
    plan_error = energy_difference(plan, meter)
    series: tuple[tuple[Series, float | None], ...] = (
        ("forecast", forecast),
        ("meter", meter),
        ("plan", plan),
    )
    return VariantScore(
        hours=len(hours),
        forecast_mwh=forecast,
        meter_mwh=meter,
        plan_mwh=plan,
        forecast_error_mwh=forecast_error,
        forecast_absolute_error_mwh=_absolute(forecast_error),
        plan_error_mwh=plan_error,
        plan_absolute_error_mwh=_absolute(plan_error),
        missing=tuple(name for name, value in series if value is None),
    )


def score_day(evidence: DayEvidence) -> DayScore:
    return DayScore(
        evidence.day,
        evidence.issue,
        {variant.key: _score_variant(evidence, variant) for variant in VARIANTS},
    )


def _percent(values: Sequence[float], metered: Sequence[float]) -> float | None:
    total = sum((Decimal(repr(value)) for value in metered), Decimal(0))
    if not values or total <= 0:
        return None
    share = Decimal(100) * sum((Decimal(repr(value)) for value in values), Decimal(0)) / total
    rounded = share.quantize(_TENTH, rounding=ROUND_HALF_UP)
    return float(rounded) if rounded else 0.0


def _daily_errors(errors: Sequence[float], metered: Sequence[float]) -> DailyErrors:
    absolute = [abs(error) for error in errors]
    return DailyErrors(
        daily_mae_mwh=rounded_mean(absolute),
        daily_mae_percent=_percent(absolute, metered),
        daily_bias_mwh=rounded_mean(errors),
        daily_bias_percent=_percent(errors, metered),
    )


def _sample(scores: Sequence[VariantScore], *, with_plan: bool) -> Sample:
    metered = [score.meter_mwh for score in scores if score.meter_mwh is not None]
    forecast = [
        score.forecast_error_mwh for score in scores if score.forecast_error_mwh is not None
    ]
    plan = [score.plan_error_mwh for score in scores if score.plan_error_mwh is not None]
    return Sample(
        days=len(scores),
        mean_metered_mwh=rounded_mean(metered),
        forecast=_daily_errors(forecast, metered),
        plan=_daily_errors(plan, metered) if with_plan else None,
    )


def summarise_variant(scores: Sequence[VariantScore]) -> VariantSummary:
    scored = [score for score in scores if score.forecast_error_mwh is not None]
    paired = [score for score in scored if score.plan_error_mwh is not None]
    return VariantSummary(
        scored=_sample(scored, with_plan=False),
        paired=_sample(paired, with_plan=True),
        days_without_meter=sum(score.hours > 0 and score.meter_mwh is None for score in scores),
        days_without_hours=sum(score.hours == 0 for score in scores),
    )


_CLEAN = {variant.meter: variant for variant in VARIANTS if variant.without_outages}
type MissingDay = Literal[
    "recalculated",
    "no_live_forecast",
    "provisional_forecast",
    "unusable_forecast",
    "no_comparable_hours",
]


@dataclass(frozen=True, slots=True)
class DecisionDay:
    evidence: DayEvidence
    available_at: datetime | None
    missing_issue: MissingDay = "no_live_forecast"


@dataclass(frozen=True, slots=True)
class HourlyFigures:
    mae_mwh: float
    mae_percent: float | None
    bias_mwh: float
    outside_percent: float


@dataclass(frozen=True, slots=True)
class HourlySample:
    hours: int
    days: int
    forecast: HourlyFigures | None
    reference: HourlyFigures | None = None


@dataclass(frozen=True, slots=True)
class DecisionScore:
    forecast: HourlySample
    kgup: HourlySample
    missing_days: Mapping[str, MissingDay]
    hours_left_out: Mapping[LeftOutReason, int]
    newer_days: int = 0
    refresh: HourlySample | None = None


@dataclass(frozen=True, slots=True)
class AsIssuedReport:
    plant_id: int
    first_day: date
    last_day: date
    read_at: datetime
    decisions: Mapping[str, DecisionScore]
    plan_source: PlanSource = "epias_first_kgup"


@dataclass(frozen=True, slots=True)
class ScoredHour:
    day: date
    hour: datetime
    forecast: Decimal
    meter: Decimal


def _sample_hours(
    hours: Sequence[ScoredHour],
    tolerance_for: Callable[[date], Decimal],
    reference: Mapping[date, Mapping[datetime, float]] | None = None,
) -> HourlySample:
    forecast, baseline = HourlyErrors(), HourlyErrors()
    days: set[date] = set()
    for row in hours:
        tolerance = tolerance_for(row.day)
        if reference is not None:
            value = reference.get(row.day, {}).get(row.hour)
            if value is None or not isfinite(value):
                continue
            baseline.add(Decimal(str(value)), row.meter, tolerance)
        forecast.add(row.forecast, row.meter, tolerance)
        days.add(row.day)
    return HourlySample(
        forecast.hours, len(days), _hourly_figures(forecast), _hourly_figures(baseline)
    )


def _hourly_figures(errors: HourlyErrors) -> HourlyFigures | None:
    if not errors.hours:
        return None
    return HourlyFigures(
        round4(errors.mean_absolute),
        round4(100 * errors.absolute / errors.metered) if errors.metered > 0 else None,
        round4(errors.mean_signed),
        round4(Decimal(100 * errors.outside) / errors.hours),
    )


def _scored_readings(day: DayEvidence, exclusions: Counter[LeftOutReason]) -> list[ScoredHour]:
    rows = []
    for hour in day.scored_hours:
        if (forecast := day.forecast.get(hour)) is None:
            continue
        variant = _CLEAN["settlement" if hour in day.settlement else "provisional"]
        reading = day.meter(variant).get(hour)
        if reading is None or not isfinite(reading):
            continue
        if (reason := day.left_out_as(hour, variant)) is not None:
            exclusions[reason] += 1
        else:
            rows.append(ScoredHour(day.day, hour, Decimal(str(forecast)), Decimal(str(reading))))
    return rows


def score_decision(
    days: Sequence[DecisionDay],
    morning: Sequence[DecisionDay] | None = None,
    *,
    tolerance_for: Callable[[date], Decimal],
) -> DecisionScore:
    hours: list[ScoredHour] = []
    missing = {}
    exclusions: Counter[LeftOutReason] = Counter()
    for row in days:
        day = row.evidence
        scored = _scored_readings(day, exclusions)
        hours.extend(scored)
        if not scored:
            missing[day.day.isoformat()] = (
                row.missing_issue
                if day.issue is None
                else "no_comparable_hours"
                if day.forecast
                else "unusable_forecast"
            )
    refreshed = (
        {
            row.evidence.day: before.evidence.forecast
            for row, before in zip(days, morning, strict=True)
            if row.available_at is not None
            and before.available_at is not None
            and row.available_at > before.available_at
        }
        if morning is not None
        else {}
    )
    return DecisionScore(
        _sample_hours(hours, tolerance_for),
        _sample_hours(
            hours, tolerance_for, {row.evidence.day: row.evidence.plan or {} for row in days}
        ),
        missing,
        dict(exclusions),
        len(refreshed),
        _sample_hours(hours, tolerance_for, refreshed) if morning is not None else None,
    )


def summed_errors(days: Sequence[DecisionDay]) -> tuple[int, HourlyErrors]:
    """Days and summed errors of the hours a decision's score counts."""
    rows = [row for day in days for row in _scored_readings(day.evidence, Counter())]
    errors = HourlyErrors()
    for row in rows:
        errors.add(row.forecast, row.meter, Decimal(0))
    return len({row.day for row in rows}), errors


def _figures(value: HourlyFigures | None) -> str:
    if value is None:
        return "-"
    share = "-" if value.mae_percent is None else f"{value.mae_percent:g}%"
    return (
        f"MAE {value.mae_mwh:g} MWh ({share}), "
        f"bias {value.bias_mwh:+g} MWh, outside band {value.outside_percent:g}%"
    )


def _missing_ranges(missing: Mapping[str, MissingDay]) -> list[str]:
    ranges: list[tuple[date, date, MissingDay]] = []
    for day_text, reason in sorted(missing.items()):
        day = date.fromisoformat(day_text)
        if ranges:
            first, last, previous_reason = ranges[-1]
            if (day - last).days == 1 and reason == previous_reason:
                ranges[-1] = first, day, reason
                continue
        ranges.append((day, day, reason))
    return [
        f"{first if first == last else f'{first} to {last}'} ({reason.replace('_', ' ')})"
        for first, last, reason in ranges
    ]


def report_text(report: AsIssuedReport) -> str:
    lines = [
        f"Day-ahead accuracy · plant {report.plant_id} · {report.first_day} to {report.last_day} · "
        "prior day in Europe/Istanbul",
    ]
    for clock, score in report.decisions.items():
        forecast, kgup = score.forecast, score.kgup
        line = (
            f"{clock} · {forecast.hours} h / {forecast.days} d · {len(score.missing_days)} missing"
        )
        lines.append(f"{line} · forecast {_figures(forecast.forecast)}")
        if kgup.hours:
            paired = (
                f" · forecast {_figures(kgup.forecast)}" if kgup.hours != forecast.hours else ""
            )
            lines.append(
                f"  First KGÜP · {kgup.hours} h / {kgup.days} d · "
                f"{_figures(kgup.reference)}{paired}"
            )
        else:
            lines.append("  First KGÜP · no paired hours")
        if (refresh := score.refresh) is not None:
            line = f"  Refresh · {score.newer_days} newer d · {refresh.hours} paired h"
            if refresh.reference is not None and refresh.forecast is not None:
                line += (
                    f" / {refresh.days} d · MAE {refresh.reference.mae_mwh:g} → "
                    f"{refresh.forecast.mae_mwh:g} MWh"
                )
            lines.append(line)
        if score.missing_days:
            lines.append("  Missing · " + ", ".join(_missing_ranges(score.missing_days)))
        if score.hours_left_out:
            lines.append(
                "  Hours left out · "
                + ", ".join(
                    f"{score.hours_left_out[reason]} {name}"
                    for reason, name in _LEFT_OUT_NAMES.items()
                    if reason in score.hours_left_out
                )
            )
    return "\n".join(lines)
