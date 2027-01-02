import json
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import timedelta
from typing import Any

import pytest
from allauth.account.models import EmailAddress
from allauth.mfa.models import Authenticator
from django.contrib.auth.models import User
from django.db import IntegrityError, connections, models, transaction
from django.http import HttpRequest
from django.test import Client, override_settings
from django.utils import timezone

from pyracast.accounts import support
from pyracast.accounts.authorization import Member
from pyracast.accounts.invitations import (
    accept_workspace_invitation,
    invitation_digest,
    invite_workspace_member,
)
from pyracast.accounts.models import (
    Membership,
    OutboundMail,
    SupportClosing,
    SupportVisit,
    Tenant,
    WorkspaceInvitation,
    WorkspaceRole,
)
from pyracast.accounts.session_tag import TAG
from pyracast.api.permissions import PLANT, REGION, ROUTE_POLICIES, TENANT
from pyracast.change_requests.models import ChangeRequest
from pyracast.db import read_snapshot
from pyracast.incidents.models import OutageCandidate, PlantIncident
from pyracast.notifications.models import (
    DeliveryRecipient,
    NotificationDelivery,
    ReminderMemberRole,
    ReminderRecipient,
    ReminderSchedule,
)
from pyracast.plants.capacity import Values
from pyracast.plants.models import (
    Plant,
    PlantRegime,
    PlantRegimeEvidence,
    PlantRegimeRow,
    ProductionObservation,
)
from pyracast.plants.operations import create_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.regions.models import Region, RegionLocationChangeRequest
from pyracast.regions.operations import submit_region
from tests.support.api import verified_admin
from tests.support.domain import make_system, plant_today
from tests.support.step_up import with_proof
from tests.support.support_visits import (
    changes,
    editing_on,
    open_path,
    operator_in_visit,
    operator_session,
    reads,
    support_headers,
)
from tests.support.workspace_screens import WorkspaceScreens, client_for, workspace_screens

pytestmark = pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])
END = "/api/session/support/end/"


def session_support(client: Client) -> Any:
    return client.get("/api/session/").json()["support"]


def end(client: Client, headers: dict[str, str]) -> Any:
    return client.post(END, {}, content_type="application/json", headers=headers)


def outcome(response: Any) -> tuple[int, str | None]:
    return response.status_code, response.json()["code"] if response.status_code >= 400 else None


def assert_closed(
    visit: SupportVisit,
    closing: str,
    logs: pytest.LogCaptureFixture,
    *,
    client_ip: str | None = None,
) -> None:
    visit.refresh_from_db()
    assert visit.closing == closing
    assert visit.closed_at is not None
    matches = [
        json.loads(record.message)
        for record in logs.records
        if '"support_closed"' in record.message
    ]
    assert [(line["target_id"], line["reason"]) for line in matches] == [(visit.pk, closing)]
    if client_ip is not None:
        assert matches[0]["client_ip"] == client_ip


def test_the_session_read_carries_only_its_own_current_visit() -> None:
    client, operator = verified_admin()
    assert session_support(client) is None
    tenant = make_system().tenant
    assert client.post(open_path(tenant), {"reason": "Ticket 12"}).status_code == 303
    answer = session_support(client)
    assert answer["tenant_id"] == tenant.pk
    assert answer["workspace"] == tenant.name
    assert set(answer) == {"visit_id", "tenant_id", "workspace", "ends_at", "editing"}
    assert answer["editing"] is False
    assert session_support(operator_session(operator)) is None
    User.objects.filter(pk=operator.pk).update(is_superuser=False)
    assert session_support(client) is None


