from collections.abc import Callable, Iterator
from datetime import date, datetime, timedelta
from typing import cast
from uuid import uuid4

import pytest
from django.contrib.auth.models import User
from django.core.mail import EmailMultiAlternatives
from django.test import override_settings
from django.utils import timezone

from pyracast.accounts.authorization import Platform
from pyracast.accounts.models import Tenant
from pyracast.errors import ConflictError, DomainError
from pyracast.notifications.models import ReminderRecipient, ReminderSchedule
from pyracast.orchestration.delivery_health import delivery_health
from pyracast.orchestration.restore_hold import hold_after_restore
from pyracast.outreach import operations, queue, register
from pyracast.outreach.leads import companies_that_said_no
from pyracast.outreach.models import (
    Contact,
    HeldBack,
    MailRefusal,
    OutreachMail,
    OutreachOutcome,
    RecipientRole,
    RegisterEvent,
    RegisterEventKind,
    SenderDetails,
)
from pyracast.outreach.operations import ContactCard, When
from pyracast.outreach.people import Firm, offered, picked_with_roles, team
from pyracast.outreach.refusals import refuse_by_link, refused, refused_count
from pyracast.outreach.waiting import waiting_lines
from pyracast.regions.models import Region
from tests.support.concurrency import behind_open_transaction
from tests.support.delivery_health import alarm_count
from tests.support.offers import plant_of
from tests.support.outreach import (
    CONNECTED,
    NOON,
    Mailbox,
    draft,
    firm_with_team,
    local,
    plan,
    platform_operator,
    seen,
    sender,
    token_of,
)

pytestmark = pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])
# A Thursday; the third working day after it is Tuesday the 29th.
LEAVES = NOON + timedelta(minutes=5)
FIRM = Firm("Göl Örnek")
ADDRESS = "info@gol.example"
LATE = "register_refusal_late"

type At = Callable[[datetime], datetime]


@pytest.fixture(autouse=True)
def mailbox() -> Iterator[type[Mailbox]]:
    Mailbox.reset()
    with override_settings(**CONNECTED):
        yield Mailbox
    Mailbox.reset()


@pytest.fixture
def at(monkeypatch: pytest.MonkeyPatch) -> At:
    def move(moment: datetime) -> datetime:
        monkeypatch.setattr(timezone, "now", lambda: moment)
        return moment

    move(NOON)
    return move


@pytest.fixture
def operator(at: At) -> User:
    user = platform_operator()
    sender(user)
    return user


def registered(operator: User) -> None:
    operations.record_iys_registration(Platform(operator), date(2026, 12, 1))


def contact(operator: User, firm: Firm = FIRM, address: str = ADDRESS) -> Contact:
    entry = operations.NewContact(address=address, domain_confirmed=True)
    return operations.add_contact(Platform(operator), firm, entry)


def newest() -> int:
    return RegisterEvent.objects.order_by("-pk").values_list("pk", flat=True).first() or 0


def record(operator: User, event: RegisterEventKind, *, address: str = ADDRESS, **how: str) -> None:
    operations.record_in_register(Platform(operator), address, event, seen=newest(), **how)


def status(row: OutreachMail) -> tuple[str, str, str]:
    row.refresh_from_db()
    return row.status, row.held_back, row.held_back_detail


def refused_by_link(operator: User, mailbox: type[Mailbox], moment: datetime) -> MailRefusal:
    """An address that is open in İYS and pressed the link of our mail."""
    row = plan(operator, draft(operator, FIRM), NOON)[0]
    queue.send_outreach_mail(row.pk, LEAVES)
    refuse_by_link(token_of(cast(EmailMultiAlternatives, mailbox.sent[-1])), "", moment)
    return MailRefusal.objects.get()


def lines(moment: datetime) -> list[str]:
    return [line.text for line in waiting_lines(moment)]


def test_without_a_registration_nobody_is_asked_about(
    operator: User, mailbox: type[Mailbox]
) -> None:
    contact(operator)
    row = plan(operator, draft(operator, FIRM), NOON)[0]
    queue.send_outreach_mail(row.pk, LEAVES)
    assert len(mailbox.sent) == 1


