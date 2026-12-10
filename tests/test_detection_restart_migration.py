from datetime import UTC, date, datetime, time, timedelta
from typing import Any

import pytest
from django.db import connection, migrations
from django.db.migrations.loader import MigrationLoader

from pyracast.incidents.detection_state import (
    OutageDetectionScan,
    OutageReferenceDecision,
    OutageReferenceSource,
)
from pyracast.incidents.models import OutageCandidate, OutageCandidateEvidence
from pyracast.method_forecasts.outage_runtime import _claim, _publish, evaluate_claim
from pyracast.plants.outage_signals import initial_checkpoint
from tests.support.migrations import forward, historical_create, historical_rows, migrate_schema
from tests.support.outage_scan import (
    decision_evidence,
    earlier_configuration,
    history_limit,
    readings,
    record_outage,
    reference_series,
    serve_ghi,
    site_midnight,
)
from tests.support.plant_capacity import MORNING, TODAY, CapacitySite, make_capacity_site, period

pytestmark = pytest.mark.django_db(transaction=True)

PREVIOUS = ("incidents", "0009_outage_effect")
DAY = timedelta(days=1)
HOUR = timedelta(hours=1)
FIRST = date(2026, 11, 1)
SCANNED = TODAY - 3 * DAY
DEBT_COLUMNS = (
    "restart_owed_from",
    "restart_owed_configuration_id",
    "restart_owed_meter_id",
    "scanned_from",
)


def at(day: date, hour: int) -> datetime:
    return datetime.combine(day, time(hour), UTC)


def release_migration() -> Any:
    loader = MigrationLoader(connection)
    [leaf] = loader.graph.leaf_nodes("incidents")
    assert leaf != PREVIOUS, "No migration follows the outage effect migration."
    return loader.graph.nodes[leaf]


def window(day: date) -> dict[str, Any]:
    return {
        "day": day.isoformat(),
        "begins": at(day, 7).isoformat(),
        "ends": at(day, 12).isoformat(),
        "actual_mwh": 390.0,
        "expected_mwh": 390.0,
        "compared_hours": 5,
        "comparison_intervals": [[at(day, 7).isoformat(), at(day, 12).isoformat()]],
        "deficit_intervals": [],
        "satellite_ghi": [],
        "reference_snapshot_ids": [],
        "meter_sources": ["manual"],
        "meter_observation_ids": [],
        "meter_snapshot_ids": [],
    }


def candidate(schema: Any, site: CapacitySite, configuration_id: int, **values: Any) -> Any:
    configuration = site.plant.current_configuration
    assert configuration is not None
    starts = at(SCANNED - 10 * DAY, 8)
    row = historical_create(
        schema,
        OutageCandidate,
        plant_id=site.plant.pk,
        kind="persistent_derating",
        priority="yellow",
        starts_at=starts,
        ends_at=None,
        observed_through=starts + 4 * HOUR,
        actual_mwh=50.0,
        expected_mwh=78.0,
        severity=0.36,
        evidence={
            "configuration_id": configuration_id,
            "measurement_basis": configuration.measurement_basis,
            "meter_identity_revision_id": None,
            **reference_series(configuration, OutageReferenceSource.SATELLITE),
            "compared_hours": 4,
        },
        evidence_start=starts,
        evidence_end=starts + 4 * HOUR,
        evaluated_at=MORNING - DAY,
        algorithm_version="frozen-reference-derating-v1",
        tracked_from=starts,
        tracked_through=starts + 4 * HOUR,
        tracked_support=[[starts.isoformat(), (starts + 4 * HOUR).isoformat()]],
        **values,
    )
    historical_create(
        schema,
        OutageCandidateEvidence,
        candidate_id=row.pk,
        revision=1,
        support=[[starts.isoformat(), (starts + 4 * HOUR).isoformat()]],
    )
    return row


def stored(model: type[Any]) -> list[dict[str, Any]]:
    return list(model.objects.order_by("pk").values())


