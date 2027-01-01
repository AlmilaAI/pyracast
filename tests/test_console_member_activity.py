import time
from datetime import UTC, datetime, timedelta

import pytest
from allauth.account.models import EmailAddress
from allauth.mfa.models import Authenticator
from allauth.socialaccount.models import SocialAccount
from allauth.usersessions.models import UserSession
from django.contrib.auth.models import User
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from pyracast.accounts import retention as account_retention
from pyracast.accounts.authorization import Member
from pyracast.accounts.models import (
    Membership,
    Tenant,
    UserActivity,
    WorkspaceRole,
)
from pyracast.accounts.sessions import LAST_USED_REFRESH_SECONDS, record_user_activity
from pyracast.erasure import erase_account
from pyracast.errors import CONTACT_EMAIL
from pyracast.notifications.models import NotificationDelivery
from pyracast.notifications.operations import configure_reminders
from pyracast.notifications.send_window import PREPARATION_GRACE
from pyracast.notifications.stops import _token, stop_forecast_mail
from pyracast.plants.capacity import Values
from pyracast.plants.parameters import PlantParameters
from pyracast.regions.models import Region, RegionStatus
from pyracast.regions.review import set_review_status
from tests.support.account_sessions import account, signed_in
from tests.support.api import verified_admin
from tests.support.domain import NOW, plant_today
from tests.support.notifications import freeze, member_set
from tests.support.passkeys import PasskeyDevice
from tests.support.sites import submit_site
from tests.support.workspaces import verified_account

pytestmark = pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])


def _make_workspace(
    name: str, *, admin_email: str = "admin@firm.example", viewer_email: str = "viewer@firm.example"
) -> tuple[Tenant, User, User]:
    tenant = Tenant.objects.create(name=name)
    admin = verified_account(f"{name}-admin".lower().replace(" ", "-"), admin_email)
    viewer = verified_account(f"{name}-viewer".lower().replace(" ", "-"), viewer_email)
    Membership.objects.create(tenant=tenant, user=admin, role=WorkspaceRole.ADMIN)
    Membership.objects.create(tenant=tenant, user=viewer, role=WorkspaceRole.VIEWER)
    return tenant, admin, viewer


def _approved_plant(
    owner: User, tenant: Tenant, name: str, *, latitude: float = 40.0, longitude: float = 30.0
) -> Region:
    region = submit_site(
        Member(owner),
        tenant.pk,
        PlantParameters(production_start=plant_today(), name=name),
        Values(2.0, 2.0),
        latitude=latitude,
        longitude=longitude,
    )
    set_review_status(region, RegionStatus.APPROVED)
    region.refresh_from_db()
    return region


def _activity_writes(client: Client, monkeypatch: pytest.MonkeyPatch, at: float) -> int:
    monkeypatch.setattr(time, "time", lambda: at)
    with CaptureQueriesContext(connection) as queries:
        assert client.get("/api/session/").status_code == 200
    return sum(
        1
        for query in queries.captured_queries
        if "accounts_useractivity" in query["sql"]
        and query["sql"].lstrip().upper().startswith(("INSERT", "UPDATE"))
    )


