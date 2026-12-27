from datetime import timedelta
from decimal import Decimal

import pytest
from django.db import IntegrityError, transaction

from pyracast.db import violated_constraint
from pyracast.method_forecasts import issue
from pyracast.method_forecasts.inputs import WeatherSite, prepare
from pyracast.method_forecasts.runtime import plant_facts
from pyracast.openmeteo.access import Mode
from pyracast.plants.capacity import CapacityArray, Row, record_capacity
from pyracast.plants.models import (
    ArrayPlacement,
    CapacityOrigin,
    ForecastSeries,
    MethodIssue,
    MethodIssueOrigin,
    MethodIssueStatus,
    MountKind,
    ThermalClass,
)
from tests.support.method_issues import (
    HISTORY_FROM,
    SLOT,
    accept_any_record,
    capacity_of,
    enroll,
    neutral_plant,
)

pytestmark = pytest.mark.django_db(transaction=True)


def test_each_layout_gets_one_row_per_target_day(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = neutral_plant(monkeypatch)
    facts = enroll(system, plant, monkeypatch)
    configuration = plant.current_configuration
    assert configuration is not None

    # Tracker plant: compute_rows and failure_rows write exactly 1 row per target day.
    tracker_site = WeatherSite(
        plant_facts(system.region, facts),
        facts,
        capacity_of(plant),
        SLOT,
        Mode.PAID,
        measurement_basis="net_export",
    )
    prepared_tracker = prepare(tracker_site, SLOT, {})
    accept_any_record(monkeypatch)
    tracker_computed = issue.compute_rows(
        tracker_site, configuration, prepared_tracker, lambda: 0.01
    )
    assert len(tracker_computed) == len(prepared_tracker.inputs.target_days)
    assert {row.version for row in tracker_computed} == {ForecastSeries.OPEN_BLEND_V7}

    tracker_failed = issue.failure_rows(
        tracker_site, configuration, MethodIssueStatus.UNSUPPORTED_MOUNTING, {}
    )
    assert len(tracker_failed) == 3
    assert {row.version for row in tracker_failed} == {ForecastSeries.OPEN_BLEND_V7}

    # Fixed plant: compute_rows and failure_rows write exactly 1 row per target day.
    fixed_array = CapacityArray(
        dc_share=Decimal("1.000000"),
        placement=ArrayPlacement.ROOF,
        mount=MountKind.FIXED,
        tilt=15.0,
        azimuth=180.0,
        gamma_pdc=-0.0035,
        thermal_class=ThermalClass.SEMI_INTEGRATED,
    )
    fixed_cap = record_capacity(
        plant,
        (Row(1, HISTORY_FROM, 20.0, 24.0, arrays=(fixed_array,)),),
        actor=system.admin,
        origin=CapacityOrigin.PLATFORM,
        recorded_at=SLOT - timedelta(days=1),
        revision=capacity_of(plant).revision + 1,
    )
    fixed_site = WeatherSite(
        plant_facts(system.region, facts),
        facts,
        fixed_cap,
        SLOT,
        Mode.PAID,
        measurement_basis="net_export",
    )
    prepared_fixed = prepare(fixed_site, SLOT, {})
    fixed_computed = issue.compute_rows(fixed_site, configuration, prepared_fixed, lambda: 0.01)
    assert len(fixed_computed) == len(prepared_fixed.inputs.target_days)
    assert {row.version for row in fixed_computed} == {ForecastSeries.OPEN_BLEND_V7}

    fixed_failed = issue.failure_rows(
        fixed_site, configuration, MethodIssueStatus.UNSUPPORTED_MOUNTING, {}
    )
    assert len(fixed_failed) == 3
    assert {row.version for row in fixed_failed} == {ForecastSeries.OPEN_BLEND_V7}


def test_method_version_series_and_slot_uniqueness_constraints(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = neutral_plant(monkeypatch)
    facts = enroll(system, plant, monkeypatch)
    configuration = plant.current_configuration
    assert configuration is not None
    capacity = capacity_of(plant)
    target = SLOT.date() + timedelta(days=1)

    for version, offset in (
        ("open-blend-v6", 0),
        ("open-blend-v7", 1),
        # Of a later release: the database holds no list of versions.
        ("open-blend-v99", 2),
    ):
        MethodIssue.objects.create(
            plant=plant,
            configuration=configuration,
            facts=facts,
            capacity=capacity,
            version=version,
            origin=MethodIssueOrigin.LIVE,
            target_date=target + timedelta(days=offset),
            slot_at=SLOT,
            reference_at=SLOT,
            cutoff_at=SLOT + timedelta(days=1),
            issued_at=SLOT,
            mode="paid",
            status=MethodIssueStatus.ISSUED,
            payloads={"60": {}},
            outage_scenarios={"60": None},
            steps=[{}],
            inputs={},
            diagnostics={},
        )

    with pytest.raises(IntegrityError) as duplicate_slot, transaction.atomic():
        MethodIssue.objects.create(
            plant=plant,
            configuration=configuration,
            facts=facts,
            capacity=capacity,
            version="open-blend-v7",
            origin=MethodIssueOrigin.LIVE,
            target_date=target,
            slot_at=SLOT,
            reference_at=SLOT,
            cutoff_at=SLOT + timedelta(days=1),
            issued_at=SLOT,
            mode="paid",
            status=MethodIssueStatus.ISSUED,
            payloads={"60": {}},
            outage_scenarios={"60": None},
            steps=[{}],
            inputs={},
            diagnostics={},
        )
    assert violated_constraint(duplicate_slot.value) == "methodissue_slot_day_uniq"
