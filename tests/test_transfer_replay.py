from datetime import date, timedelta

import pytest

from pyracast.accounts.authorization import Platform
from pyracast.connections.models import SiteBinding
from pyracast.forecasts.models import ForecastSnapshot
from pyracast.plants.activation import activate_calibration
from pyracast.plants.models import ForecastIssuance, Plant, PlantConfiguration
from pyracast.plants.numerics import MODEL_VERSION
from tests.support.domain import NOW, System
from tests.support.incident_calibration import incident
from tests.support.plant_operations import make_plant, publish_snapshot, ready_run, snapshot_for

pytestmark = pytest.mark.django_db(transaction=True)

DAY = date(2026, 11, 10)


def _declare_tracking(system: System, plant: Plant) -> None:
    SiteBinding.objects.filter(pk=system.binding.pk).update(dc_capacity_kw=1)
    PlantConfiguration.objects.filter(plant=plant).update(mounting_type="tracking")


def _stored(plant: Plant, snapshot: ForecastSnapshot) -> ForecastIssuance:
    return ForecastIssuance.objects.get(plant=plant, snapshot=snapshot, target_date=DAY)


def test_saved_forecast_keeps_its_calibration_after_the_transfer_model_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    run = ready_run(system, plant)
    activate_calibration(
        Platform(system.admin), system.tenant.pk, system.region.pk, plant.pk, run.pk
    )
    source = publish_snapshot(snapshot_for(system, DAY, collected_at=NOW))
    saved = _stored(plant, source)
    assert saved.calibration_id == run.pk
    assert saved.payloads["60"]["model_version"] == MODEL_VERSION
    _declare_tracking(system, plant)
    assert _stored(plant, source).payloads == saved.payloads
    assert ForecastIssuance.objects.count() == 1
    fresh = _stored(plant, source)
    payload = fresh.payloads["30"]
    assert fresh.calibration_id == run.pk
    assert payload["factor"] == 0.5
    assert payload["model_version"] == MODEL_VERSION
    assert "uncalibrated" not in payload["quality_flags"]
    assert fresh.payloads == saved.payloads
    assert ForecastIssuance.objects.count() == 1


def test_outage_scenario_replays_the_transfer_model_of_its_saved_forecast(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    incident(system, plant, NOW - timedelta(hours=1), None)
    source = publish_snapshot(snapshot_for(system, DAY, collected_at=NOW))
    _declare_tracking(system, plant)
    result = _stored(plant, source)
    normal = result.payloads["60"]
    scenario = result.outage_scenarios["60"]["result"]
    assert normal["model_version"] == scenario["model_version"] == MODEL_VERSION
    assert scenario["partial_energy_mwh"] == pytest.approx(0.5 * normal["partial_energy_mwh"])
