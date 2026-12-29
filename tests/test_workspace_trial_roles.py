from __future__ import annotations

import logging
import threading
from datetime import timedelta
from typing import Any, cast

import pytest
from allauth.account.models import EmailAddress
from django.contrib.admin.models import LogEntry
from django.contrib.auth.models import User
from django.db import IntegrityError, connections, transaction
from django.utils import timezone

from pyracast.accounts.authorization import Member, Platform, Support, VisitAct
from pyracast.accounts.models import (
    ErrorCostBearer,
    Membership,
    SupportVisit,
    Tenant,
    WorkspaceRole,
    WorkspaceTrialRoles,
)
from pyracast.accounts.trial_roles import (
    TrialRolesChange,
    change_workspace_trial_roles,
    workspace_trial_roles,
)
from pyracast.erasure import erase_account
from pyracast.errors import ConflictError, DomainError, ErrorCode, ForbiddenError
from tests.support.domain import NOW, make_system

pytestmark = pytest.mark.django_db(transaction=True)


def _platform_admin(username: str = "operator") -> User:
    return User.objects.create_superuser(
        username=username, email=f"{username}@example.test", password=None
    )


def _open_support_visit(operator: User, tenant: Tenant) -> SupportVisit:
    now = timezone.now()
    return SupportVisit.objects.create(
        user=operator,
        tenant_id=tenant.pk,
        workspace=tenant.name,
        reason="Investigating trial setup",
        session_digest="a" * 64,
        started_at=now,
        ends_at=now + timedelta(minutes=20),
    )


def test_default_read_returns_empty_revision_zero_without_creating_row() -> None:
    system = make_system()
    roles = workspace_trial_roles(Member(system.member), system.tenant.pk)
    assert roles.revision == 0
    assert roles.error_cost_bearer == ""
    assert roles.kgup_filer_label == ""
    assert roles.outage_reporter_label == ""
    assert roles.updated_at is None
    assert not WorkspaceTrialRoles.objects.filter(tenant=system.tenant).exists()


def test_workspace_admin_can_write_partial_update_clear_and_noop() -> None:
    system = make_system()
    access = Member(system.member)

    created = change_workspace_trial_roles(
        access,
        system.tenant.pk,
        change=TrialRolesChange(
            error_cost_bearer=ErrorCostBearer.PLANT,
            kgup_filer_label="  Enerji ticaret ekibi  ",
            outage_reporter_label="Saha işletme sorumlusu",
        ),
        expected_revision=0,
    )
    assert created.revision == 1
    assert created.error_cost_bearer == "plant"
    assert created.kgup_filer_label == "Enerji ticaret ekibi"
    assert created.outage_reporter_label == "Saha işletme sorumlusu"
    assert created.updated_at is not None

    # No-op save does not bump revision or updated_at.
    same = change_workspace_trial_roles(
        access,
        system.tenant.pk,
        change=TrialRolesChange(error_cost_bearer=ErrorCostBearer.PLANT),
        expected_revision=1,
    )
    assert same == created

    # Partial update preserves omitted fields and explicit empty string clears.
    updated = change_workspace_trial_roles(
        access,
        system.tenant.pk,
        change=TrialRolesChange(
            error_cost_bearer=ErrorCostBearer.AGGREGATOR,
            outage_reporter_label="",
        ),
        expected_revision=1,
    )
    assert updated.revision == 2
    assert updated.error_cost_bearer == "aggregator"
    assert updated.kgup_filer_label == "Enerji ticaret ekibi"
    assert updated.outage_reporter_label == ""

    cleared = change_workspace_trial_roles(
        access,
        system.tenant.pk,
        change=TrialRolesChange(error_cost_bearer="", kgup_filer_label="   "),
        expected_revision=2,
    )
    assert cleared.revision == 3
    assert cleared.error_cost_bearer == ""
    assert cleared.kgup_filer_label == ""


