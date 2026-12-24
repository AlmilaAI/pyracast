from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal
from threading import Event

import pytest
from django.contrib.auth.models import User
from django.core.exceptions import PermissionDenied
from django.db import close_old_connections, connections, transaction
from django.test import Client

from pyracast import trash
from pyracast.accounts.authorization import Member
from pyracast.accounts.models import Membership, Tenant, WorkspaceRole
from pyracast.accounts.operations import reassign_workspace_admin
from pyracast.forecasts.models import CollectionJob
from pyracast.incidents.operations import finish_incident, save_incident
from pyracast.notifications.models import ReminderSchedule
from pyracast.notifications.operations import configure_reminders
from pyracast.plants import operations
from pyracast.plants.capacity import Values
from pyracast.plants.models import Plant, PlantEvent
from pyracast.plants.parameters import PlantParameters
from pyracast.plants.production_changes import ObservationInput
from pyracast.regions.models import AuditEvent, Region, RegionLocationChangeRequest
from pyracast.regions.operations import request_location_change, submit_region
from tests.support.domain import NOW, System, make_system, plant_today
from tests.support.notifications import member_set
from tests.support.production_files import enter_observations
from tests.support.provider_rows import with_provider_rows
from tests.support.sites import submit_site

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.mark.parametrize(
    ("method", "suffix"),
    [
        ("post", "sites/"),
        ("delete", "regions/{region}/"),
        ("post", "regions/{region}/location-change-requests/"),
        ("post", "regions/{region}/restore/"),
        ("post", "regions/{region}/resubmit/"),
        ("put", "regions/{region}/reminders/"),
        ("post", "regions/{region}/plants/"),
        ("put", "regions/{region}/plants/{plant}/"),
        ("post", "regions/{region}/plants/{plant}/outages/"),
        ("put", "regions/{region}/plants/{plant}/outages/1/"),
        ("post", "regions/{region}/plants/{plant}/outages/1/resolve/"),
        ("post", "regions/{region}/plants/{plant}/outages/1/cancel/"),
        ("post", "invitations/"),
        ("delete", "invitations/1/"),
    ],
)
def test_viewer_cannot_mutate_any_workspace_endpoint(method: str, suffix: str) -> None:
    system = make_system(approved=True)
    plant = operations.create_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        PlantParameters(production_start=plant_today(), name="PV"),
        Values(1, 1),
    )
    viewer = User.objects.create_user(username="viewer")
    Membership.objects.create(user=viewer, tenant=system.tenant)
    client = Client()
    client.force_login(viewer)
    before = (Region.objects.count(), Plant.objects.count(), AuditEvent.objects.count())
    path = f"/api/tenants/{system.tenant.pk}/" + suffix.format(
        region=system.region.pk, plant=plant.pk
    )
    response = getattr(client, method)(path, {}, content_type="application/json")
    assert response.status_code == 403, response.content
    assert (Region.objects.count(), Plant.objects.count(), AuditEvent.objects.count()) == before
    system.region.refresh_from_db()
    assert system.region.deleted_at is None
    assert not ReminderSchedule.objects.exists()


def mutation_calls(system: System, actor: User, plant: Plant) -> list[Callable[[], object]]:
    tenant_id, region_id, plant_id = system.tenant.pk, system.region.pk, plant.pk
    return [
        lambda: submit_region(
            Member(actor),
            tenant_id,
            name="New",
            latitude=41,
            longitude=30,
        ),
        lambda: request_location_change(
            Member(actor),
            region_id,
            tenant_id,
            expected_revision=1,
            latitude=41,
            longitude=30,
        ),
        lambda: submit_site(
            Member(actor),
            tenant_id,
            PlantParameters(production_start=plant_today(), name="New"),
            Values(1, 1),
            latitude=41,
            longitude=30,
        ),
        lambda: operations.create_plant(
            Member(actor),
            tenant_id,
            region_id,
            PlantParameters(production_start=plant_today(), name="New"),
            Values(1, 1),
        ),
        lambda: operations.revise_plant(
            Member(actor),
            tenant_id,
            region_id,
            plant_id,
            PlantParameters(production_start=plant_today(), name="Changed"),
        ),
        lambda: enter_observations(
            Member(actor),
            tenant_id,
            region_id,
            plant_id,
            configuration_id=1,
            unit="MWh",
            observations=[ObservationInput(NOW - timedelta(hours=1), NOW, Decimal(1))],
        ),
        lambda: save_incident(Member(actor), tenant_id, region_id, plant_id),
        lambda: finish_incident(
            Member(actor),
            tenant_id,
            region_id,
            plant_id,
            incident_id=1,
            expected_revision=1,
            cancel=True,
        ),
        lambda: configure_reminders(
            Member(actor),
            tenant_id,
            region_id,
            expected_member_set=member_set(tenant_id),
            language="en",
            enabled=False,
            recipients=[],
            now=NOW,
        ),
        lambda: trash.trash_region(Member(actor), tenant_id, region_id),
        lambda: trash.restore_region(Member(actor), tenant_id, region_id),
    ]


