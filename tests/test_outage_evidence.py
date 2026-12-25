from dataclasses import replace
from datetime import date, timedelta
from typing import Any

import pytest
from django.test import Client

from pyracast.accounts.authorization import Member
from pyracast.accounts.models import Tenant
from pyracast.errors import DomainError
from pyracast.incidents.models import IncidentRevision, PlantIncident
from pyracast.incidents.operations import save_incident
from pyracast.local_time import local_day_bounds
from pyracast.method_forecasts.capacity_save import save_capacity
from pyracast.plants.capacity import Correct, capacity_rows
from pyracast.plants.models import Plant
from pyracast.plants.operations import revise_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.regions.models import Region
from tests.support.concurrency import row_locked_elsewhere, short_lock_timeout
from tests.support.domain import NOW, System, declared_start
from tests.support.incidents import incident
from tests.support.method_issues import capacity_of
from tests.support.plant_operations import (
    make_plant,
)
from tests.support.trash_operations import sibling_plant

pytestmark = pytest.mark.django_db(transaction=True)


def outages_url(system: System, plant: Plant, region_id: int | None = None) -> str:
    region = system.region.pk if region_id is None else region_id
    return f"/api/tenants/{system.tenant.pk}/regions/{region}/plants/{plant.pk}/outages/"


def admin(system: System) -> Client:
    client = Client()
    client.force_login(system.member)
    return client


def test_reopening_a_resolved_panel_record_declares_and_validates_the_current_capacity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    scope = (Member(system.member), system.tenant.pk, system.region.pk, plant.pk)
    start, end = local_day_bounds(date(2026, 11, 8), system.region.timezone)
    outage = incident(system, plant, start, end, effect="reduced_capacity", available_dc_mw=100)
    resolved_under = outage.declared_configuration_id
    rebuilt = revise_plant(
        *scope,
        PlantParameters(
            production_start=declared_start(plant) - timedelta(days=1),
            name="Plant",
        ),
    )
    listed = capacity_of(plant)
    (row,) = capacity_rows(listed)
    with pytest.raises(DomainError, match="100 MWp"):
        save_capacity(
            *scope,
            listed.revision,
            Correct(replace(row, export_limit_mw=70, dc_capacity_mw=80)),
        )
    save_capacity(
        *scope,
        listed.revision,
        Correct(replace(row, export_limit_mw=70, dc_capacity_mw=110)),
    )
    client = admin(system)
    detail = f"{outages_url(system, plant)}{outage.pk}/"
    payload = {
        "kind": "inverter",
        "title": "Inverter outage",
        "starts_at": start.isoformat(),
        "ends_at": None,
        "effect": "reduced_capacity",
        "expected_revision": 1,
    }
    rejected = client.put(
        detail, payload | {"available_dc_mw": 110}, content_type="application/json"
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
            effect="unknown",
            stations_out=[],
            available_dc_mw=None,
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
                    "effect": "unknown",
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
        "effect": "unknown",
    }
    pk = system.region.pk if model is Region else plant.pk
    with row_locked_elsewhere(model, pk), short_lock_timeout():
        response = client.post(outages_url(system, plant), payload, content_type="application/json")
    assert response.status_code == 503, response.content
    assert response.json()["code"] == "busy"
    assert response.headers["Retry-After"]
    assert not PlantIncident.objects.exists()
# Run once beside this change.
