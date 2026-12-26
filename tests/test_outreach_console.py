from datetime import timedelta
from html import unescape
from typing import Any
from uuid import uuid4

import pytest
from allauth.mfa.models import Authenticator
from django.contrib.auth.models import User
from django.core import mail
from django.test import Client, override_settings
from django.urls import reverse
from django.utils import timezone

from pyracast.accounts.models import SupportVisit
from pyracast.accounts.security import CONSOLE_PROOF
from pyracast.outreach import operations, queue
from pyracast.outreach.models import (
    Contact,
    ContactReason,
    MailRefusal,
    OutreachMail,
    OutreachOutcome,
    SenderDetails,
)
from pyracast.outreach.people import Firm, team
from tests.support.api import verified_admin
from tests.support.outreach import (
    CONNECTED,
    NOON,
    Mailbox,
    add_contact,
    firm_with_team,
    own_text,
    sender,
)
from tests.support.passkeys import PasskeyDevice
from tests.support.step_up import with_proof

pytestmark = pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])
LEAVES = NOON + timedelta(minutes=5)
TURKISH = {"accept-language": "tr"}


@pytest.fixture(autouse=True)
def clock(monkeypatch: pytest.MonkeyPatch) -> None:
    Mailbox.reset()
    monkeypatch.setattr(timezone, "now", lambda: NOON)


@pytest.fixture
def console() -> Client:
    client, user = verified_admin()
    User.objects.filter(pk=user.pk).update(email="deniz@operator.example")
    prove(client, PasskeyDevice().seed(user, "Phone"))
    return client


def prove(client: Client, factor: Authenticator, *, age: float = 0) -> None:
    with_proof(
        client, factor.user, "mfa", age=age, reauthenticated=True, type=factor.type, id=factor.pk
    )


def url(name: str, *args: object) -> str:
    return reverse(f"admin:workspace_{name}", args=args)


def text(response: Any, status: int = 200) -> str:
    assert response.status_code == status, response.content[:400]
    return unescape(response.content.decode())


def write(client: Client, firm: Firm, message: str = "Merhaba,\n\nDeneme için.") -> str:
    page = f"{url('email_text')}?firm={firm.tenant_id}&to={team(firm)[0].key}"
    form = own_text(client, page, subject="Örnek GES: deneme", message=message)
    response = client.post(page, form)
    assert response.status_code == 302, response.content
    return str(form["submission"])


def press(client: Client, submission: str, **data: str) -> Any:
    page = client.get(url("email_look", submission))
    return client.post(
        url("email_look", submission),
        {"seen": page.context["seen"], "when": "soon"} | data,
        follow=True,
    )


@override_settings(**CONNECTED)
def test_an_email_goes_from_the_search_to_its_answer(console: Client) -> None:
    firm, user = firm_with_team()
    assert "Önce gönderen" not in text(console.get(url("emails"), headers=TURKISH))
    assert "İlk e-postadan önce" in text(console.get(url("emails"), headers=TURKISH))
    details = {"name": "Deniz Örnek", "phone": "0500 000 00 00", "address": "Örnek Mah. No: 1"}
    console.post(url("email_sender"), details)
    assert SenderDetails.objects.get().address == details["address"]

    people = url("email_people")
    found = text(console.get(people, {"q": "örnek en"}, headers=TURKISH))
    assert f'href="?firm={firm.tenant_id}"' in found
    chosen = text(console.get(people, {"firm": str(firm.tenant_id)}, headers=TURKISH))
    assert "Kime?" in chosen
    assert user.email in chosen
    writing = text(
        console.get(
            url("email_text"),
            {"firm": str(firm.tenant_id), "to": f"member-{user.pk}"},
            headers=TURKISH,
        )
    )
    assert "Ne gönderelim?" in writing
    submission = write(console, firm)

    look = text(console.get(url("email_look", submission), headers=TURKISH))
    assert "Bugün 13:57" in look
    assert "Yarın 10:00" in look  # noqa: RUF001 -- Turkish copy.
    assert "Gönder: Ayşe" in look
    planned = press(console, submission, **{})
    row = OutreachMail.objects.get()
    assert row.status == "planned"
    assert "Leaves today 13:57." in text(planned)
    assert "Gidiş: bugün 13:57." in text(console.get(url("email", row.pk), headers=TURKISH))
    assert "Gidecekler" in text(console.get(url("emails"), headers=TURKISH))

    queue.send_outreach_mail(row.pk, LEAVES)
    assert len(Mailbox.sent) == 1
    console.post(url("email", row.pk), {"outcome": "answered", "note": "Yarın arayacak"})  # noqa: RUF001 -- Turkish copy.
    assert "Son 90 gün: 1 e-posta, 1 yanıt" in text(console.get(url("emails"), headers=TURKISH))  # noqa: RUF001 -- Turkish copy.
    assert "Yanıt geldi" in text(console.get(url("emails_sent"), headers=TURKISH))  # noqa: RUF001 -- Turkish copy.
    assert "Örnek GES: deneme" in text(
        console.get(url("email_firm"), {"firm": str(firm.tenant_id)}, headers=TURKISH)
    )


