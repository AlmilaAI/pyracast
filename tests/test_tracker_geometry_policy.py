from datetime import date, datetime, timedelta
from typing import Any, cast

import pytest

from pyracast.accounts.authorization import Platform
from pyracast.connections.models import SiteBinding
from pyracast.forecasts.models import ForecastSnapshot
from pyracast.local_time import local_day_bounds
from pyracast.plants import tracking
from pyracast.plants.activation import activate_calibration
from pyracast.plants.calibration_data import build_calibration_dataset
from pyracast.plants.capacity import Row
from pyracast.plants.forecasting import forecast_payload, power_intervals, power_limit
from pyracast.plants.incident_forecasts import incident_scenario
from pyracast.plants.models import CalibrationRun, ForecastIssuance, Plant, PlantConfiguration
from pyracast.plants.numerics import MODEL_VERSION
from pyracast.plants.tracking import MODEL_V1, MODEL_V2
from pyracast.plants.training import run_calibration
from pyracast.plants.transfer import reference_power_mw, transfer_model
from tests.support.domain import NOW, ProviderSystem
from tests.support.incident_calibration import incident
from tests.support.method_issues import rows_at
from tests.support.plant_operations import (
    make_provider_plant,
    publish_snapshot,
    ready_run,
    request_run,
    snapshot_for,
)
from tests.support.plant_training import history

pytestmark = pytest.mark.django_db(transaction=True)

DAY = date(2026, 11, 10)
VERSIONS = [MODEL_V1, MODEL_V2]


