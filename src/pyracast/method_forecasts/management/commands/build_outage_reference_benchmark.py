import json
import sys
from datetime import UTC, datetime, timedelta
from math import isfinite
from typing import Any

from django.core.exceptions import ValidationError
from django.core.management import BaseCommand, CommandError
from django.utils import timezone

from pyracast.incidents.detection_state import OutageReferenceSource
from pyracast.method_forecasts.assemble import canonical_json
from pyracast.method_forecasts.outage_reference_benchmark import (
    build_paired_benchmark,
    paired_report_payload,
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
    benchmark = build_paired_benchmark(
        benchmark_id=document["benchmark_id"],
        scope_sha256=scope,
        fit_through=fit,
        holdout_start=first,
        holdout_end=last,
        actuals=actuals,
        solcast_hours=solcast_hours,
        satellite_hours=satellite_hours,
        reference_models=reference_models,
    )
    benchmark.selection(now)
    report = paired_report_payload(
        benchmark_id=benchmark.identifier,
        scope_sha256=benchmark.scope_sha256,
        fit_through=benchmark.fit_through,
        holdout_start=benchmark.holdout_start,
        holdout_end=benchmark.holdout_end,
        weeks=benchmark.weeks,
        reference_models=benchmark.reference_models,
    )
    report["evidence_sha256"] = benchmark.evidence_sha256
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
