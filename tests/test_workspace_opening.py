import threading
import time
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import timedelta
from typing import Any

import pytest
from allauth.account.models import EmailAddress
from allauth.mfa.totp.internal.auth import TOTP, generate_totp_secret
from django.contrib.auth.models import User
from django.core.cache import caches
from django.db import IntegrityError, connection, connections
from django.db.models.signals import pre_save
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from pyracast import trash
from pyracast.accounts.authorization import Member, Platform
from pyracast.accounts.invitations import accept_workspace_invitation, invite_workspace_member
from pyracast.accounts.models import (
    Membership,
    Tenant,
    UserLanguagePreference,
    WorkspaceAdminChange,
    WorkspaceInvitation,
    WorkspaceRole,
)
from pyracast.accounts.operations import reassign_workspace_admin, register_account
from pyracast.accounts.retention import purge_closed_invitations
from pyracast.accounts.session_tag import TAG
from pyracast.connections.operations import create_account
from pyracast.errors import DomainError, ErrorCode, ForbiddenError
from pyracast.forecasts.validation import validate_binding
from pyracast.plants.approval import ReviewDecision, decide_review
from pyracast.regions.models import AuditEvent, Region, RegionStatus, purge_due_of
from pyracast.regions.operations import (
    approve_location_change,
    request_location_change,
    submit_region,
)
from pyracast.regions.workspaces import (
    open_workspace,
    require_workspace_name,
    unapproved_administered_workspace_count,
)
from tests.support.approvals import approve_region
from tests.support.auth_lifecycle import submit
from tests.support.company_registration import AUTH, DETAILS, PASSWORD, signup
from tests.support.domain import NOW, FakeAdapter, seed_binding
from tests.support.support_visits import changes, editing_on, operator_in_visit, support_headers
from tests.support.workspaces import invitation_token, signed_in, verified_account

pytestmark = pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])

EN_LIMIT_MESSAGE = (
    "You can open at most 3 workspaces without an approved plant. "
    "Finish setting up one of them and wait for approval, or write to Pyracast support."
)
TR_LIMIT_MESSAGE = (
    "Onayl\u0131 santrali olmayan en fazla 3 çal\u0131şma alan\u0131 açabilirsiniz. "
    "Birinin kurulumunu tamamlay\u0131p onay bekleyin veya Pyracast destek ekibine yaz\u0131n."
)
INVISIBLE_CHARACTER_MESSAGES = {
    "en": "The company name contains an invisible character. Type the name again.",
    "tr": "Şirket ad\u0131nda görünmeyen bir karakter var. Ad\u0131 yeniden yaz\u0131n.",
}

_pausing = threading.local()


def _on_own_connection[T](fn: Callable[[], T]) -> Callable[[], T]:
    def run() -> T:
        try:
            return fn()
        finally:
            connections.close_all()

    return run


def _blocked_by(pid: int) -> bool:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT count(*) FROM pg_stat_activity WHERE %s = ANY(pg_blocking_pids(pid))",
            [pid],
        )
        row = cursor.fetchone()
    return bool(row and row[0])


def _customer_with_workspace(
    username: str = "owner",
    email: str = "owner@example.com",
    workspace_name: str = "First Solar",
    language: str = "en",
) -> tuple[User, Tenant]:
    user = User.objects.create_user(username=username, email=email, password=PASSWORD)
    EmailAddress.objects.create(user=user, email=email, verified=True, primary=True)
    register_account(user, language=language, workspace_name=workspace_name)
    tenant = Membership.objects.get(user=user).tenant
    return user, tenant


def _platform_admin(username: str = "platform-admin") -> User:
    return User.objects.create_user(
        username=username,
        email=f"{username}@example.com",
        password=PASSWORD,
        is_staff=True,
        is_superuser=True,
    )


