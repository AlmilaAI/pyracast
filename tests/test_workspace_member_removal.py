from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier, Event
from typing import Any

import pytest
from allauth.account.models import EmailAddress
from django.contrib.auth.models import User
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import (
    OperationalError,
    close_old_connections,
    connection,
    connections,
    transaction,
)
from django.test import Client, override_settings
from django.utils import timezone

from pyracast.accounts.authorization import Member, Platform, authorize
from pyracast.accounts.invitations import (
    accept_workspace_invitation,
    invitation_digest,
    invite_workspace_member,
)
from pyracast.accounts.models import (
    Membership,
    Tenant,
    UserLanguagePreference,
    WorkspaceAdminChange,
    WorkspaceInvitation,
    WorkspaceMemberRemoval,
    WorkspaceRole,
)
from pyracast.accounts.operations import reassign_workspace_admin, remove_workspace_member
from pyracast.accounts.processes import lock_account
from pyracast.errors import DomainError, ErrorCode
from pyracast.notifications import recipients
from pyracast.notifications.models import ReminderRecipientTie, ReminderSchedule
from pyracast.notifications.recipients import recipient_key
from pyracast.plants.capacity import Values
from pyracast.plants.models import Plant
from pyracast.plants.operations import create_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.regions.models import AuditEvent, Region
from tests.support.concurrency import (
    behind_open_transaction,
    row_locked_elsewhere,
    short_lock_timeout,
)
from tests.support.domain import make_system, plant_today
from tests.support.notifications import store
from tests.support.workspaces import (
    administered_workspace,
    invitation_token,
    signed_in,
    verified_account,
)

pytestmark = pytest.mark.django_db(transaction=True)

ALIAS = "alias@example.com"


@pytest.fixture(name="workspace")
def removal_workspace() -> tuple[Tenant, User, User]:
    tenant = Tenant.objects.create(name="Solar workspace")
    administrator = User.objects.create_user(username="workspace-admin", email="admin@example.com")
    viewer = User.objects.create_user(username="viewer", email="viewer@example.com")
    Membership.objects.create(tenant=tenant, user=administrator, role=WorkspaceRole.ADMIN)
    Membership.objects.create(tenant=tenant, user=viewer)
    return tenant, administrator, viewer


def outstanding_invitation(
    tenant: Tenant, actor: User, email: str, token: str
) -> WorkspaceInvitation:
    return WorkspaceInvitation.objects.create(
        tenant=tenant,
        created_by=actor,
        email=email,
        token_hash=invitation_digest(token),
        expires_at=timezone.now() + timedelta(days=1),
    )


def test_removal_revokes_access_in_existing_session_and_preserves_account_and_resources() -> None:
    system = make_system()
    plant = create_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        PlantParameters(production_start=plant_today(), mounting_type="fixed", name="PV"),
        Values(1, 1),
    )
    viewer = User.objects.create_user(username="viewer", email="viewer@example.com")
    Membership.objects.create(tenant=system.tenant, user=viewer)
    other = Tenant.objects.create(name="Other")
    Membership.objects.create(tenant=other, user=viewer, role="admin")
    preference = UserLanguagePreference.objects.create(user=viewer, language="tr")
    viewer_client = Client()
    viewer_client.force_login(viewer)
    base = f"/api/tenants/{system.tenant.pk}/"
    region_url = f"{base}regions/{system.region.pk}/"
    location_url = f"{region_url}location-change-requests/"
    assert viewer_client.get(location_url).status_code == 200
    before = (Region.objects.count(), Plant.objects.count(), AuditEvent.objects.count())
    client = Client(enforce_csrf_checks=True)
    client.force_login(system.member)
    url = f"{base}members/{viewer.pk}/"
    assert client.delete(url).status_code == 403
    csrf = client.get("/api/session/").json()["csrf_token"]
    assert client.delete(url, HTTP_X_CSRFTOKEN=csrf).status_code == 204
    assert client.delete(url, HTTP_X_CSRFTOKEN=csrf).status_code == 204
    assert viewer_client.get(location_url).status_code == 403
    assert viewer_client.get(f"{base}sites/").status_code == 403
    assert viewer_client.delete(region_url).status_code == 403
    assert viewer_client.get("/api/session/").json()["user"]["id"] == viewer.pk
    assert [row["id"] for row in viewer_client.get("/api/tenants/").json()["results"]] == [other.pk]
    assert viewer_client.get(f"/api/tenants/{other.pk}/members/").status_code == 200
    assert User.objects.get(pk=viewer.pk).is_active
    assert UserLanguagePreference.objects.get(pk=preference.pk).language == "tr"
    assert (Region.objects.count(), Plant.objects.count(), AuditEvent.objects.count()) == before
    assert Plant.objects.get(pk=plant.pk).region_id == system.region.pk
    audit = WorkspaceMemberRemoval.objects.get()
    assert (audit.actor_id, audit.user_id, audit.tenant_id) == (
        system.member.pk,
        viewer.pk,
        system.tenant.pk,
    )


