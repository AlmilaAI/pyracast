import json
import re
import time
from collections import OrderedDict
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal
from threading import Event
from typing import Any
from uuid import uuid4

import pytest
from allauth.account.internal.flows.login import AUTHENTICATION_METHODS_SESSION_KEY
from allauth.account.models import EmailAddress
from django.contrib.auth import SESSION_KEY
from django.contrib.auth.models import User
from django.core.mail import EmailMultiAlternatives
from django.db import IntegrityError, connection, connections, transaction
from django.test import Client
from django.utils import timezone

from pyracast.accounts import operations, security, support
from pyracast.accounts.audit import refusal_throttle
from pyracast.accounts.authorization import Member
from pyracast.accounts.invitations import compose_invitation
from pyracast.accounts.models import (
    InvitationDeliveryStatus,
    Membership,
    OutboundMail,
    SupportClosing,
    SupportVisit,
    Tenant,
    WorkspaceInvitation,
    WorkspaceRole,
)
from pyracast.accounts.processes import lock_account
from pyracast.accounts.sessions import activity_refresh_due
from pyracast.change_requests.models import ChangeRequest
from pyracast.change_requests.operations import submit_production
from pyracast.incidents.models import PlantIncident
from pyracast.notifications.models import ReminderMemberRole, ReminderRecipient
from pyracast.plants.models import Plant
from pyracast.plants.production_changes import ProductionChange
from tests.support.account_sessions import capture_security_events, moment
from tests.support.concurrency import behind_open_transaction
from tests.support.domain import NOW
from tests.support.plant_operations import make_plant
from tests.support.step_up import holds_current_authority, proofs
from tests.support.support_visits import (
    EDITING,
    changes,
    confirm_with_passkey,
    editing_on,
    editings,
    operator_in_visit,
    support_headers,
    switch_editing,
)
from tests.support.workspace_screens import (
    ADDRESS,
    LOCATION_NOTE,
    OUTAGE_TITLE,
    VIEWER_ADDRESS,
    WorkspaceScreens,
    client_for,
    workspace_screens,
)

pytestmark = pytest.mark.django_db(transaction=True)

READ_ONLY = (403, "support_read_only")
ENDED = (403, "support_ended")
INVITEE = "support-invitee@example.test"
RECORDED_OUTAGE = "Support recorded outage"
CHANGED_PLANT = "Changed plant"
INVITATION_TOKEN = re.compile(r"#token=[\w-]+")


def outcome(response: Any) -> tuple[int, str | None]:
    return response.status_code, response.json()["code"] if response.status_code >= 400 else None


def outage(title: str = RECORDED_OUTAGE) -> dict[str, Any]:
    start = NOW - timedelta(days=1)
    return {
        "kind": "inverter",
        "title": title,
        "starts_at": start.isoformat(),
        "ends_at": (start + timedelta(hours=1)).isoformat(),
        "effect": "plant_stopped",
    }


def _backend_pid() -> int:
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_backend_pid()")
        row = cursor.fetchone()
    assert row is not None
    return int(row[0])


def _waits_for(holder: int, waiter: int) -> bool:
    with connection.cursor() as cursor:
        cursor.execute("SELECT %s = ANY(pg_blocking_pids(%s))", [holder, waiter])
        row = cursor.fetchone()
    return bool(row and row[0])


LOCKING_ACCOUNT_READ = re.compile(
    r'^\s*SELECT\b.*\bFROM\s+"?auth_user"?\s+WHERE\s+"?auth_user"?\s*\.\s*"?id"?\s*=.*'
    r"\bFOR\s+UPDATE\s*$",
    re.IGNORECASE | re.DOTALL,
)


def _waits_to_lock_the_account(holder: int, waiter: int) -> bool:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT %s = ANY(pg_blocking_pids(pid)), state, wait_event_type, query"
            " FROM pg_stat_activity WHERE pid = %s",
            [holder, waiter],
        )
        row = cursor.fetchone()
    return bool(
        row
        and row[0]
        and row[1] == "active"
        and row[2] == "Lock"
        and LOCKING_ACCOUNT_READ.search(row[3])
    )