def test_support_reads_require_both_headers_and_the_session_and_workspace_of_entry() -> None:
    system = make_system()
    plant = create_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        PlantParameters(name="Plant", production_start=plant_today()),
        Values(10, 10),
    )
    client, visit = operator_in_visit(system.tenant)
    base = f"/api/tenants/{system.tenant.pk}/"
    child = f"{base}regions/{system.region.pk}/plants/{plant.pk}/"
    sites = base + "sites/"
    forecast = child + f"forecast/?date={timezone.localdate()}"
    headers = support_headers(client, visit)
    assert outcome(client.get(sites)) == (403, "membership_required")
    assert outcome(client.get(sites, headers={"X-Support-Visit": str(visit.pk)})) == (
        403,
        "support_ended",
    )
    for invalid in ("", "12345678901234567890", "²", "1x", str(visit.pk + 1)):
        assert outcome(client.get(sites, headers=headers | {"X-Support-Visit": invalid})) == (
            403,
            "support_ended",
        )
    second = operator_session(visit.user)
    assert outcome(second.get(sites, headers=support_headers(second, visit))) == (
        403,
        "support_ended",
    )
    other = Tenant.objects.create(name="Another workspace")
    assert outcome(client.get(f"/api/tenants/{other.pk}/sites/", headers=headers)) == (
        403,
        "support_ended",
    )
    visit.refresh_from_db()
    assert visit.closed_at is None
    for url in (sites, forecast, child + "performance/"):
        assert outcome(client.get(url, headers=headers)) == (200, None)
    assert outcome(client.get(base + "members/", headers=headers)) == (200, None)
    assert outcome(client.get(sites, headers=headers)) == (200, None)
    assert reads().objects.filter(visit=visit, resource="sites").count() == 1


@pytest.mark.parametrize(
    ("boundary", "code"), [("membership", "membership_required"), ("visit", "support_ended")]
)
def test_forecast_checks_access_again_inside_its_snapshot(
    boundary: str,
    code: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system = make_system()
    plant = create_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        PlantParameters(name="Plant", production_start=plant_today()),
        Values(10, 10),
    )
    url = (
        f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{plant.pk}/"
        f"forecast/?date={timezone.localdate()}"
    )
    client, visit = operator_in_visit(system.tenant)
    if boundary == "membership":
        client = Client()
        client.force_login(system.member)
        assert client.get(url).status_code == 200
    headers = support_headers(client, visit) if boundary == "visit" else {}

    @contextmanager
    def changed_snapshot() -> Iterator[None]:
        if boundary == "membership":
            Membership.objects.filter(user=system.member, tenant=system.tenant).delete()
        else:
            support.close(visit, SupportClosing.LEFT)
        with read_snapshot():
            yield

    monkeypatch.setattr("pyracast.plants.history.read_snapshot", changed_snapshot)
    assert outcome(client.get(url, headers=headers)) == (403, code)
    assert not reads().objects.exists()