def test_removal_rejects_other_actors_and_admin_target_and_scopes_target(
    workspace: tuple[Tenant, User, User],
) -> None:
    tenant, administrator, viewer = workspace
    outsider = User.objects.create_user(username="outsider")
    platform = User.objects.create_superuser(username="platform")
    other = Tenant.objects.create(name="Other")
    Membership.objects.create(tenant=other, user=outsider, role="admin")
    for actor in (viewer, outsider, platform):
        with pytest.raises(PermissionDenied):
            remove_workspace_member(Member(actor), tenant.pk, viewer.pk)
    client = Client()
    for actor in (viewer, outsider, platform):
        client.force_login(actor)
        assert client.delete(f"/api/tenants/{tenant.pk}/members/{viewer.pk}/").status_code == 403
    client.force_login(administrator)
    assert client.delete(f"/api/tenants/{tenant.pk}/members/{administrator.pk}/").status_code == 400
    assert client.delete(f"/api/tenants/{tenant.pk}/members/{outsider.pk}/").status_code == 204
    assert client.delete(f"/api/tenants/{tenant.pk}/members/999999/").status_code == 204
    administrator.is_active = False
    administrator.save(update_fields=["is_active"])
    with pytest.raises(PermissionDenied):
        remove_workspace_member(Member(administrator), tenant.pk, viewer.pk)
    assert Membership.objects.count() == 3
    assert not WorkspaceMemberRemoval.objects.exists()


@override_settings(
    MAILERS={"default": {"BACKEND": "django.core.mail.backends.locmem.EmailBackend"}}
)
def test_removal_expires_known_email_invitations_but_allows_intentional_new_invite(
    workspace: tuple[Tenant, User, User],
) -> None:
    tenant, administrator, viewer = workspace
    EmailAddress.objects.create(user=viewer, email="ALIAS@example.com", verified=True)
    EmailAddress.objects.create(user=viewer, email="unverified@example.com", verified=False)
    other = Tenant.objects.create(name="Other")
    invitations = [
        outstanding_invitation(tenant, administrator, email, f"old-{index}")
        for index, email in enumerate((viewer.email, "Alias@Example.com", "unverified@example.com"))
    ]
    unrelated = outstanding_invitation(tenant, administrator, "another@example.com", "unrelated")
    foreign = outstanding_invitation(other, administrator, "alias@example.com", "other")
    remove_workspace_member(Member(administrator), tenant.pk, viewer.pk)
    for index, invitation in enumerate(invitations):
        invitation.refresh_from_db()
        assert (invitation.state_at(timezone.now()), invitation.revoked_reason) == (
            "revoked",
            "member_removed",
        )
        with pytest.raises(ValidationError, match="no longer valid"):
            accept_workspace_invitation(viewer, f"old-{index}")
    unrelated.refresh_from_db()
    foreign.refresh_from_db()
    assert unrelated.expires_at > timezone.now()
    assert foreign.expires_at > timezone.now()
    WorkspaceInvitation.objects.update(created_at=timezone.now() - timedelta(days=1, minutes=1))
    invite_workspace_member(Member(administrator), tenant.pk, "alias@example.com")
    assert accept_workspace_invitation(viewer, invitation_token()).role == "viewer"
    assert WorkspaceMemberRemoval.objects.count() == 1