def test_user_activity_is_written_at_most_once_an_hour_and_outlives_sessions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tenant = Tenant.objects.create(name="Horizon Solar")
    user = account("horizon-owner")
    Membership.objects.create(tenant=tenant, user=user, role=WorkspaceRole.ADMIN)

    start = datetime(2026, 12, 1, 8, 0, tzinfo=UTC)
    monkeypatch.setattr(time, "time", lambda: start.timestamp())
    monkeypatch.setattr(timezone, "now", lambda: start)
    client = signed_in(user)
    user.refresh_from_db()
    assert user.last_login == start
    assert not UserActivity.objects.filter(user=user).exists()

    # After 61s the device record refreshes, but durable UserActivity waits for an hour.
    assert _activity_writes(client, monkeypatch, start.timestamp() + 61) == 0
    assert not UserActivity.objects.filter(user=user).exists()

    # After one hour, durable UserActivity is recorded once and throttled for the next hour.
    later = start + timedelta(seconds=LAST_USED_REFRESH_SECONDS + 10)
    monkeypatch.setattr(timezone, "now", lambda: later)
    assert _activity_writes(client, monkeypatch, later.timestamp()) == 1
    assert UserActivity.objects.get(user=user).last_used_at == later

    within_hour = later + timedelta(minutes=15)
    monkeypatch.setattr(timezone, "now", lambda: within_hour)
    assert _activity_writes(client, monkeypatch, within_hour.timestamp()) == 0
    assert UserActivity.objects.get(user=user).last_used_at == later

    # Earlier writes never move last_used_at backwards.
    record_user_activity(user.pk, start)
    assert UserActivity.objects.get(user=user).last_used_at == later

    # Ending the session removes UserSession, while durable last use remains visible.
    token = client.get("/api/session/").json()["csrf_token"]
    assert (
        client.delete("/api/auth/browser/v1/auth/session", HTTP_X_CSRFTOKEN=token).status_code
        == 401
    )
    assert not UserSession.objects.filter(user=user).exists()

    admin_client, _ = verified_admin()
    member_url = reverse("admin:workspace_member", args=(tenant.pk, user.pk))
    workspace_html = admin_client.get(
        reverse("admin:workspace_tenant", args=(tenant.pk,))
    ).content.decode()
    list_html = admin_client.get(reverse("admin:workspace_tenants")).content.decode()
    member_html = admin_client.get(member_url).content.decode()

    expected_local = "1 Dec 2026,"
    assert f'href="{member_url}"' in workspace_html
    assert expected_local in workspace_html
    assert "12:00" in workspace_html
    assert expected_local in list_html
    assert "12:00" in list_html
    assert "Last use" in member_html
    assert "Last sign-in" in member_html
    assert "11:00" in member_html
    assert "12:00" in member_html
    assert "Open sessions" not in member_html


def test_person_page_guards_other_workspaces_deleted_workspaces_and_methods() -> None:
    first, owner, viewer = _make_workspace("First Firm")
    second, other_admin, _ = _make_workspace(
        "Second Firm", admin_email="other@second.example", viewer_email="v2@second.example"
    )
    client, _ = verified_admin()

    # Another workspace's person returns 404.
    assert (
        client.get(reverse("admin:workspace_member", args=(first.pk, other_admin.pk))).status_code
        == 404
    )
    assert (
        client.get(reverse("admin:workspace_member", args=(second.pk, viewer.pk))).status_code
        == 404
    )
    assert client.get(reverse("admin:workspace_member", args=(999999, owner.pk))).status_code == 404
    assert (
        client.post(reverse("admin:workspace_member", args=(first.pk, viewer.pk))).status_code
        == 405
    )

    # Deleted workspace returns 404.
    Tenant.objects.filter(pk=first.pk).update(deleted_at=NOW)
    assert (
        client.get(reverse("admin:workspace_member", args=(first.pk, viewer.pk))).status_code == 404
    )

    # Non-console identity is redirected away.
    outsider = Client()
    outsider.force_login(other_admin)
    assert (
        outsider.get(
            reverse("admin:workspace_member", args=(second.pk, other_admin.pk))
        ).status_code
        == 302
    )


