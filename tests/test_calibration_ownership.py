from collections.abc import Callable
from datetime import date, timedelta

import pytest
from django.contrib.auth.models import User
from django.db import connection
from django.test.utils import CaptureQueriesContext

from pyracast.accounts.authorization import Platform
from pyracast.accounts.models import Membership, WorkspaceRole
from pyracast.errors import ErrorCode, ForbiddenError
from pyracast.plants.activation import activate_calibration, reset_calibration
from pyracast.plants.automation import set_calibration_automation
from pyracast.plants.models import CalibrationActivation, CalibrationRun, Plant, PlantEvent
from pyracast.plants.operations import request_calibration
from tests.support.domain import NOW, System
from tests.support.plant_operations import make_provider_plant, ready_run

pytestmark = pytest.mark.django_db(transaction=True)


def activate(actor: User, system: System, plant: Plant, run: CalibrationRun) -> None:
    result = activate_calibration(
        Platform(actor), system.tenant.pk, system.region.pk, plant.pk, run.pk
    )
    assert result.actor_id == actor.pk


def reset(actor: User, system: System, plant: Plant, _run: CalibrationRun) -> None:
    result = reset_calibration(Platform(actor), system.tenant.pk, system.region.pk, plant.pk)
    assert result.actor_id == actor.pk


def request(actor: User, system: System, plant: Plant, _run: CalibrationRun) -> None:
    assert plant.current_configuration_id is not None
    result = request_calibration(
        Platform(actor),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        configuration_id=plant.current_configuration_id,
        start_date=date(2026, 10, 1),
        end_date=date(2026, 10, 7),
    )
    assert result.requested_by_id == actor.pk


def enable(actor: User, system: System, plant: Plant, _run: CalibrationRun) -> None:
    result = set_calibration_automation(
        Platform(actor), system.tenant.pk, system.region.pk, plant.pk, enabled=True
    )
    assert result.automatic_calibration_enabled_by_id == actor.pk


def disable(actor: User, system: System, plant: Plant, _run: CalibrationRun) -> None:
    result = set_calibration_automation(
        Platform(actor), system.tenant.pk, system.region.pk, plant.pk, enabled=False
    )
    result.refresh_from_db()
    assert not result.automatic_calibration_enabled
    event = PlantEvent.objects.get(plant=plant, action="calibration_automation_disabled")
    assert event.actor_id == actor.pk


Operation = Callable[[User, System, Plant, CalibrationRun], None]


@pytest.mark.parametrize("operation", [activate, reset, request, enable, disable])
@pytest.mark.parametrize("role", ["administrator", "viewer", "inactive-staff", "superuser"])
def test_only_platform_administrators_can_change_calibration(
    monkeypatch: pytest.MonkeyPatch, operation: Operation, role: str
) -> None:
    system, plant = make_provider_plant(monkeypatch)
    run = ready_run(system, plant)
    if role == "administrator":
        actor = system.member
    else:
        actor = User.objects.create_user(
            role,
            is_active=role != "inactive-staff",
            is_staff=role == "inactive-staff",
            is_superuser=role != "viewer",
        )
        if role == "viewer":
            Membership.objects.create(tenant=system.tenant, user=actor, role=WorkspaceRole.VIEWER)
    Plant.objects.filter(pk=plant.pk).update(
        automatic_calibration_enabled=True,
        automatic_calibration_enabled_by=system.member,
        next_calibration_check_at=NOW + timedelta(days=1),
    )
    before = list(PlantEvent.objects.filter(plant=plant).values())

    with CaptureQueriesContext(connection) as queries, pytest.raises(ForbiddenError) as refusal:
        operation(actor, system, plant, run)

    assert refusal.value.code == ErrorCode.PLATFORM_ADMIN_REQUIRED
    assert [
        query["sql"]
        for query in queries.captured_queries
        if "FOR UPDATE" in query["sql"].upper() or "FOR NO KEY UPDATE" in query["sql"].upper()
    ] == []
    assert list(PlantEvent.objects.filter(plant=plant).values()) == before
    assert not CalibrationActivation.objects.filter(plant=plant).exists()
    assert list(CalibrationRun.objects.filter(plant=plant).values_list("pk", flat=True)) == [run.pk]
    plant.refresh_from_db()
    assert plant.automatic_calibration_enabled
    assert plant.automatic_calibration_enabled_by_id == system.member.pk
    assert plant.next_calibration_check_at == NOW + timedelta(days=1)


@pytest.mark.parametrize("operation", [activate, reset, request, enable, disable])
def test_platform_administrator_can_change_calibration_without_a_membership(
    monkeypatch: pytest.MonkeyPatch, operation: Operation
) -> None:
    system, plant = make_provider_plant(monkeypatch)
    if operation is disable:
        enabler = User.objects.create_user("enabler", is_staff=True, is_superuser=True)
        set_calibration_automation(
            Platform(enabler), system.tenant.pk, system.region.pk, plant.pk, enabled=True
        )
    run = ready_run(system, plant)
    assert not Membership.objects.filter(user=system.admin).exists()

    operation(system.admin, system, plant, run)