def test_removal_rolls_back_when_audit_cannot_be_saved(
    workspace: tuple[Tenant, User, User], monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant, administrator, viewer = workspace
    EmailAddress.objects.create(user=viewer, email=viewer.email, verified=True)
    invitation = outstanding_invitation(tenant, administrator, viewer.email, "old")

    def fail(*args: object, **kwargs: object) -> None:
        raise RuntimeError("audit unavailable")

    monkeypatch.setattr(WorkspaceMemberRemoval, "save", fail)
    with pytest.raises(RuntimeError, match="audit unavailable"):
        remove_workspace_member(Member(administrator), tenant.pk, viewer.pk)
    invitation.refresh_from_db()
    assert invitation.revoked_at is None
    assert Membership.objects.filter(tenant=tenant, user=viewer).exists()


def test_concurrent_removal_is_idempotent(workspace: tuple[Tenant, User, User]) -> None:
    tenant, administrator, viewer = workspace
    assert connection.vendor == "postgresql"
    barrier = Barrier(2)

    def remove() -> None:
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            remove_workspace_member(Member(administrator), tenant.pk, viewer.pk)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(remove) for _ in range(2)]
        for future in futures:
            future.result(timeout=15)
    assert not Membership.objects.filter(tenant=tenant, user=viewer).exists()
    assert WorkspaceMemberRemoval.objects.count() == 1


@pytest.mark.parametrize(
    ("first", "second"),
    [("remove", "transfer"), ("remove", "accept"), ("transfer", "remove"), ("accept", "remove")],
)
def test_removal_serializes_with_transfer_and_invitation_acceptance(
    workspace: tuple[Tenant, User, User], first: str, second: str
) -> None:
    tenant, administrator, viewer = workspace
    platform = User.objects.create_superuser(username="platform")
    EmailAddress.objects.create(user=viewer, email=viewer.email, verified=True)
    outstanding_invitation(tenant, administrator, viewer.email, "pending")
    first_finished, second_started = Event(), Event()

    def operation(name: str) -> str:
        try:
            if name == "remove":
                remove_workspace_member(Member(administrator), tenant.pk, viewer.pk)
            elif name == "transfer":
                reassign_workspace_admin(
                    platform, tenant.pk, viewer.pk, expected_admin_id=administrator.pk
                )
            else:
                accept_workspace_invitation(viewer, "pending")
        except PermissionDenied, ValidationError:
            return "rejected"
        return "done"

    def run_first() -> str:
        close_old_connections()
        try:
            with transaction.atomic():
                Tenant.objects.select_for_update().get(pk=tenant.pk)
                result = operation(first)
                first_finished.set()
                assert second_started.wait(timeout=10)
                return result
        finally:
            connections.close_all()

    def run_second() -> str:
        close_old_connections()
        try:
            assert first_finished.wait(timeout=10)
            second_started.set()
            return operation(second)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        initial, following = pool.submit(run_first), pool.submit(run_second)
        assert initial.result(timeout=15) == "done"
        assert following.result(timeout=15) == ("done" if first == "accept" else "rejected")
    if first == "transfer":
        assert Membership.objects.get(tenant=tenant, user=viewer).role == "admin"
        assert WorkspaceAdminChange.objects.count() == 1
        assert not WorkspaceMemberRemoval.objects.exists()
        with pytest.raises(PermissionDenied):
            authorize(Member(administrator), tenant.pk, role=WorkspaceRole.ADMIN)
    else:
        assert not Membership.objects.filter(tenant=tenant, user=viewer).exists()
        assert WorkspaceMemberRemoval.objects.count() == 1
        assert Membership.objects.get(tenant=tenant, user=administrator).role == "admin"


def administrators(tenant: Tenant) -> list[int]:
    return list(
        Membership.objects.filter(tenant=tenant, role=WorkspaceRole.ADMIN).values_list(
            "user_id", flat=True
        )
    )


