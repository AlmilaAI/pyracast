from dataclasses import replace
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any, cast
from uuid import uuid4

import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.utils import timezone

from pyracast.accounts.authorization import Member
from pyracast.incidents.models import OpenLossAnswer, PlantIncident
from pyracast.incidents.operations import create_incident, record_open_loss_answer
from pyracast.local_time import local_day_bounds
from pyracast.metering.plant_codes import propose_code
from pyracast.plants.capacity import (
    Row,
    Values,
    assumed_array_for_mounting,
    capacity_rows,
    latest_capacity,
    record_capacity,
)
from pyracast.plants.models import (
    CapacityOrigin,
    Plant,
)
from pyracast.plants.operations import create_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.plants.production import plant_today
from tests.support.domain import NOW, System, labelled, make_system

if TYPE_CHECKING:
    from pyracast.plants.models import PlantConfiguration

    class ConfiguredPlant(Plant):
        current_configuration: PlantConfiguration
else:
    ConfiguredPlant = Plant


def make_plant(
    monkeypatch: pytest.MonkeyPatch,
    *,
    eic: str = "",
    label: str = "",
    mounting_type: str = "fixed",
) -> tuple[System, ConfiguredPlant]:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    system = make_system(approved=True, label=label)
    return system, add_plant(monkeypatch, system, eic, label, mounting_type)


def add_plant(
    monkeypatch: pytest.MonkeyPatch, system: System, eic: str, label: str, mounting_type: str
) -> ConfiguredPlant:
    with monkeypatch.context() as clock:
        clock.setattr(timezone, "now", lambda: NOW - timedelta(days=100))
        plant = create_plant(
            Member(system.member),
            system.tenant.pk,
            system.region.pk,
            PlantParameters(
                production_start=date(2025, 10, 23),
                name=labelled("Plant", label),
            ),
            Values(100, 130, date(2025, 10, 23), mounting_type=mounting_type),
        )
        if eic:
            propose_code(
                Member(system.member),
                system.tenant.pk,
                system.region.pk,
                plant.pk,
                code=eic,
                from_creation=True,
            )
    assert plant.current_configuration is not None
    return cast(ConfiguredPlant, plant)


def add_capacity_row(system: System, plant: Plant, **values: Any) -> Any:
    client = Client()
    client.force_login(system.member)
    return client.post(
        f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{plant.pk}/capacity/",
        {"operation": "add", "revision": 1, **values},
        content_type="application/json",
    )


def set_plant_mounting(plant: Plant, mounting_type: str) -> None:
    latest = latest_capacity(plant.pk)
    assert latest is not None
    array = assumed_array_for_mounting(mounting_type)
    replace_capacity_rows(
        plant, tuple(replace(row, arrays=(array,)) for row in capacity_rows(latest))
    )


def replace_capacity_rows(plant: Plant, rows: tuple[Row, ...]) -> None:
    latest = latest_capacity(plant.pk)
    assert latest is not None
    record_capacity(
        plant,
        rows,
        actor=latest.actor,
        origin=CapacityOrigin.SYSTEM,
        revision=latest.revision + 1,
        recorded_at=latest.recorded_at,
    )


def set_plant_inverter(plant: Plant, inverter_capacity_mw: float | None) -> None:
    latest = latest_capacity(plant.pk)
    assert latest is not None
    replace_capacity_rows(
        plant,
        tuple(
            replace(row, inverter_capacity_mw=inverter_capacity_mw) for row in capacity_rows(latest)
        ),
    )


def record_answered_partial_loss(
    monkeypatch: pytest.MonkeyPatch,
    actor: User,
    tenant_id: int,
    region_id: int,
    plant: Plant,
    *,
    answered_at: datetime,
    title: str = "Reduced panel output",
    notes: str = "",
    available_dc_mw: float = 80.0,
) -> tuple[PlantIncident, OpenLossAnswer]:
    started_on = plant_today(plant, answered_at) - timedelta(days=1)
    with monkeypatch.context() as clock:
        clock.setattr(timezone, "now", lambda: answered_at - timedelta(days=1))
        incident = create_incident(
            Member(actor),
            tenant_id,
            region_id,
            plant.pk,
            idempotency_key=uuid4(),
            kind="panels",
            title=title,
            notes=notes,
            starts_at=local_day_bounds(started_on, plant.region.timezone)[0],
            ends_at=None,
            effect="reduced_capacity",
            stations_out=[],
            available_dc_mw=available_dc_mw,
        )
        clock.setattr(timezone, "now", lambda: answered_at)
        recorded = record_open_loss_answer(
            Member(actor),
            tenant_id,
            region_id,
            plant.pk,
            incident_id=incident.pk,
            expected_revision=1,
            question="still_so",
        )
    return recorded.incident, OpenLossAnswer.objects.get(revision__incident=incident)
