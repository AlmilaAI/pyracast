from collections.abc import Iterator
from datetime import timedelta

import pytest
from django.apps.registry import Apps
from django.db import IntegrityError, connection, models, transaction
from django.db.migrations.executor import MigrationExecutor

from pyracast.accounts.models import Membership
from pyracast.notifications.models import (
    DeliveryRecipient,
    ReminderMemberRole,
    ReminderRecipient,
)
from tests.support.domain import NOW, System, make_system
from tests.support.migrations import constraints, forward, migrate

pytestmark = pytest.mark.django_db(transaction=True)

PREVIOUS = (("notifications", "0010_delivery_preparation_metadata"),)
ROLES = (("notifications", "0011_recipient_roles"),)
SLOT = NOW + timedelta(hours=1)


@pytest.fixture
def previous() -> Iterator[tuple[System, Apps]]:
    system = make_system(approved=True)
    migrate(*PREVIOUS)
    try:
        yield system, MigrationExecutor(connection).loader.project_state(PREVIOUS).apps
    finally:
        forward()


def manager(apps: Apps, name: str) -> models.Manager[models.Model]:
    model: type[models.Model] = apps.get_model("notifications", name)
    return model._default_manager


def legacy_rows(system: System, apps: Apps) -> tuple[int, int]:
    schedule = manager(apps, "ReminderSchedule").create(
        region_id=system.region.pk, effective_from=NOW, times=["10:00"], enabled=True
    )
    manager(apps, "ReminderRecipient").create(
        schedule_id=schedule.pk, address="Ops@example.com", key="ops@example.com"
    )
    delivery = manager(apps, "NotificationDelivery").create(
        schedule_id=schedule.pk,
        binding_id=system.binding.pk,
        scheduled_for=SLOT,
        available_at=SLOT,
        preparation_deadline=SLOT,
        status="sent",
        transmit_started_at=SLOT,
        sent_at=SLOT,
    )
    manager(apps, "DeliveryRecipient").create(
        delivery_id=delivery.pk, address="Ops@example.com", key="ops@example.com"
    )
    return int(schedule.pk), int(delivery.pk)


def columns(table: str) -> set[str]:
    with connection.cursor() as cursor:
        return {
            column.name for column in connection.introspection.get_table_description(cursor, table)
        }


def tables() -> set[str]:
    with connection.cursor() as cursor:
        return set(connection.introspection.table_names(cursor))


def functions(name: str) -> int:
    with connection.cursor() as cursor:
        cursor.execute("SELECT count(*) FROM pg_proc WHERE proname = %s", [name])
        row = cursor.fetchone()
    assert row is not None
    return int(row[0])


def test_existing_recipient_roles_keep_their_scope_when_mailbox_only_bcc_is_introduced() -> None:
    system = make_system()
    before = ("notifications", "0018_delivery_today_issue")
    migrate(before)
    try:
        apps = MigrationExecutor(connection).loader.project_state([before]).apps
        schedule = manager(apps, "ReminderSchedule").create(
            region_id=system.region.pk, effective_from=NOW
        )
        recipient = manager(apps, "ReminderRecipient")
        for role, address in (("bcc", "hidden@example.com"), ("", "default@example.com")):
            recipient.create(schedule_id=schedule.pk, address=address, key=address, role=role)
    finally:
        forward()

    rows = ReminderRecipient.objects.filter(schedule_id=schedule.pk)
    assert list(rows.order_by("pk").values_list("role", "address_only_bcc")) == [
        ("bcc", False),
        ("", False),
    ]
    assert rows.filter(role="bcc").update(address_only_bcc=True) == 1
    for role in ("", "to", "cc"):
        with pytest.raises(IntegrityError), transaction.atomic():
            rows.filter(address_only_bcc=True).update(role=role)


def test_existing_schedules_stay_hidden_and_their_rows_carry_no_visible_role(
    previous: tuple[System, Apps],
) -> None:
    system, apps = previous
    schedule_id, delivery_id = legacy_rows(system, apps)

    migrate(*ROLES)

    role_apps = MigrationExecutor(connection).loader.project_state(ROLES).apps
    assert (
        manager(role_apps, "ReminderSchedule")
        .filter(
            pk=schedule_id,
            hide_recipients=True,
            hidden_by_departure=False,
        )
        .exists()
    )
    assert "reminderschedule_hidden_by_departure_chk" in constraints(
        "notifications_reminderschedule"
    )
    assert list(
        ReminderRecipient.objects.filter(schedule_id=schedule_id).values_list(
            "address", "role", "role_members"
        )
    ) == [("Ops@example.com", "", [])]
    assert list(
        DeliveryRecipient.objects.filter(delivery_id=delivery_id).values_list("address", "role")
    ) == [("Ops@example.com", "bcc")]
    assert not ReminderMemberRole.objects.exists()
    assert {
        "reminderrecipient_role_chk",
        "reminderrecipient_role_members_chk",
    } <= constraints("notifications_reminderrecipient").keys()
    assert {"deliveryrecipient_role_chk"} <= constraints("notifications_deliveryrecipient").keys()
    assert {
        "remindermemberrole_schedule_membership_uniq",
        "remindermemberrole_role_chk",
    } <= constraints("notifications_remindermemberrole").keys()


def test_the_migration_reverses_to_the_previous_schema_and_keeps_every_row(
    previous: tuple[System, Apps],
) -> None:
    system, apps = previous
    schedule_id, delivery_id = legacy_rows(system, apps)
    migrate(*ROLES)
    role_apps = MigrationExecutor(connection).loader.project_state(ROLES).apps
    manager(role_apps, "ReminderSchedule").filter(pk=schedule_id).update(hidden_by_departure=True)
    ReminderRecipient.objects.filter(schedule_id=schedule_id).update(role="to")
    ReminderMemberRole.objects.create(
        schedule_id=schedule_id,
        membership=Membership.objects.get(user=system.member),
        role="cc",
    )

    migrate(*PREVIOUS)

    assert {"hide_recipients", "hidden_by_departure"}.isdisjoint(
        columns("notifications_reminderschedule")
    )
    assert "role" not in columns("notifications_reminderrecipient")
    assert "role" not in columns("notifications_deliveryrecipient")
    assert "role_members" not in columns("notifications_reminderrecipient")
    assert "notifications_remindermemberrole" not in tables()
    assert functions("guard_remindermemberrole_workspace") == 0
    assert manager(apps, "ReminderRecipient").filter(schedule_id=schedule_id).count() == 1
    assert manager(apps, "DeliveryRecipient").filter(delivery_id=delivery_id).count() == 1