def refusal(response: Any) -> tuple[int, str]:
    return response.status_code, response.json()["code"] if response.status_code >= 400 else ""


@pytest.mark.parametrize("first", ["transfer", "removal"])
def test_the_outgoing_and_the_incoming_administrator_removing_each_other_leave_one_administrator(
    workspace: tuple[Tenant, User, User], first: str
) -> None:
    tenant, administrator, viewer = workspace
    platform = User.objects.create_superuser(username="platform")
    outgoing, incoming = signed_in(administrator), signed_in(viewer)
    members = f"/api/tenants/{tenant.pk}/members/"

    def transfer() -> str:
        try:
            reassign_workspace_admin(
                platform, tenant.pk, viewer.pk, expected_admin_id=administrator.pk
            )
        except ValidationError as refused:
            return str(refused.code)
        return "done"

    def remove_the_incoming() -> object:
        return outgoing.delete(f"{members}{viewer.pk}/")

    if first == "transfer":
        moved, removed = behind_open_transaction(transfer, remove_the_incoming)
        assert (moved, refusal(removed)) == ("done", (403, "workspace_admin_required"))
        counter = incoming.delete(f"{members}{administrator.pk}/")
        assert counter.status_code == 204
        assert administrators(tenant) == [viewer.pk]
        assert not Membership.objects.filter(tenant=tenant, user=administrator).exists()
    else:
        removed, moved = behind_open_transaction(remove_the_incoming, transfer)
        assert (refusal(removed), moved) == ((204, ""), "member_unavailable")
        counter = incoming.delete(f"{members}{administrator.pk}/")
        assert refusal(counter) == (403, "membership_required")
        assert administrators(tenant) == [administrator.pk]
        assert not Membership.objects.filter(tenant=tenant, user=viewer).exists()
    assert WorkspaceMemberRemoval.objects.count() == 1


def test_an_address_the_member_verifies_while_being_removed_is_covered_by_the_removal(
    workspace: tuple[Tenant, User, User],
) -> None:
    tenant, administrator, viewer = workspace
    late = outstanding_invitation(tenant, administrator, "late@example.com", "late")
    client = signed_in(administrator)

    def verify_a_new_address() -> None:
        lock_account(viewer.pk)
        EmailAddress.objects.create(user=viewer, email="late@example.com", verified=True)

    _, removed = behind_open_transaction(
        verify_a_new_address,
        lambda: client.delete(f"/api/tenants/{tenant.pk}/members/{viewer.pk}/"),
    )

    assert removed.status_code == 204
    late.refresh_from_db()
    assert (late.revoked_at is not None, late.revoked_reason) == (True, "member_removed")
    assert not Membership.objects.filter(tenant=tenant, user=viewer).exists()


def test_a_refused_removal_does_not_wait_for_the_members_account(
    workspace: tuple[Tenant, User, User],
) -> None:
    tenant, administrator, viewer = workspace
    other = User.objects.create_user(username="other-viewer")
    Membership.objects.create(tenant=tenant, user=other)
    outsider = User.objects.create_user(username="outsider")

    with row_locked_elsewhere(User, viewer.pk), short_lock_timeout():
        for access in (Member(other), Member(outsider), Platform(administrator)):
            with pytest.raises(PermissionDenied):
                remove_workspace_member(access, tenant.pk, viewer.pk)

    assert Membership.objects.filter(tenant=tenant, user=viewer).exists()


@pytest.mark.parametrize("held", ["account", "workspace"])
@pytest.mark.parametrize("platform", [False, True], ids=["self", "console"])
def test_removing_the_administrator_is_refused_before_the_removal_takes_any_lock(
    workspace: tuple[Tenant, User, User], held: str, platform: bool
) -> None:
    # A workspace-first writer that holds the workspace may lock the administrator's account
    # next; a removal holding that account while it waits for the workspace would close a cycle.
    tenant, administrator, _viewer = workspace
    access = (
        Platform(User.objects.create_superuser(username="platform"))
        if platform
        else Member(administrator)
    )
    row: tuple[type[Any], int] = (
        (User, administrator.pk) if held == "account" else (Tenant, tenant.pk)
    )

    with (
        row_locked_elsewhere(*row),
        short_lock_timeout(),
        pytest.raises(DomainError) as refused,
    ):
        remove_workspace_member(access, tenant.pk, administrator.pk)

    assert refused.value.code == ErrorCode.WORKSPACE_ADMIN_NOT_REMOVABLE
    assert administrators(tenant) == [administrator.pk]


