from collections.abc import Sequence
from datetime import datetime, timedelta
from html import unescape
from typing import Any
from urllib.parse import urlencode
from uuid import uuid4

import pytest
from django.contrib.auth.models import User
from django.test import Client, override_settings
from django.urls import reverse
from django.utils import timezone

from pyracast.accounts.authorization import Platform
from pyracast.accounts.models import Membership, Tenant, WorkspaceRole
from pyracast.errors import DomainError, ErrorCode
from pyracast.outreach import operations, queue, several_firms
from pyracast.outreach.comparisons import Compared
from pyracast.outreach.models import (
    Contact,
    ContactReason,
    HeldBack,
    OutreachKind,
    OutreachMail,
    OutreachRecipient,
    RecipientRole,
    RefusalSource,
)
from pyracast.outreach.operations import NewContact, When
from pyracast.outreach.people import Addressee, Firm, one_mail_each, picked_with_roles, team
from pyracast.outreach.refusals import record_recipient_refusals
from pyracast.outreach.shared_text import refuse_names_of_one
from pyracast.plants.models import Plant
from tests.support.api import verified_admin
from tests.support.offers import plant_of
from tests.support.outreach import (
    CONNECTED,
    NOON,
    Mailbox,
    add_contact,
    draft,
    firm_with_team,
    join,
    own_text,
    plan,
    platform_operator,
    seen,
    sender,
)
from tests.support.passkeys import PasskeyDevice
from tests.support.several_firms import ComparedFirms, figures, stopped_figures
from tests.support.step_up import with_proof

pytestmark = pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])
LEAVES = NOON + timedelta(minutes=5)
TURKISH = {"accept-language": "tr"}
OWN_TEXT = "Merhaba,\n\nOcak ayında yeni bir hizmet başlatıyoruz."  # noqa: RUF001 -- Turkish copy.


@pytest.fixture(autouse=True)
def clock(monkeypatch: pytest.MonkeyPatch) -> None:
    Mailbox.reset()
    monkeypatch.setattr(timezone, "now", lambda: NOON)


@pytest.fixture
def firms(monkeypatch: pytest.MonkeyPatch) -> ComparedFirms:
    return ComparedFirms.installed(monkeypatch)


@pytest.fixture
def console() -> Client:
    client, user = verified_admin()
    User.objects.filter(pk=user.pk).update(email="deniz@operator.example")
    factor = PasskeyDevice().seed(user, "Phone")
    with_proof(client, user, "mfa", age=0, reauthenticated=True, type=factor.type, id=factor.pk)
    sender(user)
    return client


def operator() -> User:
    return User.objects.get(is_superuser=True)


def url(name: str, *args: object) -> str:
    return reverse(f"admin:workspace_{name}", args=args)


def text(response: Any, status: int = 200) -> str:
    assert response.status_code == status, response.content[:400]
    return unescape(response.content.decode())


def whole_teams(firms: Sequence[Firm]) -> str:
    pairs = [
        pair
        for firm in firms
        for pair in [("firm", firm.tenant_id), *(("to", member.key) for member in team(firm))]
    ]
    return f"?{urlencode(pairs)}"


def answers(shown: Any) -> dict[str, object]:
    """The form as the page holds it."""
    initial = shown.context["form"].initial
    return {"submission": str(initial["submission"]), "seen": initial["seen"], "closing": "call"}


def refused_press(console: Client, page: str, data: dict[str, object]) -> Any:
    """Not followed by the test client, which would sort the address by its keys."""
    back = console.post(page, data, headers=TURKISH)
    assert back["Location"] == page
    return console.get(page, headers=TURKISH)


def compared(console: Client, chosen_firms: Sequence[Firm]) -> str:
    page = url("email_comparison") + whole_teams(chosen_firms)
    data = answers(console.get(page))
    response = console.post(page, data)
    assert response.status_code == 302, response.content
    return str(data["submission"])


def open_all(console: Client, submission: str) -> None:
    for mail in OutreachMail.objects.filter(submission=submission):
        assert console.get(url("email_draft", submission, mail.pk)).status_code == 200
        preview = console.get(url("email_one_preview", submission, mail.pk))
        assert mail.message.splitlines()[0] in text(preview)


def press(console: Client, submission: str, when: str = "soon") -> Any:
    page = console.get(url("email_look", submission))
    return console.post(
        url("email_look", submission), {"seen": page.context["seen"], "when": when}, follow=True
    )


def write_text(console: Client, chosen_firms: Sequence[Firm], message: str = OWN_TEXT) -> Any:
    page = url("email_text") + whole_teams(chosen_firms)
    data = own_text(console, page, language="tr", subject="Yeni hizmet", message=message)
    return console.post(page, data, headers=TURKISH)