def _approve_location(
    owner: User,
    admin: User,
    tenant: Tenant,
    *,
    name: str = "Approved Plant",
    latitude: float = 37.5,
    longitude: float = 30.5,
    site_id: str = "site-1",
) -> Region:
    account = create_account(
        admin,
        provider="fixture",
        external_account_id=f"acct-{tenant.pk}-{site_id}",
        api_key="",
    )
    region = submit_region(
        Member(owner), tenant.pk, name=name, latitude=latitude, longitude=longitude
    )
    binding = seed_binding(
        admin,
        region.pk,
        provider_account_id=account.pk,
        site_id=site_id,
        capacity_kw=1000.0,
    )
    validate_binding(admin, binding.pk, FakeAdapter(), NOW - timedelta(hours=1))
    approve_region(admin, region.pk, binding.pk, NOW, verified_market_code=False)
    region.refresh_from_db()
    assert region.status == RegionStatus.APPROVED
    return region


def _post_tenant(client: Client, name: str, *, language: str = "en") -> Any:
    return client.post(
        "/api/tenants/",
        {"name": name},
        content_type="application/json",
        headers={"Accept-Language": language},
    )


def test_signed_in_customer_opens_another_workspace() -> None:
    user, first = _customer_with_workspace()
    client = signed_in(user)

    response = _post_tenant(client, "  North   Solar  ")

    assert response.status_code == 201
    created = response.json()
    second = Tenant.objects.get(pk=created["id"])
    assert created == {
        "id": second.pk,
        "name": "North Solar",
        "role": "admin",
        "pending_review_count": 0,
        "unread_outcome_count": 0,
        "support_changed_at": None,
    }
    assert second.is_internal is False
    assert second.designation_revision == 1
    assert UserLanguagePreference.objects.filter(user=user).count() == 1
    assert not WorkspaceAdminChange.objects.exists()
    assert not AuditEvent.objects.exists()

    listing = client.get("/api/tenants/")
    assert listing.status_code == 200
    assert [row["id"] for row in listing.json()["results"]] == [first.pk, second.pk]


@pytest.mark.parametrize("language", ["en", "tr"])
def test_open_workspace_enforces_signup_name_rules(language: str) -> None:
    user, _ = _customer_with_workspace(
        username=f"namecheck-{language}", email=f"{language}@x.test", language=language
    )
    client = signed_in(user)
    domain_cases = [
        "",
        "   ",
        "Sun\u200bEnergy",
        "Sun\nEnergy",
        "https://x.test",
        "info@x.test",
        "x.com",
    ]
    for index, bad_name in enumerate(domain_cases):
        caches["default"].clear()
        signup_client = Client(enforce_csrf_checks=True)
        token = signup_client.get("/api/session/").json()["csrf_token"]
        signup_response = signup_client.post(
            AUTH + "auth/signup",
            DETAILS | {"email": f"signup-{language}-{index}@example.com", "company_name": bad_name},
            content_type="application/json",
            HTTP_X_CSRFTOKEN=token,
            headers={"Accept-Language": language},
        )
        assert signup_response.status_code == 400
        expected_message = signup_response.json()["fields"]["company_name"]

        api_response = _post_tenant(client, bad_name, language=language)

        assert api_response.status_code == 400
        body = api_response.json()
        assert body["code"] == "invalid_request"
        assert body["fields"]["name"] == expected_message

    caches["default"].clear()
    null_signup_client = Client(enforce_csrf_checks=True)
    null_token = null_signup_client.get("/api/session/").json()["csrf_token"]
    null_signup = null_signup_client.post(
        AUTH + "auth/signup",
        DETAILS | {"email": f"null-{language}@example.com", "company_name": "Sun\x00Energy"},
        content_type="application/json",
        HTTP_X_CSRFTOKEN=null_token,
        headers={"Accept-Language": language},
    )
    assert null_signup.status_code == 400

    null_api = _post_tenant(client, "Sun\x00Energy", language=language)
    assert null_api.status_code == 400
    assert null_api.json()["code"] == "invalid_request"
    assert null_api.json()["fields"]["name"] == INVISIBLE_CHARACTER_MESSAGES[language]

    long_name = "a" * 201
    caches["default"].clear()
    long_signup_client = Client(enforce_csrf_checks=True)
    long_token = long_signup_client.get("/api/session/").json()["csrf_token"]
    long_signup = long_signup_client.post(
        AUTH + "auth/signup",
        DETAILS | {"email": f"long-{language}@example.com", "company_name": long_name},
        content_type="application/json",
        HTTP_X_CSRFTOKEN=long_token,
        headers={"Accept-Language": language},
    )
    assert long_signup.status_code == 400

    long_api = _post_tenant(client, long_name, language=language)
    assert long_api.status_code == 400
    assert long_api.json()["code"] == "invalid_request"
    assert long_api.json()["fields"]["name"]
    assert Tenant.objects.count() == 1


