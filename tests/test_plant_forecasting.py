from dataclasses import replace
from datetime import date, timedelta
from typing import Any, cast

import pytest
from django.core.exceptions import PermissionDenied, ValidationError

from pyracast.accounts.authorization import Member, Platform
from pyracast.accounts.models import Membership
from pyracast.forecasts.faults import CalculationOutOfRangeError, DamagedStoredDataError
from pyracast.method_forecasts.capacity_save import save_capacity
from pyracast.plants import forecasting
from pyracast.plants.activation import activate_calibration
from pyracast.plants.capacity import Correct, Row, capacity_rows
from pyracast.plants.forecasting import power_intervals, power_limit
from pyracast.plants.history import plant_outlook
from pyracast.plants.models import (
    CalibrationActivation,
    CalibrationRun,
    ForecastIssuance,
    PlantConfiguration,
)
from pyracast.plants.numerics import MODEL_VERSION
from pyracast.plants.operations import revise_plant
from pyracast.plants.parameters import PlantParameters
from tests.support.domain import NOW, declared_start
from tests.support.invariants import stored_again
from tests.support.method_issues import capacity_of, rows_at
from tests.support.plant_operations import (
    make_plant,
    make_provider_plant,
    publish_snapshot,
    ready_run,
    snapshot_for,
)

pytestmark = pytest.mark.django_db(transaction=True)
DAY = date(2026, 11, 8)


def test_native_clipping_zero_missingness_and_immutable_issuance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_provider_plant(monkeypatch)
    source = snapshot_for(system, DAY, power_kw=0)
    source.normalized_intervals[0]["power_kw"] = 120 / 130
    source.normalized_intervals[1]["power_kw"] = 80 / 130
    stored_again(source)
    configuration = plant.current_configuration
    assert configuration is not None
    rows = rows_at(plant.pk, source.collected_at)
    assert [
        interval.power_mw
        for interval in power_intervals(
            source, configuration, model_version=MODEL_VERSION, rows=rows
        )[:2]
    ] == [120.0, 80.0]
    publish_snapshot(source)
    issuance = ForecastIssuance.objects.get(plant=plant, snapshot=source)
    numerical = issuance.payloads["60"]
    assert numerical["energy_mwh"] == 90.0
    assert numerical["intervals"][0]["energy_mwh"] == 90.0
    assert numerical["intervals"][1]["energy_mwh"] == 0
    assert numerical["complete"]
    assert "geometry_not_modeled" in numerical["quality_flags"]
    assert ForecastIssuance.objects.count() == 1
    source.normalized_intervals[1]["power_kw"] = None
    stored_again(source)
    issuance.refresh_from_db()
    assert issuance.payloads["60"] == numerical
    assert set(issuance.payloads) == {"60"}


def test_absent_configuration_and_source_are_explicit(monkeypatch: pytest.MonkeyPatch) -> None:
    system, plant = make_plant(monkeypatch)
    access = Member(system.member)
    result = plant_outlook(
        access,
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        target_date=DAY,
        resolution_minutes=15,
    )
    assert result["freshness"] == "missing"
    assert result["unavailable_reason"] == "forecast_unavailable"
    assert result["result"] is None
    PlantConfiguration.objects.update(created_at=NOW)
    result = plant_outlook(
        access,
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        target_date=DAY,
        resolution_minutes=60,
    )
    assert result["freshness"] == "missing"
    assert result["unavailable_reason"] == "configuration_unavailable"
    assert result["configuration_id"] is None
    assert result["result"] is None


@pytest.mark.parametrize(
    "arguments",
    [
        {"resolution_minutes": 30},
        {"resolution_minutes": True},
        {"target_date": date(2025, 1, 1)},
        {"target_date": date(2027, 1, 1)},
    ],
)
def test_forecast_input_bounds(monkeypatch: pytest.MonkeyPatch, arguments: dict[str, Any]) -> None:
    system, plant = make_plant(monkeypatch)
    values: dict[str, Any] = {"target_date": DAY, "resolution_minutes": 60}
    values.update(arguments)
    membership = Membership.objects.get(user=system.member, tenant=system.tenant)
    with pytest.raises(ValidationError):
        plant_outlook(
            Member(system.member),
            system.tenant.pk,
            system.region.pk,
            plant.pk,
            **values,
        )
    membership.delete()
    with pytest.raises(PermissionDenied):
        plant_outlook(
            Member(system.member),
            system.tenant.pk,
            system.region.pk,
            plant.pk,
            **values,
        )


