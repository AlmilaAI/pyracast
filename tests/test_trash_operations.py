import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from threading import Barrier
from typing import Any

import pytest
from django.apps import apps
from django.contrib.auth.models import User
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import close_old_connections, connection, models
from django.db.models import QuerySet
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from pyracast.accounts.authorization import Member, Platform, WorkspaceAccess
from pyracast.accounts.models import Membership, Tenant, WorkspaceRole
from pyracast.errors import DomainError
from pyracast.notifications.models import (
    NotificationDelivery,
    RecipientRole,
    ReminderMemberRole,
    ReminderSchedule,
)
from pyracast.outreach.models import Offer, OutreachMail
from pyracast.plants.models import Plant, PlantConfiguration, PlantEvent, ProductionObservation
from pyracast.regions.models import AuditEvent, Region
from pyracast.trash import (
    RETENTION,
    purge_expired,
    restore_region,
    trash_region,
)
from tests.support.concurrency import behind_open_transaction
from tests.support.domain import NOW, System
from tests.support.errors import raises_code
from tests.support.notification_groups import group, member
from tests.support.notifications import chosen
from tests.support.offers import sent_offer
from tests.support.plant_operations import make_plant
from tests.support.trash_operations import (
    remaining_purge_work,
    revised_observation,
    sibling,
    sibling_plant,
)

pytestmark = pytest.mark.django_db(transaction=True)


def linked_records(system: System, plant: Plant) -> ReminderSchedule:
    configuration = plant.configurations.get()
    ProductionObservation.objects.create(
        plant=plant,
        configuration=configuration,
        measurement_basis=configuration.measurement_basis,
        starts_at=NOW - timedelta(days=1),
        ends_at=NOW - timedelta(hours=23),
        energy_mwh=1,
        quality="valid",
        source="meter",
        recorded_by=system.member,
    )
    schedule = ReminderSchedule.objects.create(
        configured_by=system.member,
        region=system.region,
        enabled=True,
        effective_from=NOW - timedelta(days=1),
    )
    for index, status in enumerate(("pending", "retry", "sending", "sent", "uncertain")):
        leased = status in {"sending", "uncertain"}
        NotificationDelivery.objects.create(
            schedule=schedule,
            region_revision=system.region.revision,
            status=status,
            prepared_message={"kind": "current"} if status == "sending" else None,
            scheduled_for=NOW + timedelta(minutes=index),
            preparation_deadline=NOW + timedelta(minutes=index),
            available_at=NOW,
            lease_token=uuid.uuid4() if leased else None,
            lease_expires_at=NOW + timedelta(minutes=5) if leased else None,
        )
    return schedule