def test_unapproved_workspace_guard_at_edge_and_after_approval() -> None:
    user = verified_account("guard-owner", "guard@example.com")
    admin = _platform_admin("guard-admin")
    client = signed_in(user)

    opened_ids: list[int] = []
    for index in range(1, 4):
        response = _post_tenant(client, f"Solar {index}")
        assert response.status_code == 201
        opened_ids.append(response.json()["id"])

    refused_en = _post_tenant(client, "Solar 4", language="en")
    assert refused_en.status_code == 409
    assert refused_en.json()["code"] == "unapproved_workspace_limit"
    assert refused_en.json()["message"] == EN_LIMIT_MESSAGE

    refused_tr = _post_tenant(client, "Solar 4", language="tr")
    assert refused_tr.status_code == 409
    assert refused_tr.json()["code"] == "unapproved_workspace_limit"
    assert refused_tr.json()["message"] == TR_LIMIT_MESSAGE
    assert Tenant.objects.count() == 3

    with CaptureQueriesContext(connection) as queries:
        assert unapproved_administered_workspace_count(user.pk) == 3
    assert len(queries) == 1

    first_tenant = Tenant.objects.get(pk=opened_ids[0])
    _approve_location(user, admin, first_tenant)

    fourth = _post_tenant(client, "Solar 4")
    assert fourth.status_code == 201
    assert Tenant.objects.count() == 4

    fifth = _post_tenant(client, "Solar 5")
    assert fifth.status_code == 409
    assert fifth.json()["code"] == "unapproved_workspace_limit"
    assert Tenant.objects.count() == 4


@pytest.mark.parametrize(
    "case",
    ["bin_and_restore", "purge", "suspend", "move", "second_approved_remains"],
)
def test_guard_tracks_location_lifecycle_transitions(case: str) -> None:
    user = verified_account(f"life-{case}", f"{case}@example.com")
    admin = _platform_admin(f"life-admin-{case}")
    client = signed_in(user)

    for index in range(1, 3):
        assert _post_tenant(client, f"Unapproved {index}").status_code == 201
    approved_response = _post_tenant(client, "Approved Workspace")
    assert approved_response.status_code == 201
    workspace = Tenant.objects.get(pk=approved_response.json()["id"])
    region = _approve_location(user, admin, workspace, name="Main Site", site_id="site-main")

    if case == "bin_and_restore":
        trash.trash_region(Member(user), workspace.pk, region.pk)
        refused = _post_tenant(client, "Blocked While Binned")
        assert refused.status_code == 409
        assert refused.json()["code"] == "unapproved_workspace_limit"

        trash.restore_region(Member(user), workspace.pk, region.pk)
        allowed = _post_tenant(client, "Allowed After Restore")
        assert allowed.status_code == 201
    elif case == "purge":
        trash.trash_region(Member(user), workspace.pk, region.pk)
        region.refresh_from_db()
        expired_at = purge_due_of(region) + timedelta(seconds=1)
        for _ in range(20):
            trash.purge_expired(expired_at)
            if not Region.objects.filter(pk=region.pk).exists():
                break
        assert not Region.objects.filter(pk=region.pk).exists()
        refused = _post_tenant(client, "Blocked After Purge")
        assert refused.status_code == 409
        assert refused.json()["code"] == "unapproved_workspace_limit"
    elif case == "suspend":
        assert decide_review(admin, region.pk, ReviewDecision.SUSPEND, reason="Location review")
        region.refresh_from_db()
        assert region.status == RegionStatus.SUSPENDED
        assert region.approved_revision == region.revision
        refused = _post_tenant(client, "Blocked While Suspended")
        assert refused.status_code == 409
        assert refused.json()["code"] == "unapproved_workspace_limit"
    elif case == "move":
        change = request_location_change(
            Member(user),
            region.pk,
            workspace.pk,
            expected_revision=region.revision,
            latitude=38.0,
            longitude=31.0,
            reason="Updated coordinates",
        )
        approve_location_change(admin, change.pk, expected_revision=region.revision)
        region.refresh_from_db()
        assert region.status == RegionStatus.PENDING
        assert region.approved_revision is None
        refused = _post_tenant(client, "Blocked After Move")
        assert refused.status_code == 409
        assert refused.json()["code"] == "unapproved_workspace_limit"
    else:
        _approve_location(
            user,
            admin,
            workspace,
            name="Backup Site",
            latitude=38.2,
            longitude=31.2,
            site_id="site-backup",
        )
        trash.trash_region(Member(user), workspace.pk, region.pk)
        allowed = _post_tenant(client, "Still Allowed")
        assert allowed.status_code == 201