def changed_while_waiting[T](
    hold: Callable[[], object],
    waiter: Callable[[], T],
    meanwhile: Callable[[], object],
    *,
    blocked: Callable[[int, int], bool] = _waits_for,
) -> T:
    # The holder takes its locks, lets the waiter block on them, then changes the state and
    # commits, so the waiter decides on what it reads after its lock is granted.
    held, release = Event(), Event()
    pids: dict[str, int] = {}

    def holder() -> None:
        try:
            with transaction.atomic():
                pids["holder"] = _backend_pid()
                hold()
                held.set()
                assert release.wait(timeout=20)
                meanwhile()
        finally:
            connections.close_all()

    def wait() -> T:
        try:
            pids["waiter"] = _backend_pid()
            return waiter()
        finally:
            connections.close_all()

    with ThreadPoolExecutor(2) as pool:
        holding = pool.submit(holder)
        try:
            assert held.wait(timeout=10), holding.exception(timeout=0)
            waiting = pool.submit(wait)
            deadline = time.monotonic() + 10
            while not waiting.done() and (
                "waiter" not in pids or not blocked(pids["holder"], pids["waiter"])
            ):
                assert time.monotonic() < deadline
                time.sleep(0.02)
            assert not waiting.done(), "The write did not wait for the visit's locks."
        finally:
            release.set()
        holding.result(timeout=20)
        return waiting.result(timeout=20)


def plant_in_visit(monkeypatch: pytest.MonkeyPatch) -> tuple[Client, SupportVisit, str]:
    system, plant = make_plant(monkeypatch)
    client, visit = operator_in_visit(system.tenant)
    editing_on(client, visit)
    path = f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{plant.pk}/"
    return client, visit, path + "outages/"