@override_settings(**CONNECTED)
def test_the_same_page_pressed_twice_sends_one_mail(console: Client) -> None:
    firm, _user = firm_with_team()
    sender(_operator())
    submission = write(console, firm)
    page = console.get(url("email_look", submission))
    form = {"seen": page.context["seen"], "when": "soon"}
    console.post(url("email_look", submission), form)
    again = console.post(url("email_look", submission), form, follow=True)
    assert "nothing is sent twice" in text(again)
    assert OutreachMail.objects.count() == 1

    row = OutreachMail.objects.get()
    stopped = console.post(url("emails_stop"), {"mail": row.pk}, follow=True)
    assert "waits as a draft" in text(stopped)
    stale = console.post(url("email_look", submission), form)
    assert "Look at it again" in text(stale, 400)
    row.refresh_from_db()
    assert row.status == "draft"


def _operator() -> User:
    return User.objects.get(is_superuser=True)


@override_settings(**CONNECTED)
def test_a_stop_that_comes_too_late_says_so(console: Client) -> None:
    firm, _user = firm_with_team()
    sender(_operator())
    submission = write(console, firm)
    press(console, submission)
    row = OutreachMail.objects.get()
    queue.send_outreach_mail(row.pk, LEAVES)
    answer = console.post(url("emails_stop"), {"mail": row.pk}, follow=True)
    assert "had already left" in text(answer)


@override_settings(**CONNECTED)
def test_an_old_page_deletes_no_mail_that_leaves(console: Client) -> None:
    firm, _user = firm_with_team()
    sender(_operator())
    submission = write(console, firm)
    press(console, submission)
    row = OutreachMail.objects.get()

    def delete() -> str:
        response = console.post(
            url("email_draft_deletion", submission), follow=True, headers=TURKISH
        )
        # The page where it can be stopped.
        assert response.redirect_chain[0][0] == url("email", row.pk)
        return text(response)

    page = delete()
    assert "Silinmedi" in page
    assert "Taslak silindi" not in page
    assert "13:57" in page
    assert url("emails_stop") in page
    assert OutreachMail.objects.filter(status="planned").count() == 1
    queue.send_outreach_mail(row.pk, LEAVES)
    page = delete()
    assert "Silinmedi" in page
    # Nothing is left of a draft that is already gone.
    OutreachMail.objects.all().delete()
    gone = console.post(url("email_draft_deletion", submission), follow=True, headers=TURKISH)
    assert gone.redirect_chain[0][0] == url("emails")


def test_without_the_mailbox_the_page_offers_no_send(console: Client) -> None:
    firm, _user = firm_with_team()
    sender(_operator())
    submission = write(console, firm)
    page = text(console.get(url("email_look", submission), headers=TURKISH))
    assert "Posta kutusu bağlı değil. E-posta hazırlanır ama gitmez." in page  # noqa: RUF001 -- Turkish copy.
    assert 'name="when"' not in page
    refused = console.post(
        url("email_look", submission),
        {"seen": console.get(url("email_look", submission)).context["seen"], "when": "soon"},
    )
    assert "not connected" in text(refused, 400)
    assert OutreachMail.objects.get().status == "draft"
    assert mail.outbox == []


