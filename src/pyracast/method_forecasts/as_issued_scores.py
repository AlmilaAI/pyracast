from collections import Counter
from collections.abc import Callable, Container, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime
from decimal import ROUND_HALF_UP, Decimal
from math import isfinite
from typing import TYPE_CHECKING, Any, Literal

from pyracast.plants.compared_hours import energy_difference, rounded_mean, rounded_sum

if TYPE_CHECKING:
    from _typeshed import DataclassInstance

type Series = Literal["forecast", "meter", "plan"]
type Meter = Literal["settlement", "provisional"]
type PlanSource = Literal["epias_first_kgup"]
type LeftOutReason = Literal["outage", "curtailed", "false_zero"]
type LeftOutCounts = Mapping[str, Mapping[LeftOutReason, int]]

_TENTH = Decimal("0.1")
_PLAN_SOURCE_NAMES: dict[PlanSource, str] = {"epias_first_kgup": "First KGÜP"}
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


@dataclass(frozen=True, slots=True)
class AsIssuedReport:
    plant_id: int
    first_day: date
    last_day: date
    decision_rule: str
    plan_source: PlanSource
    read_at: datetime
    days_in_span: int
    missed_days: tuple[date, ...]
    missed_count: int
    days: tuple[DayScore, ...]
    summary: Mapping[str, VariantSummary]
    hours_left_out: LeftOutCounts


def count_left_out(evidence: Sequence[tuple[MeteredHours, Container[datetime]]]) -> LeftOutCounts:
    """The hours with a reading and a forecast that each variant leaves out, by their reason; a
    variant that leaves none out is absent."""
    counts = {
        variant.key: Counter(
            reason
            for item, forecast_hours in evidence
            for hour in item.scored_hours
            if hour in forecast_hours
            and hour in item.meter(variant)
            and (reason := item.left_out_as(hour, variant)) is not None
        )
        for variant in VARIANTS
    }
    return {key: dict(reasons) for key, reasons in counts.items() if reasons}


def left_out_lines(counts: LeftOutCounts, variant: Variant) -> list[str]:
    if (reasons := counts.get(variant.key)) is None:
        return []
    named = ", ".join(
        f"{reasons[reason]} {name}" for reason, name in _LEFT_OUT_NAMES.items() if reason in reasons
    )
    return [f"Hours left out: {named}"]


def report_fields(report: DataclassInstance) -> dict[str, Any]:
    fields = asdict(report)
    if not fields["hours_left_out"]:
        del fields["hours_left_out"]
    return fields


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


def summarise(days: Sequence[DayScore]) -> dict[str, VariantSummary]:
    return {
        variant.key: summarise_variant([day.variants[variant.key] for day in days])
        for variant in VARIANTS
    }


def span_report(
    *,
    plant_id: int,
    decision_rule: str,
    plan_source: PlanSource,
    read_at: datetime,
    evidence: Sequence[DayEvidence],
) -> AsIssuedReport:
    days = tuple(score_day(day) for day in evidence)
    missed = tuple(day.day for day in days if day.issue is None)
    return AsIssuedReport(
        plant_id=plant_id,
        first_day=evidence[0].day,
        last_day=evidence[-1].day,
        decision_rule=decision_rule,
        plan_source=plan_source,
        read_at=read_at,
        days_in_span=len(days),
        missed_days=missed,
        missed_count=len(missed),
        days=days,
        summary=summarise(days),
        hours_left_out=count_left_out([(day, day.forecast) for day in evidence]),
    )


_COLUMNS = (
    ("day", 11),
    ("hours", 5),
    ("issue", 6),
    ("issued (UTC)", 17),
    ("forecast", 9),
    ("meter", 8),
    ("error", 7),
    ("|error|", 8),
    ("plan", 7),
    ("plan error", 0),
)


def _row(cells: Sequence[str]) -> str:
    return " ".join(
        cell.ljust(width) for cell, (_, width) in zip(cells, _COLUMNS, strict=True)
    ).rstrip()


def _mwh(value: float | None) -> str:
    return "-" if value is None else f"{value:.2f}"


def _signed(value: float | None) -> str:
    return "-" if value is None else f"{value:+.2f}"


def _day_row(day: DayScore, score: VariantScore) -> str:
    def energy(value: float | None) -> str:
        if score.hours == 0:
            return "-"
        return "missing" if value is None else f"{value:.2f}"

    issue = day.issue
    return _row(
        (
            day.day.isoformat(),
            str(score.hours),
            "-" if issue is None else str(issue.id),
            "-" if issue is None else f"{issue.issued_at.astimezone(UTC):%Y-%m-%d %H:%M}",
            energy(score.forecast_mwh),
            energy(score.meter_mwh),
            _signed(score.forecast_error_mwh),
            _mwh(score.forecast_absolute_error_mwh),
            energy(score.plan_mwh),
            _signed(score.plan_error_mwh),
        )
    )


def _days(count: int) -> str:
    return f"{count} day" if count == 1 else f"{count} days"


def _figure(
    value: float | None, percent: float | None, render: Callable[[float | None], str]
) -> str:
    share = "(-)" if percent is None else f"({percent:.1f} %)"
    return f"{render(value)} MWh {share}"


def _errors(errors: DailyErrors) -> str:
    mae = _figure(errors.daily_mae_mwh, errors.daily_mae_percent, _mwh)
    bias = _figure(errors.daily_bias_mwh, errors.daily_bias_percent, _signed)
    return f"daily MAE {mae}, daily bias {bias}"


def _summary_lines(summary: VariantSummary) -> list[str]:
    scored, paired = summary.scored, summary.paired
    lines = [
        f"Forecast: {_days(scored.days)}, {_errors(scored.forecast)}, "
        f"mean metered day {_mwh(scored.mean_metered_mwh)} MWh"
        if scored.days
        else "Forecast: no day with the forecast and this meter."
    ]
    if paired.days and paired.plan is not None:
        lines.append(
            f"Forecast and plan on the same {_days(paired.days)}: "
            f"forecast {_errors(paired.forecast)}; plan {_errors(paired.plan)}; "
            f"mean metered day {_mwh(paired.mean_metered_mwh)} MWh"
        )
    else:
        lines.append("Forecast and plan: no day with the forecast, the plan and this meter.")
    lines.append(
        f"Days without this meter: {summary.days_without_meter} · "
        f"days with no hour to score: {summary.days_without_hours}"
    )
    return lines


def _section(report: AsIssuedReport, variant: Variant) -> list[str]:
    return [
        "",
        variant.title,
        _row([name for name, _ in _COLUMNS]),
        *(_day_row(day, day.variants[variant.key]) for day in report.days),
        *_summary_lines(report.summary[variant.key]),
        *left_out_lines(report.hours_left_out, variant),
    ]


def report_text(report: AsIssuedReport) -> str:
    missed = ", ".join(day.isoformat() for day in report.missed_days) or "-"
    plan = _PLAN_SOURCE_NAMES[report.plan_source]
    lines = [
        f"Day-ahead accuracy as issued · plant {report.plant_id} · "
        f"{report.first_day.isoformat()} to {report.last_day.isoformat()}",
        f"Decision time: {report.decision_rule} · plan: {plan} · "
        f"read at {report.read_at.isoformat()}",
        f"Missed days ({report.missed_count}): {missed}",
    ]
    for variant in VARIANTS:
        lines.extend(_section(report, variant))
    return "\n".join(lines)
