from datetime import date, timedelta
from html import unescape
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from django.contrib.auth.models import User
from django.core.mail import EmailMultiAlternatives
from django.test import Client, override_settings
from django.urls import reverse
from django.utils import timezone

from pyracast.accounts.authorization import Platform
from pyracast.outreach import operations, queue
from pyracast.outreach.composition import compose
from pyracast.outreach.models import (
    Contact,
    MailRefusal,
    OutreachMail,
    RegisterEvent,
    SenderDetails,
)
from pyracast.outreach.people import Firm
from pyracast.outreach.refusals import refuse_by_link
from pyracast.outreach.waiting import Task, WaitingLine
from pyracast.platform_admin.health import presented
from pyracast.platform_admin.waiting_rows import WaitingRow
from tests.support.api import verified_admin
from tests.support.outreach import (
    CONNECTED,
    NOON,
    Mailbox,
    draft,
    local,
    plan,
    sender,
    token_of,
)
from tests.support.passkeys import PasskeyDevice
from tests.support.step_up import with_proof

pytestmark = pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])
LEAVES = NOON + timedelta(minutes=5)
FIRM = Firm("Göl")
ADDRESS = "info@gol.example"
TURKISH = {"accept-language": "tr"}


@pytest.fixture(autouse=True)
def clock(monkeypatch: pytest.MonkeyPatch) -> None:
    Mailbox.reset()
    monkeypatch.setattr(timezone, "now", lambda: NOON)


@pytest.fixture
def operator() -> User:
    _client, user = verified_admin()
    User.objects.filter(pk=user.pk).update(email="deniz@operator.example")
    user.refresh_from_db()
    sender(user)
    return user


@pytest.fixture
def console(operator: User) -> Client:
    client = Client()
    client.force_login(operator)
    factor = PasskeyDevice().seed(operator, "Phone")
    with_proof(client, operator, "mfa", age=0, reauthenticated=True, type=factor.type, id=factor.pk)
    return client


@pytest.fixture
def contact(operator: User) -> Contact:
    entry = operations.NewContact(address=ADDRESS)
    return operations.add_contact(Platform(operator), FIRM, entry)


def url(name: str, *args: object) -> str:
    return reverse(f"admin:workspace_{name}", args=args)


def text(response: Any, status: int = 200) -> str:
    assert response.status_code == status, response.content[:400]
    return " ".join(unescape(response.content.decode()).split())


def register(client: Client, day: str = "2026-12-01") -> Any:
    return client.post(url("email_register"), {"registered_on": day}, follow=True)


def look(client: Client, submission: UUID) -> Any:
    return client.get(url("email_look", submission), headers=TURKISH)


def press(client: Client, event: str, **data: object) -> Any:
    newest = RegisterEvent.objects.order_by("-pk").first()
    form = {"address": ADDRESS, "event": event, "seen": newest.pk if newest else 0}
    return client.post(url("email_register_event"), form | data, follow=True, headers=TURKISH)


def test_the_sender_page_connects_the_register(console: Client) -> None:
    page = url("email_sender")
    assert "İYS bağlı değil." in text(console.get(page, headers=TURKISH))  # noqa: RUF001 -- Turkish copy.
    assert "Saved." in text(register(console))
    connected = text(console.get(page, headers=TURKISH))
    assert "İYS bağlı değil." not in connected  # noqa: RUF001 -- Turkish copy.
    assert 'value="2026-12-01"' in connected
    assert "This day has not come yet." in text(register(console, "2026-12-25"))
    assert "Enter a valid date." in text(register(console, "soon"))
    assert SenderDetails.objects.get().iys_registered_on == date(2026, 12, 1)


@override_settings(**CONNECTED)
def test_each_address_shows_its_state_and_what_can_be_done(
    console: Client, operator: User, contact: Contact, monkeypatch: pytest.MonkeyPatch
) -> None:
    submission = draft(operator, FIRM)
    assert "İYS" not in text(look(console, submission))
    register(console)

    absent = look(console, submission)
    assert "İYS’de yok" in text(absent)  # noqa: RUF001 -- Turkish copy.
    assert "Önce adresleri İYS’de kontrol edin." in text(absent)  # noqa: RUF001 -- Turkish copy.
    assert absent.context["unchecked"]
    assert 'value="entered"' in text(absent)
    assert 'value="refused_there"' not in text(absent)

    entered = press(console, "entered", draft=str(submission))
    assert entered.redirect_chain[-1][0] == url("email_look", submission)
    assert "İYS’de onaylı, kontrol 24 Aralık" in text(entered)  # noqa: RUF001 -- Turkish copy.
    assert not entered.context["unchecked"]
    assert 'value="still_open"' not in text(entered)

    monkeypatch.setattr(timezone, "now", lambda: local("2026-12-30 12:00"))
    stale = text(look(console, submission))
    assert "Son kontrol 24 Aralık: yeniden bakın" in stale  # noqa: RUF001 -- Turkish copy.
    assert 'value="still_open"' in stale
    refused = text(press(console, "refused_there", draft=str(submission)))
    assert "İYS’de ret vermiş" in refused  # noqa: RUF001 -- Turkish copy.
    assert 'value="still_open"' not in refused
    people = text(console.get(url("email_people"), {"name": FIRM.name}, headers=TURKISH))
    assert "Yazmamızı istemiyor" in people  # noqa: RUF001 -- Turkish copy.