@pytest.mark.parametrize(
    ("change", "status", "code", "closing"),
    [
        ("closed", 403, "support_ended", SupportClosing.LEFT),
        ("expired", 403, "support_ended", SupportClosing.EXPIRED),
        ("revoked", 403, "support_ended", SupportClosing.REVOKED),
        ("recording failed", 500, "server_error", ""),
    ],
)
def test_portfolio_withholds_data_that_can_no_longer_be_recorded(
    change: str,
    status: int,
    code: str,
    closing: str,
    monkeypatch: pytest.MonkeyPatch,
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    tenant = Tenant.objects.create(name="Customer workspace")
    client, visit = operator_in_visit(tenant)
    record_read = support.record_read

    def change_before_recording(request: HttpRequest) -> bool:
        match change:
            case "closed":
                support.close(visit, SupportClosing.LEFT)
            case "expired":
                monkeypatch.setattr(timezone, "now", lambda: visit.ends_at)
            case "revoked":
                Authenticator.objects.filter(user=visit.user).delete()
            case "recording failed":
                raise RuntimeError("Recording unavailable")
        return record_read(request)

    monkeypatch.setattr(support, "record_read", change_before_recording)
    response = client.get(
        f"/api/tenants/{tenant.pk}/sites/", headers=support_headers(client, visit)
    )
    assert outcome(response) == (status, code)
    assert b'"results"' not in response.content
    assert not reads().objects.exists()
    if closing:
        assert_closed(visit, closing, pyracast_logs)
    else:
        visit.refresh_from_db()
        assert visit.closed_at is None


@pytest.mark.parametrize("trigger", ["deadline", "staff", "authenticator"])
def test_a_visit_stops_when_its_deadline_or_authority_is_lost(
    trigger: str,
    monkeypatch: pytest.MonkeyPatch,
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    tenant = make_system().tenant
    client, visit = operator_in_visit(tenant)
    if trigger == "deadline":
        monkeypatch.setattr(timezone, "now", lambda: visit.ends_at)
    elif trigger == "staff":
        User.objects.filter(pk=visit.user_id).update(is_staff=False)
    else:
        Authenticator.objects.filter(user_id=visit.user_id).delete()
    assert session_support(client) is None
    visit.refresh_from_db()
    assert visit.closed_at is None
    url = f"/api/tenants/{tenant.pk}/sites/"
    assert outcome(client.get(url, headers=support_headers(client, visit))) == (
        403,
        "support_ended",
    )
    assert_closed(visit, "expired" if trigger == "deadline" else "revoked", pyracast_logs)
    if trigger == "deadline":
        assert visit.closed_at == visit.ends_at


def test_a_former_operator_joins_as_a_viewer_and_the_old_visit_is_revoked(
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    system = make_system()
    client, visit = operator_in_visit(system.tenant)
    User.objects.filter(pk=visit.user_id).update(is_staff=False, is_superuser=False)
    address = "operator@example.test"
    EmailAddress.objects.create(user=visit.user, email=address, verified=True)
    invitation = invite_workspace_member(Member(system.member), system.tenant.pk, address)
    invitation.token_hash = invitation_digest("test-acceptance")
    invitation.save(update_fields=["token_hash"])
    assert accept_workspace_invitation(visit.user, "test-acceptance").role == WorkspaceRole.VIEWER

    assert session_support(client) is None
    url = f"/api/tenants/{system.tenant.pk}/sites/"
    assert outcome(client.get(url, headers=support_headers(client, visit))) == (
        403,
        "support_ended",
    )
    assert_closed(visit, "revoked", pyracast_logs)
    assert client.get(url).status_code == 200
    assert outcome(client.get(f"/api/tenants/{system.tenant.pk}/members/")) == (
        403,
        "workspace_admin_required",
    )


def test_a_visit_cannot_close_as_joined() -> None:
    tenant = Tenant.objects.create(name="Customer workspace")
    _, visit = operator_in_visit(tenant)
    with (
        pytest.raises(IntegrityError, match="supportvisit_closing_reason_chk"),
        transaction.atomic(),
    ):
        SupportVisit.objects.filter(pk=visit.pk).update(
            closing="joined", closed_at=visit.started_at
        )
    visit.refresh_from_db()
    assert visit.closing is None


def test_leave_is_an_account_post() -> None:
    client, _ = verified_admin()
    response = end(client, {"X-Session-Tag": client.session[TAG], "X-Support-Visit": "500"})
    assert response.status_code == 204


def test_leave_is_csrf_protected_idempotent_and_needs_no_confirmation(
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    tenant = make_system().tenant
    client, visit = operator_in_visit(tenant)
    client.handler.enforce_csrf_checks = True
    answer = client.get("/api/session/").json()
    headers = support_headers(client, visit)
    assert outcome(end(client, headers)) == (403, "csrf_failed")
    factor = Authenticator.objects.get(user_id=visit.user_id)
    with_proof(
        client, visit.user, "mfa", age=301, reauthenticated=True, type=factor.type, id=factor.pk
    )
    headers["X-CSRFToken"] = answer["csrf_token"]
    assert (
        client.post(
            END, {}, content_type="application/json", headers=headers, REMOTE_ADDR="192.0.2.41"
        ).status_code
        == 204
    )
    assert end(client, headers).status_code == 204
    assert session_support(client) is None
    assert_closed(visit, "left", pyracast_logs, client_ip="192.0.2.41")


def test_leaving_a_replaced_visit_does_not_close_the_current_visit() -> None:
    tenant = make_system().tenant
    client, visit = operator_in_visit(tenant)
    other = Tenant.objects.create(name="Another workspace")
    assert client.post(open_path(other), {"reason": "Second"}).status_code == 303
    assert end(client, support_headers(client, visit)).status_code == 204
    assert session_support(client)["tenant_id"] == other.pk


@pytest.mark.parametrize(
    ("action", "late"), [("leave", True), ("sign out", False), ("sign out", True)]
)
def test_sign_out_and_a_late_exit_record_the_end_once(
    action: str,
    late: bool,
    monkeypatch: pytest.MonkeyPatch,
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    tenant = make_system().tenant
    client, visit = operator_in_visit(tenant)
    if late:
        monkeypatch.setattr(timezone, "now", lambda: visit.ends_at + timedelta(seconds=1))
    if action == "leave":
        assert end(client, support_headers(client, visit)).status_code == 204
    else:
        assert client.post("/admin/logout/", REMOTE_ADDR="192.0.2.42").status_code == 302
    assert_closed(
        visit,
        "expired" if late else "signed_out",
        pyracast_logs,
        client_ip="192.0.2.42" if action == "sign out" else None,
    )
    if late:
        assert visit.closed_at == visit.ends_at


@pytest.mark.parametrize("signed_in", [False, True], ids=["anonymous", "without-session-tag"])
def test_sign_out_without_a_bound_session_leaves_the_visit_open(
    signed_in: bool,
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    tenant = Tenant.objects.create(name="Customer workspace")
    operator_client, visit = operator_in_visit(tenant)
    client = operator_client if signed_in else Client()
    if signed_in:
        session = client.session
        del session[TAG]
        session.save()

    response = client.post("/admin/logout/")

    assert (response.status_code, response["Location"]) == (302, "/app/")
    assert client.get("/api/session/").json()["user"] is None
    visit.refresh_from_db()
    assert visit.closed_at is None
    assert not any('"support_closed"' in record.message for record in pyracast_logs.records)


def customer_state() -> dict[str, list[dict[str, Any]]]:
    tables: tuple[type[models.Model], ...] = (
        Membership,
        OutboundMail,
        WorkspaceInvitation,
        ChangeRequest,
        PlantIncident,
        OutageCandidate,
        NotificationDelivery,
        ReminderRecipient,
        ReminderMemberRole,
        DeliveryRecipient,
        ReminderSchedule,
        Plant,
        PlantRegime,
        PlantRegimeEvidence,
        PlantRegimeRow,
        ProductionObservation,
        Region,
        RegionLocationChangeRequest,
    )
    return {
        table._meta.label: list(table._default_manager.order_by("pk").values()) for table in tables
    }


def visited_workspace() -> tuple[Tenant, User]:
    tenant = Tenant.objects.create(name="Visited workspace")
    administrator = User.objects.create_user(username="visited-admin")
    Membership.objects.create(tenant=tenant, user=administrator, role=WorkspaceRole.ADMIN)
    region = submit_region(
        Member(administrator),
        tenant.pk,
        name="Visited site",
        latitude=39,
        longitude=29,
    )
    create_plant(
        Member(administrator),
        tenant.pk,
        region.pk,
        PlantParameters(production_start=plant_today(), name="Visited plant"),
        Values(10, 10),
    )
    return tenant, administrator


def foreign_ids(screens: WorkspaceScreens) -> dict[str, int]:
    return {
        "region_id": screens.plant.region_id,
        "plant_id": screens.plant.pk,
        "request_id": screens.proposal.pk,
        "invitation_id": screens.invitation.pk,
        "entry_id": 999999,
        "user_id": screens.viewer.pk,
        "incident_id": screens.outage.pk,
        "candidate_id": screens.candidate.pk,
        "job_id": 1,
        "token_id": 1,
    }


def address(route: str, ids: dict[str, int]) -> str:
    for name, value in ids.items():
        route = route.replace(f"<int:{name}>", str(value))
    return "/" + route


def tenant_methods() -> list[tuple[str, str]]:
    return [
        (route, method)
        for route, methods in ROUTE_POLICIES.items()
        if route.startswith(TENANT)
        for method in methods
    ]


OK, NOT_FOUND, INVALID = (200, None), (404, "not_found"), (400, "invalid_request")
# The administrator's answers on its own workspace's address with another workspace's ids.
FOREIGN_WRITES: dict[tuple[str, str], tuple[int, str | None]] = {
    (TENANT + "change-requests/<int:request_id>/approve/", "POST"): INVALID,
    (TENANT + "change-requests/<int:request_id>/reject/", "POST"): INVALID,
    (TENANT + "change-requests/<int:request_id>/seen/", "POST"): NOT_FOUND,
    (TENANT + "change-requests/seen/", "POST"): OK,
    (TENANT + "change-requests/<int:request_id>/withdraw/", "POST"): NOT_FOUND,
    (TENANT + "invitations/", "POST"): INVALID,
    (TENANT + "unreachable-addresses/<int:entry_id>/", "POST"): INVALID,
    (TENANT + "invitations/<int:invitation_id>/", "DELETE"): (400, "invitation_unavailable"),
    (TENANT + "invitations/<int:invitation_id>/resend/", "POST"): (400, "invitation_unavailable"),
    (TENANT + "members/<int:user_id>/", "DELETE"): (204, None),
    (TENANT + "links/installer/", "POST"): INVALID,
    (TENANT + "links/", "POST"): INVALID,
    (TENANT + "feed-tokens/", "POST"): INVALID,
    (TENANT + "feed-tokens/<int:token_id>/", "DELETE"): (401, "not_authenticated"),
    (TENANT + "feed-tokens/<int:token_id>/rotate/", "POST"): INVALID,
    (TENANT + "terms/", "POST"): INVALID,
    (REGION + "reminders/resume/", "POST"): INVALID,
    (TENANT + "sites/", "POST"): INVALID,
    (TENANT + "sites/location-check/", "POST"): INVALID,
    (TENANT + "sites/preview/", "POST"): INVALID,
    (REGION, "DELETE"): NOT_FOUND,
    (REGION + "location-change-requests/", "POST"): NOT_FOUND,
    (REGION + "location-change-requests/<int:request_id>/withdraw/", "POST"): NOT_FOUND,
    (REGION + "plants/", "POST"): NOT_FOUND,
    (REGION + "reminders/", "PUT"): INVALID,
    (REGION + "reminders/preview/", "POST"): INVALID,
    (REGION + "restore/", "POST"): NOT_FOUND,
    (REGION + "resubmit/", "POST"): NOT_FOUND,
    (PLANT, "PUT"): NOT_FOUND,
    (PLANT + "capacity/", "POST"): NOT_FOUND,
    (PLANT + "code/", "POST"): INVALID,
    (PLANT + "panel-care/", "PUT"): NOT_FOUND,
    (PLANT + "forecast-interval/", "PUT"): NOT_FOUND,
    (PLANT + "change-requests/incidents/", "POST"): INVALID,
    (PLANT + "change-requests/production/", "POST"): INVALID,
    (PLANT + "outage-candidates/<int:candidate_id>/confirm/", "POST"): INVALID,
    (PLANT + "outage-candidates/<int:candidate_id>/link/", "POST"): INVALID,
    (PLANT + "outage-candidates/<int:candidate_id>/reject/", "POST"): INVALID,
    (PLANT + "outage-candidates/<int:candidate_id>/take-back/", "POST"): INVALID,
    (PLANT + "outages/", "POST"): NOT_FOUND,
    (PLANT + "outages/price-stops/", "PUT"): NOT_FOUND,
    (PLANT + "outages/<int:incident_id>/", "PUT"): NOT_FOUND,
    (PLANT + "outages/<int:incident_id>/acknowledge/", "POST"): INVALID,
    (PLANT + "outages/<int:incident_id>/cancel/", "POST"): NOT_FOUND,
    (PLANT + "outages/<int:incident_id>/resolve/", "POST"): NOT_FOUND,
    (PLANT + "outages/<int:incident_id>/still-open/", "POST"): NOT_FOUND,
    (PLANT + "filed-plan/", "POST"): NOT_FOUND,
    (PLANT + "filed-plan/retract/", "POST"): NOT_FOUND,
    (PLANT + "production-plan/", "POST"): NOT_FOUND,
    (PLANT + "production/changes/", "POST"): NOT_FOUND,
    (PLANT + "production/changes/preview/", "POST"): NOT_FOUND,
    (PLANT + "production/imports/", "POST"): NOT_FOUND,
    (PLANT + "production/imports/<int:job_id>/answers/", "POST"): NOT_FOUND,
    (PLANT + "production/imports/<int:job_id>/confirm/", "POST"): NOT_FOUND,
    (PLANT + "production/imports/<int:job_id>/cancel/", "POST"): NOT_FOUND,
    (PLANT + "regime/", "POST"): NOT_FOUND,
}


PERSONAL_WRITES = {
    (route, method)
    for route, methods in ROUTE_POLICIES.items()
    for method, policy in methods.items()
    if policy.access in ("personal", "direct_admin")
} | {(TENANT + "terms/", "POST"), (REGION + "reminders/resume/", "POST")}


@override_settings(PYRACAST_PLANT_LINKS=True)
def test_a_visit_editing_with_another_workspaces_ids_gets_the_administrators_answers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    foreign = workspace_screens(monkeypatch)
    tenant, administrator = visited_workspace()
    ids = {"tenant_id": tenant.pk, **foreign_ids(foreign)}
    admin = client_for(administrator)
    client, visit = operator_in_visit(tenant)
    editing_on(client, visit)
    headers = support_headers(client, visit)
    before = customer_state()
    for route, method in tenant_methods():
        url = address(route, ids)
        if method == "GET":
            expected = NOT_FOUND if "<int:" in route.removeprefix(TENANT) else OK
            if route == TENANT + "registered-plants/":
                expected = INVALID  # asked without a name
            assert outcome(admin.get(url)) == expected, route
            visit_expected = (
                (403, "permission_denied")
                if route in {TENANT + "feed-tokens/", TENANT + "links/"}
                else expected
            )
            assert outcome(client.get(url, headers=headers)) == visit_expected, route
            continue
        response = client.generic(
            method, url, b"{}", content_type="application/json", headers=headers
        )
        answer: tuple[int, str | None] = (
            (403, "permission_denied")
            if (route, method) in PERSONAL_WRITES
            else FOREIGN_WRITES[(route, method)]
        )
        assert outcome(response) == answer, (route, method)
    assert customer_state() == before
    reads_before = reads().objects.count()
    answers = {
        (route, method): outcome(
            admin.generic(method, address(route, ids), b"{}", content_type="application/json")
        )
        for route, method in tenant_methods()
        if method != "GET"
    }
    assert answers == FOREIGN_WRITES
    assert customer_state() == before
    assert reads().objects.count() == reads_before


@pytest.mark.parametrize("ending", ["leave", "expiry", "replacement"])
def test_a_write_with_the_headers_of_an_ended_visit_changes_and_records_nothing(
    ending: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant, _administrator = visited_workspace()
    client, visit = operator_in_visit(tenant)
    editing_on(client, visit)
    headers = support_headers(client, visit)
    if ending == "leave":
        assert end(client, headers).status_code == 204
    if ending == "expiry":
        monkeypatch.setattr(timezone, "now", lambda: visit.ends_at)
    if ending == "replacement":
        other = Tenant.objects.create(name="Another workspace")
        assert client.post(open_path(other), {"reason": "Ticket 13"}).status_code == 303
    before = customer_state()
    response = client.post(
        f"/api/tenants/{tenant.pk}/invitations/",
        {"email": "late-invitee@example.test"},
        content_type="application/json",
        headers=headers,
    )
    assert outcome(response) == (403, "support_ended")
    assert customer_state() == before
    assert not changes().objects.exists()


def test_removing_an_account_of_another_workspace_does_not_wait_for_its_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    foreign = workspace_screens(monkeypatch)
    tenant, administrator = visited_workspace()
    admin = client_for(administrator)
    url = f"/api/tenants/{tenant.pk}/members/{foreign.viewer.pk}/"

    def remove() -> tuple[tuple[int, str | None], float]:
        started = time.monotonic()
        try:
            return outcome(admin.delete(url)), time.monotonic() - started
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as pool, transaction.atomic():
        User.objects.select_for_update().get(pk=foreign.viewer.pk)
        answer, elapsed = pool.submit(remove).result(timeout=30)
    assert answer == (204, None)
    assert elapsed < 2
    assert Membership.objects.filter(user=foreign.viewer).exists()


@pytest.mark.parametrize("role", [WorkspaceRole.ADMIN, WorkspaceRole.VIEWER])
def test_a_member_naming_a_visit_is_refused_as_an_ended_visit(role: str) -> None:
    tenant = Tenant.objects.create(name="Customer workspace")
    person = User.objects.create_user(username="person")
    Membership.objects.create(tenant=tenant, user=person, role=role)
    _, visit = operator_in_visit(tenant)
    member = client_for(person)
    response = member.get(
        f"/api/tenants/{tenant.pk}/sites/",
        headers={"X-Session-Tag": member.session.get(TAG, ""), "X-Support-Visit": str(visit.pk)},
    )
    assert outcome(response) == (403, "support_ended")
    visit.refresh_from_db()
    assert visit.closed_at is None


def test_a_visit_sends_and_changes_nothing_for_the_customer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    screens = workspace_screens(monkeypatch)
    before = customer_state()
    client, visit = operator_in_visit(screens.tenant)
    headers = support_headers(client, visit)
    for path in (path for paths in screens.route_reads().values() for path in paths):
        client.get(path, headers=headers)
    assert end(client, headers).status_code == 204
    assert customer_state() == before