def test_viewer_outsider_support_and_platform_boundaries() -> None:
    system = make_system()
    other = make_system(label="other")
    viewer = User.objects.create_user(username="viewer", email="viewer@example.test")
    Membership.objects.create(tenant=system.tenant, user=viewer, role=WorkspaceRole.VIEWER)
    operator = _platform_admin()
    ordinary_user = User.objects.create_user(username="not-admin", email="plain@example.test")

    # Viewer can read, cannot write.
    assert workspace_trial_roles(Member(viewer), system.tenant.pk).revision == 0
    with pytest.raises(ForbiddenError) as denied_write:
        change_workspace_trial_roles(
            Member(viewer),
            system.tenant.pk,
            change=TrialRolesChange(error_cost_bearer=ErrorCostBearer.SUPPLIER),
            expected_revision=0,
        )
    assert denied_write.value.code == ErrorCode.WORKSPACE_ADMIN_REQUIRED

    # Cross-tenant member cannot read or write.
    with pytest.raises(ForbiddenError) as err_other_read:
        workspace_trial_roles(Member(other.member), system.tenant.pk)
    assert err_other_read.value.code == ErrorCode.MEMBERSHIP_REQUIRED
    with pytest.raises(ForbiddenError) as err_other_write:
        change_workspace_trial_roles(
            Member(other.member),
            system.tenant.pk,
            change=TrialRolesChange(error_cost_bearer=ErrorCostBearer.UNKNOWN),
            expected_revision=0,
        )
    assert err_other_write.value.code == ErrorCode.MEMBERSHIP_REQUIRED

    # Non-platform user wrapped in Platform is refused.
    with pytest.raises(ForbiddenError) as err_read:
        workspace_trial_roles(Platform(ordinary_user), system.tenant.pk)
    assert err_read.value.code == ErrorCode.PLATFORM_ADMIN_REQUIRED
    with pytest.raises(ForbiddenError) as err_write:
        change_workspace_trial_roles(
            Platform(ordinary_user),
            system.tenant.pk,
            change=TrialRolesChange(error_cost_bearer=ErrorCostBearer.PLANT),
            expected_revision=0,
        )
    assert err_write.value.code == ErrorCode.PLATFORM_ADMIN_REQUIRED

    # Platform admin can read and write when not in a support visit, and logs a console LogEntry.
    saved = change_workspace_trial_roles(
        Platform(operator),
        system.tenant.pk,
        change=TrialRolesChange(
            error_cost_bearer=ErrorCostBearer.SUPPLIER,
            kgup_filer_label="Desk team 2026-12-29",
        ),
        expected_revision=0,
    )
    assert saved.revision == 1
    assert workspace_trial_roles(Platform(operator), system.tenant.pk).error_cost_bearer == (
        "supplier"
    )
    entry = LogEntry.objects.filter(user=operator, object_id=str(system.tenant.pk)).get()
    assert entry.change_message == "Updated trial roles."
    assert "Desk team" not in entry.change_message

    # Support visit access and Platform access during a live support visit are both refused.
    visit = _open_support_visit(operator, system.tenant)
    support_access = cast(Any, Support(visit, VisitAct("POST", "trial-roles", None)))
    with pytest.raises(ForbiddenError) as sup_read:
        workspace_trial_roles(support_access, system.tenant.pk)
    assert sup_read.value.code == ErrorCode.PERMISSION_DENIED
    with pytest.raises(ForbiddenError) as sup_write:
        change_workspace_trial_roles(
            support_access,
            system.tenant.pk,
            change=TrialRolesChange(error_cost_bearer=ErrorCostBearer.PLANT),
            expected_revision=1,
        )
    assert sup_write.value.code == ErrorCode.PERMISSION_DENIED

    with pytest.raises(ForbiddenError) as plat_read:
        workspace_trial_roles(Platform(operator), system.tenant.pk)
    assert plat_read.value.code == ErrorCode.SUPPORT_READ_ONLY
    with pytest.raises(ForbiddenError) as plat_write:
        change_workspace_trial_roles(
            Platform(operator),
            system.tenant.pk,
            change=TrialRolesChange(error_cost_bearer=ErrorCostBearer.PLANT),
            expected_revision=1,
        )
    assert plat_write.value.code == ErrorCode.SUPPORT_READ_ONLY


