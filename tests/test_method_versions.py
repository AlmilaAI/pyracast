from datetime import date, timedelta
from decimal import Decimal

import pytest
from django.db import IntegrityError, transaction

from pyracast.db import violated_constraint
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
    PublishedSeries,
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


def test_choose_version_writes_one_row_per_slot_and_db_forbids_two_versions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.forecast_method.method import (
        OPEN_BLEND_V2,
        OPEN_BLEND_V3,
        OPEN_BLEND_V4,
        choose_version,
    )

    assert set(VERSIONS) == {OPEN_BLEND_V2, OPEN_BLEND_V3, OPEN_BLEND_V4}
    assert dict(CANDIDATES) == {}

    fixed = PanelArray(1.0, FixedMount(20.0, 180.0), -0.0035, 20.0, 0.0)
    ew = (
        PanelArray(0.5, FixedMount(10.0, 90.0), -0.0035, 20.0, 0.0),
        PanelArray(0.5, FixedMount(10.0, 270.0), -0.0035, 20.0, 0.0),
    )
    custom_tracker = PanelArray(1.0, SingleAxisMount(200.0, 0.40, 60.0, False), -0.0035, 29.0, 0.0)

    assert choose_version((DatedLayout(HISTORY_FROM, (OPEN_BLEND_V2_TRACKER,)),)) == OPEN_BLEND_V4
    assert (
        choose_version(
            (
                DatedLayout(HISTORY_FROM, (OPEN_BLEND_V2_TRACKER,)),
                DatedLayout(date(2026, 6, 1), (OPEN_BLEND_V2_TRACKER,)),
            )
        )
        == OPEN_BLEND_V4
    )
    assert choose_version((DatedLayout(HISTORY_FROM, (fixed,)),)) == OPEN_BLEND_V4
    assert choose_version((DatedLayout(HISTORY_FROM, ew),)) == OPEN_BLEND_V4
    assert choose_version((DatedLayout(HISTORY_FROM, (custom_tracker,)),)) == OPEN_BLEND_V4
    assert (
        choose_version(
            (
                DatedLayout(HISTORY_FROM, (OPEN_BLEND_V2_TRACKER,)),
                DatedLayout(date(2026, 6, 1), (fixed,)),
            )
        )
        == OPEN_BLEND_V4
    )
    assert choose_version(()) == OPEN_BLEND_V4

    system, plant = neutral_plant(monkeypatch)
    facts = enroll(system, plant, monkeypatch)
    configuration = plant.current_configuration
    assert configuration is not None

    # Tracker plant: compute_rows and failure_rows write exactly 1 row per target day (v4).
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
    assert {row.version for row in tracker_computed} == {OPEN_BLEND_V4}

    tracker_failed = issue.failure_rows(
        tracker_site, configuration, MethodIssueStatus.UNSUPPORTED_MOUNTING, {}
    )
    assert len(tracker_failed) == 3
    assert {row.version for row in tracker_failed} == {OPEN_BLEND_V4}

    # Fixed plant: compute_rows and failure_rows write exactly 1 row per target day (v4).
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
    assert {row.version for row in fixed_computed} == {OPEN_BLEND_V4}

    fixed_failed = issue.failure_rows(
        fixed_site, configuration, MethodIssueStatus.UNSUPPORTED_MOUNTING, {}
    )
    assert len(fixed_failed) == 3
    assert {row.version for row in fixed_failed} == {OPEN_BLEND_V4}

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


