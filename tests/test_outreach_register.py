import re
from collections.abc import Callable, Iterator
from datetime import date, datetime, timedelta
from html import unescape
from typing import Any, cast

import pytest
from django.contrib.admin.models import LogEntry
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
    Contact,
    HeldBack,
    MailRefusal,
    OutreachMail,
    OutreachOutcome,
    RefusalSource,
    SenderDetails,
)
from pyracast.outreach.people import Firm
from pyracast.outreach.refusals import refuse_by_link, refused
from pyracast.outreach.waiting import Task, WaitingLine, waiting_lines
from pyracast.platform_admin.health import presented
from pyracast.platform_admin.outreach import firm_query
from pyracast.platform_admin.waiting_rows import WaitingRow
from tests.support.concurrency import behind_open_transaction
from tests.support.delivery_health import alarm_count
from tests.support.outreach import (
    CONNECTED,
    NOON,
    Mailbox,
    add_contact,
    draft,
    firm_with_team,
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
    operations.enter_refusal(Platform(operator), refusal.pk, revision=refusal.revision)


def seen_there(operator: User, address: str = ADDRESS) -> None:
    operations.add_refusals(Platform(operator), [address], RefusalSource.REGISTER, NOON, "")


def withdraw(operator: User) -> None:
    refusal = MailRefusal.objects.get()
    operations.withdraw_refusal(
        Platform(operator), refusal.pk, "Telefon etti.", revision=refusal.revision
    )


def said_no(operator: User, source: RefusalSource, moment: datetime, note: str = "") -> None:
    operations.add_refusals(Platform(operator), [ADDRESS], source, moment, note)


def shown_in(page: str, action: str) -> dict[str, str]:
    """What the form of this action posts back unseen."""
    form = page[page.index(f'action="{action}"') :].partition("</form>")[0]
    hidden = re.findall(r'<input type="hidden" name="(\w+)" value="([^"]*)"', form)
    return {name: value for name, value in hidden if name != "csrfmiddlewaretoken"}


def audit(refusal: MailRefusal) -> list[str]:
    logged = LogEntry.objects.filter(
        content_type__model="mailrefusal", object_id=str(refusal.pk)
    ).order_by("pk")
    return list(logged.values_list("change_message", flat=True))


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


def test_a_page_of_an_older_refusal_never_touches_a_newer_one_of_the_same_minute(
    console: Client, operator: User
) -> None:
    said_no(operator, RefusalSource.PHONE, NOON)
    refusal = MailRefusal.objects.get()
    page = console.get(url("email_refusals")).content.decode()
    mark = url("email_refusal_entered", refusal.pk)
    end = url("email_refusal_withdraw", refusal.pk)
    entered, withdrawn = shown_in(page, mark), shown_in(page, end) | {"note": "Telefon etti."}
    withdraw(operator)
    said_no(operator, RefusalSource.PHONE, NOON)

    changed = "The refusal changed after you opened this page."
    assert changed in text(console.post(mark, entered, follow=True))
    assert changed in text(console.post(end, withdrawn), 400)
    refusal.refresh_from_db()
    assert refused(ADDRESS)
    assert refusal.to_enter


def test_the_earliest_no_that_stands_sets_the_last_day(operator: User, at: At) -> None:
    row = sent_mail(operator)
    refusal = press_the_link(local("2027-01-04 18:00"))
    at(local("2027-01-05 10:00"))
    now = local("2027-01-05 10:00")
    assert lines(now) == ["Enter 1 refusal in İYS by 7 January 2027"]
    opened = refusal.revision
    operations.record_outcome(
        Platform(operator),
        row.pk,
        OutreachOutcome.NO_MORE_MAIL,
        "",
        refused_by=RefusalSource.REPLY,
        refused_at=local("2026-12-25 09:30"),
    )
    assert lines(now) == ["Enter 1 refusal in İYS by 30 December 2026"]
    refusal.refresh_from_db()
    assert (refusal.source, refusal.refused_at) == ("reply", local("2026-12-25 09:30"))
    assert audit(refusal) == ["An earlier no than that of 2027-01-04 18:00 (link) is known."]
    # A page opened before names another day than İYS has to get.
    with pytest.raises(ConflictError, match="Open it again"):
        operations.enter_refusal(Platform(operator), refusal.pk, revision=opened)

    with pytest.raises(DomainError, match="already on this list"):
        said_no(operator, RefusalSource.PHONE, local("2026-12-28 12:00"))
    said_no(operator, RefusalSource.PHONE, local("2026-12-24 12:00"), "Santral")
    refusal.refresh_from_db()
    assert (refusal.source, refusal.note) == ("phone", "Santral")
    assert refusal.recipient == row.recipients.get()
    # The day that İYS got stays.
    enter(operator, refusal)
    with pytest.raises(DomainError, match="already on this list"):
        said_no(operator, RefusalSource.PHONE, local("2026-12-23 12:00"))


def test_a_withdrawal_logs_the_refusal_it_ends(operator: User) -> None:
    sent_mail(operator)
    press_the_link(LEAVES)
    withdraw(operator)
    refusal = MailRefusal.objects.get()
    assert audit(refusal) == ["Withdrew the refusal of 2026-12-24 13:57 (link): Telefon etti."]


def test_an_entry_is_due_after_the_religious_holidays(operator: User) -> None:
    said_no(operator, RefusalSource.PHONE, local("2026-05-26 11:00"))
    assert lines(local("2026-06-03 12:00"))[0] == "Enter 1 refusal in İYS by 3 June 2026"
    assert alarm_count(LATE, local("2026-06-03 12:00")) == 0
    assert alarm_count(LATE, local("2026-06-04 00:01")) == 1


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
    told = {
        "outcome": "no_more_mail",
        "refused_by": "reply",
        "refused_at": "2026-12-23T18:40",
    }
    assert console.post(url("email", row.pk), told).status_code == 302
    refusal = MailRefusal.objects.get(source=RefusalSource.REPLY)
    assert refusal.refused_at == local("2026-12-23 18:40")

    listed = text(console.get(page, headers=TURKISH))
    assert "Göl Örnek · 23 Ara 2026 18:40 · yanıt" in listed  # noqa: RUF001 -- Turkish copy.
    assert "E-posta · Tacir · Ret · 23.12.2026 18:40" in listed
    assert "Son gün 28 Aralık Pazartesi" in listed  # noqa: RUF001 -- Turkish copy.
    assert f'value="{ADDRESS}"' in listed  # What the button copies.
    # What waits for an entry stands first, and only that has the button and the line for İYS.
    assert listed.index(ADDRESS) < listed.index("eski@gol.example")
    assert listed.count("İYS’ye girdim") == 1  # noqa: RUF001 -- Turkish copy.
    assert listed.count("Tacir · Ret") == 1

    at(local("2026-12-29 09:00"))
    assert "Son gün 28 Aralık idi" in text(  # noqa: RUF001 -- Turkish copy.
        console.get(page, headers=TURKISH)
    )
    mark = url("email_refusal_entered", refusal.pk)
    assert console.post(mark, {"revision": "first"}).status_code == 404
    shown = {"revision": refusal.revision}
    entered = text(console.post(mark, shown, follow=True, headers=TURKISH))
    who = operator.get_full_name() or operator.email
    assert f"İYS’ye girildi: 29 Ara 2026 09:00, {who}" in entered  # noqa: RUF001 -- Turkish copy.
    assert "Tamamlananlar: 2" in entered
    assert "Girilecek ret yok." in entered


def test_the_refusal_with_the_nearest_last_day_stands_first(
    console: Client, operator: User
) -> None:
    for address, day in (("yeni@gol.example", 23), ("eski@gol.example", 21)):
        asked = local(f"2026-12-{day} 10:00")
        operations.add_refusals(Platform(operator), [address], RefusalSource.PHONE, asked, "")
    listed = text(console.get(url("email_refusals")))
    assert listed.index("eski@gol.example") < listed.index("yeni@gol.example")


@pytest.mark.parametrize(
    ("source", "said"),
    [
        (RefusalSource.LINK, "· düğme"),
        (RefusalSource.TYPED, "düğme, adresi elle yazdı"),  # noqa: RUF001 -- Turkish copy.
        (RefusalSource.PHONE, "· telefon"),
        (RefusalSource.TOLD, "size söyledi"),
    ],
)
def test_the_other_ways_of_a_refusal(
    console: Client, operator: User, source: RefusalSource, said: str
) -> None:
    row = sent_mail(operator)
    if source == RefusalSource.LINK:
        press_the_link(LEAVES)
    elif source == RefusalSource.TYPED:
        refuse_by_link(token_of(cast(EmailMultiAlternatives, Mailbox.sent[-1])), ADDRESS, LEAVES)
    else:
        outcome = OutreachOutcome.NO_MORE_MAIL
        operations.record_outcome(Platform(operator), row.pk, outcome, "", refused_by=source)
    assert MailRefusal.objects.get().source == source
    assert said in text(console.get(url("email_refusals"), headers=TURKISH))


def test_the_operator_adds_a_refusal_that_answers_no_mail(console: Client) -> None:
    page = url("email_refusals")
    entry = {
        "address": " Info@Gol.example",
        "source": "register",
        "refused_at": "2026-12-22T16:05",
        "note": "Göl GES",
    }
    coming = text(console.post(page, entry | {"refused_at": "2026-12-25T10:00"}), 400)
    assert "This time has not come yet." in coming
    assert not MailRefusal.objects.exists()
    saved = text(console.post(page, entry, follow=True, headers=TURKISH))
    assert "Göl Örnek · 22 Ara 2026 16:05 · İYS · Göl GES" in saved
    assert "Girilecek ret yok." in saved
    assert "zaten bu listede" in text(console.post(page, entry, headers=TURKISH), 400)
    assert MailRefusal.objects.get().address == ADDRESS


def test_a_firm_that_wants_no_mail_is_refused_in_one_step(
    console: Client, operator: User, at: At
) -> None:
    firm, ayse = firm_with_team()
    add_contact(operator, firm, "santral@firma.example")
    sent_mail_to_firm = plan(operator, draft(operator, firm), NOON)[0]
    queue.send_outreach_mail(sent_mail_to_firm.pk, LEAVES)
    Contact.objects.get(address="santral@firma.example").delete()  # Written to before.
    assert Tenant.objects.filter(name=firm.name).exists()

    firm_page = text(console.get(url("email_firm") + f"?{firm_query(firm)}"))
    page = url("email_refusals") + f"?{firm_query(firm)}"
    assert page in firm_page
    form = console.get(page).context["add_form"]
    assert sorted(form["addresses"].initial) == sorted([ayse.email, "santral@firma.example"])
    entry = {
        "addresses": form["addresses"].initial,
        "source": "phone",
        "refused_at": "2026-12-24T09:00",
    }
    at(LEAVES)
    assert console.post(page, entry).status_code == 302
    assert set(MailRefusal.objects.values_list("address", "firm_name", "source")) == {
        (ayse.email, firm.name, "phone"),
        ("santral@firma.example", firm.name, "phone"),
    }
    assert list(companies_that_said_no()) == [Tenant.objects.get(pk=firm.tenant_id or 0)]
    with pytest.raises(DomainError):
        draft(operator, firm)


def test_a_refusal_typed_by_hand_names_the_firm_we_know_the_address_from(operator: User) -> None:
    firm, ayse = firm_with_team()
    tenant = Tenant.objects.create(name="Kişisi olan")
    add_contact(operator, Firm(tenant.name, tenant.pk), "kisi@olan.example")
    for address in (ayse.email, "kisi@olan.example", ADDRESS, "kimse@yok.example"):
        operations.add_refusals(Platform(operator), [address], RefusalSource.PHONE, NOON, "")
    assert list(MailRefusal.objects.order_by("pk").values_list("firm_name", flat=True)) == [
        firm.name,
        tenant.name,
        FIRM.name,
        "",
    ]
    # Neither firm got a mail; the refusal of its people counts all the same.
    assert set(companies_that_said_no()) == {Tenant.objects.get(pk=firm.tenant_id or 0), tenant}


def test_a_refusal_outlives_the_contact_the_firm_and_the_workspace(
    console: Client, operator: User
) -> None:
    firm, ayse = firm_with_team("Kapanan Enerji")
    add_contact(operator, firm, "santral@firma.example")
    row = plan(operator, draft(operator, firm), NOON)[0]
    queue.send_outreach_mail(row.pk, LEAVES)
    operations.record_outcome(
        Platform(operator), row.pk, OutreachOutcome.NO_MORE_MAIL, "", refused_by=RefusalSource.PHONE
    )
    seen_there(operator)
    Contact.objects.all().delete()
    Tenant.objects.all().delete()
    ayse.delete()
    assert all(map(refused, (ADDRESS, "santral@firma.example", ayse.email)))
    listed = text(console.get(url("email_refusals")))
    assert listed.count("Kapanan Enerji") == 2
    assert ayse.email in listed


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