def test_internal_and_missing_tenants_return_identical_404() -> None:
    system = make_system()
    Tenant.objects.filter(pk=system.tenant.pk).update(is_internal=True)
    operator = _platform_admin()

    for tenant_id in (system.tenant.pk, 999_999_999):
        with pytest.raises(DomainError) as read_err:
            workspace_trial_roles(Platform(operator), tenant_id)
        assert (read_err.value.code, read_err.value.status) == (ErrorCode.NOT_FOUND, 404)

        with pytest.raises(DomainError) as write_err:
            change_workspace_trial_roles(
                Platform(operator),
                tenant_id,
                change=TrialRolesChange(error_cost_bearer=ErrorCostBearer.PLANT),
                expected_revision=0,
            )
        assert (write_err.value.code, write_err.value.status) == (ErrorCode.NOT_FOUND, 404)


def test_validation_rejects_pii_links_newlines_and_bad_revisions_without_echoing(
    caplog: pytest.LogCaptureFixture,
) -> None:
    system = make_system()
    access = Member(system.member)
    caplog.set_level(logging.INFO, logger="pyracast.accounts.trial_roles")

    bad_cases: list[tuple[TrialRolesChange, Any, str]] = [
        (TrialRolesChange(error_cost_bearer="broker"), 0, "error_cost_bearer"),
        (TrialRolesChange(error_cost_bearer=cast(Any, 123)), 0, "error_cost_bearer"),
        (TrialRolesChange(kgup_filer_label=cast(Any, 123)), 0, "kgup_filer_label"),
        (TrialRolesChange(kgup_filer_label="Line 1\nLine 2"), 0, "kgup_filer_label"),
        (TrialRolesChange(kgup_filer_label="Line 1\u2028Line 2"), 0, "kgup_filer_label"),
        (TrialRolesChange(kgup_filer_label="Line 1\u2029Line 2"), 0, "kgup_filer_label"),
        (TrialRolesChange(kgup_filer_label="desk@secret-firm.tr"), 0, "kgup_filer_label"),
        (TrialRolesChange(kgup_filer_label="https://portal.example.tr"), 0, "kgup_filer_label"),
        (TrialRolesChange(kgup_filer_label="Ara +90 532 123 45 67"), 0, "kgup_filer_label"),
        (
            TrialRolesChange(kgup_filer_label="Ara +90\u00a0532\u00a0123\u00a045\u00a067"),
            0,
            "kgup_filer_label",
        ),
        (TrialRolesChange(outage_reporter_label="x" * 101), 0, "outage_reporter_label"),
        (TrialRolesChange(error_cost_bearer=ErrorCostBearer.PLANT), True, "expected_revision"),
        (TrialRolesChange(error_cost_bearer=ErrorCostBearer.PLANT), -1, "expected_revision"),
    ]
    for change, rev, expected_field in bad_cases:
        with pytest.raises(DomainError) as err:
            change_workspace_trial_roles(
                access, system.tenant.pk, change=change, expected_revision=rev
            )
        assert err.value.code == ErrorCode.INVALID_REQUEST
        assert err.value.field == expected_field
        assert "secret-firm.tr" not in str(err.value)
        assert "532 123" not in str(err.value)

    # Valid save logs metadata only, never label text.
    change_workspace_trial_roles(
        access,
        system.tenant.pk,
        change=TrialRolesChange(
            error_cost_bearer=ErrorCostBearer.PLANT,
            kgup_filer_label="Ticaret Masasi 100 MW",
        ),
        expected_revision=0,
    )
    # DB CheckConstraint also rejects Unicode line/paragraph separators directly.
    with pytest.raises(IntegrityError), transaction.atomic():
        WorkspaceTrialRoles.objects.filter(tenant=system.tenant).update(
            kgup_filer_label="Bad\u2028Line"
        )

    assert any(f"tenant_id={system.tenant.pk}" in rec.message for rec in caplog.records)
    assert all("Ticaret Masasi" not in rec.message for rec in caplog.records)
    assert str(WorkspaceTrialRoles.objects.get(tenant=system.tenant)) == (
        f"Trial roles {system.tenant.pk}"
    )


