from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from math import isfinite
from typing import Any, Literal, cast

from django.db import connection
from django.db.models import Q, QuerySet
from django.db.models.functions import ExtractHour

from pyracast.openmeteo.series import HOUR, stamp

from .contracts import (
    CONTRACT_META_KEYS,
    VALUE_ARRAYS,
    contract_digest,
    run_contract_fields,
    weather_hosts,
)
from .models import HostedRun, HostedRunEvidence, WeatherGridChange, WeatherGridDisposition
from .plan import LEAD_DAYS, Kind
from .selection import metadata_valid

GRID_CHANGE_LOCK_SPACE = 0x50595747
type Comparability = Literal[
    "incompatible_contract",
    "invalid_metadata",
    "insufficient_evidence",
    "incompatible_request",
    "comparable",
]
type Transition = Literal["cell", "height", "both", "unchanged"]


def _stored_profile(run: HostedRun, evidence: HostedRunEvidence) -> dict[str, Any] | None:
    contract, domains = evidence.contract, evidence.domain_evidence
    if not isinstance(contract, dict) or not isinstance(domains, dict):
        return None
    fields = run_contract_fields(run)
    if not fields.items() <= contract.items():
        return None
    profile = {k: v for k, v in contract.items() if k not in fields}
    if evidence.legacy:
        profile.pop("recorded_request", None)
    elif "recorded_request" in profile:
        return None
    if (
        not profile.keys() >= CONTRACT_META_KEYS
        or profile["contract_version"] != evidence.contract_version
        or profile["mode"] != run.mode
        or profile["model"] != run.model
        or profile["kind"] != run.kind
        or profile["hour_count"] != run.hour_count
        or profile["lead_days"] != LEAD_DAYS.get(cast(Kind, run.kind))
        or profile["product"] != ("single_run" if run.run_time else "previous_runs")
        or not isinstance(profile["applicable_domains"], list)
        or domains.get("configured_domains") != profile["applicable_domains"]
        or contract_digest(profile) != evidence.contract_sha256
    ):
        return None
    return profile


def _coordinate(value: str, expected: Decimal, limit: int) -> bool:
    try:
        raw = Decimal(value)
    except InvalidOperation:
        return False
    return (
        raw.is_finite()
        and raw.copy_abs() <= limit
        and raw == expected
        and not (raw.is_zero() and raw.is_signed())
    )


def _matches_request(run: HostedRun, profile: dict[str, Any], request: dict[str, Any]) -> bool:
    if any(
        not isinstance(profile[k], str) or request.get(k) != profile[k]
        for k in ("endpoint", "path")
    ) or request.get("host") not in weather_hosts(run.mode, profile["endpoint"]):
        return False
    params: dict[str, str] = {}
    for pair in request["params"]:
        if (
            not isinstance(pair, list)
            or len(pair) != 2
            or not all(isinstance(v, str) for v in pair)
        ):
            return False
        key, value = pair
        if key in params or key.casefold() == "apikey":
            return False
        params[key] = value
    variables = profile["requested_variables"]
    fixed = {k: v for k, v in profile.items() if k not in CONTRACT_META_KEYS}
    if (
        not _coordinate(params.pop("latitude", ""), run.latitude, 90)
        or not _coordinate(params.pop("longitude", ""), run.longitude, 180)
        or not isinstance(variables, list)
        or not variables
        or not all(isinstance(v, str) and v for v in variables)
        or not all(isinstance(v, str) for v in fixed.values())
        or ("elevation" in fixed and profile["elevation_treatment"] == "provider_default_dem")
    ):
        return False
    first = run.first_hour.astimezone(UTC)
    times = (
        {"run": stamp(run.run_time.astimezone(UTC)), "forecast_hours": str(run.hour_count + 1)}
        if run.run_time
        else {"start_hour": stamp(first + HOUR), "end_hour": stamp(first + run.hour_count * HOUR)}
    )
    return params == {**fixed, "models": run.model, "hourly": ",".join(variables), **times}