def test_deactivated_member_and_never_signed_in_omit_empty_facts() -> None:
    tenant, owner, viewer = _make_workspace("Quiet Firm")
    User.objects.filter(pk=viewer.pk).update(is_active=False)
    viewer.set_unusable_password()
    viewer.save(update_fields=("password",))
    client, _ = verified_admin()

    en_workspace = client.get(
        reverse("admin:workspace_tenant", args=(tenant.pk,)), HTTP_ACCEPT_LANGUAGE="en"
    ).content.decode()
    tr_workspace = client.get(
        reverse("admin:workspace_tenant", args=(tenant.pk,)), HTTP_ACCEPT_LANGUAGE="tr"
    ).content.decode()
    assert "Last use" in en_workspace
    assert "Never" in en_workspace
    assert "Son kullan\u0131m" in tr_workspace
    assert "Hiç kullanmad\u0131" in tr_workspace

    en_list = client.get(
        reverse("admin:workspace_tenants"), HTTP_ACCEPT_LANGUAGE="en"
    ).content.decode()
    tr_list = client.get(
        reverse("admin:workspace_tenants"), HTTP_ACCEPT_LANGUAGE="tr"
    ).content.decode()
    assert "Last use" in en_list
    assert "Never" in en_list
    assert "Son kullan\u0131m" in tr_list
    assert "Hiç kullan\u0131lmad\u0131" in tr_list

    member_url = reverse("admin:workspace_member", args=(tenant.pk, viewer.pk))
    html = client.get(member_url, HTTP_ACCEPT_LANGUAGE="en").content.decode()
    assert "Account deactivated" in html
    assert "Never" in html
    assert "Last sign-in" not in html
    assert "Sign-in methods" not in html
    assert "Open sessions" not in html
    assert "Forecast emails" not in html
    admin_url = reverse("admin:workspace_tenant_administrator", args=(tenant.pk,))
    assert f'href="{admin_url}?member={viewer.pk}"' not in html
    assert (
        f'href="{reverse("admin:workspace_member_removal", args=(tenant.pk, viewer.pk))}"' in html
    )

    # Active non-admin gets both Make administrator and Remove links.
    active_viewer = verified_account("active-viewer", "active@firm.example")
    Membership.objects.create(tenant=tenant, user=active_viewer, role=WorkspaceRole.VIEWER)
    active_html = client.get(
        reverse("admin:workspace_member", args=(tenant.pk, active_viewer.pk)),
        HTTP_ACCEPT_LANGUAGE="en",
    ).content.decode()
    assert f'href="{admin_url}?member={active_viewer.pk}"' in active_html
    assert (
        f'href="{reverse("admin:workspace_member_removal", args=(tenant.pk, active_viewer.pk))}"'
        in active_html
    )

    # Username-only account with no email omits Account panel cleanly.
    no_email = User.objects.create_user(username="no-email-member")
    no_email.set_unusable_password()
    no_email.save(update_fields=("password",))
    Membership.objects.create(tenant=tenant, user=no_email, role=WorkspaceRole.VIEWER)
    no_email_html = client.get(
        reverse("admin:workspace_member", args=(tenant.pk, no_email.pk)),
        HTTP_ACCEPT_LANGUAGE="en",
    ).content.decode()
    assert "no-email-member" in no_email_html
    assert "Email address" not in no_email_html
    assert "Sign-in methods" not in no_email_html

    # Workspace administrator gets neither removal nor make-administrator links.
    owner_html = client.get(
        reverse("admin:workspace_member", args=(tenant.pk, owner.pk)),
        HTTP_ACCEPT_LANGUAGE="en",
    ).content.decode()
    assert f"/members/{owner.pk}/removal/" not in owner_html
    assert f"?member={owner.pk}" not in owner_html


