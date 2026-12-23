import json
from dataclasses import dataclass
from datetime import date, timedelta
from hashlib import sha256

import pytest

from pyracast.incidents.detection_state import OutageDetectionScan
from pyracast.method_forecasts import outage_reference_runtime as reference
from pyracast.method_forecasts import outage_runtime
from pyracast.method_forecasts.outage_reference_benchmark import scope_digest
from pyracast.method_forecasts.outage_sources import current_reference_models
from pyracast.plants.capacity import capacity_rows, current_capacity
from pyracast.plants.models import ProductionObservation
from tests.support.outage_reference import (
    day_range,
    make_unbound_plant,
    midday,
    seed_satellite_matched_production,
)

pytestmark = pytest.mark.django_db(transaction=True)

LAST_DAY = date(2026, 7, 10)


@dataclass(frozen=True)
class Case:
    outcome: str
    first_day: date = date(2026, 6, 1)
    measured_from: date | None = date(2026, 6, 1)
    in_satellite_area: bool = True
    gathers_from: date | None = None


@pytest.mark.parametrize(
    "case",
    [
        pytest.param(Case("ready", gathers_from=date(2026, 6, 1)), id="ready"),
        pytest.param(Case("waiting", measured_from=date(2026, 7, 9)), id="too-few-measured-days"),
        pytest.param(
            Case("waiting", first_day=date(2026, 7, 11), measured_from=None), id="no-finished-day"
        ),
        pytest.param(
            Case("area_unsupported", in_satellite_area=False), id="outside-the-satellite-area"
        ),
    ],
)
def test_unchanged_evidence_keeps_the_fingerprint_that_spares_a_refused_plant_a_rescan(
    monkeypatch: pytest.MonkeyPatch, case: Case
) -> None:
    now = midday(LAST_DAY + timedelta(days=1))
    approved_at = midday(case.first_day) - timedelta(hours=2)
    harness = make_unbound_plant(monkeypatch, approved_at=approved_at, first_day=case.first_day)
    if case.measured_from is not None:
        seed_satellite_matched_production(
            harness,
            day_range(case.measured_from, LAST_DAY),
            ghi_wm2=600.0,
            ratio_for_day=0.80,
            recorded_at=approved_at,
        )
    monkeypatch.setattr("django.utils.timezone.now", lambda: now)
    monkeypatch.setattr(
        reference, "satellite_area_supported", lambda *_place: case.in_satellite_area
    )
    scan = OutageDetectionScan.objects.create(
        plant=harness.plant, configuration=harness.configuration, next_scan_at=now
    )
    claim = outage_runtime._claim(scan.pk, now)
    assert claim is not None

    snapshot = reference._read_reference_snapshot(claim)

    configuration = harness.configuration
    capacity = current_capacity(harness.plant.pk)
    newest = ProductionObservation.objects.order_by("-pk").first()
    evidence = {
        "scope_sha256": scope_digest(harness.plant.pk, configuration.pk, None),
        "reference_models": current_reference_models(configuration, capacity_rows(capacity)),
        "capacity_id": capacity.pk,
        "evidence_first": case.first_day.isoformat(),
        "evidence_last": LAST_DAY.isoformat(),
        "gather_first": None if case.gathers_from is None else case.gathers_from.isoformat(),
        "incident_revision_ids": [],
        "observation_watermark": None if newest is None else newest.pk,
        "effective_meter_snapshot_ids": [],
        "meter_withdrawal_ids": [],
        "eligible_solcast_snapshot_ids": [],
        "ghi_coverage_digest": "" if case.gathers_from is None else sha256(b"[]").hexdigest(),
    }
    written = json.dumps(evidence, sort_keys=True, separators=(",", ":")).encode()
    assert snapshot.early_outcome == case.outcome
    assert snapshot.input_fingerprint == sha256(written).hexdigest()