def test_stale_revision_and_concurrent_first_write_conflict() -> None:
    system = make_system()
    barrier = threading.Barrier(2)
    results: list[object] = []

    def worker(bearer: ErrorCostBearer) -> None:
        connections.close_all()
        try:
            barrier.wait(timeout=5)
            saved = change_workspace_trial_roles(
                Member(system.member),
                system.tenant.pk,
                change=TrialRolesChange(error_cost_bearer=bearer),
                expected_revision=0,
            )
            results.append(saved)
        except ConflictError as conflict:
            results.append(conflict)
        finally:
            connections.close_all()

    t1 = threading.Thread(target=worker, args=(ErrorCostBearer.PLANT,))
    t2 = threading.Thread(target=worker, args=(ErrorCostBearer.AGGREGATOR,))
    t1.start()
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)

    assert len(results) == 2
    assert sum(isinstance(item, ConflictError) for item in results) == 1
    assert sum(not isinstance(item, ConflictError) for item in results) == 1
    assert WorkspaceTrialRoles.objects.get(tenant=system.tenant).revision == 1


def test_account_erasure_scrubs_matching_email_in_role_labels() -> None:
    system = make_system()
    target = User.objects.create_user(username="departing", email="departing@example.test")
    other = User.objects.create_user(username="other-departing", email="outage@example.test")
    WorkspaceTrialRoles.objects.create(
        tenant=system.tenant,
        error_cost_bearer=ErrorCostBearer.PLANT,
        kgup_filer_label="departing@example.test",
        outage_reporter_label="outage@example.test",
        revision=1,
        updated_at=NOW,
    )

    result = erase_account(target.pk, execute=True)
    assert result.changes["accounts.WorkspaceTrialRoles"] == 1
    row = WorkspaceTrialRoles.objects.get(tenant=system.tenant)
    assert row.error_cost_bearer == ErrorCostBearer.PLANT
    assert row.kgup_filer_label == ""
    assert row.outage_reporter_label == "outage@example.test"
    assert row.revision == 2

    # Erasing second user scrubs outage_reporter_label without touching kgup_filer_label.
    result2 = erase_account(other.pk, execute=True)
    assert result2.changes["accounts.WorkspaceTrialRoles"] == 1
    row.refresh_from_db()
    assert row.outage_reporter_label == ""
    assert row.revision == 3

    # Substring email (ann@ vs joann@) must NOT be scrubbed and revision must NOT bump.
    ann = User.objects.create_user(username="ann-sub", email="ann@example.test")
    WorkspaceTrialRoles.objects.filter(tenant=system.tenant).update(
        kgup_filer_label="joann@example.test"
    )
    res_sub = erase_account(ann.pk, execute=True)
    assert "accounts.WorkspaceTrialRoles" not in res_sub.changes
    row.refresh_from_db()
    assert row.kgup_filer_label == "joann@example.test"
    assert row.revision == 3

    # Address verified by another account must NOT be scrubbed.
    holder = User.objects.create_user(username="holder-role", email="shared-role@example.test")
    EmailAddress.objects.create(
        user=holder, email="shared-role@example.test", verified=True, primary=True
    )
    leaver = User.objects.create_user(username="leaver-role", email="shared-role@example.test")
    WorkspaceTrialRoles.objects.filter(tenant=system.tenant).update(
        kgup_filer_label="shared-role@example.test"
    )
    res_held = erase_account(leaver.pk, execute=True)
    assert "accounts.WorkspaceTrialRoles" not in res_held.changes
    row.refresh_from_db()
    assert row.kgup_filer_label == "shared-role@example.test"

    # Erasing a user with no email address and an unrelated user hit both fast-return paths.
    no_email = User.objects.create_user(username="no-email-user", email="")
    erase_account(no_email.pk, execute=True)
    unrelated = User.objects.create_user(username="unrelated-user", email="nobody@unrelated.test")
    erase_account(unrelated.pk, execute=True)
