from datetime import date, datetime, timedelta

import pytest
from django.utils import timezone

from pyracast.accounts.authorization import Platform
from pyracast.connections.models import SiteBinding
from pyracast.forecasts.models import ForecastSnapshot
from pyracast.irradiance import local_day_bounds
from pyracast.plants.activation import activate_calibration
from pyracast.plants.incident_forecasts import incident_scenario
from pyracast.plants.models import ForecastIssuance, Plant
from pyracast.plants.numerics import MODEL_VERSION
from tests.support.domain import NOW, ProviderSystem
from tests.support.incident_calibration import incident
from tests.support.plant_operations import (
    make_provider_plant,
    publish_snapshot,
    ready_run,
    set_plant_mounting,
    snapshot_for,
)

pytestmark = pytest.mark.django_db(transaction=True)

DAY = date(2026, 11, 10)


def _declare_tracking(system: ProviderSystem, plant: Plant) -> None:
    SiteBinding.objects.filter(pk=system.binding.pk).update(dc_capacity_kw=1)
    set_plant_mounting(plant, "tracking")


def _at(value: str) -> datetime:
    return datetime.fromisoformat(value)


def _stored(plant: Plant, snapshot: ForecastSnapshot) -> ForecastIssuance:
    return ForecastIssuance.objects.get(plant=plant, snapshot=snapshot, target_date=DAY)


def test_saved_forecast_keeps_its_calibration_after_the_transfer_model_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_provider_plant(monkeypatch)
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
    assert set(fresh.payloads) == {"60"}
    payload = fresh.payloads["60"]
    assert fresh.calibration_id == run.pk
    assert payload["factor"] == 0.5
    assert payload["model_version"] == MODEL_VERSION
    assert "uncalibrated" not in payload["quality_flags"]
    assert fresh.payloads == saved.payloads
    assert ForecastIssuance.objects.count() == 1


def test_outage_scenario_replays_the_transfer_model_of_its_saved_forecast(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_provider_plant(monkeypatch)
    source = publish_snapshot(snapshot_for(system, DAY, collected_at=NOW))
    _declare_tracking(system, plant)
    saved = _stored(plant, source)
    start, _ = local_day_bounds(DAY, system.binding.timezone)
    stop = start + timedelta(hours=11)
    monkeypatch.setattr(timezone, "now", lambda: stop + timedelta(minutes=30))
    incident(system, plant, stop, None)
    normal = saved.payloads["60"]
    outlook = {
        "plant_id": plant.pk,
        "configuration_id": saved.configuration_id,
        "calibration_id": saved.calibration_id,
        "result": normal,
    }
    scenario = incident_scenario(outlook, DAY, 60, stop + timedelta(minutes=30)).scenario
    assert scenario is not None
    result = scenario["result"]
    assert isinstance(result, dict)
    hours = list(zip(normal["intervals"], result["intervals"], strict=True))
    before = [(saved_hour, hour) for saved_hour, hour in hours if _at(saved_hour["end"]) <= stop]
    stopped = [hour for saved_hour, hour in hours if _at(saved_hour["start"]) >= stop]
    assert before
    assert all(hour["energy_mwh"] == saved_hour["energy_mwh"] > 0 for saved_hour, hour in before)
    assert stopped
    assert all(hour["energy_mwh"] == 0 for hour in stopped)
    assert result["model_version"] == normal["model_version"] == MODEL_VERSION
