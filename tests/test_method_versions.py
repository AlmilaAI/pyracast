from datetime import date, timedelta
from decimal import Decimal

import pytest
from django.db import IntegrityError, transaction

from pyracast.forecast_method.candidates import CANDIDATES
from pyracast.forecast_method.contract import (
    DatedLayout,
    FixedMount,
    PanelArray,
    SingleAxisMount,
)
from pyracast.forecast_method.method import OPEN_BLEND_V2_TRACKER, VERSIONS
from pyracast.method_forecasts import issue
from pyracast.method_forecasts.inputs import WeatherSite, prepare
from pyracast.method_forecasts.runtime import plant_facts
from pyracast.openmeteo.access import Mode
from pyracast.plants.capacity import CapacityArray, Row, record_capacity
from pyracast.plants.models import (
    ArrayPlacement,
    CapacityOrigin,
    MethodIssue,
    MethodIssueOrigin,
    MethodIssueStatus,
    MountKind,
    ThermalClass,
)
from tests.support.method_issues import HISTORY_FROM, SLOT, capacity_of, enroll, neutral_plant

pytestmark = pytest.mark.django_db(transaction=True)


def test_choose_version_writes_one_row_per_slot_and_db_forbids_two_versions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.forecast_method.method import OPEN_BLEND_V2, OPEN_BLEND_V3, choose_version

    assert set(VERSIONS) == {OPEN_BLEND_V2, OPEN_BLEND_V3}
    assert dict(CANDIDATES) == {}

    fixed = PanelArray(1.0, FixedMount(20.0, 180.0), -0.0035, 20.0, 0.0)
    ew = (
        PanelArray(0.5, FixedMount(10.0, 90.0), -0.0035, 20.0, 0.0),
        PanelArray(0.5, FixedMount(10.0, 270.0), -0.0035, 20.0, 0.0),
    )
    custom_tracker = PanelArray(1.0, SingleAxisMount(200.0, 0.40, 60.0, False), -0.0035, 29.0, 0.0)

    assert choose_version((DatedLayout(HISTORY_FROM, (OPEN_BLEND_V2_TRACKER,)),)) == OPEN_BLEND_V2
    assert (
        choose_version(
            (
                DatedLayout(HISTORY_FROM, (OPEN_BLEND_V2_TRACKER,)),
                DatedLayout(date(2026, 6, 1), (OPEN_BLEND_V2_TRACKER,)),
            )
        )
        == OPEN_BLEND_V2
    )
    assert choose_version((DatedLayout(HISTORY_FROM, (fixed,)),)) == OPEN_BLEND_V3
    assert choose_version((DatedLayout(HISTORY_FROM, ew),)) == OPEN_BLEND_V3
    assert choose_version((DatedLayout(HISTORY_FROM, (custom_tracker,)),)) == OPEN_BLEND_V3
    assert (
        choose_version(
            (
                DatedLayout(HISTORY_FROM, (OPEN_BLEND_V2_TRACKER,)),
                DatedLayout(date(2026, 6, 1), (fixed,)),
            )
        )
        == OPEN_BLEND_V3
    )
    assert choose_version(()) == OPEN_BLEND_V3

    system, plant = neutral_plant(monkeypatch)
    facts = enroll(system, plant, monkeypatch)
    configuration = plant.current_configuration
    assert configuration is not None

    # Tracker plant: compute_rows and failure_rows write exactly 1 row per target day (v2).
    tracker_site = WeatherSite(
        plant_facts(system.region, facts),
        facts,
        capacity_of(plant),
        SLOT,
        Mode.PAID,
        measurement_basis="net_export",
    )
    prepared_v2 = prepare(tracker_site, SLOT, {})
    v2_computed = issue.compute_rows(tracker_site, configuration, prepared_v2, lambda: 0.01)
    assert len(v2_computed) == len(prepared_v2.inputs.target_days)
    assert {row.version for row in v2_computed} == {OPEN_BLEND_V2}

    v2_failed = issue.failure_rows(
        tracker_site, configuration, MethodIssueStatus.UNSUPPORTED_MOUNTING, {}
    )
    assert len(v2_failed) == 3
    assert {row.version for row in v2_failed} == {OPEN_BLEND_V2}

    # Fixed plant: compute_rows and failure_rows write exactly 1 row per target day (v3).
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
    prepared_v3 = prepare(fixed_site, SLOT, {})
    v3_computed = issue.compute_rows(fixed_site, configuration, prepared_v3, lambda: 0.01)
    assert len(v3_computed) == len(prepared_v3.inputs.target_days)
    assert {row.version for row in v3_computed} == {OPEN_BLEND_V3}

    v3_failed = issue.failure_rows(
        fixed_site, configuration, MethodIssueStatus.UNSUPPORTED_MOUNTING, {}
    )
    assert len(v3_failed) == 3
    assert {row.version for row in v3_failed} == {OPEN_BLEND_V3}

    # PostgreSQL forbids two versions for the same (plant, slot_at, target_date).
    target = SLOT.date() + timedelta(days=1)
    MethodIssue.objects.create(
        plant=plant,
        configuration=configuration,
        facts=facts,
        capacity=fixed_cap,
        version=OPEN_BLEND_V2,
        origin=MethodIssueOrigin.LIVE,
        target_date=target,
        slot_at=SLOT,
        reference_at=SLOT,
        cutoff_at=SLOT + timedelta(days=1),
        issued_at=SLOT,
        mode="paid",
        status=MethodIssueStatus.SHORT_METER_HISTORY,
        inputs={},
        diagnostics={},
    )
    with pytest.raises(IntegrityError) as error, transaction.atomic():
        MethodIssue.objects.create(
            plant=plant,
            configuration=configuration,
            facts=facts,
            capacity=fixed_cap,
            version=OPEN_BLEND_V3,
            origin=MethodIssueOrigin.LIVE,
            target_date=target,
            slot_at=SLOT,
            reference_at=SLOT,
            cutoff_at=SLOT + timedelta(days=1),
            issued_at=SLOT,
            mode="paid",
            status=MethodIssueStatus.SHORT_METER_HISTORY,
            inputs={},
            diagnostics={},
        )
    assert (
        getattr(getattr(error.value.__cause__, "diag", None), "constraint_name", None)
        == "methodissue_slot_day_uniq"
    )
