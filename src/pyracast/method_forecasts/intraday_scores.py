from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from math import isfinite
from zoneinfo import ZoneInfo

from .as_issued_scores import VARIANTS, Meter, Variant

MARKET_ZONE = ZoneInfo("Europe/Istanbul")
_FOUR_PLACES = Decimal("0.0001")
_ZERO = Decimal("0")
_HUNDRED = Decimal("100")


@dataclass(frozen=True, slots=True)
class ShadowPairEvidence:
    """Paired morning and shadow hourly MWh keyed by UTC hour start."""

    target_date: date
    slot_at: datetime
    reference_at: datetime
    shadow_issued_at: datetime
    morning_issue_id: int
    shadow_issue_id: int
    changed_meter_evidence: bool
    scored_hours: tuple[datetime, ...]
    outage_hours: Mapping[Meter, frozenset[datetime]]
    morning_forecast: Mapping[datetime, float]
    shadow_forecast: Mapping[datetime, float]
    provisional: Mapping[datetime, float]
    settlement: Mapping[datetime, float]

    def meter(self, variant: Variant) -> Mapping[datetime, float]:
        return self.settlement if variant.meter == "settlement" else self.provisional

    def hours(self, variant: Variant) -> tuple[datetime, ...]:
        if not variant.without_outages:
            return self.scored_hours
        outages = self.outage_hours[variant.meter]
        return tuple(hour for hour in self.scored_hours if hour not in outages)


@dataclass(frozen=True, slots=True)
class IntradayBucket:
    month: str
    update_time_utc: str
    horizon: str | None
    lead_hours: int | None
    target_hour: int | None
    pairs: int
    morning_mae_mw: float
    shadow_mae_mw: float
    delta_mae_mw: float
    morning_bias_mw: float
    shadow_bias_mw: float
    morning_excess_mwh: float | None
    shadow_excess_mwh: float | None
    delta_excess_mwh: float | None


@dataclass(frozen=True, slots=True)
class IntradayVariantScore:
    pairs: int
    hours_before_lead_cutoff: int
    hours_without_meter: int
    hours_with_missing_forecast: int
    by_lead_hour: tuple[IntradayBucket, ...]
    by_horizon: tuple[IntradayBucket, ...]
    by_month_update: tuple[IntradayBucket, ...]


@dataclass(frozen=True, slots=True)
class IntradayAccuracyReport:
    plant_id: int
    first_day: date
    last_day: date
    measurement_basis: str | None
    read_at: datetime
    lead_minutes: int
    tolerance_percent: float | None
    shadow_issues_in_span: int
    paired_issues: int
    excluded_without_morning_baseline: int
    excluded_other_basis: int
    pairs_with_changed_meter_evidence: int
    variants: dict[str, IntradayVariantScore]


@dataclass(slots=True)
class _Accumulator:
    pairs: int = 0
    morning_abs: Decimal = _ZERO
    shadow_abs: Decimal = _ZERO
    morning_err: Decimal = _ZERO
    shadow_err: Decimal = _ZERO
    morning_excess: Decimal = _ZERO
    shadow_excess: Decimal = _ZERO

    def add(
        self,
        morning: Decimal,
        shadow: Decimal,
        meter: Decimal,
        tolerance_share: Decimal | None,
    ) -> None:
        m_err = morning - meter
        s_err = shadow - meter
        m_abs = abs(m_err)
        s_abs = abs(s_err)
        self.pairs += 1
        self.morning_abs += m_abs
        self.shadow_abs += s_abs
        self.morning_err += m_err
        self.shadow_err += s_err
        if tolerance_share is not None:
            self.morning_excess += max(_ZERO, m_abs - tolerance_share * morning)
            self.shadow_excess += max(_ZERO, s_abs - tolerance_share * shadow)

    def bucket(
        self,
        *,
        month: str,
        update_time_utc: str,
        horizon: str | None,
        lead_hours: int | None,
        target_hour: int | None,
        has_tolerance: bool,
    ) -> IntradayBucket:
        count = Decimal(self.pairs)
        morning_mae = self.morning_abs / count
        shadow_mae = self.shadow_abs / count
        delta_mae = shadow_mae - morning_mae
        morning_bias = self.morning_err / count
        shadow_bias = self.shadow_err / count
        if has_tolerance:
            morning_ex: float | None = _round4(self.morning_excess)
            shadow_ex: float | None = _round4(self.shadow_excess)
            delta_ex: float | None = _round4(self.shadow_excess - self.morning_excess)
        else:
            morning_ex = None
            shadow_ex = None
            delta_ex = None
        return IntradayBucket(
            month=month,
            update_time_utc=update_time_utc,
            horizon=horizon,
            lead_hours=lead_hours,
            target_hour=target_hour,
            pairs=self.pairs,
            morning_mae_mw=_round4(morning_mae),
            shadow_mae_mw=_round4(shadow_mae),
            delta_mae_mw=_round4(delta_mae),
            morning_bias_mw=_round4(morning_bias),
            shadow_bias_mw=_round4(shadow_bias),
            morning_excess_mwh=morning_ex,
            shadow_excess_mwh=shadow_ex,
            delta_excess_mwh=delta_ex,
        )