def test_a_second_company_joins_the_same_page(console: Client) -> None:
    first, member = firm_with_team("Örnek Enerji")
    second, other = firm_with_team("Bozkır Örnek")  # noqa: RUF001 -- Turkish copy.
    query = {"firm": str(first.tenant_id), "to": f"member-{member.pk}"}
    page = text(console.get(url("email_people"), query | {"q": "bozk"}, headers=TURKISH))
    assert "Başka firma ekle" in page
    assert f'value="add_firm:firm:{second.tenant_id}"' in page
    assert "Bozkır Örnek</button>" in page  # noqa: RUF001 -- Turkish copy.
    unticked = f"?firm={first.tenant_id}&picked=1&q=bozk&firm={second.tenant_id}&picked=1&name="
    pressed = console.get(url("email_people") + unticked)
    assert [
        (group.firm, {o.person.key for o in group.team if o.checked})
        for group in pressed.context["groups"]
    ] == [(first, set()), (second, set())]
    assert "No company matches" not in text(pressed)
    nothing = console.get(url("email_people"), query | {"q": "yok"})
    assert "No company matches" in text(nothing)
    added = f"?{urlencode(query)}&firm={second.tenant_id}"
    both = console.get(url("email_people") + added)
    assert [group.firm for group in both.context["groups"]] == [first, second]
    assert f'value="member-{member.pk}" checked' in text(both)

    entry = {
        "action": "add:1",
        "company": [f"0:firm:{first.tenant_id}", f"1:firm:{second.tenant_id}"],
        "pick-0": [f"member-{member.pk}"],
        f"role-0-member-{member.pk}": "to",
        "add_address-1": "ali@yayla.example",
        "add_name-1": "Ali Tan",
        "add_domain-1": "on",
    }
    chosen_now = console.post(url("email_people") + added, entry)["Location"]
    contact = Contact.objects.get()
    assert contact.tenant_id == second.tenant_id
    assert [
        {o.person.key for o in (*group.team, *group.contacts) if o.checked}
        for group in console.get(chosen_now).context["groups"]
    ] == [{f"member-{member.pk}"}, {f"contact-{contact.pk}"}]
    # An offer still goes to one company only.
    text_page = console.get(
        chosen_now.replace(url("email_people"), url("email_text")), headers=TURKISH
    )
    assert "2 firma · Örnek Enerji, Bozkır Örnek" in text(text_page)  # noqa: RUF001 -- Turkish copy.
    assert next(k for k in text_page.context["kinds"] if k.label == "Teklif").address is None
    assert other.pk is not None


def test_refused_team_members_are_disabled_on_step_one(console: Client) -> None:
    firm, _member = firm_with_team("Örnek Enerji")
    _other_firm, colleague = firm_with_team("Yayla Örnek")
    tenant = Tenant.objects.get(pk=firm.tenant_id or 0)
    Membership.objects.create(tenant=tenant, user=colleague, role=WorkspaceRole.VIEWER)
    mail = OutreachMail.objects.get(submission=draft(operator(), firm))
    page = f"{url('email_people')}?firm={firm.tenant_id}"
    selectable = []
    for recipient in mail.recipients.order_by("pk"):
        record_recipient_refusals([recipient], RefusalSource.LINK, NOON)
        shown = console.get(page)
        selectable.append(any(not opt.person.refused for opt in shown.context["groups"][0].team))
    assert selectable == [True, False]


def test_the_register_check_keeps_the_other_companies(console: Client) -> None:
    first, member = firm_with_team("Örnek Enerji")
    contact = operations.add_contact(
        Platform(operator()),
        Firm("Yayla"),
        NewContact(
            name="Santral", address="info@yayla.example", reason=ContactReason.GENERAL_ADDRESS
        ),
    )
    query = f"firm={first.tenant_id}&to=member-{member.pk}&name=Yayla&to=contact-{contact.pk}"
    people = f"{url('email_people')}?{query}"
    check = f"{url('email_contact_register', contact.pk)}?{query}"
    assert f'action="{check}"' in text(console.get(people))
    assert console.post(check)["Location"] == people
    assert console.get(people).context["unchecked"] == []


def test_more_companies_than_a_day_can_take_are_no_page(console: Client) -> None:
    query = "&".join(f"name=Firma {index}" for index in range(operations.DAILY_MAILS + 1))
    assert console.get(f"{url('email_people')}?{query}").status_code == 404


def test_people_need_a_company(console: Client) -> None:
    too_long = f"{url('email_people')}?name={'x' * 121}&to=contact-1"
    assert console.get(too_long).context["groups"] == []
    entry = {"action": "add:0", "add_name-0": "Ali Tan", "add_address-0": "ali@yayla.example"}
    assert console.post(too_long, entry).status_code == 404
    assert not Contact.objects.exists()


@override_settings(**CONNECTED)
def test_each_company_gets_the_figures_of_its_own_plant(
    console: Client, firms: ComparedFirms
) -> None:
    first, _ayse = firms.add("Örnek Enerji", {"Büyük GES": "4", "Orta GES": "3", "Son GES": "2"})
    second, _other = firms.add("Bozkır Örnek")  # noqa: RUF001 -- Turkish copy.
    page = console.get(url("email_comparison") + whole_teams([first, second]))
    # A company that uses us gets its report also where nobody leads.
    assert [row["plant"].name for row in page.context["sendable"]] == [
        "Büyük GES",
        "Bozkır Örnek GES",  # noqa: RUF001 -- Turkish copy.
    ]
    submission = compared(console, [first, second])
    look = console.get(url("email_look", submission), headers=TURKISH)
    body = text(look)
    assert "2 e-posta gidecek" in body
    assert "Önce bütün e-postalara bakın: 2 kaldı." in body  # noqa: RUF001 -- Turkish copy.
    assert "Bozkır Örnek GES, Kasım 2026: hatamız %25 daha az" in body  # noqa: RUF001 -- Turkish copy.
    assert 'btn--primary" disabled' in body

    refused = press(console, submission)
    assert "Look at every email first: 2 left." in text(refused, 400)
    open_all(console, submission)
    assert "Bakıldı" in text(console.get(url("email_look", submission), headers=TURKISH))  # noqa: RUF001 -- Turkish copy.
    planned = text(press(console, submission))
    assert "Stop all" in planned
    gone = console.get(url("email_draft", submission, OutreachMail.objects.earliest("pk").pk))
    assert gone["Location"] == url("emails")
    for mail in OutreachMail.objects.order_by("pk"):
        assert mail.comparison is not None
        assert mail.comparison.belongs_to(mail.tenant_id)
        assert mail.text.startswith("Sayın Ayşe Gök,")  # noqa: RUF001 -- Turkish copy.
        assert mail.comparison.plant_name in mail.html
        queue.send_outreach_mail(mail.pk, LEAVES)
    assert [message.to for message in Mailbox.sent] == [
        [member.address] for firm in (first, second) for member in team(firm)
    ]