@override_settings(**CONNECTED)
def test_a_copy_goes_to_the_writer_first(console: Client) -> None:
    firm, _user = firm_with_team()
    sender(_operator())
    submission = write(console, firm)
    page = press(console, submission, action="copy")
    assert "The copy goes to deniz@operator.example." in text(page)
    copy = OutreachMail.objects.exclude(copy_of=None).get()
    queue.send_outreach_mail(copy.pk, NOON)
    assert Mailbox.sent[0].to == ["deniz@operator.example"]
    assert console.get(url("email", copy.pk)).status_code == 404


def test_the_preview_is_the_mail_alone_with_dead_links(console: Client) -> None:
    firm, _user = firm_with_team()
    sender(_operator())
    submission = write(console, firm, "Merhaba,\n\n<script>alert(1)</script>")
    page = console.get(url("email_draft_preview", submission))
    policy = page.headers["Content-Security-Policy"]
    assert "default-src 'none'" in policy
    assert "script-src" not in policy
    assert page.headers["X-Frame-Options"] == "SAMEORIGIN"
    body = page.content.decode()
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in body
    assert "href=" not in body
    # Every other page keeps the console's own policy.
    look = console.get(url("email_look", submission))
    assert "script-src" in look.headers["Content-Security-Policy"]


@pytest.mark.parametrize(
    ("subject", "message", "answer"),
    [
        ("Sizden %40 az", "Merhaba,\n\nDeneme.", "“%40”"),
        ("Deneme", "Merhaba,\n\nHata 4 MWh.", "“4 MWh”"),
        ("Deneme", "Merhaba,", "Yazınızı yazın."),  # noqa: RUF001 -- Turkish copy.
    ],
)
def test_a_refused_text_stays_on_the_page(
    console: Client, subject: str, message: str, answer: str
) -> None:
    firm, user = firm_with_team()
    page = console.post(
        f"{url('email_text')}?firm={firm.tenant_id}&to=member-{user.pk}",
        {"submission": str(uuid4()), "subject": subject, "message": message},
        headers=TURKISH,
    )
    assert answer in text(page, 400)
    assert subject in text(page, 400)
    assert not OutreachMail.objects.exists()


def test_a_line_break_never_reaches_a_header(console: Client) -> None:
    firm, user = firm_with_team()
    page = f"{url('email_text')}?firm={firm.tenant_id}&to=member-{user.pk}"
    subject = "Deneme\r\nBcc: baska@firma.example"
    form = own_text(console, page, subject=subject, message="Merhaba,\n\nDeneme.")
    console.post(page, form)
    assert OutreachMail.objects.get().subject == "Deneme Bcc: baska@firma.example"
    console.post(
        url("email_sender"),
        {"name": "Deniz\nBcc: x@y.example", "phone": "0500", "address": "Örnek Mah."},
    )
    assert "\n" not in SenderDetails.objects.get().name


def test_a_person_outside_the_team(console: Client) -> None:
    firm, _user = firm_with_team()
    page = f"{url('email_people')}?firm={firm.tenant_id}"
    base = {
        "company": f"0:firm:{firm.tenant_id}",
        "action": "add:0",
        "add_name-0": "Mehmet Demir",
        "add_address-0": "Mehmet@Baska.example",
    }
    refused = text(console.post(page, base, headers=TURKISH), 400)
    assert "Bu adres bu firmanın" in refused  # noqa: RUF001 -- Turkish copy.
    added = console.post(page, base | {"add_domain-0": "on"}, follow=True)
    assert "Mehmet Demir added." in text(added)
    contact = Contact.objects.get()
    assert contact.address == "mehmet@baska.example"

    console.post(url("email_contact_deletion", contact.pk))
    assert not Contact.objects.exists()