def test_person_in_two_workspaces_shows_roles_sign_in_methods_sessions_and_forecast_mails() -> None:
    first, person, _ = _make_workspace(
        "Alpha Solar", admin_email="deniz@alpha.example", viewer_email="other@alpha.example"
    )
    second = Tenant.objects.create(name="Beta Energy")
    Membership.objects.create(tenant=second, user=person, role=WorkspaceRole.VIEWER)
    deleted_ws = Tenant.objects.create(name="Old Energy", deleted_at=NOW)
    Membership.objects.create(tenant=deleted_ws, user=person, role=WorkspaceRole.VIEWER)

    # Sign-in methods: password + passkey + Google + Microsoft + authenticator app, plus 2nd email.
    person.set_password("long-test-password-for-person")
    person.save(update_fields=("password",))
    EmailAddress.objects.create(
        user=person, email="deniz.alt@alpha.example", primary=False, verified=True
    )
    PasskeyDevice().seed(person, "Laptop key")
    Authenticator.objects.create(user=person, type=Authenticator.Type.TOTP, data={})
    SocialAccount.objects.create(user=person, provider="google", uid="g-1")
    SocialAccount.objects.create(user=person, provider="microsoft", uid="m-1")

    # Open sessions: phones, tablets, computer, unknown, plus one expired & one orphan.
    live_agents = (
        ("Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15", "Phone"),
        ("Mozilla/5.0 (Linux; Android 15; Pixel 9) Mobile Safari/537.36", "Phone"),
        ("Mozilla/5.0 (iPad; CPU OS 18_0 like Mac OS X) AppleWebKit/605.1.15", "Tablet"),
        ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0", "Computer"),
        ("CustomInternalClient/1.0", "Unknown device"),
    )
    for index, (agent, _kind) in enumerate(live_agents):
        c = Client(HTTP_USER_AGENT=agent, REMOTE_ADDR=f"198.51.100.{10 + index}")
        c.force_login(person)
        assert c.get("/api/session/").status_code == 200
        UserSession.objects.filter(session_key=c.session.session_key).update(
            last_seen_at=timezone.now() - timedelta(minutes=index),
        )
    # Expired session (idle > 30d) must not show as open.
    expired_client = Client(HTTP_USER_AGENT="ExpiredBrowser/9.9", REMOTE_ADDR="198.51.100.99")
    expired_client.force_login(person)
    assert expired_client.get("/api/session/").status_code == 200
    expired_session = expired_client.session
    expired_session["last_activity_at"] = time.time() - 31 * 24 * 60 * 60
    expired_session.save()
    # Orphan UserSession (no django_session row) must not show as open.
    UserSession.objects.create(
        user=person,
        session_key="orphan-session-key-123456789012",
        ip="203.0.113.55",
        user_agent="OrphanAgent/2.0",
    )

    admin_client, _operator = verified_admin()

    # Forecast emails: sending in Alpha, stopped in Alpha, paused in Beta, external-only ignored.
    alpha_sending = _approved_plant(person, first, "Konya North", latitude=38.0, longitude=32.5)
    alpha_stopped = _approved_plant(person, first, "Konya South", latitude=37.5, longitude=32.6)
    alpha_external = _approved_plant(person, first, "Konya External", latitude=37.8, longitude=33.0)
    beta_admin = verified_account("beta-admin", "admin@beta.example")
    Membership.objects.create(tenant=second, user=beta_admin, role=WorkspaceRole.ADMIN)
    beta_paused = _approved_plant(beta_admin, second, "Izmir West", latitude=38.4, longitude=27.1)

    configure_reminders(
        Member(person),
        first.pk,
        alpha_sending.pk,
        expected_member_set=member_set(first.pk),
        language="tr",
        enabled=True,
        include_workspace_members=True,
        recipients=[],
        now=NOW,
    )
    configure_reminders(
        Member(person),
        first.pk,
        alpha_stopped.pk,
        expected_member_set=member_set(first.pk),
        language="tr",
        enabled=True,
        include_workspace_members=True,
        recipients=[],
        now=NOW,
    )
    stopped_schedule = alpha_stopped.reminderschedule_set.get()
    delivery = NotificationDelivery.objects.create(
        schedule=stopped_schedule,
        region_revision=alpha_stopped.revision,
        scheduled_for=NOW,
        available_at=NOW,
        preparation_deadline=NOW + PREPARATION_GRACE,
        transmit_started_at=NOW,
        recipient_count=1,
    )
    freeze(delivery, [person.email])
    stop_forecast_mail(_token(delivery), person.email)
    configure_reminders(
        Member(person),
        first.pk,
        alpha_external.pk,
        expected_member_set=member_set(first.pk),
        language="tr",
        enabled=True,
        include_workspace_members=False,
        recipients=["outside@other.example"],
        now=NOW,
    )
    configure_reminders(
        Member(beta_admin),
        second.pk,
        beta_paused.pk,
        expected_member_set=member_set(second.pk),
        language="tr",
        enabled=False,
        include_workspace_members=True,
        recipients=[],
        now=NOW,
    )

    url = reverse("admin:workspace_member", args=(first.pk, person.pk))
    html = admin_client.get(url, HTTP_ACCEPT_LANGUAGE="en").content.decode()

    assert "deniz@alpha.example" in html
    assert "deniz.alt@alpha.example" in html
    assert "Alpha Solar" in html
    assert "Beta Energy" in html
    assert "Old Energy" in html
    assert "Deleted" in html
    assert "Password" in html
    assert "Passkey" in html
    assert "Google" in html
    assert "Microsoft" in html
    assert "Authenticator app" in html
    assert "Open sessions" in html
    assert ">5</span>" in html
    for _agent, kind in live_agents:
        assert kind in html
    # No IP addresses and no raw user-agent strings ever appear.
    for forbidden in (
        "198.51.100.",
        "203.0.113.55",
        "Mozilla/5.0",
        "AppleWebKit",
        "CustomInternalClient",
        "ExpiredBrowser",
        "OrphanAgent",
        "outside@other.example",
    ):
        assert forbidden not in html

    assert "Konya North" in html
    assert "Konya South" in html
    assert "Izmir West" in html
    assert "Konya External" not in html
    assert ">On</span>" in html
    assert ">Stopped</span>" in html
    assert ">Paused</span>" in html

    # Turkish catalogue check.
    tr_html = admin_client.get(url, HTTP_ACCEPT_LANGUAGE="tr").content.decode()
    for text in (
        "Son kullan\u0131m",
        "Son oturum açma",
        "Kay\u0131t tarihi",
        "Giriş yöntemleri",
        "Şifre",
        "Geçiş anahtar\u0131",
        "Doğrulama uygulamas\u0131",
        "Aç\u0131k oturumlar",
        "Telefon",
        "Tablet",
        "Bilgisayar",
        "Bilinmeyen cihaz",
        "Tahmin e-postalar\u0131",
        "Aç\u0131k",
        "Durdurdu",
        "Duraklat\u0131ld\u0131",
    ):
        assert text in tr_html