def test_parallel_openings_at_guard_edge_allow_exactly_one() -> None:
    user = verified_account("parallel-owner", "parallel@example.com")
    for index in range(1, 3):
        assert _post_tenant(signed_in(user), f"Seed {index}").status_code == 201

    client_a = signed_in(user)
    client_b = signed_in(user)
    assert client_a.session.session_key != client_b.session.session_key

    reached_create = threading.Event()
    resume = threading.Event()
    holder_pid: list[int] = []

    def pause_first_tenant(**kwargs: Any) -> None:
        if getattr(_pausing, "active", False) and not reached_create.is_set():
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_backend_pid()")
                holder_pid.extend(cursor.fetchone() or ())
            reached_create.set()
            assert resume.wait(timeout=10)

    def run_a() -> Any:
        _pausing.active = True
        try:
            return _post_tenant(client_a, "Parallel A")
        finally:
            _pausing.active = False

    def run_b() -> Any:
        return _post_tenant(client_b, "Parallel B")

    pre_save.connect(pause_first_tenant, sender=Tenant, weak=False)
    try:
        with ThreadPoolExecutor(1) as pool_a, ThreadPoolExecutor(1) as pool_b:
            future_a: Future[Any] = pool_a.submit(_on_own_connection(run_a))
            assert reached_create.wait(timeout=10), "Thread A never reached Tenant creation"
            future_b: Future[Any] = pool_b.submit(_on_own_connection(run_b))
            deadline = time.monotonic() + 10
            observed_block = False
            while not future_b.done():
                if _blocked_by(holder_pid[0]):
                    observed_block = True
                    break
                assert time.monotonic() < deadline
                time.sleep(0.02)
            resume.set()
            response_a = future_a.result(timeout=20)
            response_b = future_b.result(timeout=20)
    finally:
        resume.set()
        pre_save.disconnect(pause_first_tenant, sender=Tenant)

    assert observed_block, "Thread B was not blocked by Thread A's account lock"
    assert response_a.status_code == 201
    assert response_b.status_code == 409
    assert response_b.json()["code"] == "unapproved_workspace_limit"
    assert Membership.objects.filter(user=user, role=WorkspaceRole.ADMIN).count() == 3