def _tracking_plant(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[ProviderSystem, Plant, PlantConfiguration]:
    system, plant = make_provider_plant(monkeypatch, mounting_type="tracking")
    SiteBinding.objects.filter(pk=system.binding.pk).update(dc_capacity_kw=1)
    return system, plant, _configuration(plant)


def _configuration(plant: Plant) -> PlantConfiguration:
    return PlantConfiguration.objects.select_related("binding").get(plant=plant)


def _default(monkeypatch: pytest.MonkeyPatch, model: str) -> None:
    monkeypatch.setattr(tracking, "DEFAULT_MODEL", model)


def _calibration(system: ProviderSystem, plant: Plant, model: str) -> CalibrationRun:
    run = ready_run(system, plant)
    run.result["transfer_model"] = model
    run.save(update_fields=("result",))
    return run


def _activate(system: ProviderSystem, plant: Plant, run: CalibrationRun) -> None:
    activate_calibration(
        Platform(system.admin), system.tenant.pk, system.region.pk, plant.pk, run.pk
    )


def _new_payload(
    configuration: PlantConfiguration,
    snapshot: ForecastSnapshot,
    calibration: CalibrationRun | None,
    day: date,
    resolution: int,
) -> dict[str, object]:
    rows = rows_at(configuration.plant_id, snapshot.collected_at)
    return forecast_payload(
        configuration,
        snapshot,
        calibration,
        day,
        resolution,
        model_version=transfer_model(configuration, calibration, rows),
        rows=rows,
    )


def _powers(payload: dict[str, object]) -> list[object]:
    return [row["mean_power_mw"] for row in cast(list[dict[str, object]], payload["intervals"])]


@pytest.mark.parametrize("default", VERSIONS)
def test_new_forecasts_and_calibrations_record_and_use_the_default_version(
    monkeypatch: pytest.MonkeyPatch, default: str
) -> None:
    system, plant, configuration = _tracking_plant(monkeypatch)
    _default(monkeypatch, default)
    snapshot = publish_snapshot(snapshot_for(system, DAY, collected_at=NOW))
    issuance = ForecastIssuance.objects.get()
    assert set(issuance.payloads) == {"15", "60"}
    payload = issuance.payloads["60"]
    quarter_payload = issuance.payloads["15"]
    assert quarter_payload["resolution_minutes"] == 15
    assert quarter_payload["energy_mwh"] == payload["energy_mwh"]
    assert len(quarter_payload["intervals"]) == 4 * len(payload["intervals"])
    assert issuance.model_version == payload["model_version"] == default
    limit = power_limit(configuration, Row(1, DAY, 100.0, 130.0))
    assert limit is not None
    rows = rows_at(configuration.plant_id, snapshot.collected_at)
    native_powers = [
        reference_power_mw(
            configuration,
            datetime.fromisoformat(row["start"]),
            datetime.fromisoformat(row["end"]),
            row["power_kw"],
            model_version=default,
            dc_capacity_mw=130.0,
            rows=rows,
        )
        for row in snapshot.normalized_intervals
    ]
    assert [
        interval.power_mw
        for interval in power_intervals(snapshot, configuration, model_version=default, rows=rows)
    ] == native_powers
    half_hour_powers = [min(limit, power) for power in native_powers]
    assert _powers(payload) == [
        half_hour_powers[index] * 0.5 + half_hour_powers[index + 1] * 0.5
        for index in range(0, len(half_hour_powers), 2)
    ]
    history(system, plant)
    run = request_run(system, plant)
    assert run_calibration(run.pk, NOW)
    run.refresh_from_db()
    assert run.result["transfer_model"] == default
    pieces = [
        piece
        for observation in run.dataset_manifest["observations"]
        for piece in observation["intervals"]
    ]
    assert pieces
    assert [piece["power_mw"] for piece in pieces] == [
        reference_power_mw(
            configuration,
            datetime.fromisoformat(piece["start"]),
            datetime.fromisoformat(piece["end"]),
            0.4,
            model_version=default,
            dc_capacity_mw=130.0,
            rows=rows,
        )
        for piece in pieces
    ]


def test_the_two_versions_give_tracking_plants_different_numbers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, _, configuration = _tracking_plant(monkeypatch)
    snapshot = snapshot_for(system, DAY, collected_at=NOW)
    payloads = {}
    for default in VERSIONS:
        _default(monkeypatch, default)
        payloads[default] = _new_payload(configuration, snapshot, None, DAY, 60)
    assert _powers(payloads[MODEL_V1]) != _powers(payloads[MODEL_V2])
    assert payloads[MODEL_V1]["model_version"] == MODEL_V1
    assert payloads[MODEL_V2]["model_version"] == MODEL_V2


def test_an_outage_scenario_replays_the_version_recorded_in_its_forecast(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant, configuration = _tracking_plant(monkeypatch)
    _default(monkeypatch, MODEL_V1)
    first = _calibration(system, plant, MODEL_V1)
    _activate(system, plant, first)
    incident(system, plant, NOW - timedelta(hours=1), None)
    snapshot = snapshot_for(system, DAY, collected_at=NOW)

    def scenario() -> dict[str, Any]:
        outlook = {
            "plant_id": plant.pk,
            "configuration_id": configuration.pk,
            "calibration_id": first.pk,
            "result": _new_payload(configuration, snapshot, first, DAY, 60),
        }
        return cast(dict[str, Any], incident_scenario(outlook, DAY, 60, NOW).scenario)

    under_v1 = scenario()
    _default(monkeypatch, MODEL_V2)
    assert scenario() == under_v1
    assert under_v1["result"]["model_version"] == MODEL_V1
    assert under_v1["status"] == "estimated"


def test_an_outage_scenario_keeps_the_outlooks_geometry_version_when_evidence_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant, configuration = _tracking_plant(monkeypatch)
    _default(monkeypatch, MODEL_V1)
    first = _calibration(system, plant, MODEL_V1)
    _activate(system, plant, first)
    snapshot = snapshot_for(system, DAY, collected_at=NOW)
    normal = _new_payload(configuration, snapshot, first, DAY, 60)
    outlook = {
        "plant_id": plant.pk,
        "configuration_id": configuration.pk,
        "calibration_id": first.pk,
        "result": normal,
    }
    window, _ = local_day_bounds(first.window_end, system.binding.timezone)
    incident(system, plant, window + timedelta(hours=9), window + timedelta(hours=10))
    incident(system, plant, NOW - timedelta(hours=1), None)
    under_v1 = incident_scenario(outlook, DAY, 60, NOW)
    scenario = cast(dict[str, Any], under_v1.scenario)
    assert under_v1.evidence_changed is True
    assert "calibration_evidence_changed" in scenario["result"]["quality_flags"]
    assert normal["model_version"] == scenario["result"]["model_version"] == MODEL_V1
    assert normal["factor"] == scenario["result"]["factor"] == first.factor
    _default(monkeypatch, MODEL_V2)
    assert incident_scenario(outlook, DAY, 60, NOW) == under_v1


def test_a_v1_calibration_keeps_its_plant_on_v1_until_a_refit_under_v2_is_activated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant, configuration = _tracking_plant(monkeypatch)
    _default(monkeypatch, MODEL_V1)
    first = _calibration(system, plant, MODEL_V1)
    _activate(system, plant, first)
    snapshot = publish_snapshot(snapshot_for(system, DAY, collected_at=NOW))
    under_v1 = _new_payload(configuration, snapshot, first, DAY, 60)
    issuance = ForecastIssuance.objects.get()
    assert (issuance.calibration_id, issuance.model_version, issuance.factor) == (
        first.pk,
        MODEL_V1,
        0.5,
    )
    _default(monkeypatch, MODEL_V2)
    assert _new_payload(configuration, snapshot, first, DAY, 60) == under_v1
    assert under_v1["model_version"] == MODEL_V1
    assert _new_payload(configuration, snapshot, None, DAY, 60)["model_version"] == MODEL_V2
    second = _calibration(system, plant, MODEL_V2)
    _activate(system, plant, second)
    refit = _new_payload(configuration, snapshot, second, DAY, 60)
    _default(monkeypatch, MODEL_V1)
    assert _new_payload(configuration, snapshot, second, DAY, 60) == refit
    assert refit["model_version"] == MODEL_V2
    assert _powers(refit) != _powers(under_v1)


@pytest.mark.parametrize(("default", "incumbent"), [(MODEL_V1, 0.5), (MODEL_V2, 1.0)])
def test_a_refit_is_compared_only_with_an_incumbent_fitted_under_its_own_version(
    monkeypatch: pytest.MonkeyPatch, default: str, incumbent: float
) -> None:
    system, plant, configuration = _tracking_plant(monkeypatch)
    history(system, plant)
    first = _calibration(system, plant, MODEL_V1)
    _activate(system, plant, first)
    _default(monkeypatch, default)
    refit = request_run(system, plant)
    dataset = build_calibration_dataset(refit, configuration)
    assert dataset.transfer_model == default
    assert dataset.incumbent_factor == incumbent
    assert dataset.incumbent_is_active is (default == MODEL_V1)


def test_fixed_plants_are_identical_under_both_default_versions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_provider_plant(monkeypatch)
    configuration = _configuration(plant)
    history(system, plant)
    snapshot = snapshot_for(system, DAY, collected_at=NOW)
    results = []
    for default in VERSIONS:
        _default(monkeypatch, default)
        run = request_run(system, plant)
        assert run_calibration(run.pk, NOW)
        run.refresh_from_db()
        payload = _new_payload(configuration, snapshot, None, DAY, 60)
        assert payload["model_version"] == run.result["transfer_model"] == MODEL_VERSION
        results.append(
            (
                run.status,
                run.factor,
                run.result,
                run.dataset_manifest,
                run.dataset_sha256,
                payload,
            )
        )
    assert results[0] == results[1]
