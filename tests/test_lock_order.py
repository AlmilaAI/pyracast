import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import Any, cast

import httpx
import pytest
from allauth.account.models import EmailAddress
from django.conf import LazySettings
from django.contrib.auth.models import User
from django.db import connection, transaction
from django.db.models import BooleanField, Case, Q, Value, When
from django.db.models.expressions import RawSQL
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from psycopg.pq import TransactionStatus

from pyracast.accounts import authorization
from pyracast.accounts.authorization import Member, Platform
from pyracast.accounts.invitations import accept_workspace_invitation, invitation_digest
from pyracast.accounts.models import Membership, Tenant, WorkspaceInvitation, WorkspaceRole
from pyracast.accounts.operations import remove_workspace_member
from pyracast.accounts.retention import reclaim_signup
from pyracast.epias import EpiasClient
from pyracast.erasure import erase_account
from pyracast.hosted_weather.models import WeatherIncident
from pyracast.metering.code_state import plant_code_state, workspace_code_state
from pyracast.metering.directory_models import DirectoryScope
from pyracast.metering.directory_reconcile import reconcile_market_directory
from pyracast.metering.models import LookupOutcome, PlantCodeProposal
from pyracast.metering.operations import connect_epias
from pyracast.metering.plant_codes import connect_accepted_proposal, connect_proposal
from pyracast.notifications.jobs import process_notification
from pyracast.notifications.models import RecipientRole, ReminderRecipient, ReminderSchedule
from pyracast.notifications.operations import MemberChoice, configure_reminders
from pyracast.notifications.scheduler import enqueue_due
from pyracast.plants import training
from pyracast.plants.automation import prepare_due_calibrations, set_calibration_automation
from pyracast.plants.models import CalibrationRun, Plant
from pyracast.plants.operations import revise_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.plants.preparation import prepare_requested_calibrations
from pyracast.regions.workspaces import open_workspace
from tests.support.calibration_automation import evaluated_run, import_fit_history
from tests.support.concurrency import behind_open_transaction
from tests.support.domain import NOW, ProviderSystem, System, make_system, with_provider_site
from tests.support.lock_order import (
    CALIBRATION_LOCK_ORDER,
    PERSON,
    WORKSPACE,
    LockOrder,
    lock_order,
)
from tests.support.market_directory import publish
from tests.support.metering import PROVIDER_PLANT, FixtureClient, connected, disconnect, night_jobs
from tests.support.morning import Morning
from tests.support.morning import morning as morning
from tests.support.notification_groups import group, member
from tests.support.notification_transmission import replying
from tests.support.notifications import (
    SLOT,
    chosen,
    disclosed,
    member_bound,
    member_set,
    schedule_addresses,
)
from tests.support.plant_operations import make_plant, request_run
from tests.support.support_visits import editing_on, operator_in_visit
from tests.support.weather_loads import WeatherScenario
from tests.support.weather_loads import weather as weather

pytestmark = pytest.mark.django_db(transaction=True)


def automated(system: System, plant: Plant) -> None:
    set_calibration_automation(
        Platform(system.admin), system.tenant.pk, system.region.pk, plant.pk, enabled=True
    )


def exhausted_run(system: System, plant: Plant, attempts: int) -> CalibrationRun:
    automated(system, plant)
    run = request_run(system, plant)
    CalibrationRun.objects.filter(pk=run.pk).update(attempts=attempts)
    return run


def departure(leave: Callable[[User], object], system: System) -> Callable[[], object]:
    """A viewer on the forecast email leaves; the departure deletes their row under the locks."""
    viewer = member(system, "viewer@example.com")
    schedule = group(system, ["viewer@example.com", "ops@example.com"])

    def depart() -> object:
        left = leave(viewer)
        assert schedule_addresses(schedule) == ["ops@example.com"]
        return left

    return depart


def erasure(monkeypatch: pytest.MonkeyPatch, system: System, plant: Plant) -> Callable[[], object]:
    return departure(lambda viewer: erase_account(viewer.pk, execute=True), system)


def removal(monkeypatch: pytest.MonkeyPatch, system: System, plant: Plant) -> Callable[[], object]:
    return departure(
        lambda viewer: remove_workspace_member(Member(system.member), system.tenant.pk, viewer.pk),
        system,
    )


def console_removal(
    monkeypatch: pytest.MonkeyPatch, system: System, plant: Plant
) -> Callable[[], object]:
    return departure(
        lambda viewer: remove_workspace_member(Platform(system.admin), system.tenant.pk, viewer.pk),
        system,
    )


def _support(system: System, resource: str) -> authorization.Support:
    client, visit = operator_in_visit(system.tenant)
    editing_on(client, visit)
    return authorization.Support(visit, authorization.VisitAct("PUT", resource, system.region.pk))


def support_write(
    monkeypatch: pytest.MonkeyPatch, system: System, plant: Plant
) -> Callable[[], object]:
    access = _support(system, "regions/plants")
    configuration = plant.current_configuration
    assert configuration is not None
    parameters = PlantParameters.of("Renamed in a visit", configuration)
    return lambda: revise_plant(
        access,
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        parameters,
    )


def support_removal(
    monkeypatch: pytest.MonkeyPatch, system: System, plant: Plant
) -> Callable[[], object]:
    viewer = User.objects.create(username="viewer")
    Membership.objects.create(user=viewer, tenant=system.tenant)
    access = _support(system, "members")
    return lambda: remove_workspace_member(access, system.tenant.pk, viewer.pk)


def acceptance(
    monkeypatch: pytest.MonkeyPatch, system: System, plant: Plant
) -> Callable[[], object]:
    guest = User.objects.create(username="guest")
    EmailAddress.objects.create(user=guest, email="guest@example.com", verified=True)
    WorkspaceInvitation.objects.create(
        tenant=system.tenant,
        email="guest@example.com",
        token_hash=invitation_digest("guest-token"),
        created_by=system.member,
        expires_at=NOW + timedelta(days=7),
    )
    return lambda: accept_workspace_invitation(guest, "guest-token")


def _shared_heads_after_workspace(queries: CaptureQueriesContext) -> None:
    locks = [q["sql"] for q in queries if "FOR UPDATE" in q["sql"] or "FOR SHARE" in q["sql"]]
    (share,) = [i for i, sql in enumerate(locks) if "FOR SHARE" in sql]
    assert "metering_directoryhead ORDER BY scope FOR SHARE" in locks[share]
    assert any("plants_plant" in sql for sql in locks[:share])
    assert not any(
        "metering_marketaccount" in sql or "metering_directoryrefresh" in sql for sql in locks
    )


def test_connection_writers_lock_the_operator_before_the_workspace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert PROVIDER_PLANT.eic is not None
    system, plant = make_plant(monkeypatch, eic=PROVIDER_PLANT.eic)
    lookup = PlantCodeProposal.objects.open().get(plant=plant)
    lookup.outcome = "not_found"
    lookup.looked_up_at = NOW
    lookup.save(update_fields=("outcome", "looked_up_at"))
    with lock_order() as queued:
        assert connect_epias(
            plant.pk,
            access=Platform(system.admin),
            proposal_id=lookup.pk,
            expected_version=plant_code_state(plant).version,
            provider_plant_id=PROVIDER_PLANT.id,
        )
    with lock_order() as published, CaptureQueriesContext(connection) as queries:
        for scope in DirectoryScope:
            assert (
                publish(scope, cast(EpiasClient, FixtureClient()), timezone.now()).status
                == "succeeded"
            )
    assert not published.locked & (WORKSPACE | {PERSON})
    locks = [q["sql"] for q in queries if "FOR UPDATE" in q["sql"]]
    for index, sql in enumerate(locks):
        if "metering_directoryhead" in sql:
            assert "metering_marketaccount" in locks[index - 1]
            assert "metering_directoryrefresh" in locks[index + 1]
    assert sum("metering_directoryhead" in sql for sql in locks) == 2
    with lock_order() as verified:
        reconcile_market_directory(timezone.now())
    with lock_order() as connected_order, CaptureQueriesContext(connection) as statements:
        connect_proposal(
            Platform(system.admin),
            system.tenant.pk,
            system.region.pk,
            plant.pk,
            proposal_id=lookup.pk,
            expected_version=plant_code_state(plant).version,
        )
    _shared_heads_after_workspace(statements)
    for order in (queued, verified, connected_order):
        assert order.code_locks == []
        assert PERSON in order.locked
        assert order.locked & WORKSPACE
        assert order.late == []
    assert plant.epiasconnection.enabled