def test_viewer_in_workspace_a_opens_b_and_stays_isolated() -> None:
    admin_a, workspace_a = _customer_with_workspace("admin-a", "admin-a@example.com", "Alpha Solar")
    viewer = verified_account("viewer-a", "viewer-a@example.com")
    Membership.objects.create(user=viewer, tenant=workspace_a, role=WorkspaceRole.VIEWER)
    region_a = submit_region(
        Member(admin_a), workspace_a.pk, name="Alpha Plant", latitude=37.0, longitude=30.0
    )

    client = signed_in(viewer)
    opened = _post_tenant(client, "Beta Solar")
    assert opened.status_code == 201
    workspace_b_id = opened.json()["id"]
    assert opened.json()["role"] == "admin"

    assert Membership.objects.get(user=viewer, tenant=workspace_a).role == WorkspaceRole.VIEWER
    assert Membership.objects.get(user=viewer, tenant_id=workspace_b_id).role == WorkspaceRole.ADMIN

    members_a = client.get(f"/api/tenants/{workspace_a.pk}/members/")
    assert members_a.status_code == 403
    assert members_a.json()["code"] == "workspace_admin_required"

    delete_a = client.delete(f"/api/tenants/{workspace_a.pk}/regions/{region_a.pk}/")
    assert delete_a.status_code == 403
    assert delete_a.json()["code"] == "workspace_admin_required"

    sites_b = client.get(f"/api/tenants/{workspace_b_id}/sites/")
    assert sites_b.status_code == 200
    assert sites_b.json()["results"] == []

    cross_delete = client.delete(f"/api/tenants/{workspace_b_id}/regions/{region_a.pk}/")
    assert cross_delete.status_code == 404


def test_open_workspace_refuses_ineligible_callers() -> None:
    # Anonymous
    anonymous = _post_tenant(Client(), "Anon Solar")
    assert anonymous.status_code == 401
    assert anonymous.json()["code"] == "not_authenticated"

    # Unverified sign-up session
    unverified_client = Client(enforce_csrf_checks=True)
    signup_response = signup(
        unverified_client, {"email": "unverified@example.com", "company_name": "Pending Co"}
    )
    assert signup_response.status_code == 401
    unverified_csrf = unverified_client.get("/api/session/").json()["csrf_token"]
    unverified_post = unverified_client.post(
        "/api/tenants/",
        {"name": "Sneak Co"},
        content_type="application/json",
        HTTP_X_CSRFTOKEN=unverified_csrf,
    )
    assert unverified_post.status_code == 401
    assert unverified_post.json()["code"] == "not_authenticated"

    # MFA-pending session
    mfa_user = verified_account("mfa-user", "mfa@example.com")
    mfa_user.set_password(PASSWORD)
    mfa_user.save(update_fields=["password"])
    TOTP.activate(mfa_user, generate_totp_secret())
    mfa_client = Client(enforce_csrf_checks=True)
    login_response = submit(
        mfa_client, "auth/login", {"email": mfa_user.email, "password": PASSWORD}
    )
    assert login_response.status_code == 401
    mfa_csrf = mfa_client.get("/api/session/").json()["csrf_token"]
    mfa_post = mfa_client.post(
        "/api/tenants/",
        {"name": "MFA Pending Co"},
        content_type="application/json",
        HTTP_X_CSRFTOKEN=mfa_csrf,
    )
    assert mfa_post.status_code == 401
    assert mfa_post.json()["code"] == "not_authenticated"

    # Already-inactive account (plain 401 and stale session tag 409 session_changed)
    inactive_user = verified_account("inactive-user", "inactive@example.com")
    inactive_client = signed_in(inactive_user)
    stale_tag = str(inactive_client.session[TAG])
    inactive_user.is_active = False
    inactive_user.save(update_fields=["is_active"])

    inactive_plain = _post_tenant(inactive_client, "Inactive Co")
    assert inactive_plain.status_code == 401
    assert inactive_plain.json()["code"] == "not_authenticated"

    inactive_tagged = inactive_client.post(
        "/api/tenants/",
        {"name": "Inactive Tagged Co"},
        content_type="application/json",
        headers={"X-Session-Tag": stale_tag},
    )
    assert inactive_tagged.status_code == 409
    assert inactive_tagged.json()["code"] == "session_changed"

    # Platform admin (staff + superuser, and staff-only)
    tenants_before = Tenant.objects.count()
    for is_superuser in (True, False):
        operator = User.objects.create_user(
            username=f"staff-{is_superuser}",
            email=f"staff-{is_superuser}@example.com",
            is_staff=True,
            is_superuser=is_superuser,
        )
        operator_response = _post_tenant(signed_in(operator), "Operator Co")
        assert operator_response.status_code == 400
        assert operator_response.json()["code"] == "platform_account_cannot_join"
        assert not Membership.objects.filter(user=operator).exists()
    assert Tenant.objects.count() == tenants_before

    # Platform admin with active support visit and editing turned on
    customer_owner, visited_tenant = _customer_with_workspace(
        "visited-owner", "visited@example.com", "Visited Co"
    )
    visit_client, visit = operator_in_visit(visited_tenant)
    editing_on(visit_client, visit)
    tenants_before_visit = Tenant.objects.count()
    changes_before = changes().objects.count()

    visit_response = visit_client.post(
        "/api/tenants/",
        {"name": "Support Created Co"},
        content_type="application/json",
        headers=support_headers(visit_client, visit),
    )
    assert visit_response.status_code == 400
    assert visit_response.json()["code"] == "platform_account_cannot_join"
    assert Tenant.objects.count() == tenants_before_visit
    assert not Membership.objects.filter(user=visit.user).exists()
    assert changes().objects.count() == changes_before
    assert Membership.objects.filter(user=customer_owner).count() == 1