def test_a_general_address_is_checked_in_the_register(console: Client) -> None:
    from pyracast.accounts.authorization import Platform

    firm = Firm("Göl")
    contact = operations.add_contact(
        Platform(_operator()),
        firm,
        operations.NewContact(
            name="Santral", address="info@gol.example", reason=ContactReason.GENERAL_ADDRESS
        ),
    )
    page = f"{url('email_people')}?name=G%C3%B6l"
    assert "28.620" in text(console.get(page, headers=TURKISH))
    checked = console.post(url("email_contact_register", contact.pk), follow=True, headers=TURKISH)
    assert "28.620" not in text(checked)


@override_settings(**CONNECTED)
def test_an_answer_of_no_more_mail_joins_the_list(console: Client) -> None:
    firm, user = firm_with_team()
    sender(_operator())
    console.post(url("email_register"))
    submission = write(console, firm)
    press(console, submission)
    row = OutreachMail.objects.get()
    queue.send_outreach_mail(row.pk, LEAVES)
    console.post(url("email", row.pk), {"outcome": "no_more_mail", "note": ""})
    row.refresh_from_db()
    assert row.outcome == OutreachOutcome.NO_MORE_MAIL
    assert MailRefusal.objects.count() == 1
    page = text(console.get(url("email_refusals"), headers=TURKISH))
    assert user.email in page
    assert "İYS’ye son giriş günü: 29 Aralık 2026." in page  # noqa: RUF001 -- Turkish copy.
    refused = text(console.get(url("email_people"), {"firm": str(firm.tenant_id)}, headers=TURKISH))
    assert "Yazmamızı istemiyor" in refused  # noqa: RUF001 -- Turkish copy.
    assert "disabled" in refused


def test_a_member_cannot_open_the_emails(console: Client) -> None:
    firm, user = firm_with_team()
    write(console, firm)
    member = Client()
    member.force_login(user)
    assert member.get(url("emails")).status_code in {302, 403, 404}


def test_the_overview_lists_every_draft(console: Client) -> None:
    first, _u1 = firm_with_team("Örnek Enerji")
    second, _u2 = firm_with_team("Bozkır Enerji")  # noqa: RUF001 -- Turkish copy.
    query = (
        f"?firm={first.tenant_id}&to={team(first)[0].key}"
        f"&firm={second.tenant_id}&to={team(second)[0].key}"
    )
    page = url("email_text") + query
    form = own_text(console, page, subject="Deneme", message="Merhaba,\n\nDeneme.")
    console.post(page, form)
    submission = form["submission"]
    assert OutreachMail.objects.filter(submission=submission).count() == 2
    assert text(console.get(url("emails"), headers=TURKISH)).count(" · Taslak") == 2
    console.post(
        url("email_edit", submission),
        {"submission": submission, "subject": "Yeni", "message": "Merhaba,\n\nYeni."},
    )
    assert {row.subject for row in OutreachMail.objects.all()} == {"Yeni"}
    console.post(url("email_draft_deletion", submission))
    assert not OutreachMail.objects.exists()


@override_settings(**CONNECTED)
def test_several_firms_get_a_mail_each_and_all_can_be_stopped(console: Client) -> None:
    first, _u1 = firm_with_team("Örnek Enerji")
    second, _u2 = firm_with_team("Bozkır Enerji")  # noqa: RUF001 -- Turkish copy.
    sender(_operator())
    query = (
        f"?firm={first.tenant_id}&to={team(first)[0].key}"
        f"&firm={second.tenant_id}&to={team(second)[0].key}"
    )
    page = url("email_text") + query
    form = own_text(console, page, subject="Deneme", message="Merhaba,\n\nDeneme.")
    console.post(page, form)
    submission = form["submission"]
    page_body = text(console.get(url("email_look", submission), headers=TURKISH))
    assert "2 e-postayı gönder" in page_body  # noqa: RUF001 -- Turkish copy.
    listed = press(console, submission, when="workday")
    assert "Stop all" in text(listed)
    assert "tomorrow 10:00" in text(listed)
    mails = list(OutreachMail.objects.values_list("pk", flat=True))
    stopped = console.post(url("emails_stop"), {"mail": [*mails, "x"]}, follow=True)
    assert "Stop all" not in text(stopped)
    assert set(OutreachMail.objects.values_list("status", flat=True)) == {"draft"}
    # The page of a mail that waits as a draft is the page that sends it.
    assert "Look and send" in text(console.get(url("email", mails[0]), follow=True))