def test_an_address_is_written_to_only_after_it_stands_in_the_register(
    operator: User, mailbox: type[Mailbox]
) -> None:
    registered(operator)
    contact(operator)
    submission = draft(operator, FIRM)
    with pytest.raises(DomainError, match=f"Check {ADDRESS} in İYS first"):
        plan(operator, submission, NOON)
    record(operator, RegisterEventKind.ENTERED)
    row = plan(operator, submission, NOON)[0]
    queue.send_outreach_mail(row.pk, LEAVES)
    assert mailbox.sent[0].to == [ADDRESS]


def test_a_look_holds_for_three_working_days(operator: User, at: At) -> None:
    registered(operator)
    contact(operator)
    record(operator, RegisterEventKind.ENTERED)
    submission = draft(operator, FIRM)

    third = at(local("2026-12-29 12:00"))
    # The mail would leave on the fourth.
    with pytest.raises(DomainError, match="in İYS first"):
        plan(operator, submission, third, When.WORKDAY)
    row = plan(operator, submission, third)[0]
    operations.stop(Platform(operator), [row.pk])

    fourth = at(local("2026-12-30 12:00"))
    with pytest.raises(DomainError, match="in İYS first"):
        plan(operator, submission, fourth)
    record(operator, RegisterEventKind.STILL_OPEN)
    assert plan(operator, submission, fourth, When.WORKDAY)


def test_a_restore_makes_every_look_too_old(operator: User, at: At) -> None:
    registered(operator)
    contact(operator)
    record(operator, RegisterEventKind.ENTERED)
    submission = draft(operator, FIRM)
    hold_after_restore("postgres/by-hand.dump", NOON)
    at(LEAVES)
    with pytest.raises(DomainError, match="in İYS first"):
        plan(operator, submission, LEAVES)
    record(operator, RegisterEventKind.STILL_OPEN)
    assert plan(operator, submission, LEAVES)


def test_a_planned_mail_waits_as_a_draft_that_names_the_address(
    operator: User, mailbox: type[Mailbox]
) -> None:
    contact(operator)
    before, during = (plan(operator, draft(operator, FIRM), NOON)[0] for _ in range(2))
    # Between the claim and the transmission.
    mailbox.on_open = lambda: registered(operator)
    queue.send_outreach_mail(during.pk, LEAVES)
    mailbox.on_open = None
    queue.send_outreach_mail(before.pk, LEAVES)
    assert mailbox.sent == []
    held = ("draft", HeldBack.NOT_IN_REGISTER, ADDRESS)
    assert status(before) == status(during) == held


def test_only_a_request_with_its_day_stands_in_for_the_register(operator: User) -> None:
    registered(operator)
    card = contact(operator)
    access = Platform(operator)
    submission = draft(operator, FIRM)
    for wrong, words in (
        (ContactCard(request="Teklif istedi"), "Say when they asked"),
        (ContactCard(requested_on=date(2026, 12, 21)), "Write what they asked"),
        (ContactCard(request="Teklif istedi", requested_on=date(2026, 12, 25)), "not come yet"),
    ):
        with pytest.raises(DomainError, match=words):
            operations.save_contact(access, card.pk, wrong)
    asked = ContactCard("Ayşe Gök", "Teklif istedi", date(2026, 12, 21), "web siteniz")
    operations.save_contact(access, card.pk, asked)
    row = plan(operator, submission, NOON)[0]

    # Why we wrote stays with the mail when the card goes.
    operations.delete_contact(access, card.pk)
    assert row.recipients.get().grounds == "Teklif istedi · 21.12.2026 · web siteniz"

    # Without the request the address needs the register again.
    card = contact(operator)
    operations.save_contact(access, card.pk, asked)
    operations.save_contact(access, card.pk, ContactCard("Ayşe Gök", source="web siteniz"))
    with pytest.raises(DomainError, match="in İYS first"):
        plan(operator, draft(operator, FIRM), NOON)