def test_region_trash_preserves_history_and_invalidates_pending_work(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    schedule = linked_records(system, plant)
    region = trash_region(Member(system.member), system.tenant.pk, system.region.pk)
    assert region.deleted_at == NOW
    assert region.status == "approved"
    assert Plant.objects.filter(pk=plant.pk).exists()
    states = list(NotificationDelivery.objects.order_by("scheduled_for"))
    assert [row.status for row in states] == [
        "cancelled",
        "cancelled",
        "cancelled",
        "sent",
        "uncertain",
    ]
    assert all(row.lease_token is None and row.lease_expires_at is None for row in states[:3])
    assert states[4].lease_token is not None
    schedule.refresh_from_db()
    assert schedule.enabled
    monkeypatch.setattr(timezone, "now", lambda: NOW + timedelta(days=1))
    assert trash_region(Member(system.member), system.tenant.pk, region.pk).deleted_at == NOW
    assert AuditEvent.objects.filter(region=region, action="region_trashed").count() == 1


def test_restore_is_idempotent_and_restarts_future_schedules(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    schedule = linked_records(system, plant)
    args = (Member(system.member), system.tenant.pk, system.region.pk)
    assert restore_region(*args).deleted_at is None
    monkeypatch.setattr(timezone, "now", lambda: NOW + timedelta(days=1))
    trash_region(*args)
    restored_at = NOW + timedelta(days=2)
    monkeypatch.setattr(timezone, "now", lambda: restored_at)
    region = restore_region(*args)
    assert region.deleted_at is None
    schedule.refresh_from_db()
    assert schedule.effective_from == restored_at
    assert restore_region(*args).deleted_at is None
    assert AuditEvent.objects.filter(region=region, action="region_restored").count() == 1


def test_restore_deadline_is_strict_and_purge_boundary_is_inclusive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    args = (Member(system.member), system.tenant.pk, system.region.pk)
    trash_region(*args)
    assert purge_expired(NOW + RETENTION - timedelta(microseconds=1)) == {"regions": 0, "plants": 0}
    monkeypatch.setattr(timezone, "now", lambda: NOW + RETENTION)
    with raises_code("trash_retention_expired"):
        restore_region(*args)
    assert purge_expired() == {"regions": 1, "plants": 1}
    assert not Plant.objects.filter(pk=plant.pk).exists()
    assert not Region.objects.filter(pk=system.region.pk).exists()
    assert purge_expired() == {"regions": 0, "plants": 0}


def test_purge_region_removes_owned_dependencies_and_preserves_another_region(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    linked_records(system, plant)
    other_plant = sibling_plant(system)
    trash_region(Member(system.member), system.tenant.pk, system.region.pk)
    assert purge_expired(NOW + RETENTION) == {"regions": 1, "plants": 1}
    assert not Region.objects.filter(pk=system.region.pk).exists()
    assert not ProductionObservation.objects.exists()
    assert not ReminderSchedule.objects.exists()
    assert not NotificationDelivery.objects.exists()
    assert not PlantEvent.objects.filter(plant_id=plant.pk).exists()
    assert not PlantConfiguration.objects.filter(plant_id=plant.pk).exists()
    assert Region.objects.filter(pk=other_plant.region_id).exists()
    assert Plant.objects.filter(pk=other_plant.pk).exists()


@pytest.mark.parametrize("operation", [trash_region, restore_region])
def test_lifecycle_requires_membership_and_exact_tenant_scope(
    monkeypatch: pytest.MonkeyPatch, operation: Callable[[WorkspaceAccess, int, int], Region]
) -> None:
    system, _ = make_plant(monkeypatch)
    other = Tenant.objects.create(name="Other")
    user = User.objects.create_user(username="outsider")
    Membership.objects.create(user=user, tenant=other, role=WorkspaceRole.ADMIN)
    with pytest.raises(PermissionDenied):
        operation(Member(user), system.tenant.pk, system.region.pk)
    with pytest.raises(Region.DoesNotExist):
        operation(Member(user), other.pk, system.region.pk)


def test_concurrent_trash_is_idempotent(monkeypatch: pytest.MonkeyPatch) -> None:
    system, _ = make_plant(monkeypatch)
    barrier = Barrier(2)

    def remove() -> datetime | None:
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            return trash_region(
                Member(system.member), system.tenant.pk, system.region.pk
            ).deleted_at
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: remove(), range(2)))
    assert results == [NOW, NOW]
    assert AuditEvent.objects.filter(region=system.region, action="region_trashed").count() == 1


def test_concurrent_purge_removes_each_definition_once(monkeypatch: pytest.MonkeyPatch) -> None:
    system, _ = make_plant(monkeypatch)
    trash_region(Member(system.member), system.tenant.pk, system.region.pk)
    barrier = Barrier(2)
    original = Region.objects.select_for_update

    def synchronized_lock(**options: Any) -> QuerySet[Region]:
        barrier.wait(timeout=10)
        return original(**options)

    monkeypatch.setattr(Region.objects, "select_for_update", synchronized_lock)

    def purge() -> dict[str, int]:
        close_old_connections()
        try:
            return purge_expired(NOW + RETENTION)
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: purge(), range(2)))
    assert sum(item["plants"] for item in results) == 1
    assert sum(item["regions"] for item in results) == 1


def test_purge_validates_clock_and_bounds_each_batch(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ValidationError, match="aware"):
        purge_expired(NOW.replace(tzinfo=None))
    system, plant = make_plant(monkeypatch)
    region = sibling(system)
    trash_region(Member(system.member), system.tenant.pk, system.region.pk)
    trash_region(Member(system.member), system.tenant.pk, region.pk)
    monkeypatch.setattr("pyracast.trash.PURGE_BATCH_SIZE", 1)
    assert purge_expired(NOW + RETENTION) == {"regions": 1, "plants": 1}
    assert Region.objects.filter(pk=region.pk).exists()
    assert purge_expired(NOW + RETENTION) == {"regions": 1, "plants": 0}
    assert not Plant.objects.filter(pk=plant.pk).exists()


