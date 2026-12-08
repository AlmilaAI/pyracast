from copy import deepcopy
from dataclasses import replace
from datetime import date, timedelta
from typing import Any, cast

import pytest
from django.test import Client
from django.utils import timezone

from pyracast.accounts.authorization import Member, Platform
from pyracast.accounts.models import Tenant
from pyracast.incidents.models import IncidentRevision, PlantIncident
from pyracast.incidents.operations import save_incident
from pyracast.irradiance import local_day_bounds
from pyracast.method_forecasts.capacity_save import save_capacity
from pyracast.plants.activation import activate_calibration
from pyracast.plants.capacity import Correct, capacity_rows
from pyracast.plants.forecast_archive import prepare_forecast_issuances
from pyracast.plants.forecasting import forecast_payload
from pyracast.plants.incident_forecasts import incident_scenario, with_calibration_evidence
from pyracast.plants.models import CalibrationActivation, Plant
from pyracast.plants.operations import revise_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.plants.transfer import transfer_model
from pyracast.regions.models import Region
from tests.support.concurrency import row_locked_elsewhere, short_lock_timeout
from tests.support.domain import NOW, System, declared_start
from tests.support.incident_calibration import incident
from tests.support.method_issues import capacity_of, rows_at
from tests.support.plant_operations import make_plant, publish_snapshot, ready_run, snapshot_for
from tests.support.trash_operations import sibling_plant

pytestmark = pytest.mark.django_db(transaction=True)


def outages_url(system: System, plant: Plant, region_id: int | None = None) -> str:
    region = system.region.pk if region_id is None else region_id
    return f"/api/tenants/{system.tenant.pk}/regions/{region}/plants/{plant.pk}/outages/"


def admin(system: System) -> Client:
    client = Client()
    client.force_login(system.member)
    return client


def _prepared_outage(system: System, day: date) -> dict[str, Any]:
    snapshot = snapshot_for(system, day, collected_at=timezone.now() + timedelta(minutes=1))
    [prepared] = prepare_forecast_issuances(snapshot)
    assert prepared.target_date == day
    scenario = prepared.outage_scenarios["60"]
    assert scenario is not None
    return scenario


def test_outage_keeps_zero_power_after_rename_and_eic_edit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    day = date(2026, 11, 10)
    start, _ = local_day_bounds(day, system.binding.timezone)
    monkeypatch.setattr(timezone, "now", lambda: start + timedelta(hours=2))
    scope = (Member(system.member), system.tenant.pk, system.region.pk, plant.pk)
    declared = plant.current_configuration_id
    incident(system, plant, start + timedelta(hours=1), None, available_dc_mw=0)
    edited = revise_plant(
        *scope,
        PlantParameters(
            production_start=declared_start(plant),
            name="Renamed",
            mounting_type="fixed",
            eic="40X000000000002P",
        ),
    )
    assert edited.current_configuration_id != declared
    scenario = _prepared_outage(system, day)
    assert scenario["status"] == "estimated"
    assert scenario["result"]["intervals"][9]["mean_power_mw"] == 0
    assert scenario["result"]["intervals"][0]["mean_power_mw"] > 0
    assert "unknown_outage_impact" not in scenario["result"]["quality_flags"]
    assert "outage_configuration_changed" not in scenario["result"]["quality_flags"]
    assert scenario["result"]["provenance"]["scenario_policy"] == "reported-operating-limits-v2"


@pytest.mark.parametrize("capacity_changed", [False, True])
def test_unknown_or_changed_configuration_never_invents_affected_power(
    monkeypatch: pytest.MonkeyPatch, capacity_changed: bool
) -> None:
    system, plant = make_plant(monkeypatch)
    incident(
        system,
        plant,
        NOW - timedelta(hours=1),
        None,
        available_dc_mw=0 if capacity_changed else None,
    )
    if capacity_changed:
        revise_plant(
            Member(system.member),
            system.tenant.pk,
            system.region.pk,
            plant.pk,
            PlantParameters(
                production_start=declared_start(plant),
                mounting_type="fixed",
                name="Rebuilt",
                inverter_capacity_mw=100,
            ),
        )

    scenario = _prepared_outage(system, date(2026, 11, 10))

    assert scenario["status"] == "unknown_impact"
    assert scenario["result"]["energy_mwh"] is None
    assert {row["mean_power_mw"] for row in scenario["result"]["intervals"]} == {None}
    assert (
        "outage_configuration_changed" in scenario["result"]["quality_flags"]
    ) is capacity_changed


def test_export_constraint_does_not_reduce_ac_generation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    revised = revise_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        PlantParameters(
            production_start=declared_start(plant),
            mounting_type="fixed",
            name=plant.name,
            inverter_capacity_mw=90,
            measurement_basis="ac_generation",
        ),
    )
    incident(
        system,
        revised,
        NOW - timedelta(hours=1),
        None,
        available_dc_mw=None,
        available_export_mw=0,
    )

    scenario = _prepared_outage(system, date(2026, 11, 10))

    assert scenario["status"] == "estimated"
    assert scenario["result"]["energy_mwh"] > 0
    assert "export_constraint_not_applied_to_ac_generation" in scenario["result"]["quality_flags"]


