from datetime import timedelta

import pytest
from django.contrib.auth.models import User
from django.core.exceptions import PermissionDenied
from django.test import Client
from django.utils import timezone

from pyracast.accounts.authorization import Platform
from pyracast.accounts.models import Membership, Tenant
from pyracast.metering import operations
from pyracast.metering.models import EpiasCollectionJob, EpiasConnection
from pyracast.plants.models import Plant, PlantEvent
from tests.support.api import verified_admin
from tests.support.domain import NOW
from tests.support.metering import (
    PROVIDER_PLANT,
    FixtureClient,
    connect,
    day_data,
    disconnect,
    run_admitted_epias_job,
    verify_queued_meter,
)
from tests.support.plant_api import setup_plant
from tests.support.plant_operations import make_plant

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.mark.parametrize("identity", ["member", "staff", "inactive_admin"])
def test_connection_operations_require_admin_before_lookup_or_provider_access(
    monkeypatch: pytest.MonkeyPatch, identity: str
) -> None:
    system, plant = make_plant(monkeypatch)
    linked = connect(plant, system.admin)
    actor = system.member
    if identity != "member":
        actor = User.objects.create(
            username=identity,
            is_staff=True,
            is_superuser=identity == "inactive_admin",
            is_active=identity != "inactive_admin",
        )
    provider = FixtureClient()
    monkeypatch.setattr("pyracast.metering.lookup.get_epias_client", lambda: provider)
    assert PROVIDER_PLANT.eic is not None
    for plant_id in (plant.pk, -1):
        with pytest.raises(PermissionDenied):
            operations.connect_epias(
                plant_id,
                access=Platform(actor),
                provider_plant_id=PROVIDER_PLANT.id,
                expected_eic=PROVIDER_PLANT.eic,
                parameters_revision=plant.parameters_revision,
                connection_revision=linked.revision,
            )
        with pytest.raises(PermissionDenied):
            operations.disconnect_epias(
                plant_id,
                access=Platform(actor),
                parameters_revision=plant.parameters_revision,
                connection_revision=linked.revision,
            )
    linked.refresh_from_db()
    assert linked.enabled
    assert linked.revision == 1
    assert provider.calls == 0
    assert PlantEvent.objects.filter(plant=plant, action="epias_connected").count() == 1
    assert not PlantEvent.objects.filter(plant=plant, action="epias_disconnected").exists()


def test_admin_without_membership_connects_and_tenants_keep_isolated_status_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    assert PROVIDER_PLANT.eic is not None
    member, base, data = setup_plant(
        eic=PROVIDER_PLANT.eic, production_start=NOW.date() - timedelta(days=1)
    )
    plant = Plant.objects.get(pk=data["id"])
    source = f"{base}{plant.pk}/production-source/"
    admin, actor = verified_admin()
    assert not Membership.objects.filter(user=actor).exists()
    verify_queued_meter(plant, actor, FixtureClient())
    linked = EpiasConnection.objects.get(plant=plant)
    assert linked.connected_by_id == actor.pk
    assert PlantEvent.objects.get(plant=plant, action="epias_connected").actor_id == actor.pk
    job = EpiasCollectionJob.objects.filter(connection=linked).latest("target_date")
    assert run_admitted_epias_job(job.pk, fetch=day_data)
    assert member.get(source).json() == {"connected": True, "update_failed": False}
    outsider = User.objects.create_user("other-member")
    Membership.objects.create(user=outsider, tenant=Tenant.objects.create(name="Other"))
    foreign = Client()
    foreign.force_login(outsider)
    for viewer in (foreign, admin):
        assert viewer.get(source).status_code == 403
    disconnect(plant, actor)
    assert PlantEvent.objects.get(plant=plant, action="epias_disconnected").actor_id == actor.pk
    assert member.get(source).json() == {"connected": False, "update_failed": False}
    assert job.epiassnapshot_set.count() == 1
