from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from pyracast.accounts.authorization import Platform
from pyracast.incidents.detection_state import (
    OutageDetectionScan,
    OutageReferenceDecision,
    OutageReferenceSource,
)
from pyracast.incidents.models import OutageCandidate, OutageCandidateEvidence
from pyracast.method_forecasts import outage_runtime
from pyracast.method_forecasts.outage_reference_benchmark import (
    ReferenceBenchmark,
    WeeklyErrors,
    scope_digest,
)
from pyracast.method_forecasts.outage_runtime import (
    _claim,
    _historical_limit,
    _meter_identity,
    _publish,
    evaluate_claim,
    record_outage_reference,
    request_outage_rescan,
)
from pyracast.plants.models import Plant, PlantConfiguration, ProductionObservation
from pyracast.plants.outage_signals import DetectionHour, ReferencePiece, initial_checkpoint
from tests.support.domain import System
from tests.support.plant_capacity import MORNING, CapacitySite

HOUR = timedelta(hours=1)
DAY = timedelta(days=1)
BENCHMARK_START = datetime(2026, 10, 5, tzinfo=UTC)
UNSERIALIZED = frozenset({"id", "revision", "evaluated_at"})
EARLIER_SATELLITE_MODEL = "dwd_sis_europe_africa_v4"

type Hours = list[tuple[float, float]]

HEALTHY: Hours = [(60.0, 60.0)] * 5
STOP_AT_END: Hours = [(60.0, 60.0), (60.0, 60.0), (60.0, 0.0), (60.0, 0.0), (20.0, 20.0)]
STOP_AT_START: Hours = [(60.0, 0.0), (60.0, 0.0), (60.0, 60.0), (60.0, 60.0)]
STOP_THEN_RECOVERY: Hours = [(60.0, 0.0), (60.0, 0.0), (60.0, 60.0)]
J1_STOP_AT_END: Hours = [(60.0, 60.0), (60.0, 60.0), (60.0, 0.0), (60.0, 0.0)]
J1_WEAK_THEN_STOP: Hours = [(60.0, 15.0), (60.0, 0.0), (60.0, 0.0), (60.0, 60.0)]


def benchmark(
    winner: OutageReferenceSource, *, first: datetime = BENCHMARK_START
) -> ReferenceBenchmark:
    weeks = []
    for offset, hours, actual, lower in ((0, 16, 80, 2), (1, 18, 90, 9), (2, 30, 150, 21)):
        solcast, satellite = (lower, hours)
        if winner == OutageReferenceSource.SATELLITE:
            solcast, satellite = satellite, solcast
        weeks.append(
            WeeklyErrors(
                first.date() + offset * 7 * DAY,
                hours,
                actual,
                solcast,
                1,
                satellite,
                -1,
            )
        )
    return ReferenceBenchmark(
        "fixture-v1", "a" * 64, "b" * 64, first, first, first + 21 * DAY, tuple(weeks), {}
    )


def scan_days(monkeypatch: pytest.MonkeyPatch, days: dict[date, Hours]) -> None:
    """Serve each day's hours from 09:00 UTC as (reference MW, measured MWh) pairs."""

    def comparable_day(
        configuration: object, day: date, *args: object, **kwargs: object
    ) -> tuple[DetectionHour, ...]:
        start = datetime.combine(day, time(9), UTC)
        return tuple(
            DetectionHour(
                start + index * HOUR,
                start + (index + 1) * HOUR,
                (ReferencePiece(1, power, None),),
                measured,
            )
            for index, (power, measured) in enumerate(days.get(day, ()))
        )

    monkeypatch.setattr(outage_runtime, "comparable_day", comparable_day)


def reference_models_of(configuration: PlantConfiguration) -> dict[str, str]:
    """The reference model of each source's series for a configuration, written out by hand."""
    binding = configuration.binding
    tracker = configuration.mounting_type == "tracking"
    solcast_tracker = (
        tracker
        and binding is not None
        and binding.dc_capacity_kw is not None
        and binding.dc_capacity_kw > 0
        and 0 <= binding.losses_percent < 100
    )
    plane = "tracking-geometry-transfer-v1" if tracker else "horizontal-irradiance-v1"
    return {
        OutageReferenceSource.SATELLITE: f"dwd_sis_europe_africa_v4/{plane}",
        OutageReferenceSource.SOLCAST: (
            "tracking-geometry-transfer-v1" if solcast_tracker else "reference-power-transfer-v1"
        ),
    }


def reference_series(configuration: PlantConfiguration, source: str) -> dict[str, str]:
    return {
        "reference_source": source,
        "reference_model": reference_models_of(configuration)[source],
    }


def legacy_state(source: str, **fields: object) -> dict[str, object]:
    """A detector state as stored before reference series were named: it has no reference_model
    key at all."""
    state: dict[str, object] = {**initial_checkpoint(), **fields, "reference_source": source}
    del state["reference_model"]
    return state


def decision_evidence(configuration: PlantConfiguration) -> dict[str, object]:
    return {"reference_models": reference_models_of(configuration)}


