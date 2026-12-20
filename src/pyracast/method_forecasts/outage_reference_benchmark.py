from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from math import fsum, isfinite
from re import fullmatch
from statistics import median

from django.core.exceptions import ValidationError

from pyracast.incidents.detection_state import (
    OutageReferenceSource,
    OutageReferenceUnresolvedReason,
)
from pyracast.irradiance import local_day_bounds
from pyracast.method_forecasts.assemble import canonical_json
from pyracast.plants.outage_signals import (
    SEED_DAYS,
    DetectionHour,
    advance_derating,
    comparable_hour,
    daily_comparison,
    initial_checkpoint,
)

MIN_PAIRED_HOURS = 48
MIN_PAIRED_WEEKS = 3
BENCHMARK_POLICY = "paired_holdout_v1"
SINGLE_SOURCE_POLICY = "single_source_holdout_v1"
SINGLE_SOURCE_MAX_WAPE = 0.15
SINGLE_SOURCE_MIN_MEDIAN_DAILY_RATIO = 0.85
SINGLE_SOURCE_MAX_MEDIAN_DAILY_RATIO = 1.15
HORIZONTAL_QUARTER_GAP = 2
_DAY = timedelta(days=1)


def coverage_suffices(hours: int, weeks: int, energy_mwh: float) -> bool:
    return hours >= MIN_PAIRED_HOURS and weeks >= MIN_PAIRED_WEEKS and energy_mwh > 0


def iso_week_start(hour: datetime) -> date:
    day = hour.astimezone(UTC).date()
    return day - timedelta(days=day.weekday())