def test_a_stranger_is_offered_the_largest_plant_that_can_be_shown(
    firms: ComparedFirms, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(several_firms, "uses_us", lambda _firm: False)
    firm, _member = firms.add("Örnek Enerji", {"Büyük GES": "4", "Orta GES": "3", "Son GES": "2"})
    from tests.support.outreach import as_to

    people = {firm: as_to(team(firm))}

    def read(
        plant: str = "", reading_time: timedelta = several_firms.READING_TIME
    ) -> several_firms.FirmFigures:
        (found,) = several_firms.figures_of_each(
            people, several_firms.Span.MONTH, {firm: plant}, reading_time
        )
        return found

    found = read()
    assert found.plant is not None
    assert (found.plant.name, found.obstacle) == ("Orta GES", "")
    largest = read(plant=str(Plant.objects.get(name="Büyük GES").pk))
    assert "no clear difference" in largest.obstacle

    def refuse(_plant: Plant, _now: datetime) -> Compared:
        raise DomainError(ErrorCode.INVALID_REQUEST, "Try again.")

    monkeypatch.setattr(several_firms, "compare_plant", refuse)
    assert (read().obstacle, read().plant) == ("Try again.", None)
    assert "took too long" in read(reading_time=timedelta(0)).obstacle


def test_what_only_the_team_may_see_reaches_no_outsider(firms: ComparedFirms) -> None:
    firm, member = firms.add("Örnek Enerji")
    firms.private |= set(firms.by_plant)
    add_contact(platform_operator(), firm, "mehmet@baska.example")
    contact = f"contact-{Contact.objects.get().pk}"

    def reached(*keys: str) -> several_firms.FirmFigures:
        people = {
            firm: [
                item
                for item in picked_with_roles(firm, dict.fromkeys(keys, RecipientRole.TO))
                if not item.person.own and not item.person.refused
            ]
        }
        (found,) = several_firms.figures_of_each(people, several_firms.Span.MONTH, {})
        return found

    both = reached(contact, f"member-{member.pk}")
    assert ([item.person.address for item in both.addressees], both.obstacle) == (
        [member.email],
        "",
    )
    assert reached(f"member-{member.pk}").without_a_mail == ()
    outside = reached(contact)
    assert not outside.sendable
    for found in (both, outside):
        (left,) = found.without_a_mail
        assert (left.firm, left.people) == (firm.name, "Mehmet Demir")
        assert "not public" in left.reason


@override_settings(**CONNECTED)
def test_a_plant_that_lost_its_figures_is_named_with_its_reason(
    console: Client, firms: ComparedFirms, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(several_firms, "uses_us", lambda _firm: False)
    three = [firms.add(name)[0] for name in ("Örnek Enerji", "Bozkır Örnek", "Yayla Örnek")]  # noqa: RUF001 -- Turkish copy.
    typed = "&name=G%C3%B6l&to=contact-"
    add_contact(operator(), Firm("Göl"), "ali@gol.example")
    page = url("email_comparison") + whole_teams(three) + f"{typed}{Contact.objects.get().pk}"
    shown = console.get(page)
    assert [row.firm for row in shown.context["left"]] == ["Göl"]

    lost = Plant.objects.get(name="Yayla Örnek GES")
    firms.by_plant[lost.pk] = figures("4")
    again = refused_press(console, page, answers(shown))
    assert (
        "Artık gitmeyecek: Yayla Örnek, Ayşe Gök. Yayla Örnek GES, Kasım 2026: "  # noqa: RUF001 -- Turkish copy.
        "Bu dönemde belirgin bir fark yok." in text(again)
    )
    assert not OutreachMail.objects.exists()
    data = answers(console.get(page))
    console.post(page, data)
    assert OutreachMail.objects.count() == 2
    look = text(console.get(url("email_look", data["submission"])))
    assert "Yayla Örnek GES, November 2026: There is no clear difference in this period." in look
    assert "No plant of this company can be compared." in look


@override_settings(**CONNECTED)
def test_a_changed_mail_is_opened_again(console: Client, firms: ComparedFirms) -> None:
    three = [firms.add(name)[0] for name in ("Örnek Enerji", "Bozkır Örnek", "Yayla Örnek")]  # noqa: RUF001 -- Turkish copy.
    submission = compared(console, three)
    open_all(console, submission)
    first, second, third = OutreachMail.objects.order_by("pk")
    edit = {"submission": submission, "subject": "Yeni konu", "message": "Merhaba,\n\nYeni."}
    done = console.post(url("email_one_edit", submission, first.pk), edit)
    assert done["Location"] == url("email_draft", submission, first.pk)
    # The page for one shared text cannot give all of them the same one.
    whole = console.post(url("email_edit", submission), edit)
    assert whole["Location"] == url("email_look", submission)
    second.refresh_from_db()
    assert second.subject != "Yeni konu"
    look = console.get(url("email_look", submission))
    assert [row.opened for row in look.context["mails"]] == [False, True, True]
    assert "Look at every email first: 1 left." in text(press(console, submission), 400)

    # Left out one by one, the last mail is shown on the page that sends it.
    for mail in (first, third):
        console.post(url("email_one_deletion", submission, mail.pk))
    alone = console.get(url("email_look", submission))
    assert alone.context["texts_differ"] is False
    assert "Send: Ayşe Gök" in text(alone)
    one = console.get(url("email_draft", submission, second.pk))
    assert one["Location"] == url("email_look", submission)
    assert console.get(url("email_one_preview", submission, first.pk)).status_code == 404
    assert "Leaves today 13:57." in text(press(console, submission))


@override_settings(**CONNECTED)
def test_one_of_three_refuses_between_the_press_and_the_departure(console: Client) -> None:
    three = [firm_with_team(name)[0] for name in ("Örnek Enerji", "Bozkır Örnek", "Yayla Örnek")]  # noqa: RUF001 -- Turkish copy.
    submission = write_text(console, three)["Location"].split("/")[-2]
    look = text(console.get(url("email_look", submission)))
    assert all(member.address in look for firm in three for member in team(firm))
    assert "3 emails will leave" in look
    press(console, submission)
    mails = list(OutreachMail.objects.order_by("pk"))
    record_recipient_refusals(list(mails[1].recipients.all()), RefusalSource.LINK, NOON)
    for mail in mails:
        queue.send_outreach_mail(mail.pk, LEAVES)
    states = list(OutreachMail.objects.order_by("pk").values_list("status", "held_back"))
    assert states == [("sent", ""), ("draft", HeldBack.REFUSED), ("sent", "")]
    assert all(len(message.to) == 1 for message in Mailbox.sent)
    listed = text(console.get(url("emails"), headers=TURKISH))
    assert "Bozkır Örnek · Yeni hizmet" in listed  # noqa: RUF001 -- Turkish copy.
    assert "bu kişi yazmamızı istemiyor" in listed  # noqa: RUF001 -- Turkish copy.


@override_settings(**CONNECTED)
def test_stop_all_while_one_is_leaving(console: Client) -> None:
    three = [firm_with_team(name)[0] for name in ("Örnek Enerji", "Bozkır Örnek", "Yayla Örnek")]  # noqa: RUF001 -- Turkish copy.
    press(console, write_text(console, three)["Location"].split("/")[-2])
    first, *others = OutreachMail.objects.order_by("pk").values_list("pk", flat=True)
    pages: list[str] = []

    def stop_all() -> None:
        stopped = console.post(url("emails_stop"), {"mail": [first, *others]}, follow=True)
        pages.append(text(stopped))

    Mailbox.on_send = stop_all
    queue.send_outreach_mail(first, LEAVES)
    assert "2 emails stopped. They wait as drafts." in pages[0]
    assert "Too late" in pages[0]
    assert list(OutreachMail.objects.order_by("pk").values_list("status", flat=True)) == [
        "sent",
        "draft",
        "draft",
    ]


@override_settings(**CONNECTED)
def test_a_second_tab_takes_the_last_places(console: Client) -> None:
    six = [firm_with_team(f"Firma {index}")[0] for index in range(6)]
    submission = write_text(console, six)["Location"].split("/")[-2]
    page = console.get(url("email_look", submission))
    assert page.context["fits"] == ["soon", "workday"]
    other_ids: list[int] = []
    for index in range(6):
        full = Firm(f"Göl Örnek {index}")
        add_contact(operator(), full, f"kisi{index}@kiyi.example")
        other = draft(operator(), full)
        other_ids.extend(mail.pk for mail in plan(operator(), other, NOON))

    late = console.post(
        url("email_look", submission), {"seen": page.context["seen"], "when": "soon"}
    )
    assert "4 places are left" in text(late, 400)
    assert set(OutreachMail.objects.filter(submission=submission).values_list("status")) == {
        ("draft",)
    }
    again = console.get(url("email_look", submission))
    assert again.context["fits"] == ["workday"]
    assert "4 of the day's 10 places are free" in text(again)
    OutreachMail.objects.filter(pk__in=other_ids).update(planned_at=NOON + timedelta(days=1))
    for index in range(6):
        extra = Firm(f"Kıyı Örnek {index}")  # noqa: RUF001 -- Turkish copy.
        add_contact(operator(), extra, f"ek{index}@kiyi.example")
        plan(operator(), draft(operator(), extra), NOON)
    page = console.get(url("email_look", submission))
    assert "No room for 6 emails" in text(page)
    # The copy to the operator takes no place and needs no day.
    copy = {"seen": page.context["seen"], "action": "copy"}
    assert "The copy goes to" in text(
        console.post(url("email_look", submission), copy, follow=True)
    )


@pytest.fixture
def three(firms: ComparedFirms) -> list[Firm]:
    return [firms.add(name)[0] for name in ("Örnek Enerji", "Bozkır Örnek", "Yayla Örnek")]  # noqa: RUF001 -- Turkish copy.


def test_an_outsider_of_a_private_plant_is_named_on_both_pages(
    console: Client, firms: ComparedFirms, three: list[Firm]
) -> None:
    first, second, _third = three
    add_contact(operator(), second, "mehmet@baska.example")
    firms.private |= {Plant.objects.get(region__tenant_id=second.tenant_id or 0).pk}
    page = f"{url('email_comparison')}{whole_teams([first, second])}&to=contact-"
    page += str(Contact.objects.get().pk)
    shown = console.get(page, headers=TURKISH)
    assert "2 firma · Örnek Enerji, Bozkır Örnek<" in text(shown)  # noqa: RUF001 -- Turkish copy.
    look = console.post(page, answers(shown), headers=TURKISH, follow=True)
    assert "2 e-posta gidecek" in text(look)
    for body in (text(shown), text(look)):
        _before, left = body.split("Bunlara gitmeyecek")
        assert "Mehmet Demir" in left
        assert "Bu santralin üretimi herkese açık değil." in left  # noqa: RUF001 -- Turkish copy.


def test_the_press_reads_only_the_companies_shown_as_going(
    console: Client, firms: ComparedFirms, three: list[Firm], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(several_firms, "uses_us", lambda _firm: False)
    weak = Plant.objects.get(region__tenant_id=three[1].tenant_id or 0)
    firms.by_plant[weak.pk] = figures("4")
    page = url("email_comparison") + whole_teams(three)
    shown = console.get(page)
    # What was left out stays out, whatever became of it.
    firms.by_plant[weak.pk] = figures("2")
    read: list[int] = []

    def compare(plant: Plant, now: datetime) -> Compared:
        read.append(plant.pk)
        return firms._compare(plant, now)

    monkeypatch.setattr(several_firms, "compare_plant", compare)
    look = console.post(page, answers(shown), follow=True)
    assert weak.pk not in read
    assert len(read) == 2
    assert set(OutreachMail.objects.values_list("firm_name", flat=True)) == {
        three[0].name,
        three[2].name,
    }
    assert "no clear difference" in text(look)


def test_the_press_names_who_refused_or_left_after_the_page_opened(
    console: Client, three: list[Firm]
) -> None:
    page = url("email_comparison") + whole_teams(three)
    shown = console.get(page)
    record_recipient_refusals(
        list(OutreachMail.objects.get(submission=draft(operator(), three[0])).recipients.all()),
        RefusalSource.LINK,
        NOON,
    )
    Membership.objects.filter(tenant_id=three[1].tenant_id or 0).delete()
    again = text(refused_press(console, page, answers(shown)))
    refused = "Bu kişi yazmamızı istemiyor."  # noqa: RUF001 -- Turkish copy.
    assert f"Artık gitmeyecek: Örnek Enerji, Ayşe Gök. {refused}" in again  # noqa: RUF001 -- Turkish copy.
    gone = "Bu adres artık firmanın kişileri arasında değil."  # noqa: RUF001 -- Turkish copy.
    assert f"Artık gitmeyecek: Bozkır Örnek, Ayşe Gök. {gone}" in again  # noqa: RUF001 -- Turkish copy.
    assert "değişti" not in again
    assert not OutreachMail.objects.filter(kind=OutreachKind.COMPARISON).exists()
    # Nobody is left at all: the first step shows who refuses.
    nobody = url("email_comparison") + whole_teams(three[:2])
    assert console.get(nobody)["Location"] == url("email_people") + whole_teams(three[:2])


def test_the_press_refuses_what_the_page_did_not_show(
    console: Client, firms: ComparedFirms, three: list[Firm]
) -> None:
    page = url("email_comparison") + whole_teams(three)
    data = answers(console.get(page))
    elsewhere = url("email_comparison") + whole_teams(three[1:])
    changed = "Siz sayfayı açtıktan sonra e-posta değişti."  # noqa: RUF001 -- Turkish copy.
    assert changed in text(refused_press(console, elsewhere, data))
    assert changed in text(refused_press(console, page, data | {"seen": "forged"}))
    # We ask a company that uses us about outages; it gets no offer of a trial.
    trial = refused_press(console, page, data | {"closing": "trial"})
    assert "trial mevcut seçeneklerden biri değil" in text(trial)
    firms.by_plant[Plant.objects.earliest("pk").pk] = figures("2")
    assert changed in text(refused_press(console, page, data))
    assert not OutreachMail.objects.exists()


def test_a_new_batch_of_the_same_choice_replaces_the_waiting_one(
    console: Client, three: list[Firm]
) -> None:
    written = write_text(console, three)["Location"].split("/")[-2]
    other = compared(console, three[:2])
    compared(console, three)
    page = f"{url('email_comparison')}{whole_teams(three)}"
    batches = []
    for _press in range(2):
        shown = console.get(f"{page}&span=quarter")
        batches.append(answers(shown)["submission"])
        console.post(f"{page}&span=quarter", answers(shown))

    # Of the last choice only the last batch waits; other choices and own texts stay.
    def waiting() -> set[str]:
        return {str(mail.submission) for mail in OutreachMail.objects.all()}

    assert waiting() == {written, other, batches[1]}
    # The first choice again, after another one.
    again = compared(console, three[:2])
    assert waiting() == {written, again, batches[1]}


@override_settings(**CONNECTED)
def test_who_got_a_comparison_before_is_left_out_with_the_reason(
    console: Client, firms: ComparedFirms, three: list[Firm]
) -> None:
    both, _member = firms.add("Kıyı Enerji", {"Büyük GES": "3", "Küçük GES": "3"})  # noqa: RUF001 -- Turkish copy.
    page = url("email_comparison") + whole_teams([three[0], both, three[1]])
    early = console.get(page)
    submission = compared(console, [three[0], both])
    open_all(console, submission)
    press(console, submission)

    shown = console.get(page)
    # Also a company with a second plant: nobody gets that one only because he read the first.
    assert [row["firm"] for row in shown.context["sendable"]] == [three[1]]
    before = "This comparison was sent or planned before."
    assert [(row.firm, row.reason) for row in shown.context["left"]] == [
        ("Örnek Enerji", f"Örnek Enerji GES, November 2026: {before}"),
        ("Kıyı Enerji", f"Büyük GES, November 2026: {before}"),  # noqa: RUF001 -- Turkish copy.
    ]
    assert "daha önce gönderildi ya da planlandı" in text(  # noqa: RUF001 -- Turkish copy.
        refused_press(console, page, answers(early))
    )
    # Another period is another comparison.
    assert len(console.get(f"{page}&span=quarter").context["sendable"]) == 3
    look = console.post(page, answers(shown), follow=True)
    assert before in text(look)
    assert OutreachMail.objects.filter(status="draft").count() == 1


def test_a_mail_that_would_read_otherwise_is_looked_at_again(
    console: Client, firms: ComparedFirms, three: list[Firm]
) -> None:
    plant = Plant.objects.earliest("pk")
    page = url("email_comparison") + whole_teams(three)
    firms.by_plant[plant.pk] = stopped_figures(8)
    shown = console.get(page)
    # Neither the errors nor the counted hours differ, only the sentence.
    firms.by_plant[plant.pk] = stopped_figures(9)
    assert "email changed" in text(console.get(console.post(page, answers(shown))["Location"]))
    shown = console.get(page)
    Plant.objects.filter(pk=plant.pk).update(name="Yeni Ad GES")
    assert "email changed" in text(console.get(console.post(page, answers(shown))["Location"]))
    assert not OutreachMail.objects.exists()


def test_an_own_text_goes_to_the_team_the_page_showed(console: Client) -> None:
    firm, member = firm_with_team("Örnek Enerji")
    joined = join(firm, "zeynep")
    page = url("email_text") + whole_teams([firm])
    form = own_text(console, page, subject="Yeni hizmet", message=OWN_TEXT)
    console.post(page, form)
    assert {r.address for r in OutreachMail.objects.get().recipients.all()} == {
        member.email,
        joined.email,
    }
    OutreachMail.objects.all().delete()

    Membership.objects.filter(user=member).delete()
    again = console.post(page, form, headers=TURKISH)
    gone = "Bu adres artık firmanın kişileri arasında değil."  # noqa: RUF001 -- Turkish copy.
    assert f"Artık gitmeyecek: Örnek Enerji, Ayşe Gök. {gone}" in text(again, 400)  # noqa: RUF001 -- Turkish copy.
    # The page shown again keeps the text and names who gets it now.
    assert again.context["form"]["message"].value() == OWN_TEXT
    assert again.context["written_to"] == "Zeynep · Örnek Enerji"

    now = form | {"people": again.context["people"]}
    User.objects.filter(pk=joined.pk).update(first_name="Zeynep Nur")
    changed = console.post(page, now)
    assert "The email changed after you opened this page." in text(changed, 400)
    assert "email changed" in text(console.post(page, form | {"people": "forged"}), 400)
    assert not OutreachMail.objects.exists()
    console.post(page, form | {"people": changed.context["people"]})
    assert OutreachMail.objects.get().recipients.get().name == "Zeynep Nur"


def test_each_waiting_batch_keeps_who_was_left_out(console: Client) -> None:
    firm, member = firm_with_team("Örnek Enerji")
    record_recipient_refusals(
        list(OutreachMail.objects.get(submission=draft(operator(), firm)).recipients.all()),
        RefusalSource.LINK,
        NOON,
    )
    others = [firm_with_team(name)[0] for name in ("Bozkır Örnek", "Yayla Örnek")]  # noqa: RUF001 -- Turkish copy.
    batches = [write_text(console, [firm, other])["Location"] for other in others]
    for batch in batches:
        (left,) = console.get(batch).context["left"]
        assert left.people == member.get_full_name()


def test_a_person_of_two_companies_gets_one_mail(console: Client, firms: ComparedFirms) -> None:
    first, member = firms.add("Örnek Enerji")
    second, other = firms.add("Bozkır Örnek")  # noqa: RUF001 -- Turkish copy.
    tenant = Tenant.objects.get(pk=second.tenant_id or 0)
    Membership.objects.create(tenant=tenant, user=member, role=WorkspaceRole.VIEWER)
    text_page = url("email_text") + whole_teams([first, second])
    written = write_text(console, [first, second])["Location"]
    twice = "Aynı kişi Örnek Enerji e-postasını zaten alıyor."  # noqa: RUF001 -- Turkish copy.
    for body in (text(console.get(text_page, headers=TURKISH)), text(console.get(written))):
        assert twice in body
    assert sorted(OutreachRecipient.objects.values_list("mail__firm_name", "address")) == sorted(
        [(first.name, member.email), (second.name, other.email)]
    )

    chosen = url("email_comparison") + whole_teams([first, second])
    shown = console.get(chosen)
    assert [row["firm"] for row in shown.context["sendable"]] == [first, second]
    data = answers(shown)
    assert console.post(chosen, data).status_code == 302
    assert set(
        OutreachRecipient.objects.filter(mail__submission=str(data["submission"])).values_list(
            "mail__firm_name", "address"
        )
    ) == {(first.name, member.email), (second.name, other.email)}

    only_cc_left = (
        f"{url('email_text')}?firm={first.tenant_id}&to=member-{member.pk}"
        f"&firm={second.tenant_id}&to=member-{member.pk}&cc=member-{other.pk}"
    )
    shown = console.get(only_cc_left)
    assert [(row.firm, row.people, row.reason) for row in shown.context["left"]] == [
        (
            second.name,
            member.get_full_name(),
            f"The same person already gets the email of {first.name}.",
        ),
        (second.name, other.get_full_name(), "Choose at least one recipient in To."),
    ]
    assert first.name in shown.context["written_to"]
    assert second.name not in shown.context["written_to"]

    query = (
        f"?firm={first.tenant_id}&to=member-{member.pk}"
        f"&firm={second.tenant_id}&to=member-{member.pk}"
    )
    (left,) = console.get(url("email_comparison") + query).context["left"]
    assert left.reason == "The same person already gets the email of Örnek Enerji."
    page = console.get(url("email_comparison") + query, headers=TURKISH)
    # Only who gets a mail stands in the lead.
    assert "Adım 2 / 3 · Ayşe Gök · Örnek Enerji<" in text(page)  # noqa: RUF001 -- Turkish copy.
    # An offer names one company, so a person chosen in two gets none.
    assert next(k for k in page.context["kinds"] if k.label == "Teklif").address is None
    assert console.get(url("email_offer") + query).status_code == 302
    # Without figures in the first company the mail of the second one goes.
    del firms.by_plant[Plant.objects.get(name="Örnek Enerji GES").pk]
    Plant.objects.filter(name="Örnek Enerji GES").delete()
    kinds = console.get(url("email_text") + query, headers=TURKISH).context["kinds"]
    assert "Karşılaştırma" in [kind.label for kind in kinds]  # noqa: RUF001 -- Turkish copy.
    (sent,) = console.get(url("email_comparison") + query).context["sendable"]
    assert sent["firm"] == second


@pytest.mark.parametrize(
    ("message", "named"),
    [
        ("Merhaba,\n\nBOZKIR ÖRNEK’in planına baktım.", "BOZKIR ÖRNEK"),  # noqa: RUF001 -- Turkish copy.
        ("Merhaba,\n\nBozkır Örneğe değil, Bozkır Örneklere.", "Bozkır Örneklere"),  # noqa: RUF001 -- Turkish copy.
        ("Merhaba,\n\nINCIRLI GES için yazıyorum.", "INCIRLI GES"),  # noqa: RUF001 -- Turkish copy.
        ("Merhaba,\n\ni\u0307ncirli̇ ges için yazıyorum.", "incirli ges"),  # noqa: RUF001 -- Turkish copy.
        ("Merhaba,\n\nAyşe Gök ile konuştum.", "Ayşe Gök"),
        ("Merhaba Ayşe,\n\nYeni bir hizmet.", "Merhaba Ayşe"),
        ("Merhaba,\n\nAyşe Hanım, yeni bir hizmet.", "Ayşe Hanım"),  # noqa: RUF001 -- Turkish copy.
        ("Merhaba,\n\nGüneş ile konuştuk.", "Güneş"),
    ],
)
def test_a_text_for_several_companies_names_none(console: Client, message: str, named: str) -> None:
    both = [firm_with_team(name)[0] for name in ("Örnek Enerji", "Bozkır Örnek")]  # noqa: RUF001 -- Turkish copy.
    # Also a company that gets no mail, and its plant.
    other, _member = firm_with_team("Güneş")
    plant_of(other, "İncirli GES")
    page = text(write_text(console, both, message), 400)
    assert f"“{named}” bir ad." in page
    assert not OutreachMail.objects.exists()

    submission = write_text(console, both)["Location"].split("/")[-2]
    edit = {"submission": submission, "subject": "Yeni", "message": message}
    changed = console.post(url("email_edit", submission), edit, headers=TURKISH)
    assert f"“{named}” bir ad." in text(changed, 400)
    # One company may read its own name.
    assert write_text(console, both[:1], message).status_code == 302


def test_ordinary_words_are_no_names() -> None:
    other, _member = firm_with_team("Güneş")
    add_contact(platform_operator(), other, "mehmet@baska.example")
    refuse_names_of_one(
        {"message": "Merhaba,\n\nDeniz yanında bir güneş santrali, umut veren bir santral."},  # noqa: RUF001 -- Turkish copy.
        firms=[other],
        people=["Santral", "Umut Gök", "Deniz Kaya"],
    )


@override_settings(**CONNECTED)
def test_the_first_mail_says_where_the_address_came_from(console: Client) -> None:
    operations.add_contact(
        Platform(operator()),
        Firm("Göl"),
        NewContact(
            name="Mehmet Demir",
            address="mehmet@gol.example",
            reason=ContactReason.ASKED,
            request="Telefonda",
            source="Solar Fuarı",  # noqa: RUF001 -- Turkish copy.
        ),
    )
    line = "Adresinizi Solar Fuarı üzerinden aldık."  # noqa: RUF001 -- Turkish copy.
    for told in (True, False):
        plan(operator(), draft(operator(), Firm("Göl")), NOON)
        mail = OutreachMail.objects.latest("pk")
        assert (line in mail.text, line in mail.html) == (told, told)
        queue.send_outreach_mail(mail.pk, LEAVES)


def test_a_form_sent_again_changes_only_its_own_drafts(firms: ComparedFirms) -> None:
    access = Platform(platform_operator())
    people = one_mail_each(
        Addressee(p, RecipientRole.TO)
        for name in ("A Enerji", "B Enerji")
        for p in team(firms.add(name)[0])
    )
    submission = uuid4()

    def write(last: str) -> None:
        letters = [
            operations.Letter(item.person.firm, (item,), "Konu", f"Merhaba {index} {last}")
            for index, item in enumerate(people)
        ]
        operations.write_letters(access, submission, letters, kind=OutreachKind.OWN_TEXT)

    write("eski")
    write("yeni")
    drafts = operations.drafts(submission)
    assert [mail.message for mail in drafts] == ["Merhaba 0 yeni", "Merhaba 1 yeni"]
    mail = drafts[0]
    operations.rewrite_drafts(access, submission, "Konu", "Merhaba", mail_id=mail.pk)
    assert [mail.message for mail in operations.drafts(submission)] == ["Merhaba", "Merhaba 1 yeni"]


@override_settings(**CONNECTED)
def test_a_forged_press_with_an_unopened_mail_plans_nothing(firms: ComparedFirms) -> None:
    operator_ = platform_operator()
    sender(operator_)
    access, submission = Platform(operator_), uuid4()
    letters = [
        operations.Letter(
            person.firm,
            (Addressee(person, RecipientRole.TO),),
            "Konu",
            f"Merhaba {person.firm.tenant_id}",
        )
        for name in ("A Enerji", "B Enerji")
        for person in team(firms.add(name)[0])
    ]
    operations.write_letters(access, submission, letters, kind=OutreachKind.OWN_TEXT)
    first, second = operations.drafts(submission)
    assert operations.open_draft(access, submission, first.pk) is not None
    with pytest.raises(DomainError, match="1 left"):
        operations.plan_mails(access, submission, seen(submission, NOON), When.SOON)
    assert operations.open_draft(access, submission, second.pk) is not None
    # The signature is a part of what he looked at.
    operations.save_sender(access, operations.Signature("Deniz Örnek", "0500", "Yeni Mah."))
    with pytest.raises(DomainError, match="2 left"):
        operations.plan_mails(access, submission, seen(submission, NOON), When.SOON)
    for mail in (first, second):
        operations.open_draft(access, submission, mail.pk)
    planned = operations.plan_mails(access, submission, seen(submission, NOON), When.SOON)
    assert len(planned) == 2


def test_a_known_contact_keeps_its_source() -> None:
    operator_, firm = platform_operator(), Firm("Göl")
    entry = NewContact(
        address="info@gol.example",
        name="Ali",
        reason=ContactReason.GENERAL_ADDRESS,
        source="web siteniz",
    )
    contact = operations.add_contact(Platform(operator_), firm, entry)
    assert contact.source == "web siteniz"


def test_two_letters_to_one_company_are_rejected_together() -> None:
    operator_ = platform_operator()
    firm, member = firm_with_team()
    add_contact(operator_, firm, "info@firma.example")
    people = picked_with_roles(
        firm,
        {
            f"member-{member.pk}": RecipientRole.TO,
            f"contact-{Contact.objects.get().pk}": RecipientRole.TO,
        },
    )
    letters = [operations.Letter(firm, (item,), "Konu", "Merhaba") for item in people]
    assert len(letters) == 2
    submission = uuid4()
    with pytest.raises(DomainError, match="Each company gets one email in a batch"):
        operations.write_letters(
            Platform(operator_), submission, letters, kind=OutreachKind.OWN_TEXT
        )
    assert not OutreachMail.objects.filter(submission=submission).exists()


def test_people_who_left_between_opening_and_submitting_step_one(console: Client) -> None:
    first, member = firm_with_team("First Energy")
    second, other = firm_with_team("Second Energy")
    choice = whole_teams([first, second])
    people_page = url("email_people") + choice
    opened = console.get(people_page)
    assert all(any(option.checked for option in group.team) for group in opened.context["groups"])

    Membership.objects.filter(user__in=[member, other]).delete()

    comparison = console.get(url("email_comparison") + choice)
    assert comparison["Location"] == people_page
    assert "Choose at least one person." in text(console.get(people_page))

    response = console.post(
        people_page,
        {
            "company": [f"0:firm:{first.tenant_id}", f"1:firm:{second.tenant_id}"],
            "pick-0": f"member-{member.pk}",
            "pick-1": f"member-{other.pk}",
        },
    )
    assert "Choose at least one person." in text(response, 400)
    assert not OutreachMail.objects.exists()