def test_reopening_a_resolved_outage_declares_and_validates_the_current_configuration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    scope = (Member(system.member), system.tenant.pk, system.region.pk, plant.pk)
    start = NOW - timedelta(hours=3)
    outage = incident(system, plant, start, start + timedelta(hours=1), available_dc_mw=100)
    resolved_under = outage.declared_configuration_id
    rebuilt = revise_plant(
        *scope,
        PlantParameters(
            production_start=declared_start(plant),
            mounting_type="fixed",
            name="Plant",
            inverter_capacity_mw=80,
        ),
    )
    listed = capacity_of(plant)
    (row,) = capacity_rows(listed)
    save_capacity(
        *scope,
        listed.revision,
        Correct(replace(row, export_limit_mw=70, dc_capacity_mw=80)),
    )
    client = admin(system)
    detail = f"{outages_url(system, plant)}{outage.pk}/"
    payload = {
        "kind": "inverter",
        "title": "Inverter outage",
        "starts_at": start.isoformat(),
        "ends_at": None,
        "expected_revision": 1,
    }
    rejected = client.put(
        detail, payload | {"available_dc_mw": 100}, content_type="application/json"
    )
    assert rejected.status_code == 400, rejected.content
    assert rejected.json()["code"] == "incident_capacity_exceeded"
    reopened = client.put(
        detail, payload | {"available_dc_mw": 60}, content_type="application/json"
    )
    assert reopened.status_code == 200, reopened.content
    assert reopened.json()["status"] == "active"
    assert reopened.json()["declared_configuration_id"] == rebuilt.current_configuration_id
    assert reopened.json()["declared_configuration_id"] != resolved_under


