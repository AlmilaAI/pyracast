import json
import sys
from collections import defaultdict
from dataclasses import asdict
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from math import fsum, isfinite
from typing import Any

from django.core.exceptions import ValidationError
from django.core.management import BaseCommand, CommandError
from django.utils import timezone

from pyracast.incidents.detection_state import OutageReferenceSource
from pyracast.method_forecasts.assemble import canonical_json
from pyracast.method_forecasts.outage_reference_benchmark import (
    ReferenceBenchmark,
    WeeklyErrors,
    iso_week_start,
    scope_digest,
)

MAX_REFERENCE_MODEL_LENGTH = 100


def _utc(value: str) -> datetime:
    stamp = datetime.fromisoformat(value)
    if stamp.utcoffset() is None:
        raise ValueError("An offset is required on every timestamp.")
    return stamp.astimezone(UTC)


def _scope(series: dict[str, Any]) -> str:
    scope = series["scope"]
    if set(scope) != {"plant_id", "configuration_id", "meter_identity_id"}:
        raise ValueError("Each series needs a plant, configuration and meter scope.")
    ids = [scope["plant_id"], scope["configuration_id"]]
    if scope["meter_identity_id"] is not None:
        ids.append(scope["meter_identity_id"])
    if any(type(pk) is not int or pk <= 0 for pk in ids):
        raise ValueError("Scope identifiers must be positive integers.")
    return scope_digest(**scope)


def _reference_model(series: dict[str, Any]) -> str:
    model = series.get("reference_model")
    if type(model) is not str or not 0 < len(model) <= MAX_REFERENCE_MODEL_LENGTH:
        raise ValueError(
            "Each reference series names its reference model in at most "
            f"{MAX_REFERENCE_MODEL_LENGTH} characters."
        )
    return model


def _hours(
    series: dict[str, Any], first: datetime, last: datetime, *, measured: bool
) -> dict[datetime, float | None]:
    result: dict[datetime, float | None] = {}
    fields = {"start", "end", "mwh"}
    if measured:
        fields.add("eligible")
    for row in series["hours"]:
        if set(row) != fields or (measured and type(row["eligible"]) is not bool):
            raise ValueError("Only the measured series carries the shared boolean eligibility.")
        start, end = _utc(row["start"]), _utc(row["end"])
        if (
            start.minute
            or start.second
            or start.microsecond
            or end - start != timedelta(hours=1)
            or not first <= start < end <= last
        ):
            raise ValueError("Each interval must be a complete UTC hour inside the holdout.")
        if start in result:
            raise ValueError("A series contains a duplicate UTC hour.")
        value = row["mwh"]
        if value is not None and (
            type(value) not in (int, float) or not isfinite(value) or value < 0
        ):
            raise ValueError("Energy must be finite nonnegative MWh or null.")
        result[start] = value if not measured or row["eligible"] else None
    return result


def _week(monday: date, rows: list[tuple[float, float, float]]) -> WeeklyErrors:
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


def build_report(document: dict[str, Any], now: datetime) -> dict[str, object]:
    measured, solcast, satellite = (document[name] for name in ("measured", "solcast", "satellite"))
    scope = _scope(measured)
    if _scope(solcast) != scope or _scope(satellite) != scope:
        raise ValueError("The three series must name the same measurement scope.")
    fit, first, last = (
        _utc(document[key]) for key in ("fit_through", "holdout_start", "holdout_end")
    )
    reference_models: dict[str, str] = {
        OutageReferenceSource.SOLCAST: _reference_model(solcast),
        OutageReferenceSource.SATELLITE: _reference_model(satellite),
    }
    actuals = _hours(measured, first, last, measured=True)
    solcast_hours = _hours(solcast, first, last, measured=False)
    satellite_hours = _hours(satellite, first, last, measured=False)
    paired: defaultdict[date, list[tuple[float, float, float]]] = defaultdict(list)
    for start in sorted(actuals.keys() & solcast_hours.keys() & satellite_hours.keys()):
        actual = actuals[start]
        solcast_mwh, satellite_mwh = solcast_hours[start], satellite_hours[start]
        if actual is not None and solcast_mwh is not None and satellite_mwh is not None:
            paired[iso_week_start(start)].append((actual, solcast_mwh, satellite_mwh))
    weeks = tuple(_week(monday, rows) for monday, rows in paired.items())
    report: dict[str, object] = {
        "benchmark_id": document["benchmark_id"],
        "scope_sha256": scope,
        "fit_through": fit.isoformat(),
        "holdout_start": first.isoformat(),
        "holdout_end": last.isoformat(),
        "weekly": [dict(asdict(week), starts_on=week.starts_on.isoformat()) for week in weeks],
        "reference_models": reference_models,
    }
    digest = sha256(canonical_json(report).encode("utf-8")).hexdigest()
    benchmark = ReferenceBenchmark(
        document["benchmark_id"], digest, scope, fit, first, last, weeks, reference_models
    )
    benchmark.selection(now)
    report["evidence_sha256"] = digest
    return report


class Command(BaseCommand):
    help = "Build a paired outage reference benchmark from scoped hourly JSON on stdin."

    def handle(self, *args: object, **options: object) -> None:
        try:
            report = build_report(json.load(sys.stdin), timezone.now())
        except ValidationError as error:
            raise CommandError(error.messages[0]) from error
        except (KeyError, OverflowError, TypeError, ValueError) as error:
            raise CommandError(f"Invalid hourly benchmark input: {error}") from error
        self.stdout.write(canonical_json(report))
