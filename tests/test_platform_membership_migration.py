from datetime import timedelta

import pytest
from django.contrib.auth.models import User
from django.db import IntegrityError
from django.utils import timezone

from pyracast.accounts.models import Membership, SupportVisit, Tenant, WorkspaceRole
from tests.support.migrations import (
    historical_rows,
    historical_state,
    migrate,
    reset_to_leaf,
    triggers,
)

pytestmark = pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])

PREVIOUS = ("accounts", "0011_support_screens")
RULE = ("accounts", "0012_platform_accounts_hold_no_membership")
TRIGGERS = {"membership_platform_account_guard", "user_platform_flags_guard"}


def test_migration_reports_platform_memberships_and_rolls_back() -> None:
    migrate(PREVIOUS)
    try:
        actor = User.objects.create_user(
            username="private-operator", email="private@example.com", is_staff=True
        )
        tenants = historical_rows(historical_state(PREVIOUS), Tenant)
        viewer = tenants.create(name="Private viewer workspace")
        administrator = tenants.create(name="Private administrator workspace")
        Membership.objects.create(tenant_id=viewer.pk, user=actor)
        Membership.objects.create(tenant_id=administrator.pk, user=actor, role=WorkspaceRole.ADMIN)

        with pytest.raises(
            RuntimeError, match="Remove these memberships before this release"
        ) as failure:
            migrate(RULE)
        message = str(failure.value)
        assert f"account {actor.pk} in workspace {viewer.pk} (viewer)" in message
        assert f"account {actor.pk} in workspace {administrator.pk} (admin)" in message
        assert all(
            value not in message
            for value in (actor.email, actor.username, viewer.name, administrator.name)
        )
        assert TRIGGERS.isdisjoint(triggers())
        assert Membership.objects.filter(user=actor).count() == 2
        Membership.objects.filter(user=actor).delete()
        migrate(RULE)
        assert triggers() >= TRIGGERS
    finally:
        reset_to_leaf()


def joined_visit(actor: User) -> SupportVisit:
    now = timezone.now()
    return SupportVisit.objects.create(
        user=actor,
        tenant_id=1,
        workspace="Customer workspace",
        reason="Check forecasts",
        session_digest="visit",
        started_at=now,
        ends_at=now + timedelta(minutes=30),
        closed_at=now,
        closing="joined",
    )


def test_migration_leaves_old_closing_rule_and_rolls_back_on_joined_visit() -> None:
    migrate(PREVIOUS)
    try:
        actor = User.objects.create_user(username="operator", is_staff=True)
        visit = joined_visit(actor)
        with pytest.raises(IntegrityError, match="supportvisit_closing_reason_chk"):
            migrate(RULE)
        assert TRIGGERS.isdisjoint(triggers())
        visit.refresh_from_db()
        assert visit.closing == "joined"
        assert joined_visit(actor).closing == "joined"
    finally:
        reset_to_leaf()
    assert triggers() >= TRIGGERS