def test_the_people_of_a_workspace_need_no_entry(operator: User, mailbox: type[Mailbox]) -> None:
    registered(operator)
    firm, _member = firm_with_team()
    region = Region.objects.get(pk=plant_of(firm).region_id)
    schedule = ReminderSchedule.objects.create(region=region, enabled=True, effective_from=NOON)
    ReminderRecipient.objects.create(
        schedule=schedule, address="vardiya@firma.example", key="vardiya@firma.example"
    )
    keys = [person.key for person in (*team(firm), *offered(firm).forecast)]
    assert len(keys) == 2
    submission = uuid4()
    people = picked_with_roles(firm, dict.fromkeys(keys, RecipientRole.TO))
    operations.write_drafts(Platform(operator), submission, people, "Konu", "Merhaba,\n\nDeneme.")
    row = plan(operator, submission, NOON)[0]
    queue.send_outreach_mail(row.pk, LEAVES)
    assert len(mailbox.sent) == 1


def test_a_copy_to_ourselves_needs_no_entry(operator: User, mailbox: type[Mailbox]) -> None:
    registered(operator)
    contact(operator)
    submission = draft(operator, FIRM)
    copy = operations.send_copy(Platform(operator), submission, seen(submission, NOON))
    assert copy is not None
    queue.send_outreach_mail(copy.pk, LEAVES)
    assert mailbox.sent[0].to == [operator.email]


def test_a_refusal_goes_to_the_register_within_three_working_days(
    operator: User, mailbox: type[Mailbox]
) -> None:
    registered(operator)
    contact(operator)
    record(operator, RegisterEventKind.ENTERED)
    # Then come New Year's Day and a weekend.
    refusal = refused_by_link(operator, mailbox, local("2026-12-31 18:00"))
    asked = "Enter 1 refusal in İYS by 6 January 2027"
    assert lines(local("2026-12-31 19:00")) == [asked]
    last = local("2027-01-06 23:00")
    assert lines(last) == [asked]
    assert LATE not in delivery_health(last).alarms
    late = local("2027-01-07 09:00")
    assert alarm_count(LATE, late) == 1

    record(operator, RegisterEventKind.REFUSAL_TOLD)
    assert lines(late) == []
    assert LATE not in delivery_health(late).alarms

    # We may write again only once İYS holds the consent too.
    operations.withdraw_refusal(
        Platform(operator), refusal.pk, "Telefon etti.", refused_at=refusal.refused_at
    )
    assert refused(ADDRESS)
    with pytest.raises(DomainError, match="Write who asked"):
        record(operator, RegisterEventKind.ENTERED)
    record(operator, RegisterEventKind.ENTERED, note=" Telefon etti,\n4 Ocak ")
    assert not refused(ADDRESS)
    assert RegisterEvent.objects.get(pk=newest()).note == "Telefon etti, 4 Ocak"


def test_a_withdrawn_refusal_and_an_address_never_entered_ask_for_nothing(
    operator: User, mailbox: type[Mailbox]
) -> None:
    contact(operator)
    refusal = refused_by_link(operator, mailbox, LEAVES)
    registered(operator)
    much_later = local("2027-01-20 12:00")
    assert lines(much_later) == []
    # While it refuses, nobody enters it as open.
    with pytest.raises(DomainError, match="does not want our emails"):
        record(operator, RegisterEventKind.ENTERED)
    operations.withdraw_refusal(
        Platform(operator), refusal.pk, "Telefon etti.", refused_at=refusal.refused_at
    )
    record(operator, RegisterEventKind.ENTERED)
    assert lines(much_later) == []
    assert LATE not in delivery_health(much_later).alarms