def classify_run_comparability(run: HostedRun, evidence: HostedRunEvidence | None) -> Comparability:
    if evidence is None or (profile := _stored_profile(run, evidence)) is None:
        return "incompatible_contract"
    metadata = run.cell_latitude, run.cell_longitude, run.elevation_m
    if not all(map(isfinite, metadata)) or not metadata_valid(*metadata):
        return "invalid_metadata"
    request = evidence.contract.get("recorded_request") if evidence.legacy else run.request
    if not isinstance(request, dict) or not isinstance(request.get("params"), list):
        return "insufficient_evidence"
    if not _matches_request(run, profile, request):
        return "incompatible_request"
    return "comparable"


def classify_pair(before: HostedRun, after: HostedRun) -> Transition:
    moved = (before.cell_latitude, before.cell_longitude) != (
        after.cell_latitude,
        after.cell_longitude,
    )
    height = before.elevation_m != after.elevation_m
    if moved:
        return "both" if height else "cell"
    return "height" if height else "unchanged"


def lock_grid_series(
    latitude: Decimal,
    longitude: Decimal,
    mode: str,
    contract_version: int,
    contract_sha256: str,
    model: str,
    kind: str,
    first_hour: datetime,
) -> None:
    key = (
        f"{latitude or 0:.2f}|{longitude or 0:.2f}|{mode}|{contract_version}|"
        f"{contract_sha256}|{model}|{kind}|{first_hour.astimezone(UTC).hour:02d}"
    )
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT pg_advisory_xact_lock(%s, hashtext(%s))", [GRID_CHANGE_LOCK_SPACE, key]
        )


def _nearest(rows: QuerySet[HostedRun]) -> HostedRun | None:
    for row in rows.iterator(chunk_size=16):
        if classify_run_comparability(row, row.evidence) == "comparable":
            return row
    return None


def record_grid_changes_for_run(
    run: HostedRun, evidence: HostedRunEvidence, *, detected_at: datetime
) -> None:
    if classify_run_comparability(run, evidence) != "comparable":
        return
    series = (
        HostedRun.objects.select_related("evidence")
        .defer(*VALUE_ARRAYS)
        .alias(cycle=ExtractHour("first_hour", tzinfo=UTC))
        .filter(
            latitude=run.latitude,
            longitude=run.longitude,
            mode=run.mode,
            model=run.model,
            kind=run.kind,
            cycle=run.first_hour.astimezone(UTC).hour,
            evidence__contract_version=evidence.contract_version,
            evidence__contract_sha256=evidence.contract_sha256,
        )
    )
    previous = _nearest(
        series.filter(
            Q(first_hour__lt=run.first_hour) | Q(first_hour=run.first_hour, version__lt=run.version)
        ).order_by("-first_hour", "-version")
    )
    following = _nearest(
        series.filter(
            Q(first_hour__gt=run.first_hour) | Q(first_hour=run.first_hour, version__gt=run.version)
        ).order_by("first_hour", "version")
    )
    WeatherGridChange.objects.bulk_create(
        [
            WeatherGridChange(before_id=a.pk, after_id=b.pk, detected_at=detected_at)
            for a, b in ((previous, run), (run, following))
            if a and b and classify_pair(a, b) != "unchanged"
        ],
        ignore_conflicts=True,
    )


class DispositionOutcome(StrEnum):
    FORBIDDEN = "forbidden"
    SUPPORT_VISIT_ACTIVE = "support_visit_active"
    SESSION_ENDED = "session_ended"
    INVALID_INPUT = "invalid_input"
    NOT_FOUND = "not_found"
    CONFLICT = "conflict"
    RECORDED = "recorded"


def insert_disposition(
    *,
    change_id: int,
    expected_before_run_id: int,
    expected_after_run_id: int,
    actor_id: int,
    reason: str,
    reviewed_at: datetime,
) -> DispositionOutcome:
    change = WeatherGridChange.objects.select_for_update().filter(pk=change_id).first()
    if change is None:
        return DispositionOutcome.NOT_FOUND
    if (
        change.before_id != expected_before_run_id
        or change.after_id != expected_after_run_id
        or WeatherGridDisposition.objects.filter(change=change).exists()
    ):
        return DispositionOutcome.CONFLICT
    WeatherGridDisposition.objects.create(
        change=change, actor_id=actor_id, reason=reason, reviewed_at=reviewed_at
    )
    return DispositionOutcome.RECORDED