def _round4(value: Decimal) -> float:
    return float(value.quantize(_FOUR_PLACES, rounding=ROUND_HALF_UP))


def _horizon(slot_at: datetime, target_date: date) -> str:
    offset = (target_date - slot_at.astimezone(MARKET_ZONE).date()).days
    if offset == 0:
        return "today"
    if offset == 1:
        return "tomorrow"
    return "day_after"


def _score_variant(
    evidence: Sequence[ShadowPairEvidence],
    variant: Variant,
    lead_minutes: int,
    tolerance_share: Decimal | None,
) -> IntradayVariantScore:
    lead_delta = timedelta(minutes=lead_minutes)
    by_lead_hour: defaultdict[tuple[str, str, str, int, int], _Accumulator] = defaultdict(
        _Accumulator
    )
    by_horizon: defaultdict[tuple[str, str, str], _Accumulator] = defaultdict(_Accumulator)
    by_month_update: defaultdict[tuple[str, str], _Accumulator] = defaultdict(_Accumulator)
    pairs = 0
    before_cutoff = 0
    without_meter = 0
    missing_forecast = 0
    for item in evidence:
        cutoff = item.shadow_issued_at + lead_delta
        meter_map = item.meter(variant)
        month = item.target_date.strftime("%Y-%m")
        update_time_utc = item.slot_at.astimezone(UTC).strftime("%H:%M")
        horizon = _horizon(item.slot_at, item.target_date)
        for hour in item.hours(variant):
            if hour <= cutoff:
                before_cutoff += 1
                continue
            meter_raw = meter_map.get(hour)
            if meter_raw is None or not isfinite(meter_raw):
                without_meter += 1
                continue
            morning_raw = item.morning_forecast.get(hour)
            shadow_raw = item.shadow_forecast.get(hour)
            if (
                morning_raw is None
                or shadow_raw is None
                or not isfinite(morning_raw)
                or not isfinite(shadow_raw)
            ):
                missing_forecast += 1
                continue
            morning = Decimal(str(morning_raw))
            shadow = Decimal(str(shadow_raw))
            meter = Decimal(str(meter_raw))
            lead_hours = int((hour - item.shadow_issued_at).total_seconds() // 3600)
            target_hour = hour.astimezone(MARKET_ZONE).hour
            pairs += 1
            by_lead_hour[(month, update_time_utc, horizon, lead_hours, target_hour)].add(
                morning, shadow, meter, tolerance_share
            )
            by_horizon[(month, update_time_utc, horizon)].add(
                morning, shadow, meter, tolerance_share
            )
            by_month_update[(month, update_time_utc)].add(morning, shadow, meter, tolerance_share)
    has_tol = tolerance_share is not None
    return IntradayVariantScore(
        pairs=pairs,
        hours_before_lead_cutoff=before_cutoff,
        hours_without_meter=without_meter,
        hours_with_missing_forecast=missing_forecast,
        by_lead_hour=tuple(
            acc.bucket(
                month=month,
                update_time_utc=update_time,
                horizon=horizon,
                lead_hours=lead_h,
                target_hour=target_h,
                has_tolerance=has_tol,
            )
            for (month, update_time, horizon, lead_h, target_h), acc in sorted(by_lead_hour.items())
        ),
        by_horizon=tuple(
            acc.bucket(
                month=month,
                update_time_utc=update_time,
                horizon=horizon,
                lead_hours=None,
                target_hour=None,
                has_tolerance=has_tol,
            )
            for (month, update_time, horizon), acc in sorted(by_horizon.items())
        ),
        by_month_update=tuple(
            acc.bucket(
                month=month,
                update_time_utc=update_time,
                horizon=None,
                lead_hours=None,
                target_hour=None,
                has_tolerance=has_tol,
            )
            for (month, update_time), acc in sorted(by_month_update.items())
        ),
    )


def score_intraday_pairs(
    *,
    plant_id: int,
    first_day: date,
    last_day: date,
    measurement_basis: str | None,
    read_at: datetime,
    evidence: Sequence[ShadowPairEvidence],
    lead_minutes: int,
    tolerance_percent: Decimal | None,
    shadow_issues_in_span: int,
    excluded_without_morning_baseline: int,
    excluded_other_basis: int = 0,
) -> IntradayAccuracyReport:
    tolerance_share = None if tolerance_percent is None else tolerance_percent / _HUNDRED
    return IntradayAccuracyReport(
        plant_id=plant_id,
        first_day=first_day,
        last_day=last_day,
        measurement_basis=measurement_basis,
        read_at=read_at,
        lead_minutes=lead_minutes,
        tolerance_percent=None if tolerance_percent is None else float(tolerance_percent),
        shadow_issues_in_span=shadow_issues_in_span,
        paired_issues=len(evidence),
        excluded_without_morning_baseline=excluded_without_morning_baseline,
        excluded_other_basis=excluded_other_basis,
        pairs_with_changed_meter_evidence=sum(
            1 for item in evidence if item.changed_meter_evidence
        ),
        variants={
            variant.key: _score_variant(evidence, variant, lead_minutes, tolerance_share)
            for variant in VARIANTS
        },
    )


def report_text(report: IntradayAccuracyReport) -> str:
    lines = [
        f"Intraday shadow accuracy — plant {report.plant_id} "
        f"({report.first_day.isoformat()} to {report.last_day.isoformat()})",
        f"Measurement basis: {report.measurement_basis or 'unknown'} | "
        f"Lead cutoff: > {report.lead_minutes}m | "
        f"Paired issues: {report.paired_issues}/{report.shadow_issues_in_span} "
        f"(unpaired: {report.excluded_without_morning_baseline}, "
        f"other basis: {report.excluded_other_basis}, "
        f"changed meter evidence: {report.pairs_with_changed_meter_evidence})",
    ]
    if report.tolerance_percent is not None:
        lines.append(f"Tolerance: {report.tolerance_percent:g}% (excess energy in MWh)")
    for variant in VARIANTS:
        score = report.variants[variant.key]
        lines.append(
            f"\n{variant.title}: {score.pairs} pairs "
            f"(before lead: {score.hours_before_lead_cutoff}, "
            f"no meter: {score.hours_without_meter}, "
            f"missing forecast: {score.hours_with_missing_forecast})"
        )
        for bucket in score.by_horizon:
            entry = (
                f"  {bucket.month} {bucket.update_time_utc} UTC {bucket.horizon}: "
                f"pairs={bucket.pairs} "
                f"morning_mae={bucket.morning_mae_mw:.4f} MW "
                f"shadow_mae={bucket.shadow_mae_mw:.4f} MW "
                f"delta_mae={bucket.delta_mae_mw:+.4f} MW "
                f"morning_bias={bucket.morning_bias_mw:+.4f} MW "
                f"shadow_bias={bucket.shadow_bias_mw:+.4f} MW"
            )
            if report.tolerance_percent is not None:
                entry += (
                    f" morning_excess={bucket.morning_excess_mwh:.4f} MWh"
                    f" shadow_excess={bucket.shadow_excess_mwh:.4f} MWh"
                    f" delta_excess={bucket.delta_excess_mwh:+.4f} MWh"
                )
            lines.append(entry)
    return "\n".join(lines) + "\n"
