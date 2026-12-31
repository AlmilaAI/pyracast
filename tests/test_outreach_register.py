from collections.abc import Callable, Iterator
from datetime import date, datetime, timedelta
from html import unescape
from typing import Any, cast

import pytest
from django.contrib.auth.models import User
from django.core.mail import EmailMultiAlternatives
from django.test import Client, override_settings
from django.urls import reverse
from django.utils import timezone

from pyracast.accounts.authorization import Platform
from pyracast.accounts.models import Tenant
from pyracast.errors import ConflictError, DomainError
from pyracast.orchestration.delivery_health import delivery_health
from pyracast.outreach import operations, queue
from pyracast.outreach.composition import compose
from pyracast.outreach.leads import companies_that_said_no
from pyracast.outreach.models import (
    HeldBack,
    MailRefusal,
    OutreachMail,
    RefusalSource,
    SenderDetails,
)
from pyracast.outreach.people import Firm
from pyracast.outreach.refusals import refuse_by_link, refused
from pyracast.outreach.waiting import Task, WaitingLine, waiting_lines
from pyracast.platform_admin.health import presented
from pyracast.platform_admin.waiting_rows import WaitingRow
from tests.support.concurrency import behind_open_transaction
from tests.support.delivery_health import alarm_count
from tests.support.outreach import (
    CONNECTED,
    NOON,
    Mailbox,
    draft,
    local,
    plan,
    platform_operator,
    sender,
    token_of,
)
from tests.support.passkeys import PasskeyDevice
from tests.support.step_up import with_proof

pytestmark = pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])
LEAVES = NOON + timedelta(minutes=5)
FIRM = Firm("Göl Örnek")
ADDRESS = "info@gol.example"
LATE = "register_refusal_late"
TODAY = date(2026, 12, 24)
TURKISH = {"accept-language": "tr"}

type At = Callable[[datetime], None]


@pytest.fixture(autouse=True)
def mailbox() -> Iterator[type[Mailbox]]:
    Mailbox.reset()
    with override_settings(**CONNECTED):
        yield Mailbox
    Mailbox.reset()


@pytest.fixture
def at(monkeypatch: pytest.MonkeyPatch) -> At:
    def move(moment: datetime) -> None:
        monkeypatch.setattr(timezone, "now", lambda: moment)

    move(NOON)
    return move


@pytest.fixture
def operator(at: At) -> User:
    user = platform_operator()
    sender(user)
    operations.add_contact(Platform(user), FIRM, operations.NewContact(address=ADDRESS))
    return user


@pytest.fixture
def console(operator: User) -> Client:
    client = Client()
    client.force_login(operator)
    factor = PasskeyDevice().seed(operator, "Phone")
    with_proof(client, operator, "mfa", age=0, reauthenticated=True, type=factor.type, id=factor.pk)
    return client


def url(name: str, *args: object) -> str:
    return reverse(f"admin:workspace_{name}", args=args)


def text(response: Any, status: int = 200) -> str:
    assert response.status_code == status, response.content[:400]
    return " ".join(unescape(response.content.decode()).split())


def sent_mail(operator: User) -> OutreachMail:
    row = plan(operator, draft(operator, FIRM), NOON)[0]
    queue.send_outreach_mail(row.pk, LEAVES)
    return row


def press_the_link(moment: datetime) -> MailRefusal:
    refuse_by_link(token_of(cast(EmailMultiAlternatives, Mailbox.sent[-1])), "", moment)
    return MailRefusal.objects.get()


def enter(operator: User, refusal: MailRefusal) -> None:
    operations.enter_refusal(Platform(operator), refusal.pk, refused_at=refusal.refused_at)


def seen_there(operator: User, address: str = ADDRESS) -> None:
    operations.add_register_refusal(Platform(operator), address, TODAY, "")


def withdraw(operator: User) -> None:
    refusal = MailRefusal.objects.get()
    operations.withdraw_refusal(
        Platform(operator), refusal.pk, "Telefon etti.", refused_at=refusal.refused_at
    )


def lines(moment: datetime) -> list[str]:
    return [line.text for line in waiting_lines(moment)]


def test_every_refusal_waits_for_its_entry_until_the_last_day(operator: User, at: At) -> None:
    sent_mail(operator)
    # Then come New Year's Day and a weekend.
    refusal = press_the_link(local("2026-12-31 18:00"))
    asked = "Enter 1 refusal in İYS by 6 January 2027"
    last, late = local("2027-01-06 23:00"), local("2027-01-07 09:00")
    assert lines(last) == [asked]
    assert LATE not in delivery_health(last).alarms
    assert alarm_count(LATE, late) == 1

    at(late)
    enter(operator, refusal)
    at(late + timedelta(hours=1))
    enter(operator, refusal)  # Pressed twice.
    refusal.refresh_from_db()
    assert (refusal.entered_at, refusal.entered_by) == (late, operator)
    assert lines(late) == []
    assert LATE not in delivery_health(late).alarms


def test_a_new_refusal_after_a_withdrawal_is_entered_anew(operator: User) -> None:
    sent_mail(operator)
    first = press_the_link(LEAVES)
    enter(operator, first)
    withdraw(operator)
    again = press_the_link(LEAVES + timedelta(hours=1))
    assert (again.entered_at, again.entered_by) == (None, None)
    assert again.to_enter
    # The page of the first refusal marks nothing any more.
    with pytest.raises(ConflictError, match="Open it again"):
        enter(operator, first)
    withdraw(operator)
    assert lines(local("2027-01-20 12:00")) == []
    with pytest.raises(ConflictError, match="Open it again"):
        enter(operator, again)