def json_columns() -> set[str]:
    return {
        f'"{model._meta.db_table}"."{field.column}"'
        for model in apps.get_models()
        for field in model._meta.concrete_fields
        if isinstance(field, models.JSONField)
    }


@pytest.mark.parametrize("ours", [False, True], ids=["the firm's deletion", "ours, with offers"])
def test_purge_selects_no_json_column(monkeypatch: pytest.MonkeyPatch, *, ours: bool) -> None:
    system, plant = make_plant(monkeypatch)
    linked_records(system, plant)
    if ours:
        left_at = NOW - timedelta(days=5)
        sent_offer(plant, system.admin, left_at)
        # Only its legal name, shared with the offer above, tells whose plant it means.
        other = sent_offer(plant, system.admin, left_at, typed=True)
        OutreachMail.objects.filter(pk=other.mail_id).update(firm_name="Another name")
        Offer.objects.filter(pk=other.pk).update(typed_firm_key="another name")
    by = Platform(system.admin) if ours else Member(system.member)
    trash_region(by, system.tenant.pk, system.region.pk)
    with CaptureQueriesContext(connection) as queries:
        assert purge_expired(NOW + RETENTION) == {"regions": 1, "plants": 1}
    selected = [
        column
        for query in queries.captured_queries
        if query["sql"].lstrip().upper().startswith("SELECT")
        for column in json_columns()
        if column in query["sql"]
    ]
    assert selected == []