def test_the_release_leaves_scans_references_and_candidates_as_they_were(
    monkeypatch: pytest.MonkeyPatch, settings: Any
) -> None:
    scanned = make_capacity_site(monkeypatch, [period(FIRST, 100, 130, 28)])
    earlier = earlier_configuration(scanned, monkeypatch, at(FIRST, 6))
    record_outage(
        scanned.system,
        scanned.plant,
        site_midnight(scanned, SCANNED + 2 * DAY),
        site_midnight(scanned, SCANNED + 3 * DAY),
        "plant_stopped",
    )
    for day in (SCANNED + DAY, SCANNED + 2 * DAY):
        readings(scanned.system, scanned.plant, day, set(), healthy_mwh=78)
    unscanned = make_capacity_site(monkeypatch, [period(FIRST, 100, 130, 28)], label="unscanned")
    serve_ghi(monkeypatch, settings)

    schema = migrate_schema(PREVIOUS)
    configuration = scanned.plant.current_configuration
    assert configuration is not None
    baseline = {"factor": 1.0, "windows": [window(SCANNED - 20 * DAY)]}
    historical_create(
        schema,
        OutageDetectionScan,
        plant_id=scanned.plant.pk,
        configuration_id=configuration.pk,
        next_scan_at=MORNING - DAY,
        claimed_until=MORNING + HOUR,
        processed_through=SCANNED,
        evaluated_at=MORNING - DAY,
        last_usable_at=at(SCANNED, 12),
        data_status="available",
        checkpoint={
            "detector": initial_checkpoint()
            | reference_series(configuration, OutageReferenceSource.SATELLITE)
            | {"baseline": baseline, "healthy_through": at(SCANNED, 12).isoformat()},
            "meter_identity": None,
            "generation": "before-the-release",
        },
    )
    historical_create(
        schema,
        OutageReferenceDecision,
        configuration_id=configuration.pk,
        meter_identity_id=None,
        source=OutageReferenceSource.SATELLITE,
        evidence=decision_evidence(configuration),
    )
    ongoing = candidate(schema, scanned, configuration.pk, status="ongoing")
    stale = candidate(schema, scanned, earlier, status="stale")
    unscanned_configuration = unscanned.plant.current_configuration
    assert unscanned_configuration is not None
    historical_create(
        schema,
        OutageDetectionScan,
        plant_id=unscanned.plant.pk,
        configuration_id=unscanned_configuration.pk,
        next_scan_at=MORNING,
        data_status="reference_unverified",
    )
    historical_create(
        schema,
        OutageReferenceDecision,
        configuration_id=unscanned_configuration.pk,
        meter_identity_id=None,
        source=OutageReferenceSource.SATELLITE,
        evidence=decision_evidence(unscanned_configuration),
    )
    scans_before = list(historical_rows(schema, OutageDetectionScan).order_by("pk").values())
    decisions = list(historical_rows(schema, OutageReferenceDecision).order_by("pk").values())
    candidates = list(historical_rows(schema, OutageCandidate).order_by("pk").values())
    evidence = list(historical_rows(schema, OutageCandidateEvidence).order_by("pk").values())

    forward()

    operations = release_migration().operations
    assert not [
        operation
        for operation in operations
        if isinstance(operation, migrations.RunPython | migrations.RunSQL)
    ]
    scans_after = stored(OutageDetectionScan)
    assert [{key: row[key] for key in DEBT_COLUMNS} for row in scans_after] == [
        dict.fromkeys(DEBT_COLUMNS)
    ] * 2
    assert [
        {key: value for key, value in row.items() if key not in DEBT_COLUMNS} for row in scans_after
    ] == scans_before
    assert stored(OutageReferenceDecision) == decisions
    assert stored(OutageCandidate) == candidates
    assert stored(OutageCandidateEvidence) == evidence

    scan = OutageDetectionScan.objects.get(plant=scanned.plant)
    assert _claim(scan.pk, MORNING) is None
    after_lease = MORNING + HOUR
    claim = _claim(scan.pk, after_lease)
    assert claim is not None
    assert claim.generation == "before-the-release"
    _publish(claim, evaluate_claim(claim, after_lease), after_lease)
    scan.refresh_from_db()
    assert (scan.processed_through, scan.data_status, scan.scanned_from) == (
        SCANNED + DAY,
        "recorded_outage",
        None,
    )
    detector = scan.checkpoint["detector"]
    assert detector["baseline"] == baseline
    assert datetime.fromisoformat(detector["healthy_through"]).date() == SCANNED + DAY
    assert scan.checkpoint["generation"] == "before-the-release"
    assert stored(OutageCandidate) == candidates
    assert {row["id"] for row in candidates} == {ongoing.pk, stale.pk}

    fresh = OutageDetectionScan.objects.get(plant=unscanned.plant)
    seeding = _claim(fresh.pk, after_lease)
    assert seeding is not None
    assert seeding.previous is None
    _publish(seeding, evaluate_claim(seeding, after_lease), after_lease)
    fresh.refresh_from_db()
    assert fresh.scanned_from == seeding.start_day == history_limit(unscanned)