def configuration_of(site: CapacitySite) -> PlantConfiguration:
    site.plant.refresh_from_db()
    configuration = site.plant.current_configuration
    assert configuration is not None
    return configuration


def new_scan(site: CapacitySite, *, now: datetime = MORNING) -> OutageDetectionScan:
    configuration = configuration_of(site)
    identity = _meter_identity(configuration).identity
    decisions = OutageReferenceDecision.objects.filter(
        configuration=configuration, meter_identity_id=identity
    )
    decision = decisions.order_by("-pk").first() or OutageReferenceDecision.objects.create(
        configuration=configuration,
        meter_identity_id=identity,
        source=OutageReferenceSource.SOLCAST,
        evidence=decision_evidence(configuration),
    )
    OutageDetectionScan.objects.filter(plant=site.plant).delete()
    return OutageDetectionScan.objects.create(
        plant=site.plant,
        configuration=configuration,
        next_scan_at=now,
        checkpoint={
            "detector": initial_checkpoint() | reference_series(configuration, decision.source),
            "meter_identity": identity,
        },
    )


def scan_through(scan: OutageDetectionScan, last: date, *, now: datetime = MORNING) -> None:
    for _ in range(60):
        scan.refresh_from_db()
        if scan.processed_through is not None and scan.processed_through >= last:
            return
        OutageDetectionScan.objects.filter(pk=scan.pk).update(next_scan_at=now)
        claim = _claim(scan.pk, now)
        assert claim is not None
        claim = replace(claim, end_day=min(claim.end_day, last))
        _publish(claim, evaluate_claim(claim, now), now)
    raise AssertionError(f"the scan did not reach {last}")


def listed(site: CapacitySite) -> list[dict[str, Any]]:
    response = site.client.get(f"{site.plant_url}outage-candidates/")
    assert response.status_code == 200, response.content
    return [
        {key: value for key, value in row.items() if key not in UNSERIALIZED}
        for row in response.json()["results"]
    ]


@dataclass(frozen=True)
class ScanOutcome:
    candidates: list[dict[str, Any]]
    processed_through: date | None
    detector: object


def outcome(site: CapacitySite) -> ScanOutcome:
    scan = OutageDetectionScan.objects.get(plant=site.plant)
    return ScanOutcome(listed(site), scan.processed_through, scan.checkpoint["detector"])


def history_limit(site: CapacitySite, *, now: datetime = MORNING) -> date:
    configuration = configuration_of(site)
    today = now.astimezone(ZoneInfo(configuration.timezone)).date()
    return _historical_limit(
        configuration, today, _meter_identity(configuration).replacement_starts_at
    )


def fresh_scan(site: CapacitySite, *batch_ends: date, now: datetime = MORNING) -> ScanOutcome:
    """Scan again from nothing but the reviewed candidates, their evidence and recorded outages."""
    rows = OutageCandidate.objects.filter(plant=site.plant)
    pending = rows.filter(review_status="pending")
    OutageCandidateEvidence.objects.filter(candidate__in=pending).delete()
    pending.delete()
    for row in rows:
        reviewed = OutageCandidateEvidence.objects.filter(candidate=row).latest("revision")
        row.tracked_from = row.starts_at
        row.tracked_through = row.observed_through
        row.tracked_support = reviewed.support
        row.save(update_fields=("tracked_from", "tracked_through", "tracked_support"))
    scan = new_scan(site, now=now)
    for last in batch_ends:
        scan_through(scan, last, now=now)
    return outcome(site)


def restart(
    kind: str,
    site: CapacitySite,
    *,
    entry: int = 2,
    row: dict[str, Any] | None = None,
    now: datetime = MORNING,
) -> None:
    configuration = configuration_of(site)
    if kind == "capacity":
        assert row is not None
        response = site.save("correct", entry=entry, **row)
        assert response.status_code == 200, response.content
    elif kind == "rescan":
        request_outage_rescan(
            Platform(site.system.admin), site.plant.pk, reason="Corrected meter readings", now=now
        )
    else:
        assert kind == "reference"
        record_outage_reference(
            site.plant.pk,
            configuration_id=configuration.pk,
            meter_identity_id=_meter_identity(configuration).identity,
            benchmark=replace(
                benchmark(OutageReferenceSource.SATELLITE),
                scope_sha256=scope_digest(
                    site.plant.pk, configuration.pk, _meter_identity(configuration).identity
                ),
                reference_models=reference_models_of(configuration),
            ),
            now=now,
        )


def readings(
    system: System, plant: Plant, day: date, low_indices: set[int], *, healthy_mwh: float = 55.0
) -> None:
    utc_start = datetime.combine(day, datetime.min.time(), tzinfo=UTC)
    configuration_id = plant.current_configuration_id
    assert configuration_id is not None
    ProductionObservation.objects.bulk_create(
        [
            ProductionObservation(
                plant=plant,
                configuration_id=configuration_id,
                starts_at=utc_start + index * HOUR,
                ends_at=utc_start + (index + 1) * HOUR,
                energy_mwh=0 if index in low_indices else healthy_mwh,
                recorded_by=system.member,
                source="tenant-entered",
            )
            for index in range(5, 14)
        ],
    )