@pytest.mark.parametrize("future_field", [None, "completed_at", "cutoff_at", "created_at"])
def test_active_calibration_is_available_at_issuance(
    monkeypatch: pytest.MonkeyPatch, future_field: str | None
) -> None:
    system, plant = make_provider_plant(monkeypatch)
    source = snapshot_for(system, DAY)
    run = ready_run(system, plant)
    activation = activate_calibration(
        Platform(system.admin), system.tenant.pk, system.region.pk, plant.pk, run.pk
    )
    eligible = source.collected_at - timedelta(hours=1)
    CalibrationRun.objects.filter(pk=run.pk).update(
        created_at=eligible, cutoff_at=eligible, completed_at=eligible
    )
    CalibrationActivation.objects.filter(pk=activation.pk).update(created_at=eligible)
    if future_field is not None:
        CalibrationRun.objects.filter(pk=run.pk).update(**{future_field: NOW})
    publish_snapshot(source)
    issuance = ForecastIssuance.objects.get(plant=plant, target_date=DAY)
    result: dict[str, Any] = {
        "calibration_id": issuance.calibration_id,
        "result": issuance.payloads["60"],
    }
    assert result["calibration_id"] == (run.pk if future_field is None else None)
    assert cast(dict[str, Any], result["result"])["factor"] == (0.5 if future_field is None else 1)


def test_historical_issuance_survives_revision_at_both_resolutions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_provider_plant(monkeypatch)
    snapshot = publish_snapshot(snapshot_for(system, DAY))
    stored = ForecastIssuance.objects.get(plant=plant, snapshot=snapshot)
    original = stored.payloads
    configuration_id = stored.configuration_id
    revised = revise_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        PlantParameters(
            production_start=declared_start(plant),
            measurement_basis="ac_generation",
            name="New",
        ),
    )
    stored.refresh_from_db()
    assert stored.configuration_id == configuration_id
    assert stored.configuration_id != revised.current_configuration_id
    assert stored.payloads == original
    assert set(stored.payloads) == {"60"}
    assert stored.payloads["60"]["energy_mwh"] == 24 * (0.4 * 130.0)
    assert stored.payloads["60"]["energy_mwh"] == sum(
        row["energy_mwh"] for row in stored.payloads["60"]["intervals"]
    )


def test_measurement_basis_determines_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    system, plant = make_provider_plant(monkeypatch)
    assert plant.current_configuration_id is not None
    configuration = PlantConfiguration.objects.get(pk=plant.current_configuration_id)
    capacity = Row(1, DAY, 100.0, 120.0, inverter_capacity_mw=110.0)
    assert power_limit(configuration, capacity) == 100
    configuration.measurement_basis = "ac_generation"
    assert power_limit(configuration, capacity) == 110
    assert power_limit(configuration, Row(1, DAY, 100.0, 120.0, inverter_capacity_mw=None)) is None
    configuration.save()
    snapshot = publish_snapshot(snapshot_for(system, DAY))
    stored = ForecastIssuance.objects.get(plant=plant, snapshot=snapshot)
    assert "output_limit_unknown" in stored.payloads["60"]["quality_flags"]


@pytest.mark.parametrize("value", [True, -1, float("inf"), "bad"])
def test_corrupt_source_power_is_rejected(monkeypatch: pytest.MonkeyPatch, value: object) -> None:
    system, plant = make_provider_plant(monkeypatch)
    assert plant.current_configuration_id is not None
    source = snapshot_for(system, DAY)
    source.normalized_intervals[0]["power_kw"] = value
    configuration = PlantConfiguration.objects.select_related("binding").get(
        pk=plant.current_configuration_id
    )
    with pytest.raises(DamagedStoredDataError) as damage:
        power_intervals(
            source,
            configuration,
            model_version=MODEL_VERSION,
            rows=rows_at(plant.pk, source.collected_at),
        )
    assert (damage.value.kind, damage.value.fault) == ("forecast_snapshot", "ValueError")


