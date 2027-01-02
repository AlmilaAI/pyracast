from datetime import datetime, timedelta
from html import unescape
from typing import Any

import pytest
from django.contrib.admin.models import LogEntry
from django.contrib.auth.models import User
from django.urls import reverse
from django.utils import timezone

from pyracast.accounts.models import SupportVisit
from pyracast.notifications.models import (
    MailReturn,
    NotificationDelivery,
    ReturnKind,
    UnreachableAddress,
    UnreachableEnding,
)
from pyracast.outreach.models import Contact
from pyracast.outreach.waiting import Task, waiting_lines
from tests.support.api import verified_admin
from tests.support.domain import System
from tests.support.mail_returns import came_back, cards, entry_of, mailed_system, sent_on_day
from tests.support.notifications import save_forecast_schedule
from tests.support.passkeys import PasskeyDevice
from tests.support.step_up import with_proof

pytestmark = pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])

LEFT = "left@firm.example"
READER = "reader@reader.example"
PAGE = reverse("admin:workspace_returned_mail")
RECORD = reverse("admin:workspace_returned_mail_record")


class Desk:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.system: System = mailed_system()
        self.schedule = save_forecast_schedule(self.system, [LEFT, READER], include=True)
        self.delivery: NotificationDelivery = sent_on_day(self.schedule, 0)
        self.now: datetime = self.delivery.scheduled_for + timedelta(hours=1)
        monkeypatch.setattr(timezone, "now", lambda: self.now)
        self.console, self.operator = verified_admin()
        User.objects.filter(pk=self.operator.pk).update(email="deniz@operator.example")
        factor = PasskeyDevice().seed(self.operator, "Phone")
        with_proof(
            self.console,
            self.operator,
            "mfa",
            age=0,
            reauthenticated=True,
            type=factor.type,
            id=factor.pk,
        )

    def form(self, **changes: object) -> dict[str, object]:
        return {
            "address": LEFT,
            "delivery": self.delivery.pk,
            "kind": "gone",
            "returned_on": "2026-11-10",
            "signature_checked": "on",
        } | changes


@pytest.fixture
def desk(monkeypatch: pytest.MonkeyPatch) -> Desk:
    return Desk(monkeypatch)


def text(response: Any, status: int = 200) -> str:
    assert response.status_code == status, response.content[:400]
    return unescape(response.content.decode())


def test_a_return_is_recorded_against_the_email_it_names(desk: Desk) -> None:
    assert "No address waits for a decision." in text(desk.console.get(PAGE))
    found = text(desk.console.post(PAGE, {"address": LEFT.upper()}))
    assert f'value="{desk.delivery.pk}"' in found
    assert "10 November" in found
    assert "Which email came back?" in found
    assert not MailReturn.objects.exists()

    assert desk.console.post(RECORD, desk.form()).status_code == 302
    row = MailReturn.objects.get()
    assert (row.delivery, row.key, row.kind) == (desk.delivery, LEFT, ReturnKind.GONE)
    assert [card["address"] for card in cards(desk.system)] == [LEFT]
    listed = text(desk.console.get(PAGE))
    assert LEFT in listed
    assert "came back once, still receives" in listed
    assert "recorded: No such mailbox" in text(desk.console.post(PAGE, {"address": LEFT}))
    assert LEFT not in LogEntry.objects.latest("pk").change_message
    assert "Returned forecast emails" in text(desk.console.get(reverse("admin:workspace_emails")))


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"signature_checked": ""}, "This field is required."),
        ({"delivery": "0"}, "Select a valid choice"),
        ({"address": "stranger@firm.example"}, "Select a valid choice"),
        ({"returned_on": "2026-11-12"}, "Enter a day between the email and today."),
    ],
)
def test_a_return_without_its_email_signature_or_day_is_refused(
    desk: Desk, changes: dict[str, object], message: str
) -> None:
    assert message in text(desk.console.post(RECORD, desk.form(**changes)), 400)
    assert not MailReturn.objects.exists()
    assert not UnreachableAddress.objects.exists()


def test_an_address_without_a_recent_email_has_nothing_to_record(desk: Desk) -> None:
    missing = text(desk.console.post(PAGE, {"address": "stranger@firm.example"}), 400)
    assert "No forecast email of the last seven days went to this address." in missing
    assert text(desk.console.post(PAGE, {"address": "no address"}), 400)
    desk.now += timedelta(days=7)
    assert "No forecast email" in text(desk.console.post(PAGE, {"address": LEFT}), 400)


def test_a_record_made_by_mistake_is_taken_back_with_a_reason(desk: Desk) -> None:
    came_back(desk.operator, desk.delivery, LEFT)
    path = reverse("admin:workspace_returned_mail_mistake", args=(entry_of(LEFT).pk,))
    assert "This field is required." in text(desk.console.post(path, {"reason": " "}), 400)
    assert desk.console.post(path, {"reason": "Another address"}).status_code == 302
    entry = UnreachableAddress.objects.get()
    assert (entry.closed_as, entry.reason) == (UnreachableEnding.MISTAKE, "Another address")
    assert not MailReturn.objects.exists()
    late = desk.console.post(path, {"reason": "Again"}, follow=True)
    assert "decided on meanwhile" in text(late)
    assert cards(desk.system) == []


def test_a_support_visit_or_a_missing_passkey_closes_the_page(desk: Desk) -> None:
    other, _ = verified_admin()
    assert other.post(RECORD, desk.form()).status_code == 403
    SupportVisit.objects.create(
        user=desk.operator,
        tenant_id=desk.system.tenant.pk,
        workspace=desk.system.tenant.name,
        reason="Checking a screen",
        session_digest="a" * 64,
        started_at=desk.now,
        ends_at=desk.now + timedelta(minutes=30),
    )
    assert desk.console.post(RECORD, desk.form()).status_code == 403
    assert desk.console.get(PAGE).status_code == 403
    assert not MailReturn.objects.exists()


def test_only_the_page_behind_the_passkey_names_whom_to_telephone(desk: Desk) -> None:
    came_back(desk.operator, desk.delivery, desk.system.member.email)
    came_back(desk.operator, desk.delivery, LEFT)
    page = text(desk.console.get(PAGE))
    assert page.count("We hold no other contact.") == 1
    for name, address in (("Front desk", "desk@firm.example"), ("", "office@firm.example")):
        Contact.objects.create(
            tenant=desk.system.tenant,
            name=name,
            address=address,
            created_by=desk.operator,
            created_at=desk.now,
        )
    page = text(desk.console.get(PAGE))
    assert page.count("Contact: Front desk, desk@firm.example; office@firm.example") == 1

    without_passkey, _ = verified_admin()
    for console in (without_passkey, desk.console):
        first = text(console.get(reverse("admin:index")))
        assert "No email reaches the workspace administrator." in first
        assert f'href="{PAGE}"' in first
        assert f"{desk.system.tenant.name} · since 10 November 2026" in first
        assert "desk@firm.example" not in first
        assert "Front desk" not in first
    assert without_passkey.get(PAGE).status_code == 403
    (line,) = [row for row in waiting_lines(desk.now) if row.task == Task.ADMINISTRATOR]
    assert line.text == "No email reaches the workspace administrator."