@override_settings(**CONNECTED)
def test_a_mail_for_after_the_weekend_names_its_day(
    console: Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    firm, _user = firm_with_team()
    sender(_operator())
    submission = write(console, firm)
    friday = NOON + timedelta(days=1)
    monkeypatch.setattr(timezone, "now", lambda: friday)
    page = text(console.get(url("email_look", submission), headers=TURKISH))
    assert "28 Aralık Pazartesi 10:00" in page  # noqa: RUF001 -- Turkish copy.
    assert page.count("28 Aralık Pazartesi") == 1  # noqa: RUF001 -- Turkish copy.


def test_an_address_without_its_company_or_mail_is_not_found(console: Client) -> None:
    firm, _user = firm_with_team()
    for path, query in (
        ("email_people", {"firm": "x"}),
        ("email_firm", {"name": ""}),
        ("email_firm", {}),
    ):
        assert console.get(url(path), query).status_code == 404
    missing = str(uuid4())
    for name in ("email_look", "email_edit", "email_draft_preview"):
        assert console.get(url(name, missing)).status_code == 404
    nobody = console.get(url("email_text"), {"firm": str(firm.tenant_id)}, follow=True)
    assert "Choose at least one recipient in To." in text(nobody)


@override_settings(**CONNECTED)
def test_a_text_can_be_changed_only_while_it_waits(console: Client) -> None:
    firm, _user = firm_with_team()
    sender(_operator())
    submission = write(console, firm, "Merhaba,\n\nEn iyi tahmini garanti ederiz.")
    look = text(console.get(url("email_look", submission)))
    assert "Check these words: En iyi, garanti." in look
    assert "garanti ederiz" in text(console.get(url("email_edit", submission)))
    press(console, submission)
    moved = console.get(url("email_edit", submission))
    row = OutreachMail.objects.get()
    assert moved.headers["Location"] == url("email", row.pk)
    # The page of the draft opened again leads to the mail and claims no second press.
    assert "nothing is sent twice" not in text(
        console.get(url("email_look", submission), follow=True)
    )


@override_settings(**CONNECTED)
def test_a_press_during_a_support_visit_says_why_nothing_happened(
    console: Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    firm, _user = firm_with_team()
    sender(_operator())
    submission = write(console, firm)
    press(console, submission)
    monkeypatch.setattr(operations, "has_live_support_visit", lambda _user: True)
    row = OutreachMail.objects.get()
    stopped = console.post(url("emails_stop"), {"mail": row.pk}, follow=True)
    assert "End the active support visit" in text(stopped)
    registered = console.post(url("email_register"), follow=True)
    assert "End the active support visit" in text(registered)
    deleted = console.post(url("email_draft_deletion", submission), follow=True)
    assert "End the active support visit" in text(deleted)
    assert "The draft was deleted." not in text(deleted)
    row.refresh_from_db()
    assert row.status == "planned"


def test_an_authenticator_code_opens_no_emails() -> None:
    client, _user = verified_admin()
    for path in (url("emails"), url("email_people")):
        assert "Emails open only with a passkey." in text(client.get(path), 403)
    details = {"name": "Deniz", "phone": "0500", "address": "Örnek Mah."}
    assert client.post(url("email_sender"), details).status_code == 403
    assert not SenderDetails.objects.exists()


@override_settings(**CONNECTED)
def test_emails_need_a_current_passkey_proof(console: Client) -> None:
    firm, _user = firm_with_team()
    operator = _operator()
    sender(operator)
    submission = write(console, firm)
    form = {"seen": console.get(url("email_look", submission)).context["seen"], "when": "soon"}
    passkey = Authenticator.objects.get(user=operator, type="webauthn")
    code = Authenticator.objects.get(user=operator, type="totp")
    client = Client()
    client.force_login(operator)
    prove(client, code)
    page = text(client.get(url("email_look", submission)), 403)
    assert 'data-passkey-action="confirm"' in page
    assert f'href="{reverse("admin:index")}"' in page
    prove(client, passkey, age=CONSOLE_PROOF.seconds())
    assert client.get(url("email_look", submission)).status_code == 403
    for action in ("", "copy"):
        refused = client.post(url("email_look", submission), form | {"action": action})
        assert refused.status_code == 403
        assert "X-Console-Confirmation" in refused.headers
    assert [row.status for row in OutreachMail.objects.all()] == ["draft"]


def test_a_support_visit_reads_no_emails(console: Client) -> None:
    firm, _user = firm_with_team()
    submission = write(console, firm)
    SupportVisit.objects.create(
        user=_operator(),
        tenant_id=firm.tenant_id or 0,
        workspace=firm.name,
        reason="Checking a screen",
        session_digest="a" * 64,
        started_at=NOON,
        ends_at=NOON + timedelta(minutes=30),
    )
    for path in (
        url("emails"),
        url("email_look", submission),
        url("email_draft_preview", submission),
    ):
        page = text(console.get(path, headers=TURKISH), 403)
        assert "açık destek ziyaretini bitirin" in page  # noqa: RUF001 -- Turkish copy.
        assert "Örnek GES" not in page


def test_a_form_that_wrote_to_one_company_writes_to_no_other(console: Client) -> None:
    firm, user = firm_with_team()
    submission = write(console, firm)
    page = f"{url('email_text')}?firm={firm.tenant_id}&to=member-{user.pk}"
    typed = {"submission": submission, "message": "Merhaba,\n\nBaşka."}
    # Back in the browser and forward again with another text.
    again = console.post(page, own_text(console, page, subject="Yeni konu", **typed))
    assert again.headers["Location"] == url("email_look", submission)
    other, other_user = firm_with_team("Göl Enerji")
    page = f"{url('email_text')}?firm={other.tenant_id}&to=member-{other_user.pk}"
    answer = console.post(page, own_text(console, page, subject="Deneme", **typed))
    assert "already wrote to other people" in text(answer, 400)
    row = OutreachMail.objects.get()
    assert (row.firm_name, row.subject) == ("Örnek Enerji", "Yeni konu")


@override_settings(**CONNECTED)
def test_the_copy_form_pressed_after_the_mail_left_the_drafts(
    console: Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    firm, _user = firm_with_team()
    sender(_operator())
    submission = write(console, firm)
    monkeypatch.setattr(operations, "send_copy", lambda *_arguments: None)
    assert "The copy goes to" not in text(press(console, submission, action="copy"))
    monkeypatch.setattr(operations, "plan_mails", lambda *_arguments: [])
    assert "nothing is sent twice" in text(press(console, submission))


def test_a_contact_of_a_company_without_a_workspace(console: Client) -> None:
    firm = Firm("Göl Örnek")
    add_contact(_operator(), firm, "info@gol.example")
    contact = Contact.objects.get()
    page = console.post(url("email_contact_deletion", contact.pk), follow=True)
    assert "The person was deleted." in text(page)
    assert "Göl Örnek" in text(page)
    assert "Nobody here yet." in text(page)
    assert "Göl Örnek" in text(console.get(url("email_people"), {"name": "Göl Örnek"}))


def test_a_sender_detail_takes_no_figure(console: Client) -> None:
    page = console.post(url("email_sender"), {"name": "%40 Deniz", "phone": "0500", "address": ""})
    assert "cannot be typed by hand" in text(page, 400)
    assert "The law asks for it" in text(page, 400)
    assert not SenderDetails.objects.exists()


def test_a_refused_mailbox_is_named_where_it_is_repaired(console: Client) -> None:
    sender(_operator())
    SenderDetails.objects.update(mailbox_refused_at=NOON)
    operations_page = text(console.get(reverse("admin:workspace_operations"), headers=TURKISH))
    assert "Firma e-postalarının kutusu kabul edilmiyor" in operations_page  # noqa: RUF001 -- Turkish copy.
    assert f'href="{url("email_sender")}"' in operations_page
    with override_settings(**CONNECTED):
        page = text(console.get(url("email_sender"), headers=TURKISH))
    assert "Google kabul etmedi" in page