@pytest.mark.parametrize("action", ["update", "resolve", "cancel"])
def test_outage_of_another_plant_or_tenant_answers_404_and_changes_nothing(
    monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    system, plant = make_plant(monkeypatch)
    start = NOW - timedelta(hours=2)
    neighbour_plant, foreign_plant = sibling_plant(system), sibling_plant(system)
    neighbour, foreign = (
        save_incident(
            Member(system.member),
            system.tenant.pk,
            target.region_id,
            target.pk,
            kind="other",
            title="Elsewhere",
            notes="",
            starts_at=start,
            ends_at=None,
            available_dc_mw=None,
            available_inverter_mw=None,
            available_export_mw=None,
        )
        for target in (neighbour_plant, foreign_plant)
    )
    Region.objects.filter(pk=foreign_plant.region_id).update(
        tenant=Tenant.objects.create(name="Foreign")
    )
    client = admin(system)
    for target in (neighbour, foreign):
        detail = f"{outages_url(system, plant)}{target.pk}/"
        if action == "update":
            response = client.put(
                detail,
                {
                    "kind": "other",
                    "title": "Taken over",
                    "starts_at": start.isoformat(),
                    "expected_revision": 1,
                },
                content_type="application/json",
            )
        else:
            body: dict[str, Any] = {"expected_revision": 1}
            if action == "resolve":
                body["ends_at"] = (start + timedelta(hours=1)).isoformat()
            response = client.post(f"{detail}{action}/", body, content_type="application/json")
        assert response.status_code == 404, response.content
        target.refresh_from_db()
        assert target.revision == 1
        assert target.ends_at is None
        assert target.cancelled_at is None
        assert IncidentRevision.objects.filter(incident=target).count() == 1


@pytest.mark.parametrize("model", [Region, Plant])
def test_outage_write_behind_a_held_lock_answers_busy_and_records_nothing(
    monkeypatch: pytest.MonkeyPatch, model: type[Region] | type[Plant]
) -> None:
    system, plant = make_plant(monkeypatch)
    client = admin(system)
    payload = {
        "kind": "inverter",
        "title": "Inverter",
        "starts_at": (NOW - timedelta(hours=1)).isoformat(),
    }
    pk = system.region.pk if model is Region else plant.pk
    with row_locked_elsewhere(model, pk), short_lock_timeout():
        response = client.post(outages_url(system, plant), payload, content_type="application/json")
    assert response.status_code == 503, response.content
    assert response.json()["code"] == "busy"
    assert response.headers["Retry-After"]
    assert not PlantIncident.objects.exists()


def test_an_outage_scenario_retains_the_calibration_of_its_forecast(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    ready = ready_run(system, plant)
    scope = (Member(system.member), system.tenant.pk, system.region.pk, plant.pk)
    activate_calibration(Platform(system.admin), *scope[1:], ready.pk)
    target = date(2026, 11, 10)
    snapshot = publish_snapshot(snapshot_for(system, target, collected_at=NOW))
    monkeypatch.setattr(timezone, "now", lambda: NOW + timedelta(days=1))
    history_start, _ = local_day_bounds(date(2026, 11, 4), system.binding.timezone)
    incident(system, plant, history_start + timedelta(hours=9), history_start + timedelta(hours=10))
    day_start, _ = local_day_bounds(target, system.binding.timezone)
    active = incident(system, plant, day_start + timedelta(hours=8), None)
    payload = forecast_payload(
        ready.configuration,
        snapshot,
        ready,
        target,
        60,
        model_version=transfer_model(ready.configuration, ready),
        rows=rows_at(plant.pk, snapshot.collected_at),
    )
    outlook = {
        "plant_id": plant.pk,
        "configuration_id": ready.configuration_id,
        "calibration_id": ready.pk,
        "result": payload,
    }
    evaluated = incident_scenario(outlook, target, 60, timezone.now())
    normal = cast(dict[str, Any], with_calibration_evidence(payload, evaluated.evidence_changed))
    scenario = cast(dict[str, Any], evaluated.scenario)
    assert normal["factor"] == 0.5
    assert outlook["calibration_id"] == ready.pk
    assert "uncalibrated" not in normal["quality_flags"]
    assert "calibration_evidence_changed" in normal["quality_flags"]
    assert scenario["status"] == "estimated"
    assert scenario["incidents"][0]["id"] == active.pk
    assert scenario["result"]["factor"] == 0.5
    assert scenario["result"]["energy_mwh"] < normal["energy_mwh"]
    assert "calibration_evidence_changed" in scenario["result"]["quality_flags"]
    assert scenario["result"]["provenance"]["snapshot_id"] == normal["provenance"]["snapshot_id"]


def test_scenario_of_a_calibrated_outlook_keeps_its_factor_and_flags_changed_evidence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    ready = ready_run(system, plant)
    scope = (Member(system.member), system.tenant.pk, system.region.pk, plant.pk)
    activate_calibration(Platform(system.admin), *scope[1:], ready.pk)
    target = date(2026, 11, 10)
    snapshot = publish_snapshot(snapshot_for(system, target, collected_at=NOW))
    monkeypatch.setattr(timezone, "now", lambda: NOW + timedelta(days=1))
    normal = forecast_payload(
        ready.configuration,
        snapshot,
        ready,
        target,
        60,
        model_version=transfer_model(ready.configuration, ready),
        rows=rows_at(plant.pk, snapshot.collected_at),
    )
    outlook = {
        "plant_id": plant.pk,
        "configuration_id": ready.configuration_id,
        "calibration_id": ready.pk,
        "result": normal,
    }
    assert outlook["calibration_id"] == ready.pk
    before = deepcopy(outlook)
    history_start, _ = local_day_bounds(date(2026, 11, 4), system.binding.timezone)
    incident(system, plant, history_start + timedelta(hours=9), history_start + timedelta(hours=10))
    evaluated = incident_scenario(outlook, target, 60, timezone.now())
    assert outlook == before
    assert evaluated.scenario is None
    assert evaluated.evidence_changed is True
    normal = cast(dict[str, object], outlook["result"])
    flagged = with_calibration_evidence(normal, evaluated.evidence_changed)
    assert flagged["factor"] == 0.5
    assert "calibration_evidence_changed" in cast(list[str], flagged["quality_flags"])
    assert flagged["provenance"] == normal["provenance"]
    assert with_calibration_evidence(flagged, False) == normal


def test_a_new_issuance_keeps_the_calibration_in_use_for_both_scenarios(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    run = ready_run(system, plant)
    run.created_at = run.completed_at = run.cutoff_at = NOW - timedelta(hours=3)
    run.save()
    monkeypatch.setattr(timezone, "now", lambda: NOW - timedelta(hours=2))
    CalibrationActivation.objects.create(
        plant=plant, configuration=run.configuration, calibration=run
    )
    monkeypatch.setattr(timezone, "now", lambda: NOW - timedelta(hours=1))
    window, _ = local_day_bounds(run.window_end, system.binding.timezone)
    incident(system, plant, window + timedelta(hours=9), window + timedelta(hours=10))
    active = incident(system, plant, NOW - timedelta(minutes=90), None)
    day = date(2026, 11, 10)
    prepared = {
        item.target_date: item
        for item in prepare_forecast_issuances(snapshot_for(system, day, collected_at=NOW))
    }[day]
    assert prepared.factor == 0.5
    assert prepared.calibration_id == run.pk
    assert prepared.payloads["60"]["factor"] == 0.5
    assert "calibration_evidence_changed" in cast(
        list[str], prepared.payloads["60"]["quality_flags"]
    )
    scenario = cast(dict[str, Any], prepared.outage_scenarios["60"])
    assert scenario["status"] == "estimated"
    assert scenario["incidents"][0]["id"] == active.pk
    assert scenario["result"]["factor"] == 0.5
    assert scenario["result"]["energy_mwh"] < prepared.payloads["60"]["energy_mwh"]
    assert "calibration_evidence_changed" in scenario["result"]["quality_flags"]