def test_concurrent_promotion_never_coexists_with_workspace_membership() -> None:
    # Ordering (a): promotion commits before open_workspace acquires lock_account
    user_a = verified_account("promo-before", "promo-before@example.com")
    client_a = signed_in(user_a)
    user_a.is_staff = True
    user_a.save(update_fields=["is_staff"])

    refused_a = _post_tenant(client_a, "Late Co")
    assert refused_a.status_code == 400
    assert refused_a.json()["code"] == "platform_account_cannot_join"
    assert not Membership.objects.filter(user=user_a).exists()

    # Ordering (b): open_workspace commits 201 first; promotion then fails at DB trigger
    user_b = verified_account("promo-after", "promo-after@example.com")
    client_b = signed_in(user_b)
    created_b = _post_tenant(client_b, "First Co")
    assert created_b.status_code == 201

    with pytest.raises(IntegrityError):
        User.objects.filter(pk=user_b.pk).update(is_staff=True)
    user_b.refresh_from_db()
    assert user_b.is_staff is False
    assert Membership.objects.filter(user=user_b).count() == 1


def test_invited_and_reassigned_memberships_bypass_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    platform_admin = _platform_admin("invite-pa")
    base_time = timezone.now()
    step = 0

    def advance_clock() -> None:
        nonlocal step
        step += 1
        current = base_time + timedelta(days=step * 2)
        monkeypatch.setattr(timezone, "now", lambda current=current: current)

    # 1. Account administers 3 self-opened unapproved workspaces and accepts VIEWER + ADMIN invites
    owner = verified_account("owner-inv", "owner-inv@example.com")
    client = signed_in(owner)
    for index in range(1, 4):
        assert _post_tenant(client, f"Own {index}").status_code == 201

    other_admin, viewer_tenant = _customer_with_workspace(
        "other-admin", "other-admin@example.com", "Viewer Target"
    )
    advance_clock()
    invite_workspace_member(Member(other_admin), viewer_tenant.pk, owner.email)
    accept_workspace_invitation(owner, invitation_token())

    console_tenant = Tenant.objects.create(name="Console Target")
    advance_clock()
    invite_workspace_member(
        Platform(platform_admin), console_tenant.pk, owner.email, role=WorkspaceRole.ADMIN
    )
    accept_workspace_invitation(owner, invitation_token())

    assert Membership.objects.get(user=owner, tenant=viewer_tenant).role == WorkspaceRole.VIEWER
    assert Membership.objects.get(user=owner, tenant=console_tenant).role == WorkspaceRole.ADMIN

    # 2. Account accepts 3 console ADMIN invitations (including 1 viewer upgrade), then invitations
    # are purged by retention -> account can still open 3 of its own before the 4th is refused.
    invited_admin = verified_account("invited-admin", "invited-admin@example.com")
    for index in range(1, 4):
        tenant = Tenant.objects.create(name=f"Console Admin {index}")
        advance_clock()
        invite_workspace_member(
            Platform(platform_admin), tenant.pk, invited_admin.email, role=WorkspaceRole.ADMIN
        )
        if index == 3:
            Membership.objects.create(user=invited_admin, tenant=tenant, role=WorkspaceRole.VIEWER)
        accept_workspace_invitation(invited_admin, invitation_token())

    purged = purge_closed_invitations(timezone.now() + timedelta(days=91), 500)
    assert purged >= 3
    assert not WorkspaceInvitation.objects.filter(email=invited_admin.email).exists()

    invited_client = signed_in(invited_admin)
    for index in range(1, 4):
        assert _post_tenant(invited_client, f"Self After Invite {index}").status_code == 201
    fourth = _post_tenant(invited_client, "Self After Invite 4")
    assert fourth.status_code == 409
    assert fourth.json()["code"] == "unapproved_workspace_limit"

    # 3. Reassigned administration does not consume a self-opening slot
    reassigned_user = verified_account("reassigned", "reassigned@example.com")
    prev_admin, reassigned_tenant = _customer_with_workspace(
        "prev-admin", "prev-admin@example.com", "Reassigned Co"
    )
    Membership.objects.create(
        user=reassigned_user, tenant=reassigned_tenant, role=WorkspaceRole.VIEWER
    )
    assert reassign_workspace_admin(
        platform_admin,
        reassigned_tenant.pk,
        reassigned_user.pk,
        expected_admin_id=prev_admin.pk,
    )
    reassigned_client = signed_in(reassigned_user)
    for index in range(1, 4):
        assert _post_tenant(reassigned_client, f"Self After Reassign {index}").status_code == 201
    assert _post_tenant(reassigned_client, "Self After Reassign 4").status_code == 409

    # 4. Viewer in 4 unapproved workspaces can still open 3 of its own
    viewer_only = verified_account("viewer-many", "viewer-many@example.com")
    for index in range(1, 5):
        tenant = Tenant.objects.create(name=f"Observed {index}")
        Membership.objects.create(user=viewer_only, tenant=tenant, role=WorkspaceRole.VIEWER)
    viewer_client = signed_in(viewer_only)
    for index in range(1, 4):
        assert _post_tenant(viewer_client, f"Viewer Own {index}").status_code == 201
    assert _post_tenant(viewer_client, "Viewer Own 4").status_code == 409


def test_open_workspace_refuses_deactivated_account_and_direct_name_violations() -> None:
    user = verified_account("deactivating", "deactivating@example.com")
    # Account deactivated after authentication and before lock_account
    User.objects.filter(pk=user.pk).update(is_active=False)
    with pytest.raises(ForbiddenError) as exc_info:
        open_workspace(user, "After Deactivation")
    assert exc_info.value.code == ErrorCode.PERMISSION_DENIED
    assert not Tenant.objects.exists()
    assert not Membership.objects.exists()

    # Direct require_workspace_name coverage
    assert require_workspace_name("  Clean   Name  ") == "Clean Name"
    for bad in ("", "   ", "Sun\u200bCo", "https://example.test", "a" * 201):
        with pytest.raises(DomainError) as name_exc:
            require_workspace_name(bad)
        assert name_exc.value.code == ErrorCode.INVALID_REQUEST
        assert name_exc.value.field == "name"