def test_a_refusal_seen_in_the_register_stops_the_address_at_every_firm(operator: User) -> None:
    tenant = Tenant.objects.create(name="İkinci")
    other = Firm(tenant.name, tenant.pk)
    entry = operations.NewContact(address=ADDRESS, domain_confirmed=True)
    operations.add_contact(Platform(operator), other, entry)
    submission = draft(operator, other)
    sent = plan(operator, draft(operator, other), NOON)[0]
    queue.send_outreach_mail(sent.pk, LEAVES)
    waiting = plan(operator, draft(operator, FIRM), NOON)[0]

    seen_there(operator, " INFO@gol.example ")
    queue.send_outreach_mail(waiting.pk, LEAVES)
    waiting.refresh_from_db()
    assert (waiting.status, waiting.held_back) == ("draft", HeldBack.REFUSED)
    with pytest.raises(DomainError, match="does not want our emails"):
        plan(operator, submission, NOON)
    assert list(companies_that_said_no()) == [tenant]
    # İYS holds it already.
    assert lines(local("2027-01-20 12:00")) == []
    with pytest.raises(ConflictError):
        enter(operator, MailRefusal.objects.get())

    withdraw(operator)
    assert not refused(ADDRESS)
    seen_there(operator)
    assert refused(ADDRESS)


def test_a_refusal_seen_there_and_a_transmission_take_turns(operator: User) -> None:
    row = plan(operator, draft(operator, FIRM), NOON)[0]
    behind_open_transaction(
        lambda: seen_there(operator),
        lambda: queue.send_outreach_mail(row.pk, LEAVES),
        expect_waiter="blocks",
    )
    assert Mailbox.sent == []


def test_the_list_says_how_each_refusal_came_and_takes_its_mark(
    console: Client, operator: User, at: At
) -> None:
    page = url("email_refusals")
    seen_there(operator, "eski@gol.example")
    row = sent_mail(operator)
    told = {"outcome": "no_more_mail", "refused_by": "reply"}
    assert console.post(url("email", row.pk), told).status_code == 302
    refusal = MailRefusal.objects.get(source=RefusalSource.REPLY)

    listed = text(console.get(page, headers=TURKISH))
    assert "24 Ara 2026 · e-postayı yanıtlayarak" in listed  # noqa: RUF001 -- Turkish copy.
    assert "İYS’ye son giriş günü: 29 Aralık 2026." in listed  # noqa: RUF001 -- Turkish copy.
    # What waits for an entry stands first, and only that has the button.
    assert listed.index(ADDRESS) < listed.index("eski@gol.example")
    assert listed.count("İYS’ye girdim") == 1  # noqa: RUF001 -- Turkish copy.

    mark = url("email_refusal_entered", refusal.pk)
    assert console.post(mark, {"refused_at": "soon"}).status_code == 404
    shown = {"refused_at": refusal.refused_at.isoformat()}
    entered = text(console.post(mark, shown, follow=True, headers=TURKISH))
    assert "İYS’ye girildi: 24 Ara 2026" in entered  # noqa: RUF001 -- Turkish copy.
    assert "İYS’ye girdim" not in entered  # noqa: RUF001 -- Turkish copy.


@pytest.mark.parametrize(
    ("source", "said"),
    [
        (RefusalSource.LINK, "e-postadaki bağlantıyla"),  # noqa: RUF001 -- Turkish copy.
        (RefusalSource.PHONE, "telefonla"),
        (RefusalSource.TOLD, "size söyledi"),
    ],
)
def test_the_other_ways_of_a_refusal(
    console: Client, operator: User, source: RefusalSource, said: str
) -> None:
    row = sent_mail(operator)
    if source == RefusalSource.LINK:
        press_the_link(LEAVES)
    else:
        outcome = operations.OutreachOutcome.NO_MORE_MAIL
        operations.record_outcome(Platform(operator), row.pk, outcome, "", refused_by=source)
    assert said in text(console.get(url("email_refusals"), headers=TURKISH))


def test_the_operator_adds_an_address_that_refused_in_the_register(console: Client) -> None:
    page = url("email_refusals")
    entry = {"address": ADDRESS, "refused_on": "2026-12-22", "note": "Göl GES"}
    coming = text(console.post(page, entry | {"refused_on": "2026-12-25"}), 400)
    assert "This day has not come yet." in coming
    assert not MailRefusal.objects.exists()
    saved = text(console.post(page, entry, follow=True, headers=TURKISH))
    assert "22 Ara 2026 · İYS’de ret vermiş · Göl GES" in saved  # noqa: RUF001 -- Turkish copy.
    assert "zaten bu listede" in text(console.post(page, entry, headers=TURKISH), 400)
    assert MailRefusal.objects.count() == 1


def test_the_warnings_lead_to_the_refusals() -> None:
    line = WaitingLine(Task.REGISTER, TODAY, "Enter")
    assert WaitingRow(line).page == url("email_refusals")
    assert presented(LATE, 1).action_url == url("email_refusals")


@pytest.mark.parametrize(
    ("number", "printed"),
    [
        ("1234567890", "VKN 1234567890"),
        ("0123456789012345", "MERSİS No 0123456789012345"),
        ("Örnek VD 123", "Örnek VD 123"),
        ("", ""),
    ],
)
def test_a_mail_names_the_firm_that_writes(operator: User, number: str, printed: str) -> None:
    details = operations.Signature("Deniz", "0500", "Örnek Mah. No: 1", "Örnek Ltd.", number)
    operations.save_sender(Platform(operator), details)
    mail = OutreachMail.objects.get(submission=draft(operator, FIRM))
    composed = compose(mail, SenderDetails.objects.get())
    line = " · ".join(part for part in ("Örnek Ltd.", "Örnek Mah. No: 1", printed) if part)
    assert f"{line}\n" in composed.text
    assert f"{line}<br>" in composed.html