def test_open_blend_v4_selection_and_legacy_v2_v3_preservation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from dataclasses import replace

    from pyracast.forecast_method.contract import DatedFacts, Site
    from pyracast.forecast_method.method import (
        OPEN_BLEND_V2,
        OPEN_BLEND_V3,
        choose_version,
        forecast,
    )
    from pyracast.plants.models import METHOD_SERIES, ForecastSeries
    from tests.support.open_blend import fixed_weather_inputs

    assert set(VERSIONS) == {OPEN_BLEND_V2, OPEN_BLEND_V3, "open-blend-v4"}
    assert "open-blend-v4" in ForecastSeries.values
    assert "open-blend-v4" in [series.value for series in METHOD_SERIES]

    fixed = PanelArray(1.0, FixedMount(20.0, 180.0), -0.0035, 20.0, 0.0)
    ew = (
        PanelArray(0.5, FixedMount(10.0, 90.0), -0.0035, 20.0, 0.0),
        PanelArray(0.5, FixedMount(10.0, 270.0), -0.0035, 20.0, 0.0),
    )
    custom_tracker = PanelArray(1.0, SingleAxisMount(200.0, 0.40, 60.0, False), -0.0035, 29.0, 0.0)

    for layouts in (
        (DatedLayout(HISTORY_FROM, (OPEN_BLEND_V2_TRACKER,)),),
        (
            DatedLayout(HISTORY_FROM, (OPEN_BLEND_V2_TRACKER,)),
            DatedLayout(date(2026, 6, 1), (OPEN_BLEND_V2_TRACKER,)),
        ),
        (DatedLayout(HISTORY_FROM, (fixed,)),),
        (DatedLayout(HISTORY_FROM, ew),),
        (DatedLayout(HISTORY_FROM, (custom_tracker,)),),
        (
            DatedLayout(HISTORY_FROM, (OPEN_BLEND_V2_TRACKER,)),
            DatedLayout(date(2026, 6, 1), (fixed,)),
        ),
        (),
    ):
        assert choose_version(layouts) == "open-blend-v4"

    base = fixed_weather_inputs(
        (date(2026, 11, 30),), 80, Site(39.0, 35.0, 1000.0), "Europe/Istanbul"
    )
    first_day = base.plant.facts_by_date[0].first_day
    small_tracker = replace(
        base,
        plant=replace(base.plant, facts_by_date=(DatedFacts(first_day, 1.0, 0.8),)),
        meter=tuple(replace(hour, energy_mwh=hour.energy_mwh * 0.01) for hour in base.meter),
    )
    small_roof = replace(
        small_tracker,
        plant=replace(small_tracker.plant, layouts_by_date=(DatedLayout(first_day, ew),)),
    )

    assert forecast(OPEN_BLEND_V2, small_tracker).days[0].status == "short_analog_history"
    assert forecast(OPEN_BLEND_V3, small_roof).days[0].status == "short_analog_history"
    assert forecast("open-blend-v4", small_tracker).days[0].status == "issued"
    assert forecast("open-blend-v4", small_roof).days[0].status == "issued"
    with pytest.raises(ValueError, match="open-blend-v2 computes only its single-axis tracker"):
        forecast(OPEN_BLEND_V2, small_roof)

    system, plant = neutral_plant(monkeypatch)
    facts = enroll(system, plant, monkeypatch)
    configuration = plant.current_configuration
    assert configuration is not None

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
    assert {row.version for row in tracker_computed} == {"open-blend-v4"}
    tracker_failed = issue.failure_rows(
        tracker_site, configuration, MethodIssueStatus.UNSUPPORTED_MOUNTING, {}
    )
    assert {row.version for row in tracker_failed} == {"open-blend-v4"}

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
    assert {row.version for row in fixed_computed} == {"open-blend-v4"}
    fixed_failed = issue.failure_rows(
        fixed_site, configuration, MethodIssueStatus.UNSUPPORTED_MOUNTING, {}
    )
    assert {row.version for row in fixed_failed} == {"open-blend-v4"}

    target = SLOT.date() + timedelta(days=1)
    MethodIssue.objects.create(
        plant=plant,
        configuration=configuration,
        facts=facts,
        capacity=fixed_cap,
        version="open-blend-v4",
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
    with pytest.raises(IntegrityError) as dup_error, transaction.atomic():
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
    assert (
        getattr(getattr(dup_error.value.__cause__, "diag", None), "constraint_name", None)
        == "methodissue_slot_day_uniq"
    )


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
        ("open-blend-v2", 0),
        ("open-blend-v3", 1),
        ("open-blend-v4", 2),
        ("open-blend-v5", 3),
        ("open-blend-v5-shared", 4),
        ("open-blend-v6", 5),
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
    for offset, series in enumerate(
        ("open-blend-v4", "open-blend-v5", "open-blend-v5-shared", "open-blend-v6")
    ):
        PublishedSeries.objects.create(
            plant=plant,
            series=series,
            first_day=target + timedelta(days=offset),
            recorded_at=SLOT + timedelta(minutes=offset),
            actor=system.admin,
            reason=f"Publish {series}",
        )

    with pytest.raises(IntegrityError) as bad_version, transaction.atomic():
        MethodIssue.objects.create(
            plant=plant,
            configuration=configuration,
            facts=facts,
            capacity=capacity,
            version="open-blend-v9",
            origin=MethodIssueOrigin.LIVE,
            target_date=target + timedelta(days=5),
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
    assert violated_constraint(bad_version.value) == "methodissue_version_chk"

    with pytest.raises(IntegrityError) as bad_series, transaction.atomic():
        PublishedSeries.objects.create(
            plant=plant,
            series="open-blend-v9",
            first_day=target,
            recorded_at=SLOT,
            actor=system.admin,
            reason="Invalid series",
        )
    assert violated_constraint(bad_series.value) == "publishedseries_series_chk"

    with pytest.raises(IntegrityError) as duplicate_slot, transaction.atomic():
        MethodIssue.objects.create(
            plant=plant,
            configuration=configuration,
            facts=facts,
            capacity=capacity,
            version="open-blend-v4",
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


@pytest.mark.parametrize(
    ("version", "reads"),
    [
        ("open-blend-v2", False),
        ("open-blend-v3", False),
        ("open-blend-v4", False),
        ("open-blend-v5", True),
        ("open-blend-v5-shared", True),
        ("open-blend-v6", True),
        ("open-blend-v99", True),
    ],
)
def test_only_the_three_oldest_versions_keep_the_whole_cap(version: str, reads: bool) -> None:
    from pyracast.method_forecasts.forecast_update_scope import reads_inverter_ac

    assert reads_inverter_ac([MethodIssue(version=version)]) is reads