def test_automatic_connection_locks_the_workspace_without_a_person(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert PROVIDER_PLANT.eic is not None
    system, plant = make_plant(monkeypatch, eic=PROVIDER_PLANT.eic)
    lookup = PlantCodeProposal.objects.open().get(plant=plant)
    PlantCodeProposal.objects.filter(pk=lookup.pk).update(
        outcome=LookupOutcome.MATCHED,
        provider_plant_id=PROVIDER_PLANT.id,
        epias_name=PROVIDER_PLANT.name,
        offer_realtime_id=PROVIDER_PLANT.id,
        offer_registered_name=PROVIDER_PLANT.name,
        looked_up_at=NOW,
    )
    version = workspace_code_state(plant).version
    PlantCodeProposal.objects.filter(pk=lookup.pk).update(
        accepted_eic=lookup.eic,
        accepted_realtime_id=PROVIDER_PLANT.id,
        accepted_registered_name=PROVIDER_PLANT.name,
        accepted_by=system.member,
        accepted_at=NOW,
        accepted_origin="workspace",
        accepted_version=version,
    )
    for scope in DirectoryScope:
        publish(scope, cast(EpiasClient, FixtureClient()), timezone.now())
    with lock_order() as order, CaptureQueriesContext(connection) as statements:
        assert connect_accepted_proposal(lookup.pk)
    assert order.code_locks == []
    _shared_heads_after_workspace(statements)
    assert PERSON not in order.locked
    assert order.locked & WORKSPACE
    assert order.late == []


def source_disconnection(
    monkeypatch: pytest.MonkeyPatch, system: System, plant: Plant
) -> Callable[[], object]:
    return lambda: disconnect(plant, system.admin)


def due_check(
    monkeypatch: pytest.MonkeyPatch, system: System, plant: Plant
) -> Callable[[], object]:
    automated(system, plant)
    return lambda: prepare_due_calibrations(NOW + timedelta(days=1))


def enabling(
    monkeypatch: pytest.MonkeyPatch, system: ProviderSystem, plant: Plant
) -> Callable[[], object]:
    evaluated_run(system, plant)
    return lambda: automated(system, plant)


def claim(monkeypatch: pytest.MonkeyPatch, system: System, plant: Plant) -> Callable[[], object]:
    run = exhausted_run(system, plant, 3)
    return lambda: training._claim(run.pk, NOW)


def publication(
    monkeypatch: pytest.MonkeyPatch, system: ProviderSystem, plant: Plant
) -> Callable[[], object]:
    automated(system, plant)
    import_fit_history(system, plant)
    run = CalibrationRun.objects.get()
    return lambda: training.run_calibration(run.pk, NOW)


def failure(monkeypatch: pytest.MonkeyPatch, system: System, plant: Plant) -> Callable[[], object]:
    run = exhausted_run(system, plant, 2)

    def unusable(*_args: object) -> object:
        raise ValueError("unusable calibration data")

    monkeypatch.setattr(training, "build_calibration_dataset", unusable)
    return lambda: training.run_calibration(run.pk, NOW)


def reclamation(
    monkeypatch: pytest.MonkeyPatch, system: System, plant: Plant
) -> Callable[[], object]:
    applicant = User.objects.create_user(username="applicant", email="applicant@example.com")
    User.objects.filter(pk=applicant.pk).update(date_joined=NOW - timedelta(days=8))
    EmailAddress.objects.create(user=applicant, email=applicant.email, primary=True)
    tenant = Tenant.objects.create(name="Applicant workspace")
    Membership.objects.create(tenant=tenant, user=applicant, role=WorkspaceRole.ADMIN)

    def reclaim() -> None:
        assert reclaim_signup(applicant.pk, NOW)

    return reclaim


def requested_preparation(
    monkeypatch: pytest.MonkeyPatch, system: ProviderSystem, plant: Plant
) -> Callable[[], object]:
    automated(system, plant)
    evaluated_run(system, plant)
    Plant.objects.filter(pk=plant.pk).update(calibration_preparation_due_at=NOW)
    return lambda: prepare_requested_calibrations(NOW)


@pytest.mark.parametrize(
    ("operation", "locks_person"),
    [
        (erasure, True),
        (removal, True),
        (console_removal, True),
        (support_write, True),
        (support_removal, True),
        (acceptance, True),
        (source_disconnection, True),
        (due_check, False),
        (enabling, False),
        (claim, False),
        (publication, False),
        (failure, False),
        (requested_preparation, False),
        (reclamation, True),
    ],
)
def test_workspace_lock_order(
    monkeypatch: pytest.MonkeyPatch,
    operation: Callable[[pytest.MonkeyPatch, ProviderSystem, Plant], Callable[[], object]],
    locks_person: bool,
) -> None:
    system, plant, _linked = connected(monkeypatch)
    run = operation(monkeypatch, with_provider_site(system), plant)

    with lock_order() as order:
        run()

    assert (PERSON in order.locked) is locks_person
    assert order.locked & WORKSPACE
    assert order.late == []
    if not locks_person:
        assert order.calibration
        for locked in order.calibration:
            assert locked[0] == "accounts_tenant"
            assert locked == [table for table in CALIBRATION_LOCK_ORDER if table in locked]


def test_removing_an_account_that_is_no_member_of_the_workspace_locks_no_account() -> None:
    system = make_system()
    stranger = User.objects.create(username="stranger")
    Membership.objects.create(user=stranger, tenant=Tenant.objects.create(name="Other workspace"))

    with lock_order() as order:
        assert (
            remove_workspace_member(Member(system.member), system.tenant.pk, stranger.pk) is False
        )

    assert PERSON not in order.locked
    assert "accounts_tenant" in order.locked
    assert order.late == []


def test_opening_a_workspace_locks_only_the_account() -> None:
    system = make_system()

    with lock_order() as order:
        membership = open_workspace(system.member, "Second workspace")

    assert membership.role == WorkspaceRole.ADMIN
    assert PERSON in order.locked
    assert order.row_locks == [[PERSON]]
    assert order.late == []


def test_removing_a_member_who_joins_while_the_removal_waits_keeps_the_one_order() -> None:
    system = make_system(approved=True)
    guest = User.objects.create(username="guest", email="guest@example.com")
    EmailAddress.objects.create(user=guest, email=guest.email, verified=True, primary=True)
    WorkspaceInvitation.objects.create(
        tenant=system.tenant,
        email=guest.email,
        token_hash=invitation_digest("guest-token"),
        created_by=system.member,
        expires_at=timezone.now() + timedelta(days=7),
    )
    schedule = group(system, [guest.email, "ops@example.com"])
    orders: list[LockOrder] = []

    def remove() -> bool:
        with lock_order() as order:
            orders.append(order)
            return remove_workspace_member(Member(system.member), system.tenant.pk, guest.pk)

    joined, removed = behind_open_transaction(
        lambda: accept_workspace_invitation(guest, "guest-token"), remove
    )

    assert (joined.tenant_id, removed) == (system.tenant.pk, True)
    (order,) = orders
    assert {PERSON, "accounts_tenant", "regions_region"} <= order.locked
    assert order.late == []
    assert schedule_addresses(schedule) == ["ops@example.com"]
    assert not Membership.objects.filter(user=guest).exists()


def reminder_save(system: System) -> Callable[[], object]:
    membership = Membership.objects.get(user=system.member).pk
    settings: dict[str, Any] = {
        "enabled": True,
        "recipients": ["ops@example.com"],
        "include_workspace_members": True,
        "language": "en",
        "now": NOW,
        "hide_recipients": False,
        "member_roles": [
            MemberChoice(frozenset({membership}), system.member.email, RecipientRole.CC)
        ],
        "expected_member_set": member_set(system.tenant.pk),
    }
    digest = disclosed(system.member, system.tenant.pk, system.region.pk, **settings)
    return lambda: configure_reminders(
        Member(system.member), system.tenant.pk, system.region.pk, disclosure=digest, **settings
    )


def reminder_send(system: System) -> Callable[[], object]:
    schedule = group(system, ["ops@example.com"])
    ReminderSchedule.objects.filter(pk=schedule.pk).update(hide_recipients=False)
    ReminderRecipient.objects.filter(schedule=schedule).update(role=RecipientRole.TO)
    chosen(schedule, User.objects.get(username="alice@example.com"), RecipientRole.BCC)
    (delivery_id,) = enqueue_due(SLOT)

    def send() -> object:
        with replying(lambda message: None) as sent:
            assert process_notification(delivery_id, SLOT)
        (message,) = sent
        assert (message.to, message.bcc) == (
            ["ops@example.com", "admin@example.com"],
            ["alice@example.com"],
        )
        return message

    return send


def reminder_read(system: System) -> Callable[[], object]:
    group(system, ["ops@example.com"])
    client = Client()
    client.force_login(system.member)
    return lambda: client.get(
        f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/reminders/"
    )


def reminder_preview(system: System) -> Callable[[], object]:
    group(system, ["ops@example.com"])
    alice = Membership.objects.get(user__username="alice@example.com").pk
    client = Client()
    client.force_login(system.member)
    url = f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/reminders/"
    body = {
        "enabled": True,
        "include_workspace_members": True,
        "language": "en",
        "recipients": ["ops@example.com"],
        "expected_revision": 1,
        "hide_recipients": False,
        "address_roles": [{"address": "ops@example.com", "role": "to", "memberships": []}],
        "member_roles": [{"memberships": [alice], "address": "alice@example.com", "role": "bcc"}],
    }
    bound = member_bound(client, url, body)

    def previewed() -> object:
        response = client.post(f"{url}preview/", bound, content_type="application/json")
        assert response.status_code == 200, response.content
        return response

    return previewed


@pytest.mark.parametrize(
    "operation",
    [reminder_save, reminder_send, reminder_read, reminder_preview],
    ids=lambda op: op.__name__,
)
def test_reminders_lock_no_person_after_a_workspace_row(
    operation: Callable[[System], Callable[[], object]],
) -> None:
    system = make_system(approved=True)
    system.member.email = "admin@example.com"
    system.member.save(update_fields=["email"])
    EmailAddress.objects.create(user=system.member, email=system.member.email, verified=True)
    member(system, "alice@example.com")
    run = operation(system)

    with lock_order() as order:
        run()

    assert order.late == []
    assert ("accounts_tenant" in order.locked) == (operation is not reminder_read)


def raw(sql: str, *params: int) -> None:
    with connection.cursor() as cursor:
        cursor.execute(sql, params)


def lock_and_roll_back(person: User) -> None:
    savepoint = transaction.savepoint_create()
    list(User.objects.select_for_update().filter(pk=person.pk))
    transaction.savepoint_rollback(savepoint)


def lock_workspace_and_roll_back(alice: User, bob: User, tenant: Tenant) -> None:
    savepoint = transaction.savepoint_create()
    list(Tenant.objects.select_for_update().filter(pk=tenant.pk))
    transaction.savepoint_rollback(savepoint)


def lock_workspace_and_release(alice: User, bob: User, tenant: Tenant) -> None:
    savepoint = transaction.savepoint_create()
    list(Tenant.objects.select_for_update().filter(pk=tenant.pk))
    transaction.savepoint_commit(savepoint)


def lock_and_reuse_a_savepoint_name(alice: User) -> None:
    raw("SAVEPOINT s")
    list(User.objects.select_for_update().filter(pk=alice.pk))
    raw("SAVEPOINT s")
    raw("RELEASE SAVEPOINT s")
    raw("ROLLBACK TO SAVEPOINT s")


def fetch_alice_lock_workspace_fetch_bob(alice: User, bob: User, tenant: Tenant) -> None:
    persons = (
        User.objects.filter(pk__in=(alice.pk, bob.pk))
        .order_by("pk")
        .select_for_update()
        .iterator(chunk_size=1)
    )
    next(persons)
    list(Tenant.objects.select_for_update().filter(pk=tenant.pk))
    next(persons)


def unless_named(alice: User) -> Case:
    return Case(
        When(Q(first_name="") & Q(pk=alice.pk) & Q(last_name=""), then=Value(False)),
        default=Value(True),
        output_field=BooleanField(),
    )


def lock_a_membership_joined_to(alice: User, respell: Callable[[str], str]) -> None:
    memberships = Membership.objects.select_for_update(of=("self",))
    sql, params = memberships.filter(user=alice, user__is_active=True).query.sql_with_params()
    raw(respell(sql), *params)


def aliased_person(sql: str) -> str:
    return sql.replace('INNER JOIN "auth_user" ON', 'INNER JOIN "auth_user" "person" ON').replace(
        '"auth_user"."', '"person"."'
    )


def locked_person(sql: str) -> str:
    return sql.replace('OF "accounts_membership"', 'OF "accounts_membership", "auth_user"')


def joined_tenant(sql: str) -> str:
    return sql.replace(
        " WHERE (",
        ' INNER JOIN "accounts_tenant"'
        ' ON ("accounts_membership"."tenant_id" = "accounts_tenant"."id") WHERE (',
    )


STEPS: dict[str, Callable[[User, User, Tenant], object]] = {
    "lock workspace": lambda alice, bob, tenant: list(
        Tenant.objects.select_for_update().filter(pk=tenant.pk)
    ),
    "write workspace": lambda alice, bob, tenant: Tenant.objects.filter(pk=tenant.pk).update(
        name="Renamed"
    ),
    "lock alice while active": lambda alice, bob, tenant: list(
        User.objects.select_for_update(no_key=True).filter(pk=alice.pk, is_active=True)
    ),
    "lock bob by a filter naming alice inside a case": lambda alice, bob, tenant: list(
        User.objects.select_for_update().filter(unless_named(alice), username=bob.username)
    ),
    "lock alice and roll back to a savepoint": lambda alice, bob, tenant: lock_and_roll_back(alice),
    "lock bob and roll back to a savepoint": lambda alice, bob, tenant: lock_and_roll_back(bob),
    "lock alice and reuse a savepoint name": lambda alice, bob, tenant: (
        lock_and_reuse_a_savepoint_name(alice)
    ),
    "lock workspace and roll back to a savepoint": lock_workspace_and_roll_back,
    "lock workspace and release a savepoint": lock_workspace_and_release,
    "lock bob through an iterator": lambda alice, bob, tenant: list(
        User.objects.filter(pk=bob.pk).select_for_update().iterator()
    ),
    "fetch alice, lock workspace and fetch bob through one iterator": (
        fetch_alice_lock_workspace_fetch_bob
    ),
    "lock bob in a lateral derived table": lambda alice, bob, tenant: raw(
        "SELECT p.id FROM LATERAL (SELECT id FROM auth_user WHERE id = %s) AS p FOR UPDATE",
        bob.pk,
    ),
    "lock bob behind an empty statement": lambda alice, bob, tenant: raw(
        "SELECT 1 WHERE false; SELECT id FROM auth_user WHERE id = %s FOR UPDATE", bob.pk
    ),
    "lock workspace and bob in one execution": lambda alice, bob, tenant: raw(
        "SELECT id FROM accounts_tenant WHERE id = %s FOR UPDATE;"
        " SELECT id FROM auth_user WHERE id = %s FOR UPDATE",
        tenant.pk,
        bob.pk,
    ),
    "lock memberships with their workspace and persons": lambda alice, bob, tenant: list(
        Membership.objects.filter(tenant=tenant)
        .select_related("tenant", "user")
        .order_by("user_id")
        .select_for_update(of=("tenant", "user"))
    ),
    "lock bob with a comment inside the locking clause": lambda alice, bob, tenant: raw(
        "SELECT id FROM auth_user WHERE id = %s FOR /* row lock */ UPDATE", bob.pk
    ),
    "write bob with alice's id in a text placeholder": lambda alice, bob, tenant: (
        User.objects.filter(pk=bob.pk).update(first_name=RawSQL("CAST(%t AS text)", (alice.pk,)))
    ),
    "write alice with a subquery locking bob": lambda alice, bob, tenant: User.objects.filter(
        pk=alice.pk
    ).update(
        first_name=RawSQL("(select username from auth_user where id = %s for update)", (bob.pk,))
    ),
    "lock alice in a derived table": lambda alice, bob, tenant: raw(
        'SELECT "locked"."id" FROM (SELECT "auth_user"."id" FROM "auth_user"'
        ' WHERE "auth_user"."id" = %s FOR UPDATE) "locked"',
        alice.pk,
    ),
    "lock alice in a subquery": lambda alice, bob, tenant: raw(
        'SELECT "accounts_tenant"."id" FROM "accounts_tenant" WHERE EXISTS'
        ' (SELECT 1 FROM "auth_user" WHERE "auth_user"."id" = %s FOR UPDATE)',
        alice.pk,
    ),
    "lock alice in raw lower case": lambda alice, bob, tenant: raw(
        "select id from auth_user where id = %s for update", alice.pk
    ),
    "write alice in raw lower case": lambda alice, bob, tenant: raw(
        "update auth_user set first_name = 'Renamed' where id = %s", alice.pk
    ),
    "read alice": lambda alice, bob, tenant: list(User.objects.filter(pk=alice.pk)),
    "read alice in raw lower case": lambda alice, bob, tenant: raw(
        "select id from auth_user where id = %s", alice.pk
    ),
    "lock a membership joined to alice": lambda alice, bob, tenant: list(
        Membership.objects.select_for_update(of=("self",)).filter(user=alice, user__is_active=True)
    ),
    "lock a membership and alice joined to it": lambda alice, bob, tenant: (
        lock_a_membership_joined_to(alice, locked_person)
    ),
    "lock a membership joined to alice without a target list": lambda alice, bob, tenant: list(
        Membership.objects.select_for_update().filter(user=alice, user__is_active=True)
    ),
    "lock alice joined to her membership": lambda alice, bob, tenant: list(
        User.objects.select_for_update(of=("self",)).filter(
            membership__tenant=tenant, membership__user=alice, is_active=True
        )
    ),
    "lock a membership joined to an aliased alice": lambda alice, bob, tenant: (
        lock_a_membership_joined_to(alice, aliased_person)
    ),
    "lock a membership joined to alice in lower case": lambda alice, bob, tenant: (
        lock_a_membership_joined_to(alice, str.lower)
    ),
    "lock a membership joined to alice and its workspace": lambda alice, bob, tenant: (
        lock_a_membership_joined_to(alice, joined_tenant)
    ),
    "write a missing person": lambda alice, bob, tenant: User.objects.filter(pk=0).update(
        first_name="Renamed"
    ),
    "write a missing person by name": lambda alice, bob, tenant: User.objects.filter(
        username="nobody"
    ).update(first_name="Renamed"),
    "lock a missing person": lambda alice, bob, tenant: list(
        User.objects.select_for_update().filter(pk=0)
    ),
    "write a missing person through a subquery locking bob": lambda alice, bob, tenant: (
        User.objects.filter(
            username="nobody",
            pk=RawSQL("(select id from auth_user where id = %s for update)", (bob.pk,)),
        ).update(first_name="Renamed")
    ),
    "lock bob through a viewer membership, skipping locked rows": lambda alice, bob, tenant: list(
        User.objects.select_for_update(skip_locked=True).filter(
            pk=bob.pk, membership__role=WorkspaceRole.VIEWER
        )
    ),
    "lock bob on an empty page": lambda alice, bob, tenant: list(
        User.objects.select_for_update().filter(pk=bob.pk)[1:2]
    ),
    "lock bob through an upsert that updates nothing": lambda alice, bob, tenant: raw(
        "INSERT INTO auth_user (password, is_superuser, username, first_name, last_name, email,"
        " is_staff, is_active, date_joined) VALUES ('', false, 'bob', '', '', '', false, true,"
        " now()) ON CONFLICT (username) DO UPDATE SET first_name = 'Renamed' WHERE false"
    ),
    "lock alice by key": lambda alice, bob, tenant: list(
        User.objects.select_for_update().filter(pk=alice.pk)
    ),
    "lock alice by name": lambda alice, bob, tenant: list(
        User.objects.select_for_update().filter(username=alice.username)
    ),
    "lock alice if inactive": lambda alice, bob, tenant: list(
        User.objects.select_for_update().filter(pk=alice.pk, is_active=False)
    ),
    "lock bob by key": lambda alice, bob, tenant: list(
        User.objects.select_for_update().filter(pk=bob.pk)
    ),
    "lock bob while active": lambda alice, bob, tenant: list(
        User.objects.select_for_update().filter(pk=bob.pk, is_active=True)
    ),
    "write alice": lambda alice, bob, tenant: User.objects.filter(pk=alice.pk).update(
        first_name="Renamed"
    ),
    "write bob": lambda alice, bob, tenant: User.objects.filter(pk=bob.pk).update(
        first_name="Renamed"
    ),
    "write alice and bob in bulk": lambda alice, bob, tenant: User.objects.bulk_update(
        [User(pk=alice.pk, first_name="Alice"), User(pk=bob.pk, first_name="Bob")],
        ["first_name"],
    ),
    "delete alice": lambda alice, bob, tenant: User.objects.filter(pk=alice.pk).delete(),
    "delete bob": lambda alice, bob, tenant: User.objects.filter(pk=bob.pk).delete(),
}


def alice_bob_and_workspace() -> tuple[User, User, Tenant]:
    alice = User.objects.create(username="alice")
    bob = User.objects.create(username="bob")
    tenant = Tenant.objects.create(name="Workspace")
    Membership.objects.create(tenant=tenant, user=alice)
    return alice, bob, tenant


@transaction.atomic
def in_one_transaction(people: tuple[User, User, Tenant], *steps: str) -> None:
    for step in steps:
        STEPS[step](*people)


def detected(*steps: str) -> LockOrder:
    people = alice_bob_and_workspace()

    with lock_order() as order:
        in_one_transaction(people, *steps)

    return order


def late_statements(*steps: str) -> int:
    return len(detected(*steps).late)


@pytest.mark.parametrize(
    ("steps", "late"),
    [
        (("lock workspace", "write alice"), 1),
        (("lock alice by key", "lock workspace", "write alice"), 0),
        (("lock alice by key", "lock workspace", "write bob"), 1),
        (("lock alice while active", "lock workspace", "write alice"), 0),
        (("lock alice by name", "lock workspace", "write bob"), 1),
        (("lock alice by name", "lock workspace", "write alice"), 1),
        (("lock alice if inactive", "lock workspace", "write alice"), 1),
        (("lock bob by a filter naming alice inside a case", "lock workspace", "write alice"), 1),
        (("write alice", "lock workspace", "write alice"), 0),
        (("write alice", "lock workspace", "write bob"), 1),
        (("write bob with alice's id in a text placeholder", "lock workspace", "write alice"), 1),
        (("lock alice by key", "lock workspace", "write alice with a subquery locking bob"), 1),
        (("lock alice by key", "lock workspace", "write alice and bob in bulk"), 1),
        (
            (
                "lock alice by key",
                "lock bob by key",
                "lock workspace",
                "write alice and bob in bulk",
            ),
            1,
        ),
        (("lock alice by key", "lock workspace", "lock alice by key"), 0),
        (("lock alice by key", "lock workspace", "lock bob by key"), 1),
        (("lock workspace", "delete alice"), 1),
        (("lock alice by key", "lock workspace", "delete alice"), 0),
        (("lock alice by key", "lock workspace", "delete bob"), 1),
    ],
    ids=lambda value: ", ".join(value) if isinstance(value, tuple) else str(value),
)
def test_a_person_row_is_held_only_after_a_whole_id_filter_matched_it(
    steps: tuple[str, ...], late: int
) -> None:
    assert late_statements(*steps) == late


@pytest.mark.parametrize(
    "step",
    [
        "lock alice in a derived table",
        "lock alice in a subquery",
        "lock alice in raw lower case",
        "write alice in raw lower case",
        "lock a membership and alice joined to it",
        "lock a membership joined to alice without a target list",
        "lock alice joined to her membership",
        "lock a membership joined to an aliased alice",
        "lock a membership joined to alice in lower case",
        "lock a membership joined to alice and its workspace",
        "lock bob through an iterator",
        "lock bob in a lateral derived table",
        "lock bob with a comment inside the locking clause",
        "lock bob behind an empty statement",
        "lock bob on an empty page",
        "lock bob through an upsert that updates nothing",
        "write a missing person through a subquery locking bob",
        "write a missing person",
        "write a missing person by name",
        "lock a missing person",
        "lock bob through a viewer membership, skipping locked rows",
    ],
)
def test_an_unproven_person_lock_or_write_after_a_workspace_lock_is_late(step: str) -> None:
    assert late_statements("lock alice by key", "lock workspace", step) == 1


def test_a_person_locked_in_a_committed_transaction_is_not_held_in_the_next() -> None:
    people = alice_bob_and_workspace()

    with lock_order() as order:
        in_one_transaction(people, "lock alice by key")
        in_one_transaction(people, "lock workspace", "write alice")

    assert len(order.late) == 1


def test_a_transaction_opened_by_turning_autocommit_off_is_checked_like_an_atomic_block() -> None:
    alice, bob, tenant = alice_bob_and_workspace()
    transaction.set_autocommit(False)
    try:
        with lock_order() as order:
            STEPS["lock workspace"](alice, bob, tenant)
            STEPS["lock bob by key"](alice, bob, tenant)
        transaction.commit()
    finally:
        transaction.set_autocommit(True)

    assert len(order.late) == 1


def test_a_person_write_after_a_workspace_write_in_autocommit_is_not_late() -> None:
    alice, bob, tenant = alice_bob_and_workspace()

    with lock_order() as order:
        STEPS["write workspace"](alice, bob, tenant)
        STEPS["write alice"](alice, bob, tenant)

    assert order.late == []


@pytest.mark.parametrize(
    "step",
    [
        "lock workspace and bob in one execution",
        "lock memberships with their workspace and persons",
    ],
)
def test_one_execution_acquiring_workspace_and_person_rows_is_late(step: str) -> None:
    assert late_statements("lock alice by key", step) == 1


def test_a_workspace_lock_while_a_person_locking_cursor_is_open_is_late() -> None:
    assert (
        late_statements(
            "lock alice by key", "fetch alice, lock workspace and fetch bob through one iterator"
        )
        == 1
    )


@pytest.mark.parametrize("step", ["read alice", "read alice in raw lower case"])
def test_a_person_read_without_a_lock_after_a_workspace_lock_is_not_late(step: str) -> None:
    assert late_statements("lock workspace", step) == 0


def test_the_membership_lock_joined_to_a_person_acquires_no_person() -> None:
    order = detected("lock workspace", "lock a membership joined to alice")

    assert order.late == []
    assert PERSON not in order.locked


def test_a_workspace_write_orders_a_later_person_write_like_a_workspace_lock() -> None:
    assert late_statements("write workspace", "write alice") == 1


@pytest.mark.parametrize(
    "step", ["lock alice and roll back to a savepoint", "lock alice and reuse a savepoint name"]
)
def test_a_rollback_to_a_savepoint_releases_the_person_rows_locked_inside_it(step: str) -> None:
    assert late_statements(step, "lock workspace", "write alice") == 1


def test_a_rollback_to_a_savepoint_keeps_the_person_rows_locked_before_it() -> None:
    assert (
        late_statements(
            "lock alice by key",
            "lock bob and roll back to a savepoint",
            "lock workspace",
            "write alice",
        )
        == 0
    )


@pytest.mark.parametrize(
    ("steps", "late"),
    [
        (("lock workspace and roll back to a savepoint", "write alice"), 0),
        (("lock workspace and release a savepoint", "write alice"), 1),
        (("lock workspace", "lock workspace and roll back to a savepoint", "write alice"), 1),
    ],
    ids=lambda value: ", ".join(value) if isinstance(value, tuple) else str(value),
)
def test_a_rollback_to_a_savepoint_releases_only_the_workspace_rows_locked_inside_it(
    steps: tuple[str, ...], late: int
) -> None:
    assert late_statements(*steps) == late


def test_a_person_lock_that_reports_no_row_after_a_workspace_lock_is_late() -> None:
    alice, bob, tenant = alice_bob_and_workspace()
    User.objects.filter(pk=bob.pk).update(is_active=False)

    with lock_order() as order:
        in_one_transaction(
            (alice, bob, tenant), "lock alice by key", "lock workspace", "lock bob while active"
        )

    assert len(order.late) == 1


def test_a_person_write_that_matched_no_row_is_no_evidence_of_a_person_lock() -> None:
    assert PERSON not in detected("lock workspace", "write a missing person").locked


def test_a_workspace_lock_through_a_person_subquery_is_no_evidence_of_a_person_lock() -> None:
    alice = User.objects.create(username="alice")
    tenant = Tenant.objects.create(name="Workspace")
    Membership.objects.create(tenant=tenant, user=alice)
    memberships = Membership.objects.filter(user__username="alice").values("tenant")

    with lock_order() as order, transaction.atomic():
        list(Tenant.objects.select_for_update().filter(pk__in=memberships))

    assert order.locked == {"accounts_tenant"}


@contextmanager
def weather_lock_order() -> Iterator[list[list[float]]]:
    transactions: list[list[float]] = []
    levels = {
        "auth_user": 0,
        "hosted_weather_hostedrun": 3,
        **dict.fromkeys(
            (
                "accounts_tenant",
                "regions_region",
                "plants_plant",
                "method_forecasts_methodslotjob",
            ),
            1,
        ),
        "hosted_weather_morningopportunity": 1.75,
        **dict.fromkeys(
            (
                "hosted_weather_weatherfeed",
                "hosted_weather_weatherpointspend",
                "hosted_weather_weatherpointrepairallowance",
            ),
            1.5,
        ),
        **dict.fromkeys(
            (
                "hosted_weather_weatherservice",
                "hosted_weather_weatherhistorysettings",
                "hosted_weather_weatherperiod",
                "hosted_weather_weatherusage",
                "hosted_weather_weatherreceipt",
                "hosted_weather_weatherincident",
            ),
            2,
        ),
        **dict.fromkeys(
            ("hosted_weather_hostedrunrecheck", "hosted_weather_weatherpurchaseattempt"), 3
        ),
    }
    locks: list[float] = []

    def inspect(
        execute: Callable[..., Any], sql: str, params: Any, many: bool, context: dict[str, Any]
    ) -> Any:
        nonlocal locks
        if connection.connection.info.transaction_status is TransactionStatus.IDLE:
            locks = []
        if "pg_advisory_xact_lock(" in sql and params and params[0] == 0x50595747:
            assert locks
            assert locks[-1] in (3, 4)
            locks.append(4)
        if (
            ("FOR UPDATE" in sql or "FOR NO KEY UPDATE" in sql)
            and (table := re.search(r'FROM "(\w+)"', sql))
            and (level := levels.get(table[1])) is not None
        ):
            if not locks:
                transactions.append(locks)
            locks.append(level)
        return execute(sql, params, many, context)

    with connection.execute_wrapper(inspect), lock_order() as order:
        yield transactions
    assert order.late == []
    assert all(row == sorted(row) for row in transactions), transactions
    assert all(1.75 not in row or not {1, 1.5}.intersection(row) for row in transactions)


def test_history_purchase_retry_and_expiry_take_platform_locks_last(
    weather: WeatherScenario,
) -> None:
    from pyracast.hosted_weather.models import WeatherFeed
    from pyracast.method_forecasts.weather_history_operations import (
        retry_weather_feed,
    )
    from tests.support.weather_acquisitions import NAMED, purchase
    from tests.support.weather_loads import DAY, TODAY, weather_answer

    plant = weather.plant(first=TODAY - DAY)
    weather.connect(plant)
    purchase(NAMED, weather.clock.now.replace(month=11), arm=False)

    def answer(request: httpx.Request) -> httpx.Response:
        assert not connection.in_atomic_block
        return httpx.Response(403) if len(weather.requests) == 1 else weather_answer(request)

    weather.answer = answer
    with weather_lock_order() as transactions:
        weather.reconcile()
        load = WeatherFeed.objects.get()
        weather.slice(load.pk)
        from pyracast.method_forecasts.weather_accounts import resolve_weather_incident

        assert resolve_weather_incident(
            Platform(weather.admin),
            WeatherIncident.objects.get().pk,
            expected_generation=1,
            evidence_kind="provider_clarification",
            evidence_at=weather.clock.now,
            evidence_reference="ticket",
            remedy_note="Restored",
            now=weather.clock.now,
        )
        from tests.support.weather_loads import weather_feed

        stopped = weather_feed(plant, "stopped", calls=1)
        assert retry_weather_feed(
            Platform(weather.admin),
            load.pk,
            expected_generation=stopped.stop_generation,
            now=weather.clock.now,
        )
        weather.deliver(load.pk)
        weather.reconcile()
    assert len(weather.requests) > 1
    assert {tuple(dict.fromkeys(locks)) for locks in transactions} >= {
        (0, 1.5, 2),
        (0, 2),
        (1.5, 2),
        (1.5, 2, 3),
        (2, 3),
        (2, 3, 4),
    }


def test_morning_releases_platform_locks_before_transport(morning: Morning) -> None:
    from tests.support.morning import REFERENCE, morning_version
    from tests.support.morning import weather as answer

    morning_version(morning)

    def transport(request: httpx.Request) -> httpx.Response:
        assert not connection.in_atomic_block
        return answer(request)

    morning.transport(transport)
    with weather_lock_order() as transactions:
        morning.cycle(REFERENCE)
    assert morning.received
    assert {tuple(dict.fromkeys(locks)) for locks in transactions} >= {
        (1,),
        (1.75, 2, 3),
        (2, 3, 4),
    }


def test_an_access_probe_and_its_closing_take_platform_locks_without_a_morning_job(
    morning: Morning,
) -> None:
    from tests.support.morning import REFERENCE, TICK, morning_version
    from tests.support.morning import weather as answer

    morning.access_probes = True
    morning.hold_previous()
    morning_version(morning)
    morning.transport(lambda _: httpx.Response(403))
    morning.cycle(REFERENCE)

    def transport(request: httpx.Request) -> httpx.Response:
        assert not connection.in_atomic_block
        return answer(request)

    morning.transport(transport)
    with weather_lock_order() as transactions:
        morning.cycle(REFERENCE + TICK)
    closed = WeatherIncident.objects.values_list("service__mode", "resolution_evidence_kind")
    assert set(closed) == {("paid", "request_accepted"), ("free", "request_accepted")}
    assert {tuple(dict.fromkeys(locks)) for locks in transactions} >= {(1,), (2,)}


@pytest.mark.django_db(transaction=True, databases="__all__")
def test_replacements_lock_the_workspace_before_units_without_locking_people(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    from pyracast.forecast_method.contract import Member as WeatherMember
    from pyracast.forecasts.models import CollectionJob
    from pyracast.method_forecasts.models import RetrospectiveUnit
    from pyracast.method_forecasts.retrospective_runtime import deliver_retrospective_unit
    from pyracast.orchestration.reconcile import reconcile
    from tests.support.budgets import captured_statements
    from tests.support.method_issues import count_stations, fake_version, recorded_access
    from tests.support.retrospective import NOW as PLANNED
    from tests.support.retrospective import SLOT as PAST_SLOT
    from tests.support.retrospective import held_issue, held_run, retrospective_plant

    system, plant, facts = retrospective_plant(monkeypatch)
    CollectionJob.objects.update(status="succeeded")
    held_issue(facts)
    count_stations(plant, system.admin, PLANNED)
    for model in (WeatherMember.GFS, WeatherMember.ICON_GLOBAL):
        held_run(PAST_SLOT.replace(hour=0, minute=0), member=model, fetched_at=PLANNED)
    recorded_access(monkeypatch, settings)
    fake_version(monkeypatch)
    with lock_order() as order:
        reconcile(PLANNED)
        assert RetrospectiveUnit.objects.count() == 1
        unit = RetrospectiveUnit.objects.get()
        with captured_statements() as statements:
            deliver_retrospective_unit(unit.pk)
    unit.refresh_from_db()
    assert unit.outcome == "replaced"
    assert order.late == []
    tables = (
        "accounts_tenant",
        "regions_region",
        "plants_plant",
        "method_forecasts_retrospectiveunit",
        "method_forecasts_retrospectiverequest",
    )
    assert [
        table
        for sql in statements
        if "FOR UPDATE" in sql
        for table in tables
        if f'FROM "{table}"' in sql
    ] == list(tables) * 2


def test_bin_restore_withdrawal_and_purge_lock_only_local_meter_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from django.test.utils import CaptureQueriesContext

    from pyracast.metering.plant_codes import withdraw_proposal, workspace_code_state
    from pyracast.trash import purge_expired, restore_region, trash_region

    system, plant, meter = connected(monkeypatch)
    owner = Member(system.member)
    tenant = system.tenant.pk

    def no_code_lock() -> None:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND "
                "pid = pg_backend_pid() AND classid = %s AND objsubid = 2",
                [0x50594549],
            )
            assert cursor.fetchone() == (0,)

    with transaction.atomic():
        trash_region(owner, tenant, plant.region_id)
        no_code_lock()
    with transaction.atomic():
        restore_region(owner, tenant, plant.region_id)
        no_code_lock()
    proposal = PlantCodeProposal.objects.open().get(plant=plant)
    with transaction.atomic():
        withdraw_proposal(
            owner,
            tenant,
            plant.region_id,
            plant.pk,
            proposal.pk,
            workspace_code_state(plant).version,
        )
        no_code_lock()
    trash_region(owner, tenant, plant.region_id)
    with transaction.atomic(), CaptureQueriesContext(connection) as queries:
        assert purge_expired(NOW + timedelta(days=31))["plants"] == 1
        no_code_lock()
    locks = [row["sql"] for row in queries if "FOR UPDATE" in row["sql"]]
    region, target, parent = (
        next(index for index, sql in enumerate(locks) if f'FROM "{table}"' in sql)
        for table in ("regions_region", "plants_plant", meter._meta.db_table)
    )
    assert region < target < parent


def test_public_settlement_releases_market_locks_before_writing_a_private_projection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.metering.models import EpiasCollectionJob, MeterRequirement
    from tests.support.metering import day_data

    _, _, link = connected(monkeypatch)
    job = EpiasCollectionJob.objects.filter(connection=link).latest("target_date")
    EpiasCollectionJob.objects.filter(pk=job.pk).delete()
    assert job.requirement_id
    req = MeterRequirement.objects.get(pk=job.requirement_id)
    from pyracast.background.clock import Clock
    from pyracast.epias import EpiasCall
    from pyracast.metering import acquisition
    from pyracast.metering.periods import store_answer
    from pyracast.metering.subscriptions import reconcile_collection_projections

    clock = Clock(NOW)
    claim = acquisition.claim_requirement(req.pk, clock, admit=lambda *_: True)
    assert claim
    acquisition._arm(claim, clock, EpiasCall.REALTIME_GENERATION)
    stored = store_answer(
        claim.request.pk, claim.token, clock.now(), day_data(PROVIDER_PLANT, job.target_date)
    )
    held = False
    writes: list[str] = []
    before_projection: list[str] = []

    def inspect(execute: Callable[..., object], sql: str, *args: object) -> object:
        nonlocal held
        if 'FROM "metering_metercollection"' in sql and "FOR UPDATE" in sql:
            held = True
        if sql.startswith(("INSERT", "UPDATE", "DELETE")):
            writes.append(sql.split('"')[1])
        return execute(sql, *args)

    def after_commit(requirement_id: int, now: datetime) -> None:
        assert not connection.in_atomic_block
        assert held
        before_projection.extend(writes)
        assert not EpiasCollectionJob.objects.filter(requirement=req).exists()
        reconcile_collection_projections(requirement_id, now)

    monkeypatch.setattr(acquisition, "reconcile_collection_projections", after_commit)
    with connection.execute_wrapper(inspect):
        assert acquisition._settle_stored(claim, clock, stored)
    assert "metering_meterperiod" in before_projection
    assert set(before_projection) <= {
        "metering_metercollection",
        "metering_meterperiod",
        "metering_meterrequirement",
        "metering_metertransmission",
        "metering_meterincident",
    }
    assert EpiasCollectionJob.objects.filter(requirement=req, connection=link).count() == 1


def test_idle_market_sweep_takes_no_private_locks_and_recovers_an_omitted_projection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from django.test.utils import CaptureQueriesContext

    from pyracast.metering.models import EpiasCollectionJob
    from pyracast.metering.scheduler import enqueue_due_epias_jobs

    _, _, link = connected(monkeypatch)
    job = EpiasCollectionJob.objects.filter(connection=link).latest("target_date")
    with CaptureQueriesContext(connection) as statements:
        enqueue_due_epias_jobs(now=NOW)
    assert not [query["sql"] for query in statements if "FOR UPDATE" in query["sql"]]
    job.delete()
    enqueue_due_epias_jobs(now=NOW)
    assert (
        EpiasCollectionJob.objects.filter(
            connection=link, requirement_id=job.requirement_id
        ).count()
        == 1
    )


def test_a_delivery_lost_right_after_its_answer_does_not_wait_for_the_sweep_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.background.clock import Clock
    from pyracast.epias import EpiasCall
    from pyracast.metering import acquisition
    from pyracast.metering.models import EpiasCollectionJob, MeterRequirement
    from pyracast.metering.periods import store_answer
    from pyracast.metering.scheduler import JUST_ANSWERED, SWEEP_TURNS, enqueue_due_epias_jobs
    from tests.support.metering import day_data

    _, _, link = connected(monkeypatch)
    job = EpiasCollectionJob.objects.filter(connection=link).latest("target_date")
    assert job.requirement_id
    requirement = MeterRequirement.objects.select_related("period").get(pk=job.requirement_id)
    job.delete()
    clock = Clock(NOW)
    claim = acquisition.claim_requirement(requirement.pk, clock, admit=lambda *_: True)
    assert claim
    acquisition._arm(claim, clock, EpiasCall.REALTIME_GENERATION)
    stored = store_answer(
        claim.request.pk, claim.token, clock.now(), day_data(PROVIDER_PLANT, job.target_date)
    )
    monkeypatch.setattr(acquisition, "reconcile_collection_projections", lambda *_: None)
    assert acquisition._settle_stored(claim, clock, stored)
    delivered = EpiasCollectionJob.objects.filter(connection=link, target_date=job.target_date)
    assert not delivered.exists()

    own_turn = requirement.period.collection_id % SWEEP_TURNS
    other_turn = (own_turn + 1) % SWEEP_TURNS
    enqueue_due_epias_jobs(now=NOW + timedelta(seconds=30), turn=other_turn)
    assert delivered.count() == 1
    delivered.delete()
    later = NOW + JUST_ANSWERED + timedelta(minutes=1)
    enqueue_due_epias_jobs(now=later, turn=other_turn)
    assert not delivered.exists()
    enqueue_due_epias_jobs(now=later, turn=own_turn)
    assert delivered.count() == 1


def test_nightly_market_locks_end_before_the_first_private_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.support.metering import NEXT_NIGHT

    _, _, link = connected(monkeypatch)
    locks: list[tuple[str, int]] = []
    number = 0

    def inspect(execute: Callable[..., object], sql: str, *args: object) -> object:
        nonlocal number
        if connection.connection.info.transaction_status is TransactionStatus.IDLE:
            number += 1
        if "FOR UPDATE" in sql:
            for table in ("metering_metercollection", "regions_region"):
                if f'FROM "{table}"' in sql:
                    locks.append((table, number))
        return execute(sql, *args)

    with connection.execute_wrapper(inspect):
        assert night_jobs(link, NEXT_NIGHT)
    assert [table for table, _ in locks] == ["metering_metercollection", "regions_region"]
    assert locks[0][1] < locks[1][1]


def test_official_account_locks_never_overlap_private_projection_locks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.metering.models import OfficialScheduleJob
    from pyracast.metering.official_schedule_runtime import run_official_schedule_job
    from tests.support.domain import NOW as AT
    from tests.support.official_schedule_jobs import TODAY, JobProvider, manual_mapping
    from tests.support.plant_operations import make_plant

    system, plant = make_plant(monkeypatch)
    provider = JobProvider()
    monkeypatch.setattr("pyracast.metering.official_schedules.get_epias_client", lambda: provider)
    mapping = manual_mapping(system, plant)
    job = OfficialScheduleJob.objects.create(mapping=mapping, target_date=TODAY, available_at=AT)
    held: set[str] = set()
    seen: set[str] = set()

    def trace(
        execute: Callable[..., Any], sql: str, params: Any, many: bool, context: dict[str, Any]
    ) -> Any:
        if connection.in_atomic_block:
            transaction.on_commit(held.clear)
        else:
            held.clear()
        if "FOR UPDATE" in sql or sql.startswith(("UPDATE ", "INSERT ")):
            table = re.search(r'(?:FROM|UPDATE|INTO) "([^"]+)"', sql)
            if table:
                held.add(table[1])
                seen.add(table[1])
            if "metering_marketaccount" in held:
                assert not held.intersection(
                    {
                        "plants_plant",
                        "regions_region",
                        "metering_officialschedulejob",
                        "metering_officialschedulemapping",
                        "metering_officialschedulesnapshot",
                    }
                )
        return execute(sql, params, many, context)

    with connection.execute_wrapper(trace):
        assert run_official_schedule_job(job.pk, now=AT)
    assert {
        "metering_marketaccount",
        "metering_officialschedulejob",
        "metering_officialedition",
        "metering_officialinput",
    } <= seen


def test_directory_and_resolution_lock_the_workspace_before_the_meter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from django.test.utils import CaptureQueriesContext

    from pyracast.metering.operations import resolve_settlement_contradiction
    from tests.support.meter_periods import Meter, attach
    from tests.support.metering import NEXT_NIGHT
    from tests.support.metering_settlement import SETTLEMENT, SettlementClient

    def meter_locks(queries: CaptureQueriesContext) -> list[str]:
        return [
            match[1]
            for row in queries
            if (
                match := re.search(
                    r'FROM "(regions_region|plants_plant|metering_epiasconnection)" .*FOR UPDATE',
                    row["sql"],
                )
            )
        ]

    system, plant = make_plant(monkeypatch)
    link = attach(monkeypatch, plant, system.admin, NOW, Meter(settlement=21))
    attach(monkeypatch, plant, system.admin, NOW, Meter())
    night = NEXT_NIGHT + timedelta(days=1)
    monkeypatch.setattr(timezone, "now", lambda: night)
    for scope in DirectoryScope:
        assert publish(scope, cast(EpiasClient, SettlementClient()), night).status == "succeeded"
    with lock_order() as scheduled, CaptureQueriesContext(connection) as applied:
        reconcile_market_directory(night)
    expected = ["regions_region", "plants_plant", "metering_epiasconnection"]
    assert meter_locks(applied) == expected
    assert PERSON not in scheduled.locked
    assert scheduled.locked & WORKSPACE
    assert scheduled.late == []
    state = plant_code_state(plant)
    assert state.contradiction
    with lock_order() as queued, CaptureQueriesContext(connection) as requested:
        assert resolve_settlement_contradiction(
            plant.pk,
            access=Platform(system.admin),
            expected_version=state.version,
            contradiction_id=state.contradiction.evidence_id,
            provider_plant_id=link.provider_plant_id,
            settlement_plant_id=SETTLEMENT.id,
        )
    assert meter_locks(requested) == expected
    with lock_order() as verified, CaptureQueriesContext(connection) as finished:
        reconcile_market_directory(night)
    assert meter_locks(finished) == [*expected, "plants_plant", "plants_plant"]
    for order in (queued, verified):
        assert PERSON in order.locked
        assert order.locked & WORKSPACE
        assert order.late == []
    assert plant_code_state(plant).contradiction is None


def test_raising_point_limits_takes_the_feed_and_its_counters_before_settings(
    weather: WeatherScenario,
) -> None:
    from pyracast.hosted_weather.models import WeatherPointRepairAllowance
    from pyracast.method_forecasts.weather_history_operations import set_weather_history_limits
    from tests.support.weather_loads import AS_OF, TODAY, weather_feed

    plant = weather.plant()
    month = TODAY.replace(day=1)
    weather.limits(1, 2)
    feed = weather_feed(plant, calls=1, entry_limit_reached=True, repair_limit_month=month)
    WeatherPointRepairAllowance.objects.create(
        latitude=39, longitude=35, mode="paid", month=month, calls=2
    )
    with weather_lock_order() as transactions:
        change = set_weather_history_limits(Platform(weather.admin), 2, 3, 4, expected=(1, 2, 2))
    assert change.changed
    assert any(locks[:4] == [0, 1.5, 1.5, 1.5] and locks[-1] == 2 for locks in transactions)
    feed.refresh_from_db()
    assert not feed.entry_limit_reached
    assert feed.repair_limit_month is None
    assert (feed.next_work_tier, feed.next_work_at) == (0, AS_OF)
    assert weather.requests == []


def test_withdrawal_and_site_validity_obey_weather_lock_order(weather: WeatherScenario) -> None:
    from pyracast.accounts.authorization import Platform
    from pyracast.hosted_weather.models import HostedRun
    from pyracast.method_forecasts.operator import reconcile_method_facts
    from pyracast.openmeteo.series import Model
    from pyracast.orchestration.weather_withdrawal import (
        preview_run_withdrawal,
        withdraw_hosted_run,
    )
    from tests.support.weather_loads import DAY, TODAY, WeatherKey, midnight, seed_held

    plant = weather.plant()
    seed_held(plant, [WeatherKey(Model.ICON_GLOBAL, midnight(TODAY - DAY))])
    run = HostedRun.objects.get()
    access = Platform(weather.admin)
    now = weather.clock.now
    with weather_lock_order() as locks:
        reconcile_method_facts(now)
        preview = preview_run_withdrawal(access, run.pk, now=now)
        withdraw_hosted_run(
            access, run.pk, reason="Bad sensor", preview_token=preview.token, now=now
        )
    assert any(1 in row and 3 in row for row in locks)
    assert any(0 in row and 1 in row and 3 in row for row in locks)


@pytest.mark.parametrize("warning", [False, True])
def test_plant_notice_waits_for_authority_and_observes_a_committed_demotion(
    warning: bool,
) -> None:
    from pyracast.accounts.models import OutboundMail
    from pyracast.notifications.outbox import send_outbound_mail
    from pyracast.plants.approval import decide_review
    from pyracast.purge_warning import warn_before_purge
    from pyracast.trash import purge_due_of, trash_region
    from tests.support.concurrency import behind_open_transaction

    system = make_system()
    person = system.member
    person.email = "original@example.com"
    person.save(update_fields=["email"])
    EmailAddress.objects.create(user=person, email=person.email, primary=True, verified=True)
    Plant.objects.create(region=system.region, name="North")
    if warning:
        region = trash_region(Member(person), system.tenant.pk, system.region.pk)
        now = purge_due_of(region) - timedelta(days=1)
        assert warn_before_purge(now) == 1
    else:
        assert decide_review(system.admin, system.region.pk, "reject", reason="Check position")
        now = timezone.now()
    notice = OutboundMail.objects.get()

    def demote() -> None:
        Tenant.objects.select_for_update().get(pk=system.tenant.pk)
        Membership.objects.filter(user=person, tenant=system.tenant).update(
            role=WorkspaceRole.VIEWER
        )

    def send() -> bool:
        with lock_order() as order:
            sent = send_outbound_mail(notice.pk, now)
        assert order.late == []
        assert {PERSON, *WORKSPACE} <= order.locked
        return sent

    _, sent = behind_open_transaction(demote, send, expect_waiter="blocks")
    assert not sent
    notice.refresh_from_db()
    assert (notice.status, notice.last_error, notice.transmit_started_at) == (
        "skipped",
        "recipient_unavailable",
        None,
    )


def test_reserved_meter_claim_racing_collection_stop_holds_no_probe_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.background.clock import Clock
    from pyracast.background.deadlines import DISPATCH_RESERVATION
    from pyracast.metering import market_admission
    from pyracast.metering.acquisition import claim_requirement
    from pyracast.metering.collection_controls import set_collection_active
    from pyracast.metering.collection_models import (
        CheckReason,
        CollectionState,
        MeterCollection,
        MeterPeriod,
        MeterRequirement,
        RequirementState,
    )
    from pyracast.metering.market_priority import METER
    from pyracast.metering.models import MarketAccount
    from tests.support.concurrency import paused_in
    from tests.support.meter_acquisition import install_store

    install_store(monkeypatch)
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    operator = User.objects.create_superuser("meter-stop-operator", "stop@example.com", "pw")
    assert PROVIDER_PLANT.eic
    feed = MeterCollection.objects.create(
        eic=PROVIDER_PLANT.eic,
        provider_plant_id=PROVIDER_PLANT.id,
        source_kind="realtime_generation",
        opened_at=NOW,
    )
    first_day = NOW.date() - timedelta(days=2)
    second_day = NOW.date() - timedelta(days=1)
    first_period = MeterPeriod.objects.create(
        collection=feed, period_start=first_day, period_end=first_day
    )
    second_period = MeterPeriod.objects.create(
        collection=feed, period_start=second_day, period_end=second_day
    )
    reserved = MeterRequirement.objects.create(
        period=first_period,
        check_key="initial",
        reason=CheckReason.INITIAL,
        background=True,
        scheduled_for=NOW,
        available_at=NOW,
        dispatched_at=NOW,
    )
    sibling = MeterRequirement.objects.create(
        period=second_period,
        check_key=f"nightly:{NOW.date().isoformat()}",
        reason=CheckReason.NIGHTLY,
        background=False,
        scheduled_for=NOW,
        available_at=NOW,
    )
    MarketAccount.objects.update_or_create(
        pk=1,
        defaults={
            "kind": METER,
            "work_id": reserved.pk,
            "reserved_until": NOW + DISPATCH_RESERVATION,
        },
    )

    claimed, _ = paused_in(
        monkeypatch,
        market_admission,
        "_probe_unlocked",
        lambda: claim_requirement(reserved.pk, Clock(NOW), admit=lambda *_: True),
        lambda: set_collection_active(
            operator.pk,
            feed.pk,
            active=False,
            expected_version=feed.state_version,
            reason="No active subscribers",
        ),
        after=True,
    )

    assert claimed is None
    feed.refresh_from_db()
    reserved.refresh_from_db()
    sibling.refresh_from_db()
    assert feed.status == CollectionState.STOPPED
    assert (reserved.status, reserved.dispatched_at) == (RequirementState.SUPERSEDED, None)
    assert sibling.status == RequirementState.SUPERSEDED


@contextmanager
def _assert_account_locks_separate(forbidden: set[str]) -> Iterator[set[str]]:
    held: set[str] = set()
    seen: set[str] = set()

    def trace(
        execute: Callable[..., Any], sql: str, params: Any, many: bool, context: dict[str, Any]
    ) -> Any:
        if connection.connection.info.transaction_status is TransactionStatus.IDLE:
            held.clear()
        if "FOR UPDATE" in sql or sql.startswith(("UPDATE ", "INSERT ")):
            table = re.search(r'(?:FROM|UPDATE|INTO) "([^"]+)"', sql)
            if table:
                held.add(table[1])
                seen.add(table[1])
            if "metering_marketaccount" in held:
                assert not held.intersection(forbidden)
        return execute(sql, params, many, context)

    with connection.execute_wrapper(trace):
        yield seen


def test_standalone_acquisition_racing_unit_stop_holds_no_probe_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.background.clock import Clock
    from pyracast.background.deadlines import DISPATCH_RESERVATION
    from pyracast.epias import EpiasError
    from pyracast.metering import official_acquisition, official_schedules
    from pyracast.metering.market_controls import stop_official_resource
    from pyracast.metering.market_priority import PUBLICATION
    from pyracast.metering.models import (
        MarketAccount,
        OfficialResource,
        OfficialScheduleJob,
    )
    from pyracast.metering.official_acquisition import Acquisition, Scope, demand
    from tests.support.concurrency import paused_in
    from tests.support.official_schedule_jobs import (
        MOVED_UNIT,
        TODAY,
        UNIT,
        JobProvider,
        manual_mapping,
    )

    monkeypatch.setattr(timezone, "now", lambda: NOW)
    operator = User.objects.create_superuser("unit-stop-operator", "unit-stop@example.com", "pw")
    resource = OfficialResource.objects.create(
        uevcb_eic=UNIT.uevcb_eic,
        opened_at=NOW - timedelta(days=1),
        last_org_id=UNIT.organization_id,
        last_uevcb_id=UNIT.uevcb_id,
        last_identity_date=TODAY,
    )
    scope = Scope.plan(resource, TODAY)
    request = demand(scope, NOW, "daily")
    MarketAccount.objects.update_or_create(
        pk=1,
        defaults={
            "kind": PUBLICATION,
            "work_id": request.pk,
            "reserved_until": NOW + DISPATCH_RESERVATION,
        },
    )

    def acquire_standalone() -> str:
        try:
            Acquisition(Clock(NOW)).acquire(
                scope, "daily", lambda: pytest.fail("Stopped unit must not read provider")
            )
        except EpiasError as error:
            return str(error)
        return "unexpected"

    with monkeypatch.context() as patch:
        outcome, stopped = paused_in(
            patch,
            official_acquisition,
            "may_claim",
            acquire_standalone,
            lambda: stop_official_resource(
                resource.pk,
                actor=operator,
                expected_revision=resource.revision,
                reason="No active subscribers",
            ),
            after=True,
        )
    assert outcome == "market_request_cancelled"
    assert stopped.state == "stopped"
    request.refresh_from_db()
    assert request.status == "superseded"

    # A reserved standalone acquisition must also probe a leading private plan outside the
    # MarketAccount transaction so account and private locks never overlap.
    MarketAccount.objects.filter(pk=1).update(kind="", work_id=None, reserved_until=None)
    system, plant = make_plant(monkeypatch)
    provider = JobProvider()
    provider.known_units = (UNIT, MOVED_UNIT)
    monkeypatch.setattr(official_schedules, "get_epias_client", lambda: provider)
    mapping = manual_mapping(system, plant, MOVED_UNIT)
    catalogue_scope = Scope("plant_list", TODAY, {})
    catalogue = demand(catalogue_scope, NOW, "catalogue")
    MarketAccount.objects.update_or_create(
        pk=1,
        defaults={
            "kind": PUBLICATION,
            "work_id": catalogue.pk,
            "reserved_until": NOW + DISPATCH_RESERVATION,
        },
    )
    OfficialScheduleJob.objects.create(
        mapping=mapping,
        target_date=TODAY,
        available_at=NOW,
        retry_until=NOW + timedelta(minutes=15),
    )
    with (
        _assert_account_locks_separate(
            {"plants_plant", "regions_region", "metering_officialschedulejob"}
        ) as seen,
        pytest.raises(EpiasError, match="market_account_unavailable"),
    ):
        Acquisition(Clock(NOW)).acquire(
            catalogue_scope,
            "catalogue",
            lambda: pytest.fail("Refused catalogue must not read provider"),
        )
    assert {"metering_marketaccount", "metering_officialschedulejob"} <= seen


def test_reserved_publication_worker_keeps_account_locks_separate_from_leading_plan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.metering import official_schedules
    from pyracast.metering.market_admission import reserve
    from pyracast.metering.market_priority import PUBLICATION
    from pyracast.metering.models import OfficialScheduleJob
    from pyracast.metering.official_acquisition import Scope, demand
    from pyracast.metering.official_publication_runtime import run_official_publication
    from tests.support.official_schedule_jobs import TODAY, JobProvider, manual_mapping

    system, plant = make_plant(monkeypatch)
    provider = JobProvider()
    monkeypatch.setattr(official_schedules, "get_epias_client", lambda: provider)
    mapping = manual_mapping(system, plant)
    catalogue = demand(Scope("plant_list", TODAY, {}), NOW, "catalogue")
    assert reserve(NOW, PUBLICATION) == (PUBLICATION, catalogue.pk)
    OfficialScheduleJob.objects.create(
        mapping=mapping,
        target_date=TODAY,
        available_at=NOW,
        retry_until=NOW + timedelta(hours=1),
    )

    with _assert_account_locks_separate(
        {
            "plants_plant",
            "regions_region",
            "metering_officialschedulejob",
            "metering_officialschedulemapping",
            "metering_officialschedulesnapshot",
        }
    ) as seen:
        assert not run_official_publication(catalogue.pk, now=NOW, client=provider)
    assert {"metering_marketaccount", "metering_officialschedulejob"} <= seen


def test_locked_ahead_releases_its_probe_lock_inside_an_open_transaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.metering import market_admission, official_schedules
    from pyracast.metering.market_priority import PLAN
    from pyracast.metering.models import OfficialScheduleJob
    from tests.support.concurrency import committed_elsewhere
    from tests.support.official_schedule_jobs import TODAY, JobProvider, manual_mapping

    system, plant = make_plant(monkeypatch)
    monkeypatch.setattr(official_schedules, "get_epias_client", JobProvider)
    mapping = manual_mapping(system, plant)
    leader = OfficialScheduleJob.objects.create(
        mapping=mapping,
        target_date=TODAY,
        available_at=NOW,
        retry_until=NOW + timedelta(minutes=10),
    )
    target = OfficialScheduleJob.objects.create(
        mapping=mapping,
        target_date=TODAY - timedelta(days=1),
        available_at=NOW,
        retry_until=NOW + timedelta(minutes=25),
    )
    with transaction.atomic():
        assert market_admission._locked_ahead(PLAN, target.pk, NOW, None) == {}
        # The probed leader must be lockable immediately from another connection before commit.
        assert committed_elsewhere(
            lambda: (
                OfficialScheduleJob.objects.filter(pk=leader.pk)
                .select_for_update(nowait=True)
                .exists()
            )
        )


def test_reserved_meter_claim_racing_disconnect_keeps_locks_separate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.accounts.authorization import Platform
    from pyracast.background.clock import Clock
    from pyracast.background.deadlines import DISPATCH_RESERVATION
    from pyracast.metering import official_schedules
    from pyracast.metering.acquisition import claim_requirement
    from pyracast.metering.code_state import plant_code_state
    from pyracast.metering.jobs import claim_epias_job
    from pyracast.metering.market_priority import METER
    from pyracast.metering.models import (
        EpiasCollectionJob,
        MarketAccount,
        MeterRequirement,
        OfficialScheduleJob,
    )
    from pyracast.metering.operations import disconnect_epias
    from tests.support.concurrency import behind_open_transaction
    from tests.support.meter_acquisition import install_store
    from tests.support.official_schedule_jobs import TODAY, JobProvider, manual_mapping

    install_store(monkeypatch)
    system, plant, link = connected(monkeypatch)
    monkeypatch.setattr(official_schedules, "get_epias_client", JobProvider)
    mapping = manual_mapping(system, plant)
    job = EpiasCollectionJob.objects.filter(connection=link).latest("target_date")
    assert job.requirement_id is not None
    req = MeterRequirement.objects.get(pk=job.requirement_id)
    MarketAccount.objects.update_or_create(
        pk=1,
        defaults={
            "kind": METER,
            "work_id": req.pk,
            "reserved_until": NOW + DISPATCH_RESERVATION,
        },
    )
    OfficialScheduleJob.objects.create(
        mapping=mapping,
        target_date=TODAY,
        available_at=NOW,
        retry_until=NOW + timedelta(minutes=15),
    )

    with _assert_account_locks_separate(
        {"plants_plant", "regions_region", "metering_officialschedulejob"}
    ) as seen:
        assert claim_requirement(req.pk, Clock(NOW), admit=lambda *_: True) is None
    assert {"metering_marketaccount", "metering_officialschedulejob"} <= seen

    version = plant_code_state(plant).version
    disconnected, projected = behind_open_transaction(
        lambda: disconnect_epias(plant.pk, access=Platform(system.admin), expected_version=version),
        lambda: claim_epias_job(job.pk, NOW),
        expect_waiter="blocks",
    )
    assert disconnected is True
    assert projected is None
    job.refresh_from_db()
    assert job.status == "superseded"