def test_corrupt_source_metadata_and_changed_timezone(monkeypatch: pytest.MonkeyPatch) -> None:
    system, plant = make_provider_plant(monkeypatch)
    assert plant.current_configuration_id is not None
    source = snapshot_for(system, DAY)
    configuration = PlantConfiguration.objects.select_related("binding").get(
        pk=plant.current_configuration_id
    )
    binding = configuration.binding
    assert binding is not None
    rows = rows_at(plant.pk, source.collected_at)
    binding.capacity_kw = float("inf")
    with pytest.raises(ValueError, match="Invalid reference capacity"):
        power_intervals(source, configuration, model_version=MODEL_VERSION, rows=rows)
    binding.capacity_kw = 1
    source.normalized_intervals[0]["start"] = 1
    with pytest.raises(DamagedStoredDataError) as damage:
        power_intervals(source, configuration, model_version=MODEL_VERSION, rows=rows)
    assert (damage.value.kind, damage.value.fault) == ("forecast_snapshot", "ValueError")
    system.region.timezone = "UTC"
    system.region.save()
    replay = plant_outlook(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        target_date=DAY,
        resolution_minutes=60,
    )
    assert replay["result"] is None
    assert replay["unavailable_reason"] == "forecast_unavailable"


@pytest.mark.parametrize("power_kw", [0.4, 2.0])
def test_an_extreme_capacity_cannot_compute_a_new_reference_figure(
    monkeypatch: pytest.MonkeyPatch, power_kw: float
) -> None:
    system, plant = make_provider_plant(monkeypatch)
    day = NOW.date() + timedelta(days=1)
    source = publish_snapshot(snapshot_for(system, day, power_kw=power_kw, collected_at=NOW))
    stored = ForecastIssuance.objects.get(plant=plant, snapshot=source)
    frozen = stored.payloads
    configuration_id = plant.current_configuration_id
    listed = capacity_of(plant)
    (row,) = capacity_rows(listed)
    save_capacity(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        listed.revision,
        Correct(replace(row, export_limit_mw=1e308, dc_capacity_mw=1e308)),
    )
    plant.refresh_from_db()
    assert configuration_id is not None
    assert plant.current_configuration_id == configuration_id
    configuration = PlantConfiguration.objects.select_related("binding").get(pk=configuration_id)
    with pytest.raises(CalculationOutOfRangeError, match="must be finite"):
        forecasting.forecast_payload(
            configuration,
            source,
            None,
            day,
            60,
            model_version=MODEL_VERSION,
            rows=capacity_rows(capacity_of(plant)),
        )
    stored.refresh_from_db()
    assert stored.payloads == frozen
    assert stored.configuration_id == configuration.pk
    assert ForecastIssuance.objects.count() == 1


def test_pure_projection_claims_archive_selection_only_after_publication(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_provider_plant(monkeypatch)
    configuration = plant.current_configuration
    assert configuration is not None
    source = snapshot_for(system, DAY)
    projected = forecasting.forecast_payload(
        configuration,
        source,
        None,
        DAY,
        60,
        model_version=MODEL_VERSION,
        rows=rows_at(plant.pk, source.collected_at),
    )
    provenance = cast(dict[str, Any], projected["provenance"])
    assert provenance["selection_policy"] == "single-snapshot-forecast-projection-v1"
    assert "published_at" not in provenance
    assert not ForecastIssuance.objects.exists()
    publish_snapshot(source)
    issued = ForecastIssuance.objects.get(snapshot=source)
    published = issued.payloads["60"]
    assert (
        published["provenance"]["selection_policy"] == "latest-published-pre-daylight-issuance-v1"
    )
    assert published["provenance"]["published_at"] == source.collected_at.isoformat()
    assert published["energy_mwh"] == projected["energy_mwh"]