def test_purge_deletes_archive_rows_in_bounded_statements(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    revised_observation(system, plant, 3)
    trash_region(Member(system.member), system.tenant.pk, system.region.pk)
    monkeypatch.setattr("pyracast.trash.PURGE_CHUNK_SIZE", 1, raising=False)
    with CaptureQueriesContext(connection) as queries:
        purge_expired(NOW + RETENTION)
    deletes = [
        query["sql"]
        for query in queries.captured_queries
        if query["sql"].startswith('DELETE FROM "plants_productionobservation"')
    ]
    assert len(deletes) == 4


@pytest.mark.parametrize("first", ["restore", "purge", "partial_purge"])
def test_restore_and_purge_at_the_deadline_never_both_succeed(
    monkeypatch: pytest.MonkeyPatch, first: str
) -> None:
    system, plant = make_plant(monkeypatch)
    linked_records(system, plant)
    trash_region(Member(system.member), system.tenant.pk, system.region.pk)
    deadline = NOW + RETENTION
    monkeypatch.setattr(timezone, "now", lambda: deadline - timedelta(microseconds=1))
    if first == "partial_purge":
        monkeypatch.setattr("pyracast.trash.PURGE_STATEMENT_BUDGET", 1)

    def restore() -> str:
        try:
            restore_region(Member(system.member), system.tenant.pk, system.region.pk)
            return "restored"
        except Region.DoesNotExist:
            return "missing"
        except DomainError as error:
            return error.code

    def purge() -> dict[str, int]:
        return purge_expired(deadline)

    outcomes: tuple[object, object] = (
        behind_open_transaction(restore, purge)
        if first == "restore"
        else behind_open_transaction(purge, restore)
    )

    if first == "restore":
        assert outcomes == ("restored", {"regions": 0, "plants": 0})
        assert Region.objects.get(pk=system.region.pk).deleted_at is None
        assert Plant.objects.filter(pk=plant.pk).exists()
    elif first == "purge":
        assert outcomes == ({"regions": 1, "plants": 1}, "missing")
        assert not Region.objects.filter(pk=system.region.pk).exists()
    else:
        assert outcomes == ({"regions": 0, "plants": 0}, "trash_retention_expired")
        region = Region.objects.get(pk=system.region.pk)
        assert (region.deleted_at, region.purge_started_at) == (NOW, deadline)


def test_a_small_budget_purges_a_revised_observation_history_in_committed_steps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    chain = revised_observation(system, plant, 3)
    trash_region(Member(system.member), system.tenant.pk, system.region.pk)
    monkeypatch.setattr("pyracast.trash.PURGE_CHUNK_SIZE", 1)
    monkeypatch.setattr("pyracast.trash.PURGE_STATEMENT_BUDGET", 1)
    work = remaining_purge_work()
    assert ProductionObservation.objects.filter(pk__in=chain).count() == 4

    for _ in range(work):
        if not Region.objects.filter(pk=system.region.pk).exists():
            break
        purge_expired(NOW + RETENTION)
        left = remaining_purge_work()
        assert left < work, "every cycle commits progress"
        work = left

    assert not Region.objects.filter(pk=system.region.pk).exists()
    assert not ProductionObservation.objects.exists()


def test_an_interrupted_purge_of_a_plant_with_saved_recipient_choices_resumes_to_the_end(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, _ = make_plant(monkeypatch)
    holder = member(system, "holder@example.com")
    schedule = group(system, ["holder@example.com"])
    chosen(schedule, holder, RecipientRole.BCC)
    chosen(schedule, system.member, RecipientRole.TO)
    trash_region(Member(system.member), system.tenant.pk, system.region.pk)
    monkeypatch.setattr("pyracast.trash.PURGE_CHUNK_SIZE", 1)
    monkeypatch.setattr("pyracast.trash.PURGE_STATEMENT_BUDGET", 1)
    work = remaining_purge_work()

    for _ in range(work):
        if not Region.objects.filter(pk=system.region.pk).exists():
            break
        purge_expired(NOW + RETENTION)
        left = remaining_purge_work()
        assert left < work, "every cycle commits progress"
        work = left

    assert not Region.objects.filter(pk=system.region.pk).exists()
    assert not ReminderMemberRole.objects.exists()
    assert Membership.objects.filter(user=holder).exists()


@pytest.mark.parametrize("declared", [True, False], ids=["declared_code", "no_declared_code"])
def test_the_recycle_bin_disconnects_the_meter_in_the_name_of_the_person_who_trashed_it(
    monkeypatch: pytest.MonkeyPatch, declared: bool
) -> None:
    from pyracast import trash
    from pyracast.metering.models import EpiasConnection
    from tests.support.metering import PROVIDER_PLANT, connect

    system, plant = make_plant(monkeypatch, eic=(PROVIDER_PLANT.eic or "") if declared else "")
    connect(plant, system.admin)

    def fail_later(*arguments: object) -> None:
        raise RuntimeError("after the meter")

    with monkeypatch.context() as patch:
        patch.setattr(trash, "cancel_region_imports", fail_later)
        with pytest.raises(RuntimeError):
            trash_region(Member(system.member), system.tenant.pk, system.region.pk)
    assert not PlantEvent.objects.filter(plant=plant, action="epias_disconnected").exists()

    trash_region(Member(system.member), system.tenant.pk, system.region.pk)

    event = PlantEvent.objects.get(plant=plant, action="epias_disconnected")
    assert (event.actor_id, event.details["origin"], event.details["cause"]) == (
        system.member.pk,
        "workspace",
        "bin",
    )
    meter = EpiasConnection.objects.get(plant=plant)
    assert (
        meter.enabled,
        meter.reconnect_required,
        meter.disconnect_cause,
        meter.disconnected_by_id,
    ) == (
        False,
        True,
        "bin",
        None,
    )


def test_code_wait_keeps_operator_restrictions_through_the_bin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.metering.models import PlantCodeProposal
    from tests.support.meter_periods import attach, detach, release

    for removed in (False, True):
        system, plant = make_plant(monkeypatch, label=f"meter-{removed}")
        meter = attach(monkeypatch, plant, system.admin, NOW)
        (release if removed else detach)(monkeypatch, plant, system.admin, NOW)
        member = Member(system.member)
        trash_region(member, system.tenant.pk, plant.region_id)
        restore_region(member, system.tenant.pk, plant.region_id)
        meter.refresh_from_db()
        assert not meter.enabled
        assert meter.reconnect_required is not removed
        assert meter.disconnected_by_id == (None if removed else system.admin.pk)
        has_open_proposal = PlantCodeProposal.objects.open().filter(plant=plant).exists()
        assert not has_open_proposal
        if not removed:
            release_code = meter.eic
            from pyracast.accounts.authorization import Platform
            from pyracast.metering.plant_codes import plant_code_state, remove_code

            remove_code(
                Platform(system.admin),
                system.tenant.pk,
                plant.region_id,
                plant.pk,
                release_code,
                plant_code_state(plant).version,
            )