def test_support_visit_and_pyracast_contact_account_do_not_count_as_customer_use(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tenant = Tenant.objects.create(name="Visited Firm")
    customer = verified_account("visited-customer", "customer@visited.example")
    Membership.objects.create(tenant=tenant, user=customer, role=WorkspaceRole.ADMIN)
    ours = verified_account("pyracast-contact", CONTACT_EMAIL)
    Membership.objects.create(tenant=tenant, user=ours, role=WorkspaceRole.VIEWER)
    UserActivity.objects.create(user=ours, last_used_at=NOW)
    User.objects.filter(pk=ours.pk).update(last_login=NOW)

    # Platform admin opens a support visit and makes requests inside the workspace.
    start = NOW
    monkeypatch.setattr(time, "time", lambda: start.timestamp())
    monkeypatch.setattr(timezone, "now", lambda: start)
    admin_client, operator = verified_admin()
    visit_moment = start + timedelta(seconds=LAST_USED_REFRESH_SECONDS + 10)
    monkeypatch.setattr(time, "time", lambda: visit_moment.timestamp())
    monkeypatch.setattr(timezone, "now", lambda: visit_moment)
    assert (
        admin_client.post(
            reverse("admin:workspace_support_open", args=(tenant.pk,)), {"reason": "Check plant"}
        ).status_code
        == 303
    )
    assert admin_client.get("/api/session/").status_code == 200
    assert UserActivity.objects.filter(user=operator).exists()
    assert not UserActivity.objects.filter(user=customer).exists()

    # Workspaces list must still show Never for Visited Firm.
    list_page = admin_client.get(reverse("admin:workspace_tenants"), HTTP_ACCEPT_LANGUAGE="en")
    assert list_page.status_code == 200
    listed = next(row for row in list_page.context["page_obj"] if row.pk == tenant.pk)
    assert listed.last_used_at is None
    assert "Never" in list_page.content.decode()


def test_erasure_removes_user_activity_and_retention_keeps_active_accounts() -> None:
    tenant, _owner, viewer = _make_workspace("Erase Firm")
    EmailAddress.objects.filter(user=viewer).update(verified=True)
    UserActivity.objects.create(user=viewer, last_used_at=NOW)

    # Abandoned signup reclaim keeps an account that has UserActivity.
    abandoned = User.objects.create_user(username="used-once", email="used@example.com")
    User.objects.filter(pk=abandoned.pk).update(date_joined=timezone.now() - timedelta(days=10))
    EmailAddress.objects.create(user=abandoned, email=abandoned.email, primary=True, verified=False)
    UserActivity.objects.create(user=abandoned, last_used_at=NOW)
    assert not account_retention.reclaim_signup(abandoned.pk, timezone.now() - timedelta(days=7))
    assert User.objects.filter(pk=abandoned.pk).exists()

    # Erasure deletes UserActivity and membership, making the person's page 404.
    result = erase_account(viewer.pk, execute=True)
    assert result.changes.get("accounts.UserActivity") == 1
    assert not UserActivity.objects.filter(user_id=viewer.pk).exists()
    client, _ = verified_admin()
    assert (
        client.get(reverse("admin:workspace_member", args=(tenant.pk, viewer.pk))).status_code
        == 404
    )


def test_workspaces_list_workspace_page_and_person_page_keep_constant_query_counts() -> None:
    client, _ = verified_admin()
    tenants: list[Tenant] = []
    first_member: User | None = None

    def count_queries(url: str) -> int:
        with CaptureQueriesContext(connection) as queries:
            response = client.get(url)
            assert response.status_code == 200
        return len(queries)

    for index in range(1, 5):
        tenant = Tenant.objects.create(name=f"Scale Firm {index}")
        tenants.append(tenant)
        admin = verified_account(f"scale-admin-{index}", f"admin{index}@scale.example")
        Membership.objects.create(tenant=tenant, user=admin, role=WorkspaceRole.ADMIN)
        UserActivity.objects.create(user=admin, last_used_at=NOW - timedelta(hours=index))
        for m in range(3):
            viewer = verified_account(
                f"scale-viewer-{index}-{m}", f"viewer{index}_{m}@scale.example"
            )
            Membership.objects.create(tenant=tenant, user=viewer, role=WorkspaceRole.VIEWER)
            UserActivity.objects.create(user=viewer, last_used_at=NOW - timedelta(minutes=m))
            if first_member is None:
                first_member = viewer
        if index == 1:
            # Warm up caches.
            count_queries(reverse("admin:workspace_tenants"))
            count_queries(reverse("admin:workspace_tenant", args=(tenants[0].pk,)))
            assert first_member is not None
            count_queries(reverse("admin:workspace_member", args=(tenants[0].pk, first_member.pk)))
            base_list = count_queries(reverse("admin:workspace_tenants"))
            base_detail = count_queries(reverse("admin:workspace_tenant", args=(tenants[0].pk,)))
            base_member = count_queries(
                reverse("admin:workspace_member", args=(tenants[0].pk, first_member.pk))
            )
        else:
            assert first_member is not None
            Membership.objects.create(tenant=tenant, user=first_member, role=WorkspaceRole.VIEWER)

    assert first_member is not None
    assert count_queries(reverse("admin:workspace_tenants")) == base_list
    assert count_queries(reverse("admin:workspace_tenant", args=(tenants[0].pk,))) == base_detail
    assert (
        count_queries(reverse("admin:workspace_member", args=(tenants[0].pk, first_member.pk)))
        == base_member
    )