@pytest.mark.parametrize("identity", ["viewer", "outsider", "platform", "demoted", "inactive"])
def test_application_mutations_require_current_workspace_administrator(identity: str) -> None:
    system = with_provider_rows(make_system(approved=True))
    plant = operations.create_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        PlantParameters(production_start=plant_today(), name="PV"),
        Values(1, 1),
    )
    if identity in {"demoted", "inactive"}:
        actor = system.member
        if identity == "demoted":
            Membership.objects.filter(user=actor).update(role=WorkspaceRole.VIEWER)
        else:
            User.objects.filter(pk=actor.pk).update(is_active=False)
    else:
        actor = User.objects.create_user(username=identity, is_superuser=identity == "platform")
        if identity == "viewer":
            Membership.objects.create(user=actor, tenant=system.tenant)
    before = (Region.objects.count(), Plant.objects.count(), AuditEvent.objects.count())
    for mutate in mutation_calls(system, actor, plant):
        with pytest.raises(PermissionDenied):
            mutate()
    assert (Region.objects.count(), Plant.objects.count(), AuditEvent.objects.count()) == before
    assert CollectionJob.objects.filter(status="pending").count() == 1
    assert not ReminderSchedule.objects.exists()
    assert PlantEvent.objects.count() == 1


def test_viewer_reads_shared_records_and_changes_own_language() -> None:
    system = make_system()
    viewer = User.objects.create_user(username="viewer")
    Membership.objects.create(user=viewer, tenant=system.tenant)
    client = Client()
    client.force_login(viewer)
    base = f"/api/tenants/{system.tenant.pk}/"
    for suffix in (
        "sites/",
        f"regions/{system.region.pk}/location-change-requests/",
    ):
        assert client.get(base + suffix).status_code == 200
    trash = client.get(base + "trash/regions/")
    assert (trash.status_code, trash.json()["code"]) == (403, "workspace_admin_required")
    response = client.post(
        "/api/session/language/", {"language": "tr"}, content_type="application/json"
    )
    assert response.status_code == 200


def test_workspace_transfer_serializes_with_mutation_and_rechecks_waiting_writer() -> None:
    system = make_system()
    replacement = User.objects.create_user(username="replacement")
    Membership.objects.create(user=replacement, tenant=system.tenant)
    transferring, writer_started = Event(), Event()

    def transfer() -> None:
        close_old_connections()
        try:
            with transaction.atomic():
                Tenant.objects.select_for_update().get(pk=system.tenant.pk)
                reassign_workspace_admin(
                    system.admin,
                    system.tenant.pk,
                    replacement.pk,
                    expected_admin_id=system.member.pk,
                )
                transferring.set()
                assert writer_started.wait(timeout=10)
        finally:
            connections.close_all()

    def mutate() -> None:
        close_old_connections()
        try:
            assert transferring.wait(timeout=10)
            writer_started.set()
            with pytest.raises(PermissionDenied):
                request_location_change(
                    Member(system.member),
                    system.region.pk,
                    system.tenant.pk,
                    expected_revision=1,
                    latitude=41,
                    longitude=30,
                )
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        transfer_future, mutation_future = pool.submit(transfer), pool.submit(mutate)
        transfer_future.result(timeout=15)
        mutation_future.result(timeout=15)
    assert not RegionLocationChangeRequest.objects.exists()
    assert Membership.objects.get(user=replacement).role == WorkspaceRole.ADMIN


def test_list_reads_answer_without_waiting_while_a_writer_holds_the_tenant() -> None:
    system = make_system()
    outsider = User.objects.create_user(username="outsider")
    base = f"/api/tenants/{system.tenant.pk}/"
    reads = (
        "members/",
        "invitations/",
        "change-requests/",
        "sites/",
        "trash/regions/",
        f"regions/{system.region.pk}/plants/",
        f"regions/{system.region.pk}/location-change-requests/",
    )

    def status(user: User, path: str) -> int:
        client = Client()
        client.force_login(user)
        try:
            return client.get(base + path).status_code
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as pool, transaction.atomic():
        Tenant.objects.select_for_update().get(pk=system.tenant.pk)
        # The connection's lock timeout is 5 s: a read that queued would fail these deadlines.
        answers = {
            path: pool.submit(status, system.member, path).result(timeout=4) for path in reads
        }
        refused = {path: pool.submit(status, outsider, path).result(timeout=4) for path in reads}

    assert answers == dict.fromkeys(reads, 200)
    assert refused == dict.fromkeys(reads, 403)