def test_a_member_who_joins_while_being_removed_verifies_no_address_until_the_removal_ends(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tenant, administrator = administered_workspace()
    guest = verified_account("guest", "guest@example.com")
    EmailAddress.objects.create(user=guest, email=ALIAS, verified=False)
    outstanding_invitation(tenant, administrator, guest.email, "joining")
    alias = outstanding_invitation(tenant, administrator, ALIAS, "alias")
    verification: list[str] = []
    remove_recipients = recipients.remove_member_recipients

    def verify_the_alias() -> str:
        try:
            with short_lock_timeout(), transaction.atomic():
                lock_account(guest.pk)
                EmailAddress.objects.filter(user=guest, email=ALIAS).update(verified=True)
        except OperationalError:
            return "waited"
        finally:
            connections.close_all()
        return "verified"

    def while_removing(*args: Any) -> None:
        with ThreadPoolExecutor(1) as pool:
            verification.append(pool.submit(verify_the_alias).result(timeout=10))
        remove_recipients(*args)

    monkeypatch.setattr(recipients, "remove_member_recipients", while_removing)
    behind_open_transaction(
        lambda: accept_workspace_invitation(guest, "joining"),
        lambda: remove_workspace_member(Member(administrator), tenant.pk, guest.pk),
    )

    assert verification == ["waited"]
    assert not Membership.objects.filter(tenant=tenant, user=guest).exists()
    alias.refresh_from_db()
    assert alias.revoked_reason == "member_removed"


@pytest.mark.parametrize(
    ("first", "second"),
    [("accept", "remove"), ("remove", "accept"), ("verify", "remove"), ("remove", "verify")],
)
def test_a_removal_racing_the_members_acceptance_or_verification_leaves_nothing_of_theirs_open(
    first: str, second: str
) -> None:
    system = make_system()
    viewer = verified_account("viewer", "viewer@example.com")
    membership = Membership.objects.create(tenant=system.tenant, user=viewer)
    EmailAddress.objects.create(user=viewer, email=ALIAS, verified="accept" in (first, second))
    invitation = outstanding_invitation(system.tenant, system.member, ALIAS, "alias")
    schedule = ReminderSchedule.objects.create(region=system.region, effective_from=timezone.now())
    store(
        schedule,
        [viewer.email, ALIAS],
        {recipient_key(address): [membership.pk] for address in (viewer.email, ALIAS)},
    )

    def operation(name: str) -> str:
        if name == "remove":
            remove_workspace_member(Member(system.member), system.tenant.pk, viewer.pk)
            return "removed"
        if name == "verify":
            with transaction.atomic():
                lock_account(viewer.pk)
                EmailAddress.objects.filter(user=viewer, email=ALIAS).update(verified=True)
            return "verified"
        try:
            accept_workspace_invitation(viewer, "alias")
        except ValidationError as refused:
            return str(refused.code)
        return "accepted"

    outcomes = behind_open_transaction(lambda: operation(first), lambda: operation(second))

    expected = {
        ("accept", "remove"): ("accepted", "removed"),
        ("remove", "accept"): ("removed", "invitation_unavailable"),
        ("verify", "remove"): ("verified", "removed"),
        ("remove", "verify"): ("removed", "verified"),
    }
    assert outcomes == expected[first, second]
    invitation.refresh_from_db()
    assert invitation.state_at(timezone.now()) == ("accepted" if first == "accept" else "revoked")
    assert not WorkspaceInvitation.objects.filter(tenant=system.tenant).open().exists()
    assert not ReminderRecipientTie.objects.filter(membership_id=membership.pk).exists()
    assert not Membership.objects.filter(pk=membership.pk).exists()