def scope_digest(plant_id: int, configuration_id: int, meter_identity_id: int | None) -> str:
    scope = {
        "plant_id": plant_id,
        "configuration_id": configuration_id,
        "meter_identity_id": meter_identity_id,
    }
    return sha256(canonical_json(scope).encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class WeeklyErrors:
    starts_on: date
    hours: int
    actual_mwh: float
    solcast_absolute: float
    solcast_signed: float
    satellite_absolute: float
    satellite_signed: float

    def __post_init__(self) -> None:
        if (
            self.starts_on.weekday() != 0
            or type(self.hours) is not int
            or not 0 < self.hours <= 168
            or not all(
                type(value) in (int, float) and isfinite(value)
                for value in (
                    self.actual_mwh,
                    self.solcast_absolute,
                    self.solcast_signed,
                    self.satellite_absolute,
                    self.satellite_signed,
                )
            )
            or self.actual_mwh < 0
            or self.solcast_absolute < abs(self.solcast_signed)
            or self.satellite_absolute < abs(self.satellite_signed)
        ):
            raise ValidationError("Each ISO week needs valid paired-hour energy and error totals.")


@dataclass(frozen=True, slots=True)
class ReferenceBenchmark:
    identifier: str
    evidence_sha256: str
    scope_sha256: str
    fit_through: datetime
    holdout_start: datetime
    holdout_end: datetime
    weeks: tuple[WeeklyErrors, ...]
    # Source value to the reference model of the series the holdout compared.
    reference_models: Mapping[str, str]

    def selection(self, now: datetime) -> tuple[OutageReferenceSource, dict[str, object]]:
        if (
            fullmatch(r"[A-Za-z0-9._-]{1,64}", self.identifier) is None
            or fullmatch(r"[a-f0-9]{64}", self.evidence_sha256) is None
            or fullmatch(r"[a-f0-9]{64}", self.scope_sha256) is None
        ):
            raise ValidationError(
                "A benchmark identifier and lowercase SHA-256 digests are required."
            )
        if (
            any(
                stamp.utcoffset() is None
                for stamp in (self.fit_through, self.holdout_start, self.holdout_end)
            )
            or not self.fit_through <= self.holdout_start < self.holdout_end <= now
        ):
            raise ValidationError("The completed holdout must follow the fitted reference window.")
        start, end = self.holdout_start.astimezone(UTC), self.holdout_end.astimezone(UTC)
        if any(stamp.minute or stamp.second or stamp.microsecond for stamp in (start, end)):
            raise ValidationError("The paired holdout boundaries must be complete UTC hours.")
        weeks = sorted(self.weeks, key=lambda week: week.starts_on)
        covered = {week.starts_on for week in weeks}
        if len(covered) != len(weeks) or any(
            week.hours > _available_week_hours(start, end, week.starts_on) for week in weeks
        ):
            raise ValidationError("Use each ISO week once with complete hours inside the holdout.")
        hours = sum(week.hours for week in weeks)
        actual = fsum(week.actual_mwh for week in weeks)
        if not coverage_suffices(hours, len(covered), actual):
            raise ValidationError("The matched holdout has insufficient measured coverage.")
        solcast = fsum(week.solcast_absolute for week in weeks)
        satellite = fsum(week.satellite_absolute for week in weeks)
        if solcast == satellite:
            raise ValidationError("The matched holdout does not distinguish the reference sources.")
        source = (
            OutageReferenceSource.SOLCAST
            if solcast < satellite
            else OutageReferenceSource.SATELLITE
        )
        solcast_wins = sum(week.solcast_absolute < week.satellite_absolute for week in weeks)
        satellite_wins = sum(week.satellite_absolute < week.solcast_absolute for week in weeks)
        wins = solcast_wins if source == OutageReferenceSource.SOLCAST else satellite_wins
        if wins * 3 < len(weeks) * 2:
            raise ValidationError(
                "The lower-error source is not consistent across the holdout weeks."
            )
        return source, {
            "origin": BENCHMARK_POLICY,
            "benchmark_id": self.identifier,
            "evidence_sha256": self.evidence_sha256,
            "scope_sha256": self.scope_sha256,
            "fit_through": self.fit_through.isoformat(),
            "holdout_start": start.isoformat(),
            "holdout_end": end.isoformat(),
            "paired_hours": hours,
            "actual_mwh": actual,
            "normalization": "sum_absolute_error_over_sum_measured_energy",
            "reference_models": dict(self.reference_models),
            "sources": {
                OutageReferenceSource.SOLCAST: {
                    "mae_mwh": solcast / hours,
                    "wape": solcast / actual,
                    "mean_bias_mwh": fsum(week.solcast_signed for week in weeks) / hours,
                    "winning_weeks": solcast_wins,
                },
                OutageReferenceSource.SATELLITE: {
                    "mae_mwh": satellite / hours,
                    "wape": satellite / actual,
                    "mean_bias_mwh": fsum(week.satellite_signed for week in weeks) / hours,
                    "winning_weeks": satellite_wins,
                },
            },
            "weekly": [
                {
                    "starts_on": week.starts_on.isoformat(),
                    "hours": week.hours,
                    "actual_mwh": week.actual_mwh,
                    "solcast_absolute": week.solcast_absolute,
                    "solcast_signed": week.solcast_signed,
                    "satellite_absolute": week.satellite_absolute,
                    "satellite_signed": week.satellite_signed,
                }
                for week in weeks
            ],
        }


def _available_week_hours(first: datetime, last: datetime, monday: date) -> int:
    start = datetime.combine(monday, datetime.min.time(), UTC)
    end = start + timedelta(days=7)
    return (min(last, end) - max(first, start)) // timedelta(hours=1)


def _paired_week(monday: date, rows: list[tuple[float, float, float]]) -> WeeklyErrors:
    solcast_errors = [solcast - actual for actual, solcast, _ in rows]
    satellite_errors = [satellite - actual for actual, _, satellite in rows]
    return WeeklyErrors(
        monday,
        len(rows),
        fsum(actual for actual, _, _ in rows),
        fsum(map(abs, solcast_errors)),
        fsum(solcast_errors),
        fsum(map(abs, satellite_errors)),
        fsum(satellite_errors),
    )


def paired_weeks(
    actuals: Mapping[datetime, float | None],
    solcast_hours: Mapping[datetime, float | None],
    satellite_hours: Mapping[datetime, float | None],
) -> tuple[WeeklyErrors, ...]:
    paired: defaultdict[date, list[tuple[float, float, float]]] = defaultdict(list)
    for start in sorted(actuals.keys() & solcast_hours.keys() & satellite_hours.keys()):
        actual = actuals[start]
        solcast_mwh, satellite_mwh = solcast_hours[start], satellite_hours[start]
        if actual is not None and solcast_mwh is not None and satellite_mwh is not None:
            paired[iso_week_start(start)].append((actual, solcast_mwh, satellite_mwh))
    return tuple(_paired_week(monday, rows) for monday, rows in paired.items())


def paired_report_payload(
    *,
    benchmark_id: str,
    scope_sha256: str,
    fit_through: datetime,
    holdout_start: datetime,
    holdout_end: datetime,
    weeks: Sequence[WeeklyErrors],
    reference_models: Mapping[str, str],
) -> dict[str, object]:
    return {
        "benchmark_id": benchmark_id,
        "scope_sha256": scope_sha256,
        "fit_through": fit_through.astimezone(UTC).isoformat(),
        "holdout_start": holdout_start.astimezone(UTC).isoformat(),
        "holdout_end": holdout_end.astimezone(UTC).isoformat(),
        "weekly": [dict(asdict(week), starts_on=week.starts_on.isoformat()) for week in weeks],
        "reference_models": dict(reference_models),
    }


def paired_evidence_digest(
    *,
    benchmark_id: str,
    scope_sha256: str,
    fit_through: datetime,
    holdout_start: datetime,
    holdout_end: datetime,
    weeks: Sequence[WeeklyErrors],
    reference_models: Mapping[str, str],
) -> str:
    payload = paired_report_payload(
        benchmark_id=benchmark_id,
        scope_sha256=scope_sha256,
        fit_through=fit_through,
        holdout_start=holdout_start,
        holdout_end=holdout_end,
        weeks=weeks,
        reference_models=reference_models,
    )
    return sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def build_paired_benchmark(
    *,
    benchmark_id: str,
    scope_sha256: str,
    fit_through: datetime,
    holdout_start: datetime,
    holdout_end: datetime,
    actuals: Mapping[datetime, float | None],
    solcast_hours: Mapping[datetime, float | None],
    satellite_hours: Mapping[datetime, float | None],
    reference_models: Mapping[str, str],
) -> ReferenceBenchmark:
    fit = fit_through.astimezone(UTC)
    first = holdout_start.astimezone(UTC)
    last = holdout_end.astimezone(UTC)
    weeks = paired_weeks(actuals, solcast_hours, satellite_hours)
    models = dict(reference_models)
    digest = paired_evidence_digest(
        benchmark_id=benchmark_id,
        scope_sha256=scope_sha256,
        fit_through=fit,
        holdout_start=first,
        holdout_end=last,
        weeks=weeks,
        reference_models=models,
    )
    return ReferenceBenchmark(benchmark_id, digest, scope_sha256, fit, first, last, weeks, models)


def _valid_float(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and isfinite(value)


@dataclass(frozen=True, slots=True)
class SingleSourceWeeklyErrors:
    starts_on: date
    hours: int
    actual_mwh: float
    expected_mwh: float
    absolute_error_mwh: float
    signed_error_mwh: float

    def __post_init__(self) -> None:
        if (
            self.starts_on.weekday() != 0
            or type(self.hours) is not int
            or not 0 < self.hours <= 168
            or not all(
                _valid_float(value)
                for value in (
                    self.actual_mwh,
                    self.expected_mwh,
                    self.absolute_error_mwh,
                    self.signed_error_mwh,
                )
            )
            or self.actual_mwh < 0
            or self.expected_mwh <= 0
            or self.absolute_error_mwh < abs(self.signed_error_mwh)
        ):
            raise ValidationError(
                "Each ISO week needs valid single-source energy and error totals."
            )


@dataclass(frozen=True, slots=True)
class QuarterlyScore:
    year: int
    quarter: int
    hours: int
    weeks: int
    actual_mwh: float
    expected_mwh: float
    absolute_error_mwh: float
    wape: float | None
    median_daily_ratio: float
    passed: bool

    def __post_init__(self) -> None:
        if (
            type(self.year) is not int
            or type(self.quarter) is not int
            or not 1 <= self.quarter <= 4
            or type(self.hours) is not int
            or self.hours <= 0
            or type(self.weeks) is not int
            or self.weeks <= 0
            or not all(
                _valid_float(value)
                for value in (
                    self.actual_mwh,
                    self.expected_mwh,
                    self.absolute_error_mwh,
                    self.median_daily_ratio,
                )
            )
            or self.actual_mwh < 0
            or self.expected_mwh <= 0
            or self.absolute_error_mwh < 0
            or self.median_daily_ratio < 0
            or (self.wape is not None and (not _valid_float(self.wape) or self.wape < 0))
        ):
            raise ValidationError("Each quarterly score needs valid coverage and accuracy totals.")


def _passing_quarter_pair(
    quarters: Sequence[QuarterlyScore],
) -> tuple[tuple[int, int], tuple[int, int]] | None:
    passing = sorted((q.year, q.quarter) for q in quarters if q.passed)
    for index, first in enumerate(passing):
        first_ord = first[0] * 4 + first[1] - 1
        for second in passing[index + 1 :]:
            second_ord = second[0] * 4 + second[1] - 1
            if second_ord - first_ord == HORIZONTAL_QUARTER_GAP:
                return first, second
    return None


def _quarter_dict(score: QuarterlyScore) -> dict[str, object]:
    return {
        "quarter": f"{score.year}-Q{score.quarter}",
        "hours": score.hours,
        "weeks": score.weeks,
        "actual_mwh": score.actual_mwh,
        "expected_mwh": score.expected_mwh,
        "absolute_error_mwh": score.absolute_error_mwh,
        "wape": score.wape,
        "median_daily_ratio": score.median_daily_ratio,
        "passed": score.passed,
    }


def _single_source_week_dict(week: SingleSourceWeeklyErrors) -> dict[str, object]:
    return {
        "starts_on": week.starts_on.isoformat(),
        "hours": week.hours,
        "actual_mwh": week.actual_mwh,
        "expected_mwh": week.expected_mwh,
        "absolute_error_mwh": week.absolute_error_mwh,
        "signed_error_mwh": week.signed_error_mwh,
    }


@dataclass(frozen=True, slots=True)
class SingleSourceBenchmark:
    identifier: str
    evidence_sha256: str
    scope_sha256: str
    fit_through: datetime
    holdout_start: datetime
    holdout_end: datetime
    fit_freeze_day: date
    frozen_factor: float
    requires_opposite_quarters: bool
    median_daily_ratio: float
    weeks: tuple[SingleSourceWeeklyErrors, ...]
    quarters: tuple[QuarterlyScore, ...]
    reference_models: Mapping[str, str]

    def refusal_reason(self) -> OutageReferenceUnresolvedReason | None:
        actual = fsum(week.actual_mwh for week in self.weeks)
        wape = fsum(week.absolute_error_mwh for week in self.weeks) / actual
        if wape > SINGLE_SOURCE_MAX_WAPE or not (
            SINGLE_SOURCE_MIN_MEDIAN_DAILY_RATIO
            <= self.median_daily_ratio
            <= SINGLE_SOURCE_MAX_MEDIAN_DAILY_RATIO
        ):
            return OutageReferenceUnresolvedReason.SINGLE_SOURCE_ACCURACY_REFUSED
        if self.requires_opposite_quarters and _passing_quarter_pair(self.quarters) is None:
            return OutageReferenceUnresolvedReason.SINGLE_SOURCE_SEASONAL_REFUSED
        return None

    def selection(self, now: datetime) -> tuple[OutageReferenceSource, dict[str, object]]:
        if (
            fullmatch(r"[A-Za-z0-9._-]{1,64}", self.identifier) is None
            or fullmatch(r"[a-f0-9]{64}", self.evidence_sha256) is None
            or fullmatch(r"[a-f0-9]{64}", self.scope_sha256) is None
        ):
            raise ValidationError(
                "A benchmark identifier and lowercase SHA-256 digests are required."
            )
        if (
            any(
                stamp.utcoffset() is None
                for stamp in (self.fit_through, self.holdout_start, self.holdout_end)
            )
            or not self.fit_through <= self.holdout_start < self.holdout_end <= now
        ):
            raise ValidationError("The completed holdout must follow the fitted reference window.")
        start, end = self.holdout_start.astimezone(UTC), self.holdout_end.astimezone(UTC)
        if any(stamp.minute or stamp.second or stamp.microsecond for stamp in (start, end)):
            raise ValidationError("The holdout boundaries must be complete UTC hours.")
        if set(self.reference_models) != {OutageReferenceSource.SATELLITE}:
            raise ValidationError("A single-source benchmark must name only the satellite model.")
        if not (_valid_float(self.frozen_factor) and self.frozen_factor > 0):
            raise ValidationError("A single-source benchmark needs a positive finite factor.")
        if not (_valid_float(self.median_daily_ratio) and self.median_daily_ratio >= 0):
            raise ValidationError("A single-source benchmark needs a finite median daily ratio.")
        weeks = sorted(self.weeks, key=lambda week: week.starts_on)
        covered = {week.starts_on for week in weeks}
        if len(covered) != len(weeks) or any(
            week.hours > _available_week_hours(start, end, week.starts_on) for week in weeks
        ):
            raise ValidationError("Use each ISO week once with complete hours inside the holdout.")
        hours = sum(week.hours for week in weeks)
        actual = fsum(week.actual_mwh for week in weeks)
        if not coverage_suffices(hours, len(covered), actual):
            raise ValidationError("The holdout has insufficient measured coverage.")
        absolute = fsum(week.absolute_error_mwh for week in weeks)
        signed = fsum(week.signed_error_mwh for week in weeks)
        wape = absolute / actual
        if wape > SINGLE_SOURCE_MAX_WAPE or not (
            SINGLE_SOURCE_MIN_MEDIAN_DAILY_RATIO
            <= self.median_daily_ratio
            <= SINGLE_SOURCE_MAX_MEDIAN_DAILY_RATIO
        ):
            raise ValidationError(
                "The single-source holdout error or bias exceeded the acceptance threshold.",
                code=OutageReferenceUnresolvedReason.SINGLE_SOURCE_ACCURACY_REFUSED,
            )
        quarters = sorted(self.quarters, key=lambda item: (item.year, item.quarter))
        pair = _passing_quarter_pair(quarters)
        if self.requires_opposite_quarters and pair is None:
            raise ValidationError(
                "Horizontal irradiance requires two passing calendar quarters two apart.",
                code=OutageReferenceUnresolvedReason.SINGLE_SOURCE_SEASONAL_REFUSED,
            )
        return OutageReferenceSource.SATELLITE, {
            "origin": SINGLE_SOURCE_POLICY,
            "benchmark_id": self.identifier,
            "evidence_sha256": self.evidence_sha256,
            "scope_sha256": self.scope_sha256,
            "fit_through": self.fit_through.astimezone(UTC).isoformat(),
            "holdout_start": start.isoformat(),
            "holdout_end": end.isoformat(),
            "evaluated_hours": hours,
            "weeks": len(weeks),
            "actual_mwh": actual,
            "normalization": "sum_absolute_error_over_sum_measured_energy",
            "reference_models": dict(self.reference_models),
            "frozen_factor": self.frozen_factor,
            "fit_freeze_day": self.fit_freeze_day.isoformat(),
            "requires_opposite_quarters": self.requires_opposite_quarters,
            "sources": {
                OutageReferenceSource.SATELLITE: {
                    "mae_mwh": absolute / hours,
                    "wape": wape,
                    "mean_bias_mwh": signed / hours,
                    "median_daily_ratio": self.median_daily_ratio,
                },
            },
            "weekly": [_single_source_week_dict(week) for week in weeks],
            "quarters": [_quarter_dict(item) for item in quarters],
            "passing_quarter_pair": (
                [f"{pair[0][0]}-Q{pair[0][1]}", f"{pair[1][0]}-Q{pair[1][1]}"]
                if pair is not None
                else None
            ),
        }


def single_source_evidence_digest(
    *,
    benchmark_id: str,
    scope_sha256: str,
    fit_through: datetime,
    holdout_start: datetime,
    holdout_end: datetime,
    fit_freeze_day: date,
    frozen_factor: float,
    requires_opposite_quarters: bool,
    median_daily_ratio: float,
    weeks: Sequence[SingleSourceWeeklyErrors],
    quarters: Sequence[QuarterlyScore],
    reference_models: Mapping[str, str],
) -> str:
    payload: dict[str, object] = {
        "origin": SINGLE_SOURCE_POLICY,
        "benchmark_id": benchmark_id,
        "scope_sha256": scope_sha256,
        "fit_through": fit_through.astimezone(UTC).isoformat(),
        "holdout_start": holdout_start.astimezone(UTC).isoformat(),
        "holdout_end": holdout_end.astimezone(UTC).isoformat(),
        "fit_freeze_day": fit_freeze_day.isoformat(),
        "frozen_factor": frozen_factor,
        "requires_opposite_quarters": requires_opposite_quarters,
        "median_daily_ratio": median_daily_ratio,
        "weekly": [_single_source_week_dict(week) for week in weeks],
        "quarters": [_quarter_dict(item) for item in quarters],
        "reference_models": dict(reference_models),
    }
    return sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def build_single_source_benchmark(
    *,
    benchmark_id: str,
    scope_sha256: str,
    fit_through: datetime,
    holdout_start: datetime,
    holdout_end: datetime,
    fit_freeze_day: date,
    frozen_factor: float,
    requires_opposite_quarters: bool,
    holdout_rows: Sequence[tuple[date, datetime, float, float]],
    reference_models: Mapping[str, str],
) -> SingleSourceBenchmark:
    fit = fit_through.astimezone(UTC)
    first = holdout_start.astimezone(UTC)
    last = holdout_end.astimezone(UTC)
    by_week: defaultdict[date, list[tuple[float, float]]] = defaultdict(list)
    by_day: defaultdict[date, list[tuple[float, float]]] = defaultdict(list)
    by_quarter: defaultdict[tuple[int, int], list[tuple[date, datetime, float, float]]] = (
        defaultdict(list)
    )
    for day, hour_start, actual, expected in sorted(holdout_rows, key=lambda row: row[1]):
        by_week[iso_week_start(hour_start)].append((actual, expected))
        by_day[day].append((actual, expected))
        quarter_key = (day.year, (day.month - 1) // 3 + 1)
        by_quarter[quarter_key].append((day, hour_start, actual, expected))
    weeks = tuple(
        SingleSourceWeeklyErrors(
            monday,
            len(entries),
            fsum(actual for actual, _ in entries),
            fsum(expected for _, expected in entries),
            fsum(abs(expected - actual) for actual, expected in entries),
            fsum(expected - actual for actual, expected in entries),
        )
        for monday, entries in sorted(by_week.items())
    )
    day_ratios = {
        day: fsum(actual for actual, _ in entries) / fsum(expected for _, expected in entries)
        for day, entries in by_day.items()
    }
    overall_median = median(day_ratios.values()) if day_ratios else 0.0
    quarters: list[QuarterlyScore] = []
    for (year, quarter), entries in sorted(by_quarter.items()):
        q_hours = len(entries)
        q_weeks = len({iso_week_start(hour_start) for _, hour_start, _, _ in entries})
        q_actual = fsum(actual for _, _, actual, _ in entries)
        q_expected = fsum(expected for _, _, _, expected in entries)
        q_abs = fsum(abs(expected - actual) for _, _, actual, expected in entries)
        q_wape = q_abs / q_actual if q_actual > 0 else None
        q_days = sorted({day for day, _, _, _ in entries})
        q_median = median(day_ratios[day] for day in q_days)
        q_passed = (
            coverage_suffices(q_hours, q_weeks, q_actual)
            and q_wape is not None
            and q_wape <= SINGLE_SOURCE_MAX_WAPE
            and SINGLE_SOURCE_MIN_MEDIAN_DAILY_RATIO
            <= q_median
            <= SINGLE_SOURCE_MAX_MEDIAN_DAILY_RATIO
        )
        quarters.append(
            QuarterlyScore(
                year=year,
                quarter=quarter,
                hours=q_hours,
                weeks=q_weeks,
                actual_mwh=q_actual,
                expected_mwh=q_expected,
                absolute_error_mwh=q_abs,
                wape=q_wape,
                median_daily_ratio=q_median,
                passed=q_passed,
            )
        )
    models = dict(reference_models)
    quarter_tuple = tuple(quarters)
    digest = single_source_evidence_digest(
        benchmark_id=benchmark_id,
        scope_sha256=scope_sha256,
        fit_through=fit,
        holdout_start=first,
        holdout_end=last,
        fit_freeze_day=fit_freeze_day,
        frozen_factor=frozen_factor,
        requires_opposite_quarters=requires_opposite_quarters,
        median_daily_ratio=overall_median,
        weeks=weeks,
        quarters=quarter_tuple,
        reference_models=models,
    )
    return SingleSourceBenchmark(
        identifier=benchmark_id,
        evidence_sha256=digest,
        scope_sha256=scope_sha256,
        fit_through=fit,
        holdout_start=first,
        holdout_end=last,
        fit_freeze_day=fit_freeze_day,
        frozen_factor=frozen_factor,
        requires_opposite_quarters=requires_opposite_quarters,
        median_daily_ratio=overall_median,
        weeks=weeks,
        quarters=quarter_tuple,
        reference_models=models,
    )


def automatic_benchmark_id(
    policy: str,
    scope_sha256: str,
    reference_models: Mapping[str, str],
    fit_through: datetime,
    holdout_start: datetime,
    holdout_end: datetime,
    input_fingerprint: str,
) -> str:
    tag = "paired" if policy == BENCHMARK_POLICY else "single"
    digest = sha256(
        canonical_json(
            {
                "policy": policy,
                "scope_sha256": scope_sha256,
                "reference_models": dict(reference_models),
                "fit_through": fit_through.astimezone(UTC).isoformat(),
                "holdout_start": holdout_start.astimezone(UTC).isoformat(),
                "holdout_end": holdout_end.astimezone(UTC).isoformat(),
                "input_fingerprint": input_fingerprint,
            }
        ).encode("utf-8")
    ).hexdigest()
    return f"auto-{tag}-{digest[:32]}"


@dataclass(frozen=True, slots=True)
class FitResult:
    compared_days: int
    freeze_day: date | None
    factor: float | None


@dataclass(frozen=True, slots=True)
class HistoryDay:
    day: date
    dc_mw: float
    cap_mw: float
    hours: tuple[DetectionHour, ...]


@dataclass(frozen=True, slots=True)
class PairedHistoryDay:
    day: date
    dc_mw: float
    cap_mw: float
    solcast_hours: tuple[DetectionHour, ...]
    satellite_hours: tuple[DetectionHour, ...]


@dataclass(frozen=True, slots=True)
class BenchmarkWaiting:
    pass


@dataclass(frozen=True, slots=True)
class BenchmarkRefused:
    reason: OutageReferenceUnresolvedReason


@dataclass(frozen=True, slots=True)
class BenchmarkDecided:
    benchmark: ReferenceBenchmark | SingleSourceBenchmark
    freeze_days: Mapping[str, date]
    frozen_factors: Mapping[str, float]


type BenchmarkEvaluation = BenchmarkWaiting | BenchmarkRefused | BenchmarkDecided


def fit_source_history(days: Sequence[HistoryDay]) -> FitResult:
    """Walk ascending local days with factor 1.0 until the detector freezes a baseline."""
    state = initial_checkpoint()
    compared = 0
    for entry in days:
        daily = (
            daily_comparison(
                entry.day,
                entry.hours,
                factor=1.0,
                dc_mw=entry.dc_mw,
                cap_mw=entry.cap_mw,
            )
            if all(hour.reference for hour in entry.hours)
            else None
        )
        if daily is not None:
            compared += 1
            state, _ = advance_derating(state, entry.day, daily)
            baseline = state["baseline"]
            if baseline is not None:
                return FitResult(compared, entry.day, baseline["factor"])
    return FitResult(compared, None, None)


def evaluate_paired_history(
    days: Sequence[PairedHistoryDay],
    *,
    zone: str,
    scope_sha256: str,
    reference_models: Mapping[str, str],
    input_fingerprint: str,
    now: datetime,
    benchmark_id: str | None = None,
) -> BenchmarkEvaluation:
    if not days:
        return BenchmarkWaiting()
    ordered = sorted(days, key=lambda entry: entry.day)
    solcast_fit = fit_source_history(
        [HistoryDay(e.day, e.dc_mw, e.cap_mw, e.solcast_hours) for e in ordered]
    )
    satellite_fit = fit_source_history(
        [HistoryDay(e.day, e.dc_mw, e.cap_mw, e.satellite_hours) for e in ordered]
    )
    if (
        solcast_fit.freeze_day is None
        or solcast_fit.factor is None
        or satellite_fit.freeze_day is None
        or satellite_fit.factor is None
    ):
        unfrozen = [fit for fit in (solcast_fit, satellite_fit) if fit.freeze_day is None]
        if any(fit.compared_days >= SEED_DAYS for fit in unfrozen):
            return BenchmarkRefused(OutageReferenceUnresolvedReason.FIT_NOT_ESTABLISHED)
        return BenchmarkWaiting()
    fit_end_day = max(solcast_fit.freeze_day, satellite_fit.freeze_day)
    holdout_first_day = fit_end_day + _DAY
    evidence_last = ordered[-1].day
    if holdout_first_day > evidence_last:
        return BenchmarkWaiting()
    fit_through = local_day_bounds(fit_end_day, zone)[1].astimezone(UTC)
    holdout_start = local_day_bounds(holdout_first_day, zone)[0].astimezone(UTC)
    holdout_end = local_day_bounds(evidence_last, zone)[1].astimezone(UTC)
    actuals: dict[datetime, float | None] = {}
    solcast_expected: dict[datetime, float | None] = {}
    satellite_expected: dict[datetime, float | None] = {}
    for entry in ordered:
        if entry.day < holdout_first_day:
            continue
        sol_ok = {
            hour.starts_at: pair
            for hour in entry.solcast_hours
            if (
                pair := comparable_hour(
                    hour, factor=solcast_fit.factor, dc_mw=entry.dc_mw, cap_mw=entry.cap_mw
                )
            )
            is not None
        }
        sat_ok = {
            hour.starts_at: pair
            for hour in entry.satellite_hours
            if (
                pair := comparable_hour(
                    hour, factor=satellite_fit.factor, dc_mw=entry.dc_mw, cap_mw=entry.cap_mw
                )
            )
            is not None
        }
        for start in sorted(sol_ok.keys() & sat_ok.keys()):
            actual, sol_mwh = sol_ok[start]
            _, sat_mwh = sat_ok[start]
            actuals[start] = actual
            solcast_expected[start] = sol_mwh
            satellite_expected[start] = sat_mwh
    weeks = paired_weeks(actuals, solcast_expected, satellite_expected)
    hours = sum(week.hours for week in weeks)
    actual_total = fsum(week.actual_mwh for week in weeks)
    if not coverage_suffices(hours, len(weeks), actual_total):
        return BenchmarkWaiting()
    identifier = benchmark_id or automatic_benchmark_id(
        BENCHMARK_POLICY,
        scope_sha256,
        reference_models,
        fit_through,
        holdout_start,
        holdout_end,
        input_fingerprint,
    )
    benchmark = build_paired_benchmark(
        benchmark_id=identifier,
        scope_sha256=scope_sha256,
        fit_through=fit_through,
        holdout_start=holdout_start,
        holdout_end=holdout_end,
        actuals=actuals,
        solcast_hours=solcast_expected,
        satellite_hours=satellite_expected,
        reference_models=reference_models,
    )
    try:
        benchmark.selection(now)
    except ValidationError:
        return BenchmarkRefused(OutageReferenceUnresolvedReason.PAIRED_INCONSISTENT_WEEKS)
    return BenchmarkDecided(
        benchmark=benchmark,
        freeze_days={
            OutageReferenceSource.SOLCAST: solcast_fit.freeze_day,
            OutageReferenceSource.SATELLITE: satellite_fit.freeze_day,
        },
        frozen_factors={
            OutageReferenceSource.SOLCAST: solcast_fit.factor,
            OutageReferenceSource.SATELLITE: satellite_fit.factor,
        },
    )


def evaluate_single_source_history(
    days: Sequence[HistoryDay],
    *,
    zone: str,
    scope_sha256: str,
    reference_models: Mapping[str, str],
    requires_opposite_quarters: bool,
    input_fingerprint: str,
    now: datetime,
    benchmark_id: str | None = None,
) -> BenchmarkEvaluation:
    if not days:
        return BenchmarkWaiting()
    ordered = sorted(days, key=lambda entry: entry.day)
    fit = fit_source_history(ordered)
    if fit.freeze_day is None or fit.factor is None:
        if fit.compared_days >= SEED_DAYS:
            return BenchmarkRefused(OutageReferenceUnresolvedReason.FIT_NOT_ESTABLISHED)
        return BenchmarkWaiting()
    holdout_first_day = fit.freeze_day + _DAY
    evidence_last = ordered[-1].day
    if holdout_first_day > evidence_last:
        return BenchmarkWaiting()
    fit_through = local_day_bounds(fit.freeze_day, zone)[1].astimezone(UTC)
    holdout_start = local_day_bounds(holdout_first_day, zone)[0].astimezone(UTC)
    holdout_end = local_day_bounds(evidence_last, zone)[1].astimezone(UTC)
    holdout_rows: list[tuple[date, datetime, float, float]] = []
    for entry in ordered:
        if entry.day < holdout_first_day:
            continue
        for hour in entry.hours:
            pair = comparable_hour(hour, factor=fit.factor, dc_mw=entry.dc_mw, cap_mw=entry.cap_mw)
            if pair is not None:
                actual, expected = pair
                holdout_rows.append((entry.day, hour.starts_at, actual, expected))
    weeks_covered = {iso_week_start(row[1]) for row in holdout_rows}
    actual_total = fsum(row[2] for row in holdout_rows)
    if not coverage_suffices(len(holdout_rows), len(weeks_covered), actual_total):
        return BenchmarkWaiting()
    identifier = benchmark_id or automatic_benchmark_id(
        SINGLE_SOURCE_POLICY,
        scope_sha256,
        reference_models,
        fit_through,
        holdout_start,
        holdout_end,
        input_fingerprint,
    )
    benchmark = build_single_source_benchmark(
        benchmark_id=identifier,
        scope_sha256=scope_sha256,
        fit_through=fit_through,
        holdout_start=holdout_start,
        holdout_end=holdout_end,
        fit_freeze_day=fit.freeze_day,
        frozen_factor=fit.factor,
        requires_opposite_quarters=requires_opposite_quarters,
        holdout_rows=holdout_rows,
        reference_models=reference_models,
    )
    if (reason := benchmark.refusal_reason()) is not None:
        return BenchmarkRefused(reason)
    return BenchmarkDecided(
        benchmark=benchmark,
        freeze_days={OutageReferenceSource.SATELLITE: fit.freeze_day},
        frozen_factors={OutageReferenceSource.SATELLITE: fit.factor},
    )