def test_a_refusal_in_the_register_stops_the_address_at_every_firm(
    operator: User, mailbox: type[Mailbox]
) -> None:
    registered(operator)
    tenant = Tenant.objects.create(name="İkinci")
    other = Firm(tenant.name, tenant.pk)
    for firm in (FIRM, other):
        contact(operator, firm)
    record(operator, RegisterEventKind.ENTERED)
    waiting = plan(operator, draft(operator, FIRM), NOON)[0]
    submission = draft(operator, other)
    sent = plan(operator, draft(operator, other), NOON)[0]
    queue.send_outreach_mail(sent.pk, LEAVES)

    record(operator, RegisterEventKind.REFUSED_THERE)
    queue.send_outreach_mail(waiting.pk, LEAVES)
    assert status(waiting) == ("draft", HeldBack.REFUSED, ADDRESS)
    with pytest.raises(DomainError, match="does not want our emails"):
        plan(operator, submission, NOON)
    assert list(companies_that_said_no()) == [tenant]
    assert refused_count() == 1
    # The firm says it to us as well: one address, and İYS knows already.
    operations.record_outcome(Platform(operator), sent.pk, OutreachOutcome.NO_MORE_MAIL, "")
    assert refused_count() == 1
    assert lines(local("2027-01-20 12:00")) == []


@pytest.mark.parametrize(
    ("before", "event"),
    [
        ((), RegisterEventKind.STILL_OPEN),
        ((), RegisterEventKind.REFUSED_THERE),
        ((RegisterEventKind.ENTERED,), RegisterEventKind.REFUSAL_TOLD),
        (
            (RegisterEventKind.ENTERED, RegisterEventKind.REFUSED_THERE),
            RegisterEventKind.STILL_OPEN,
        ),
    ],
)
def test_a_step_that_cannot_follow_is_refused(
    operator: User, before: tuple[RegisterEventKind, ...], event: RegisterEventKind
) -> None:
    for earlier in before:
        record(operator, earlier)
    with pytest.raises(ConflictError, match="Open it again"):
        record(operator, event)
    assert RegisterEvent.objects.count() == len(before)


def test_two_operators_record_one_entry(operator: User) -> None:
    def press(event: RegisterEventKind) -> None:
        operations.record_in_register(Platform(operator), ADDRESS, event, seen=0)

    behind_open_transaction(
        lambda: press(RegisterEventKind.ENTERED),
        lambda: press(RegisterEventKind.ENTERED),
        expect_waiter="blocks",
    )
    assert RegisterEvent.objects.count() == 1
    # A page opened before that entry records nothing else.
    with pytest.raises(ConflictError):
        press(RegisterEventKind.REFUSED_THERE)


def test_a_refusal_there_and_a_transmission_take_turns(
    operator: User, mailbox: type[Mailbox]
) -> None:
    registered(operator)
    contact(operator)
    record(operator, RegisterEventKind.ENTERED)
    row = plan(operator, draft(operator, FIRM), NOON)[0]
    behind_open_transaction(
        lambda: record(operator, RegisterEventKind.REFUSED_THERE),
        lambda: queue.send_outreach_mail(row.pk, LEAVES),
        expect_waiter="blocks",
    )
    assert mailbox.sent == []
    assert status(row) == ("draft", HeldBack.REFUSED, ADDRESS)


def test_the_registration_can_be_corrected_and_taken_back(operator: User) -> None:
    access = Platform(operator)
    registered(operator)
    contact(operator)
    submission = draft(operator, FIRM)
    with pytest.raises(DomainError, match="not come yet"):
        operations.record_iys_registration(access, date(2026, 12, 25))
    operations.record_iys_registration(access, None)
    assert SenderDetails.objects.get().iys_registered_on is None
    assert plan(operator, submission, NOON)
    SenderDetails.objects.all().delete()
    with pytest.raises(DomainError, match="sender's details"):
        registered(operator)


def test_the_look_page_asks_once_about_each_address(operator: User) -> None:
    sender_details = SenderDetails.objects.get()
    contact(operator)
    first, second = (OutreachMail.objects.get(submission=draft(operator, FIRM)) for _ in range(2))
    assert register.rows_of([first, second], sender_details, NOON) == []
    registered(operator)
    sender_details.refresh_from_db()
    (row,) = register.rows_of([first, second], sender_details, NOON)
    assert (row.address, row.standing, row.seen) == (ADDRESS, register.Standing.ABSENT, 0)