@override_settings(**CONNECTED)
def test_a_draft_held_back_says_what_to_do(
    console: Client, operator: User, contact: Contact
) -> None:
    row = plan(operator, draft(operator, FIRM), NOON)[0]
    register(console)
    queue.send_outreach_mail(row.pk, LEAVES)
    page = text(look(console, row.submission))
    assert f"Gitmedi: önce adresi İYS’de kontrol edin. ({ADDRESS})" in page  # noqa: RUF001 -- Turkish copy.


def test_the_card_of_a_contact_leads_back_to_its_draft(
    console: Client, operator: User, contact: Contact
) -> None:
    register(console)
    submission = draft(operator, FIRM)
    card = url("email_contact", contact.pk)
    assert f'href="{card}?draft={submission}"' in text(look(console, submission))
    asked = {
        "name": "Ayşe Gök",
        "request": "Teklif istedi",
        "requested_on": "2026-12-21",
        "source": "web siteniz",
    }
    assert "Say when they asked." in text(console.post(card, asked | {"requested_on": ""}), 400)
    saved = console.post(f"{card}?draft={submission}", asked, follow=True)
    assert saved.redirect_chain[-1][0] == url("email_look", submission)
    assert saved.context["in_register"] == []
    kept = console.get(card, headers=TURKISH)
    assert "Bizden ne istediler?" in text(kept)
    assert 'value="2026-12-21"' in text(kept)

    firm_page = f"{url('email_firm')}?name=G%C3%B6l"
    assert console.post(card, asked)["Location"] == firm_page
    assert "Teklif istedi · 21.12.2026 · web siteniz" in text(console.get(firm_page))


@override_settings(**CONNECTED)
def test_a_sent_mail_says_why_we_wrote(console: Client, operator: User, contact: Contact) -> None:
    card = operations.ContactCard(source="web siteniz")
    operations.save_contact(Platform(operator), contact.pk, card)
    row = plan(operator, draft(operator, FIRM), NOON)[0]
    console.post(url("email_contact_deletion", contact.pk))
    page = text(console.get(url("email", row.pk), headers=TURKISH))
    assert "Yazma nedenimiz" in page
    assert "web siteniz" in page


@override_settings(**CONNECTED)
def test_a_refusal_is_entered_and_taken_back_on_one_page(
    console: Client, operator: User, contact: Contact
) -> None:
    register(console)
    press(console, "entered")
    row = plan(operator, draft(operator, FIRM), NOON)[0]
    queue.send_outreach_mail(row.pk, LEAVES)
    token = token_of(cast(EmailMultiAlternatives, Mailbox.sent[-1]))
    refuse_by_link(token, "", local("2026-12-31 18:00"))
    page = url("email_refusals")
    asked = text(console.get(page, headers=TURKISH))
    assert "İYS’ye son giriş günü: 6 Ocak 2027." in asked  # noqa: RUF001 -- Turkish copy.

    told = press(console, "refusal_told")
    assert told.redirect_chain[-1][0] == page
    assert "son giriş günü" not in text(told)
    assert "İYS’de ret vermiş · 24 Ara 2026" in text(told)  # noqa: RUF001 -- Turkish copy.

    refusal = MailRefusal.objects.get()
    withdrawal = {"refused_at": refusal.refused_at.isoformat(), "note": "Ali, 4 Ocak"}
    console.post(url("email_refusal_withdraw", refusal.pk), withdrawal)
    # Its note is offered again for İYS.
    assert 'name="note" value="Ali, 4 Ocak"' in text(console.get(page))
    assert "kimin ve ne zaman istediğini" in text(press(console, "entered"))
    again = text(press(console, "entered", note="Ali, 4 Ocak"))
    assert "İYS’de ret vermiş" not in again  # noqa: RUF001 -- Turkish copy.
    assert RegisterEvent.objects.count() == 3


def test_a_refusal_found_in_the_register_stands_on_the_list(
    console: Client, operator: User
) -> None:
    for event in ("entered", "refused_there"):
        press(console, event)
    listed = text(console.get(url("email_refusals"), headers=TURKISH))
    assert ADDRESS in listed
    assert "İYS’ye girdim" in listed  # noqa: RUF001 -- Turkish copy.
    assert "Yazmamızı istemeyenler" in text(console.get(url("emails"), headers=TURKISH))  # noqa: RUF001 -- Turkish copy.
    assert console.get(url("emails")).context["refusals"] == 1


def test_a_form_that_is_no_step_records_nothing(console: Client) -> None:
    broken = {"address": ADDRESS, "event": "deleted", "seen": "0", "draft": "x"}
    answer = console.post(url("email_register_event"), broken)
    assert answer["Location"] == url("email_refusals")
    gone = {"address": ADDRESS, "event": "still_open", "seen": "7", "draft": str(uuid4())}
    changed = console.post(url("email_register_event"), gone)
    assert changed["Location"] == url("email_look", gone["draft"])
    assert not RegisterEvent.objects.exists()


def test_the_warnings_lead_to_the_refusals() -> None:
    line = WaitingLine(Task.REGISTER, date(2026, 12, 31), "Enter")
    assert WaitingRow(line).page == url("email_refusals")
    assert presented("register_refusal_late", 1).action_url == url("email_refusals")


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
    operations.add_contact(Platform(operator), FIRM, operations.NewContact(address=ADDRESS))
    mail = OutreachMail.objects.get(submission=draft(operator, FIRM))
    composed = compose(mail, SenderDetails.objects.get())
    line = " · ".join(part for part in ("Örnek Ltd.", "Örnek Mah. No: 1", printed) if part)
    assert f"{line}\n" in composed.text
    assert f"{line}<br>" in composed.html
