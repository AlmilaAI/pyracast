from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from math import fsum, isfinite
from re import fullmatch

from django.core.exceptions import ValidationError

from pyracast.incidents.detection_state import OutageReferenceSource
from pyracast.method_forecasts.assemble import canonical_json

MIN_PAIRED_HOURS = 48
MIN_PAIRED_WEEKS = 3
BENCHMARK_POLICY = "paired_holdout_v1"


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