@pytest.mark.parametrize(
    ("ending", "answer"),
    [("editing_off", READ_ONLY), ("leave", ENDED), ("deadline", ENDED), ("rights", ENDED)],
)
def test_a_write_waiting_for_the_visit_decides_on_what_the_visit_is_once_it_holds_it(
    ending: str, answer: tuple[int, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    client, visit, outages = plant_in_visit(monkeypatch)
    headers = support_headers(client, visit)

    def hold() -> None:
        User.objects.select_for_update().get(pk=visit.user_id)
        SupportVisit.objects.select_for_update().get(pk=visit.pk)

    def end() -> None:
        if ending == "editing_off":
            editings().objects.create(visit=visit, at=timezone.now(), editing=False)
        if ending == "leave":
            support.close(visit, SupportClosing.LEFT)
        if ending == "deadline":
            monkeypatch.setattr(timezone, "now", lambda: visit.ends_at)
        if ending == "rights":
            User.objects.filter(pk=visit.user_id).update(is_superuser=False)

    response = changed_while_waiting(
        hold,
        lambda: client.post(outages, outage(), content_type="application/json", headers=headers),
        end,
    )
    assert outcome(response) == answer
    assert not PlantIncident.objects.filter(title=RECORDED_OUTAGE).exists()
    assert not changes().objects.exists()


def test_a_write_waiting_for_the_workspace_past_the_visit_deadline_changes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, visit, outages = plant_in_visit(monkeypatch)
    headers = support_headers(client, visit)

    response = changed_while_waiting(
        lambda: Tenant.objects.select_for_update().get(pk=visit.tenant_id),
        lambda: client.post(outages, outage(), content_type="application/json", headers=headers),
        lambda: monkeypatch.setattr(timezone, "now", lambda: visit.ends_at),
    )
    assert outcome(response) == ENDED
    assert not PlantIncident.objects.filter(title=RECORDED_OUTAGE).exists()
    assert not changes().objects.exists()
    visit.refresh_from_db()
    assert (visit.closing, visit.closed_at) == (SupportClosing.EXPIRED, visit.ends_at)


def test_a_switch_waiting_for_the_account_judges_the_passkey_proof_once_it_holds_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tenant = Tenant.objects.create(name="Visited workspace")
    client, visit = operator_in_visit(tenant)
    confirm_with_passkey(client, visit.user)
    stale = moment(time.time() + security.CONFIRMATION.seconds() + 1)

    response = changed_while_waiting(
        lambda: User.objects.select_for_update().get(pk=visit.user_id),
        lambda: switch_editing(client, visit, True),
        lambda: monkeypatch.setattr(security, "time", stale),
    )
    assert response.status_code == 401
    assert response.json()["errors"][0]["code"] == "mfa_reauthentication_required"
    assert not editings().objects.exists()


def test_a_switch_waiting_for_the_account_refuses_a_confirmation_made_stale_by_a_credential_change(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(refusal_throttle, "_seen", OrderedDict())
    events = capture_security_events(caplog, monkeypatch)
    tenant = Tenant.objects.create(name="Visited workspace")
    client, visit = operator_in_visit(tenant)
    confirm_with_passkey(client, visit.user)
    browser = Client(enforce_csrf_checks=True)
    browser.cookies = client.cookies
    token = browser.get("/api/session/").json()["csrf_token"]
    assert [proof["type"] for proof in proofs(browser)] == ["webauthn"]
    assert holds_current_authority(browser, visit.user_id)
    assert not activity_refresh_due(browser.session, time.time())
    seen = len(events())

    response = changed_while_waiting(
        lambda: User.objects.select_for_update().get(pk=visit.user_id),
        lambda: browser.post(
            EDITING,
            {"editing": True},
            content_type="application/json",
            headers={**support_headers(browser, visit), "X-CSRFToken": token},
        ),
        lambda: EmailAddress.objects.create(
            user_id=visit.user_id, email="secondary@example.com", verified=True
        ),
        blocked=_waits_to_lock_the_account,
    )

    assert response.status_code == 401, response.content
    assert response.json()["errors"][0]["code"] == "mfa_reauthentication_required"
    assert response.json()["data"]["flows"] == [
        {"id": "mfa_reauthenticate", "types": ["totp", "webauthn"]}
    ]
    stored = browser.session
    assert stored[SESSION_KEY] == str(visit.user_id)
    assert [
        (record["type"], bool(record.get("reauthenticated")))
        for record in stored[AUTHENTICATION_METHODS_SESSION_KEY]
    ] == [("totp", False), ("webauthn", False)]
    assert not editings().objects.exists()
    assert not changes().objects.exists()
    lines = events()[seen:]
    assert not [line for line in lines if line["event"] == "support_editing"]
    assert [
        (line["user_id"], line["tenant_id"], line["view"], line["reason"])
        for line in lines
        if line["event"] == "authorization_denied"
    ] == [(visit.user_id, tenant.pk, "SessionSupportEditingView", "mfa_reauthentication_required")]


def test_editing_follows_the_last_switch_even_when_the_clock_steps_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, visit, outages = plant_in_visit(monkeypatch)
    earlier = timezone.now() - timedelta(minutes=1)
    monkeypatch.setattr(timezone, "now", lambda: earlier)
    assert switch_editing(client, visit, False).json()["support"]["editing"] is False

    response = client.post(
        outages, outage(), content_type="application/json", headers=support_headers(client, visit)
    )
    assert outcome(response) == READ_ONLY
    assert not PlantIncident.objects.filter(title=RECORDED_OUTAGE).exists()
    assert not changes().objects.exists()


def test_a_write_that_holds_the_visit_first_commits_before_editing_is_switched_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, visit, outages = plant_in_visit(monkeypatch)
    headers = support_headers(client, visit)

    written, switched = behind_open_transaction(
        lambda: client.post(outages, outage(), content_type="application/json", headers=headers),
        lambda: switch_editing(client, visit, False),
    )
    assert written.status_code == 201, written.content
    assert switched.status_code == 200
    assert switched.json()["support"]["editing"] is False
    assert PlantIncident.objects.filter(title=RECORDED_OUTAGE).count() == 1
    assert changes().objects.count() == 1
    assert list(editings().objects.order_by("pk").values_list("editing", flat=True)) == [
        True,
        False,
    ]


def _pending_production(screens: WorkspaceScreens, hours: int) -> ChangeRequest:
    plant = screens.plant
    assert plant.current_configuration_id is not None
    return submit_production(
        Member(screens.viewer),
        screens.tenant.pk,
        plant.region_id,
        plant.pk,
        configuration_id=plant.current_configuration_id,
        unit="kWh",
        changes=[
            ProductionChange(
                NOW - timedelta(hours=hours + 1),
                NOW - timedelta(hours=hours),
                None,
                "set",
                Decimal(7),
            )
        ],
        reason="Second meter reading",
        idempotency_key=uuid4(),
    )


def _fingerprint(
    client: Client,
    screens: WorkspaceScreens,
    request: ChangeRequest,
    headers: dict[str, str] | None = None,
) -> str:
    detail = client.get(screens.base + f"change-requests/{request.pk}/", headers=headers)
    fingerprint: str = detail.json()["review_fingerprint"]
    return fingerprint


def _technical_details(screens: WorkspaceScreens, name: str, revision: int) -> dict[str, Any]:
    configuration = screens.plant.current_configuration
    assert configuration is not None
    return {
        "name": name,
        "production_start": configuration.production_start.isoformat(),
        "expected_revision": revision,
    }


def test_each_change_in_a_visit_is_recorded_once_without_customer_values(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    screens = workspace_screens(monkeypatch)
    lines = capture_security_events(caplog, monkeypatch)
    client, visit = operator_in_visit(screens.tenant)
    editing_on(client, visit)
    headers = support_headers(client, visit)
    plant, region = screens.plant_path, screens.region_path(screens.plant)
    site = screens.plant.region_id
    revision = screens.plant.parameters_revision

    def send(method: str, url: str, body: dict[str, Any]) -> Any:
        return client.generic(
            method, url, json.dumps(body), content_type="application/json", headers=headers
        )

    schedule = client.get(region + "reminders/", headers=headers).json()
    reminders = {
        "enabled": False,
        "include_workspace_members": False,
        "language": "en",
        "recipients": [],
        "times": [],
        "expected_revision": schedule["revision"],
        "expected_member_set": schedule["member_set"],
    }
    approval = screens.base + f"change-requests/{screens.proposal.pk}/approve/"
    start = NOW - timedelta(days=1)
    written = [
        send("POST", plant + "outages/", outage()),
        send(
            "POST",
            plant + "capacity/",
            {
                "operation": "add",
                "revision": 1,
                "first_day": start.date().isoformat(),
                "dc_capacity_mw": 131,
                "export_limit_mw": 100,
            },
        ),
        send(
            "POST",
            plant + "production-plan/",
            {
                "plans": [
                    {
                        "target_date": start.date().isoformat(),
                        "decision_at": (start - timedelta(days=1)).isoformat(),
                        "measurement_basis": "net_export",
                        "source_version": "Support plan",
                        "hours": [{"starts_at": start.isoformat(), "energy_mwh": 1}],
                    }
                ]
            },
        ),
        send("PUT", region + "reminders/", reminders),
        send("POST", screens.base + "invitations/", {"email": INVITEE}),
        send(
            "POST",
            approval,
            {"review_fingerprint": _fingerprint(client, screens, screens.proposal, headers)},
        ),
        send("DELETE", screens.base + f"members/{screens.viewer.pk}/", {}),
        send(
            "PUT",
            plant,
            _technical_details(screens, CHANGED_PLANT, revision),
        ),
    ]
    assert [response.status_code for response in written] == [
        201,
        200,
        200,
        200,
        201,
        200,
        204,
        200,
    ]
    refused = [
        send("POST", plant + "outages/", {}),
        send(
            "PUT",
            plant,
            _technical_details(screens, "Stale plant", revision),
        ),
    ]
    assert [response.status_code for response in refused] == [400, 409]

    recorded = [
        ("POST", "regions/plants/outages", site),
        ("POST", "regions/plants/capacity", site),
        ("POST", "regions/plants/production-plan", site),
        ("PUT", "regions/reminders", site),
        ("POST", "invitations", None),
        ("POST", "change-requests/approve", None),
        ("DELETE", "members", None),
        ("PUT", "regions/plants", site),
    ]
    assert (
        list(changes().objects.order_by("at", "pk").values_list("method", "resource", "site_id"))
        == recorded
    )
    assert set(changes().objects.values_list("visit_id", flat=True)) == {visit.pk}
    assert len(set(changes().objects.values_list("mark", flat=True))) == len(recorded)
    changed = [line for line in lines() if line["event"] == "support_changed"]
    assert [(line["method"], line["view"], line.get("site_id")) for line in changed] == recorded
    assert {(line["user_id"], line["tenant_id"], line["target_id"]) for line in changed} == {
        (visit.user_id, screens.tenant.pk, visit.pk)
    }
    stored = json.dumps(
        [
            list(changes().objects.values()),
            list(editings().objects.values()),
            [line for line in lines() if line["event"].startswith("support_")],
        ],
        default=str,
    )
    for value in (
        ADDRESS,
        VIEWER_ADDRESS,
        OUTAGE_TITLE,
        LOCATION_NOTE,
        INVITEE,
        RECORDED_OUTAGE,
        CHANGED_PLANT,
        screens.plant.name,
    ):
        assert value not in stored


@pytest.mark.parametrize("table", ["accounts_supportediting", "accounts_supportchange"])
@pytest.mark.parametrize("statement", ["UPDATE {table} SET at = at", "DELETE FROM {table}"])
def test_the_editing_and_change_records_cannot_be_rewritten_or_removed_early(
    table: str, statement: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, visit, outages = plant_in_visit(monkeypatch)
    response = client.post(
        outages, outage(), content_type="application/json", headers=support_headers(client, visit)
    )
    assert response.status_code == 201
    with (
        pytest.raises(IntegrityError, match="immutable and retained for 365 days"),
        transaction.atomic(),
        connection.cursor() as cursor,
    ):
        cursor.execute(statement.format(table=table))


class TwinRollbackError(Exception):
    pass


@transaction.atomic
def _mail_since(first: int) -> list[dict[str, Any]]:
    mails = []
    for row in OutboundMail.objects.filter(pk__gt=first).order_by("pk"):
        rendered = {}
        if row.invitation_id is not None:
            for language in ("en", "tr"):
                message = compose_invitation(row.invitation_id, language, NOW)
                assert isinstance(message, EmailMultiAlternatives)
                rendered[language] = {
                    "to": message.to,
                    "subject": message.subject,
                    "text": INVITATION_TOKEN.sub("#token=", str(message.body)),
                    "html": INVITATION_TOKEN.sub("#token=", str(message.alternatives[0][0])),
                }
        mails.append(
            {
                "kind": row.kind,
                "recipient": row.recipient,
                "language": row.language,
                "rendered": rendered,
            }
        )
    return mails


def _act(client: Client, headers: dict[str, str], act: tuple[str, str, dict[str, Any]]) -> Any:
    method, url, body = act
    first = OutboundMail.objects.order_by("-pk").values_list("pk", flat=True).first() or 0
    response = client.generic(
        method, url, json.dumps(body), content_type="application/json", headers=headers
    )
    return response.status_code, _mail_since(first)


def _as_twin(client: Client, act: tuple[str, str, dict[str, Any]]) -> Any:
    answer: Any = None
    try:
        with transaction.atomic():
            answer = _act(client, {}, act)
            raise TwinRollbackError
    except TwinRollbackError:
        return answer


def test_a_visit_sends_exactly_what_the_administrators_same_act_sends(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    screens = workspace_screens(monkeypatch)
    admin = client_for(screens.admin)
    client, visit = operator_in_visit(screens.tenant)

    def personal() -> list[int]:
        return [
            OutboundMail.objects.count(),
            ChangeRequest.objects.filter(outcome_seen_at__isnull=False).count(),
            Membership.objects.count(),
            ReminderRecipient.objects.count() + ReminderMemberRole.objects.count(),
        ]

    before = personal()
    editing_on(client, visit)
    assert switch_editing(client, visit, False).status_code == 200
    editing_on(client, visit)
    assert personal() == before
    headers = support_headers(client, visit)
    WorkspaceInvitation.objects.filter(pk=screens.invitation.pk).update(
        delivery_status=InvitationDeliveryStatus.FAILED
    )
    rejected = _pending_production(screens, 30)
    plant, region = screens.plant_path, screens.region_path(screens.plant)
    trashed = screens.region_path(screens.second)
    invitation = screens.base + f"invitations/{screens.invitation.pk}/"
    start = NOW - timedelta(days=2)
    observation = {
        "starts_at": start.isoformat(),
        "ends_at": (start + timedelta(hours=1)).isoformat(),
    }
    acts: list[Callable[[], tuple[str, str, dict[str, Any]]]] = [
        lambda: ("POST", screens.base + "invitations/", {"email": INVITEE}),
        lambda: ("POST", invitation + "resend/", {}),
        lambda: ("DELETE", invitation, {}),
        lambda: (
            "POST",
            screens.base + f"change-requests/{screens.proposal.pk}/approve/",
            {"review_fingerprint": _fingerprint(admin, screens, screens.proposal)},
        ),
        lambda: (
            "POST",
            screens.base + f"change-requests/{rejected.pk}/reject/",
            {"reason": "Reading checked"},
        ),
        lambda: ("DELETE", screens.base + f"members/{screens.viewer.pk}/", {}),
        lambda: (
            "PUT",
            region + "reminders/",
            {
                "enabled": False,
                "include_workspace_members": False,
                "language": "en",
                "recipients": [],
                "times": [],
                "expected_revision": (schedule := admin.get(region + "reminders/").json())[
                    "revision"
                ],
                "expected_member_set": schedule["member_set"],
            },
        ),
        lambda: ("POST", plant + "outages/", outage()),
        lambda: (
            "PUT",
            plant,
            _technical_details(
                screens, CHANGED_PLANT, Plant.objects.get(pk=screens.plant.pk).parameters_revision
            ),
        ),
        lambda: (
            "POST",
            plant + "production/changes/",
            {
                "configuration_id": Plant.objects.get(pk=screens.plant.pk).current_configuration_id,
                "unit": "MWh",
                "changes": [
                    observation | {"energy": 1, "expected_revision_id": None, "action": "set"}
                ],
            },
        ),
        lambda: ("DELETE", trashed, {}),
        lambda: ("POST", screens.base + f"regions/{screens.second.region_id}/restore/", {}),
    ]
    from pyracast.accounts.attribution import shown_actor

    admin_name = shown_actor(screens.admin)
    mailed = []
    for index, make in enumerate(acts):
        twin_status, twin_mails = _as_twin(admin, make())
        status, mails = _act(client, headers, make())
        if index in (0, 1):
            for item in mails:
                assert "Pyracast support" in item["rendered"]["en"]["text"]
                assert "Pyracast destek ekibi" in item["rendered"]["tr"]["text"]
                assert visit.user.username not in item["rendered"]["en"]["text"]
                for lang, support_label in (
                    ("en", "Pyracast support"),
                    ("tr", "Pyracast destek ekibi"),
                ):
                    for part in ("text", "html"):
                        item["rendered"][lang][part] = item["rendered"][lang][part].replace(
                            support_label, admin_name
                        )
        assert (status, mails) == (twin_status, twin_mails), make()
        assert status < 300, make()
        mailed.append([(mail["kind"], mail["recipient"]) for mail in mails])
    invitation_mail = "workspace_invitation"
    assert mailed == [
        [(invitation_mail, INVITEE)],
        [(invitation_mail, screens.invitation.email)],
        *[[]] * (len(acts) - 2),
    ]


def _another_workspace_viewer() -> User:
    other = Tenant.objects.create(name="Another workspace")
    viewer = User.objects.create_user(username="another-workspace-viewer")
    Membership.objects.create(tenant=other, user=viewer, role=WorkspaceRole.VIEWER)
    return viewer


def _support_changed_at(admin: Client, tenant: Tenant) -> object:
    rows = admin.get("/api/tenants/").json()["results"]
    return next(row["support_changed_at"] for row in rows if row["id"] == tenant.pk)


def test_removing_someone_who_is_not_a_member_in_a_visit_records_no_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    screens = workspace_screens(monkeypatch)
    outsider = _another_workspace_viewer()
    client, visit = operator_in_visit(screens.tenant)
    editing_on(client, visit)
    headers = support_headers(client, visit)
    members = screens.base + "members/"
    absent = User.objects.latest("pk").pk + 1

    for user_id in (absent, outsider.pk):
        assert outcome(client.delete(f"{members}{user_id}/", headers=headers)) == (204, None)

    assert Membership.objects.filter(user=outsider).exists()
    assert not changes().objects.filter(visit=visit).exists()
    assert _support_changed_at(client_for(screens.admin), screens.tenant) is None
    removal = client.delete(f"{members}{screens.viewer.pk}/", headers=headers)
    assert outcome(removal) == (204, None)
    assert not Membership.objects.filter(user=screens.viewer, tenant=screens.tenant).exists()
    assert list(changes().objects.filter(visit=visit).values_list("method", "resource")) == [
        ("DELETE", "members")
    ]


def test_a_visit_that_loses_a_removal_to_the_administrator_records_no_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    screens = workspace_screens(monkeypatch)
    client, visit = operator_in_visit(screens.tenant)
    editing_on(client, visit)
    headers = support_headers(client, visit)
    admin = client_for(screens.admin)
    member = screens.base + f"members/{screens.viewer.pk}/"
    found, removed = Event(), Event()

    def lock_once_the_other_removal_committed(user_id: int) -> None:
        if not found.is_set():
            found.set()
            assert removed.wait(timeout=10)
        lock_account(user_id)

    def remove_in_the_visit() -> Any:
        try:
            return client.delete(member, headers=headers)
        finally:
            connections.close_all()

    monkeypatch.setattr(operations, "lock_account", lock_once_the_other_removal_committed)
    with ThreadPoolExecutor(max_workers=1) as pool:
        visit_removal = pool.submit(remove_in_the_visit)
        try:
            assert found.wait(timeout=10), visit_removal.exception(timeout=0)
            assert outcome(admin.delete(member)) == (204, None)
        finally:
            removed.set()
        assert outcome(visit_removal.result(timeout=20)) == (204, None)

    assert not Membership.objects.filter(user=screens.viewer, tenant=screens.tenant).exists()
    assert not changes().objects.filter(visit=visit).exists()
    assert _support_changed_at(admin, screens.tenant) is None
