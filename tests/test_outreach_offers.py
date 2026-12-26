from collections.abc import Callable, Iterator
from datetime import date, datetime, timedelta
from decimal import Decimal
from io import BytesIO
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest
from allauth.account.models import EmailAddress
from django.contrib.auth.models import User
from django.core.mail import EmailMultiAlternatives
from django.db import IntegrityError, connection, transaction
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from pypdf import PdfReader
from pytest_django.fixtures import DjangoAssertNumQueries

from pyracast.accounts.authorization import Platform
from pyracast.accounts.models import Membership, WorkspaceRole
from pyracast.erasure import erase_account
from pyracast.errors import ConflictError, DomainError
from pyracast.mail.errors import MailFailure, NotSentError
from pyracast.notifications.models import ReminderRecipient, ReminderSchedule
from pyracast.orchestration.restore_hold import hold_after_restore
from pyracast.outreach import offer_operations, offer_terms, operations, queue
from pyracast.outreach.models import (
    HeldBack,
    MailRefusal,
    Offer,
    OfferCounter,
    OfferState,
    OutreachFile,
    OutreachMail,
    OutreachRecipient,
    OutreachStatus,
    SenderDetails,
)
from pyracast.outreach.offer_letters import confirmation
from pyracast.outreach.offer_operations import Acceptance, OfferAnswer, answer_of
from pyracast.outreach.people import Firm, regions_mailing_their_firm, team
from pyracast.outreach.refusals import refuse_by_link
from pyracast.plants.models import LicenceKind, Plant
from pyracast.plants.plan_source import PLAN_GATE_DEADLINE
from pyracast.platform_admin.outreach import MailRow
from pyracast.regions.models import Region
from tests.support.concurrency import behind_open_transaction
from tests.support.offers import (
    SENTENCE,
    answer,
    planned_offer,
    plant_of,
    record_licence,
    terms_for,
    typed_firm,
    write_offer,
)
from tests.support.outreach import (
    CONNECTED,
    MAILBOX,
    NOON,
    Mailbox,
    add_contact,
    firm_with_team,
    local,
    plan,
    platform_operator,
    seen,
    sender,
    token_of,
)

pytestmark = pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])
MINUTE = timedelta(minutes=1)
LEAVES = NOON + 5 * MINUTE
WEEK_LATER = local("2026-12-31 14:30")


@pytest.fixture(autouse=True)
def mailbox(monkeypatch: pytest.MonkeyPatch) -> Iterator[type[Mailbox]]:
    monkeypatch.setattr(timezone, "now", lambda: NOON)
    Mailbox.reset()
    with override_settings(**CONNECTED):
        yield Mailbox
    Mailbox.reset()


@pytest.fixture
def operator() -> User:
    user = platform_operator()
    sender(user)
    return user


@pytest.fixture
def firm() -> Firm:
    firm, _user = firm_with_team()
    plant_of(firm)
    return firm


def at(monkeypatch: pytest.MonkeyPatch, moment: datetime) -> None:
    monkeypatch.setattr(timezone, "now", lambda: moment)


def sent_offer(operator: User, firm: Firm, **changes: object) -> Offer:
    offer = planned_offer(operator, firm, NOON, **changes)
    queue.send_outreach_mail(offer.mail_id, LEAVES)
    offer.mail.refresh_from_db()
    assert offer.mail.status == OutreachStatus.SENT
    return offer


def reminder_of(operator: User, offer: Offer) -> OutreachMail:
    submission = offer_operations.write_reminder(Platform(operator), offer.mail_id)
    return OutreachMail.objects.get(submission=submission)


def held(row: OutreachMail) -> tuple[str, str]:
    row.refresh_from_db()
    return row.status, row.held_back


def test_an_offer_leaves_with_its_pdf_and_stays_as_it_was_sent(
    operator: User, firm: Firm, mailbox: type[Mailbox], monkeypatch: pytest.MonkeyPatch
) -> None:
    offer = sent_offer(operator, firm)
    (message,) = mailbox.sent
    assert isinstance(message, EmailMultiAlternatives)
    ((name, content, kind),) = [tuple(part) for part in message.attachments]
    assert (name, kind) == ("Pyracast-Teklif-2026-13.pdf", "application/pdf")
    assert message.subject == "Örnek GES için 2027 tahmin hizmeti teklifi"
    assert "Sayın Ayşe Gök," in str(message.body)  # noqa: RUF001 -- Turkish copy.
    assert "84.000 TL + KDV" in str(message.body)

    monkeypatch.setattr(offer_terms, "TERMS_VERSION", "2027-06")
    Plant.objects.update(name="Yeni ad")
    operations.save_sender(
        Platform(operator), operations.Signature("Başka Ad", "0500", "Örnek Mah. No: 2")
    )
    with pytest.raises(ConflictError, match="no longer be changed"):
        offer_operations.rewrite_offer(
            Platform(operator), offer.mail.submission, terms_for(firm, net_price=Decimal(1000))
        )
    kept = Offer.objects.get()
    assert bytes(OutreachFile.objects.get(mail=kept.mail).content) == content
    assert (kept.number, kept.state, kept.issued_on) == ("2026-13", "open", date(2026, 12, 24))
    assert (kept.net_price, kept.total_price) == (Decimal(84000), Decimal(100800))
    assert (kept.plant_name, kept.seller_name) == ("Örnek GES", "Deniz Örnek")
    assert kept.terms_version == "2027-01"
    assert [str(kept), str(OutreachFile.objects.get()), str(OfferCounter.objects.get())] == [
        "Offer 2026-13",
        "Pyracast-Teklif-2026-13.pdf",
        "2026-13",
    ]


def test_what_leaves_is_what_he_looked_at(operator: User, firm: Firm) -> None:
    submission = write_offer(operator, firm)
    looked = seen(submission, NOON)
    offer_operations.rewrite_offer(
        Platform(operator), submission, terms_for(firm, net_price=Decimal(90000))
    )
    with pytest.raises(ConflictError):
        operations.plan_mails(Platform(operator), submission, looked, operations.When.SOON)
    assert Offer.objects.get().state == OfferState.DRAFT


@pytest.mark.parametrize("licence", [LicenceKind.LICENSED, LicenceKind.UNLICENSED, None])
def test_only_a_plant_whose_plan_we_read_is_promised_its_kgup(
    operator: User, firm: Firm, licence: LicenceKind | None
) -> None:
    if licence is not None:
        record_licence(Plant.objects.get(), licence, operator)
    submission = write_offer(operator, firm if licence else typed_firm(operator))
    drafts = list(operations.drafts(submission))
    composed = operations.offer(drafts, SenderDetails.objects.get(), NOON).composed
    first_page = PdfReader(BytesIO(composed.files[0].content)).pages[0].extract_text()
    for part in (composed.text, composed.html, " ".join(first_page.split())):
        assert ("KGÜP" in part) == (licence == LicenceKind.LICENSED)
        assert (f"{PLAN_GATE_DEADLINE:%H.%M}" in part) != (licence == LicenceKind.LICENSED)


def _included_member(_operator: User, schedule: ReminderSchedule) -> None:
    schedule.include_workspace_members = True


def _typed(address: str) -> Callable[[User, ReminderSchedule], None]:
    def add(_operator: User, schedule: ReminderSchedule) -> None:
        ReminderRecipient.objects.create(schedule=schedule, address=address, key=address)

    return add


def _switched_off(_operator: User, schedule: ReminderSchedule) -> None:
    _typed("filer@plan.example")(_operator, schedule)
    schedule.enabled = False


def _only_we_are_members(_operator: User, schedule: ReminderSchedule) -> None:
    EmailAddress.objects.update(email=f"second-{MAILBOX}")
    User.objects.filter(membership__tenant=schedule.region.tenant).update(email=f"second-{MAILBOX}")
    schedule.include_workspace_members = True


@pytest.mark.parametrize(
    ("receives", "ends"),
    [
        (_included_member, True),
        (_typed("filer@plan.example"), True),
        (_typed("deniz@operator.example"), False),
        (_typed(f"second-{MAILBOX}"), False),
        (_only_we_are_members, False),
        (_switched_off, False),
        (lambda _operator, _schedule: None, False),
    ],
    ids=["member", "address", "operator", "our-domain", "our-account", "off", "nobody"],
)
def test_silence_ends_the_forecast_emails_only_where_the_firm_gets_them(
    operator: User,
    firm: Firm,
    receives: Callable[[User, ReminderSchedule], None],
    ends: bool,
) -> None:
    schedule = ReminderSchedule.objects.create(
        region=Region.objects.get(), enabled=True, effective_from=NOON
    )
    submission = write_offer(operator, firm)
    receives(operator, schedule)
    schedule.save()
    composed = operations.offer(
        list(operations.drafts(submission)), SenderDetails.objects.get(), NOON
    ).composed
    assert "Kabul gelmezse ücret doğmaz" in composed.text
    assert ("tahmin e-postaları sona erer" in composed.text) == ends  # noqa: RUF001 -- Turkish copy.


def test_a_list_of_plants_is_asked_in_as_many_queries_as_one(
    operator: User, firm: Firm, django_assert_num_queries: DjangoAssertNumQueries
) -> None:
    first = Region.objects.get()
    second, third = (
        Region.objects.create(
            tenant_id=first.tenant_id, name=name, latitude=latitude, longitude=29, timezone="UTC"
        )
        for name, latitude in (("Second GES", 40), ("Third GES", 41))
    )
    for region, address in (
        (first, "filer@plan.example"),
        (second, operator.email.upper()),
        (third, "owner@plan.example"),
    ):
        _typed(address)(
            operator,
            ReminderSchedule.objects.create(region=region, enabled=True, effective_from=NOON),
        )
    with CaptureQueriesContext(connection) as alone:
        assert regions_mailing_their_firm([first.pk]) == {first.pk}
    with django_assert_num_queries(len(alone)):
        mailing = regions_mailing_their_firm([first.pk, second.pk, third.pk])
    assert mailing == {first.pk, third.pk}


def test_an_older_draft_leaves_with_the_terms_of_the_day_it_is_sent(
    operator: User, firm: Firm
) -> None:
    submission = write_offer(operator, firm)
    Offer.objects.update(terms_version="2026-12")
    (mail,) = plan(operator, submission, NOON)
    assert Offer.objects.get().terms_version == "2027-01"
    first_page = PdfReader(BytesIO(mail.files.get().content)).pages[0].extract_text()
    assert "Kabul için bir e-posta yeterli" in first_page
    assert "Örnek Mah. No: 1" in first_page


def test_a_form_sent_twice_takes_one_number(operator: User, firm: Firm) -> None:
    submission = uuid4()
    write_offer(operator, firm, submission)
    write_offer(operator, firm, submission, net_price=Decimal(90000))
    assert Offer.objects.get().net_price == 90000
    assert OfferCounter.objects.get().last == 13


def test_a_form_sent_twice_never_moves_to_another_person(operator: User, firm: Firm) -> None:
    submission = write_offer(operator, firm)
    with pytest.raises(ConflictError, match="wrote to other people"):
        write_offer(operator, typed_firm(operator), submission)


def test_a_number_starts_again_each_year(
    operator: User, firm: Firm, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_offer(operator, firm)
    # Istanbul is in the new year three hours before UTC.
    at(monkeypatch, local("2027-01-01 00:30"))
    write_offer(operator, firm)
    assert sorted(offer.number for offer in Offer.objects.all()) == ["2026-13", "2027-1"]


def test_a_stopped_offer_is_a_draft_again_and_its_number_stays_used(
    operator: User, firm: Firm
) -> None:
    first = planned_offer(operator, firm, NOON)
    operations.stop(Platform(operator), [first.mail_id])
    first.refresh_from_db()
    assert (first.state, first.number, first.issued_on) == ("draft", "2026-14", None)
    assert not OutreachFile.objects.exists()
    second = planned_offer(operator, firm, NOON)
    assert second.number == "2026-15"


def test_two_offers_at_once_for_one_plant(operator: User, firm: Firm) -> None:
    submissions = [write_offer(operator, firm) for _ in range(2)]

    def second() -> None:
        with pytest.raises(ConflictError, match="2026-13 holds this plant"):
            plan(operator, submissions[1], NOON)

    behind_open_transaction(
        lambda: plan(operator, submissions[0], NOON), second, expect_waiter="blocks"
    )
    assert sorted(Offer.objects.values_list("state", flat=True)) == ["draft", "open"]


@pytest.mark.parametrize("known", [True, False])
def test_the_database_holds_one_open_offer_for_a_plant(
    operator: User, firm: Firm, known: bool
) -> None:
    to = firm if known else typed_firm(operator)
    planned_offer(operator, to, NOON)
    write_offer(operator, to, starts_on=date(2027, 12, 31), ends_on=date(2028, 12, 30))
    draft = Offer.objects.filter(state=OfferState.DRAFT)
    issued = {
        "state": OfferState.OPEN,
        "issued_on": date(2026, 12, 24),
        "seller_name": "Deniz",
        "seller_mailbox": "deniz@posta.example",
    }
    with pytest.raises(IntegrityError), transaction.atomic():
        draft.update(**issued)
    assert draft.update(starts_on=date(2028, 1, 1), **issued) == 1


def test_periods_may_touch_but_not_share_a_day(operator: User, firm: Firm) -> None:
    planned_offer(operator, firm, NOON)
    shared = write_offer(operator, firm, starts_on=date(2027, 12, 31), ends_on=date(2028, 12, 30))
    with pytest.raises(ConflictError, match="2026-13"):
        plan(operator, shared, NOON)
    offer_operations.rewrite_offer(
        Platform(operator),
        shared,
        terms_for(firm, starts_on=date(2028, 1, 1), ends_on=date(2028, 12, 31)),
    )
    assert plan(operator, shared, NOON)


def test_an_offer_ends_at_midnight_in_istanbul(
    operator: User, firm: Firm, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent_offer(operator, firm, valid_until=date(2026, 12, 29))
    next_offer = write_offer(operator, firm)
    at(monkeypatch, local("2026-12-29 23:59"))
    with pytest.raises(ConflictError, match="2026-13"):
        plan(operator, next_offer, local("2026-12-29 23:59"))
    midnight = local("2026-12-30 00:00")
    at(monkeypatch, midnight)
    assert plan(operator, next_offer, midnight)


def test_an_offer_past_its_last_day_does_not_leave(
    operator: User, firm: Firm, mailbox: type[Mailbox]
) -> None:
    offer = planned_offer(operator, firm, NOON, valid_until=date(2026, 12, 24))
    queue.send_outreach_mail(offer.mail_id, local("2026-12-25 00:01"))
    assert mailbox.sent == []
    assert held(offer.mail)[0] == "draft"
    offer.refresh_from_db()
    assert offer.state == OfferState.DRAFT


def test_an_offer_is_not_planned_after_its_last_day(
    operator: User, firm: Firm, monkeypatch: pytest.MonkeyPatch
) -> None:
    submission = write_offer(operator, firm, valid_until=date(2026, 12, 24))
    next_day = local("2026-12-25 12:00")
    at(monkeypatch, next_day)
    with pytest.raises(DomainError, match="last day has passed"):
        plan(operator, submission, next_day)


@pytest.mark.parametrize(
    ("planned", "after_the_wait", "outcome"),
    [
        ("2026-12-24 23:50", "2026-12-25 00:00", ("draft", HeldBack.DAY_OVER)),
        ("2026-12-24 07:50", "2026-12-24 08:00", ("planned", HeldBack.NOT_SENT)),
    ],
)
def test_the_clock_is_read_after_the_wait_for_a_lock(
    operator: User,
    firm: Firm,
    mailbox: type[Mailbox],
    monkeypatch: pytest.MonkeyPatch,
    planned: str,
    after_the_wait: str,
    outcome: tuple[str, str],
) -> None:
    pressed = local(planned)
    at(monkeypatch, pressed)
    offer = planned_offer(operator, firm, pressed, valid_until=date(2026, 12, 24))
    moment = [pressed + timedelta(minutes=6)]
    monkeypatch.setattr(queue, "Clock", lambda _now: SimpleNamespace(now=lambda: moment[0]))

    def wait(_addresses: object) -> None:
        if OutreachMail.objects.get().status == OutreachStatus.SENDING:
            moment[0] = local(after_the_wait)

    monkeypatch.setattr(queue, "lock_addresses", wait)
    queue.send_outreach_mail(offer.mail_id, moment[0])
    assert mailbox.sent == []
    assert held(offer.mail) == outcome


def test_an_offer_leaves_only_from_the_mailbox_it_names(
    operator: User, firm: Firm, mailbox: type[Mailbox]
) -> None:
    offer = planned_offer(operator, firm, NOON)
    with override_settings(PYRACAST_OUTREACH_FROM_EMAIL="ela@posta.example"):
        queue.send_outreach_mail(offer.mail_id, LEAVES)
    assert mailbox.sent == []
    assert held(offer.mail) == ("draft", HeldBack.NOT_CONNECTED)


def test_an_offer_waits_for_no_plant_of_another_company(
    operator: User, firm: Firm, mailbox: type[Mailbox]
) -> None:
    offer = planned_offer(operator, firm, NOON)
    region = Plant.objects.get().region
    region.deleted_at = NOON
    region.save(update_fields=["deleted_at"])
    queue.send_outreach_mail(offer.mail_id, LEAVES)
    assert mailbox.sent == []
    assert held(offer.mail) == ("draft", HeldBack.PLANT_GONE)


def test_an_offer_that_may_have_left_counts_as_open(
    operator: User, firm: Firm, mailbox: type[Mailbox]
) -> None:
    offer = planned_offer(operator, firm, NOON)

    def lose_the_answer() -> None:
        raise ConnectionResetError

    mailbox.on_send = lose_the_answer
    queue.send_outreach_mail(offer.mail_id, LEAVES)
    assert held(offer.mail)[0] == "uncertain"
    with pytest.raises(ConflictError, match="2026-13"):
        plan(operator, write_offer(operator, firm), NOON)
    answer(operator, offer.mail, OfferAnswer.UNDELIVERED)
    assert plan(operator, write_offer(operator, firm), NOON)


@pytest.mark.parametrize("typed_first", [True, False])
def test_a_plant_offered_by_its_name_is_not_offered_again_as_a_registered_one(
    operator: User, firm: Firm, typed_first: bool
) -> None:
    firms = [typed_firm(operator, "Örnek Holding"), firm]
    first, second = firms if typed_first else reversed(firms)
    planned_offer(operator, first, NOON)
    with pytest.raises(ConflictError, match="2026-13"):
        plan(operator, write_offer(operator, second, plant_name="örnek ges"), NOON)


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("Çiğdem GES", "ÇİĞDEM GES"),
        ("Işık GES", "ışık  ges"),  # noqa: RUF001 -- Turkish copy.
        ("Çiğdem GES", "C\u0327ig\u0306dem GES"),
    ],
)
@pytest.mark.parametrize("typed_first", [True, False])
def test_one_name_in_two_spellings_is_one_plant(
    operator: User, firm: Firm, typed_first: bool, first: str, second: str
) -> None:
    Plant.objects.update(name=first)
    firms = [typed_firm(operator, "Örnek Holding"), firm]
    one, other = firms if typed_first else reversed(firms)
    planned_offer(operator, one, NOON, plant_name=second, legal_name="Işık Enerji A.Ş.")  # noqa: RUF001 -- Turkish copy.
    again = write_offer(operator, other, plant_name=second, legal_name="IŞIK ENERJİ A.Ş.")
    with pytest.raises(ConflictError, match="2026-13"):
        plan(operator, again, NOON)


def test_the_database_reads_a_typed_name_in_any_spelling(operator: User) -> None:
    planned_offer(operator, typed_firm(operator, "Işık Enerji"), NOON, plant_name="Çiğdem GES")  # noqa: RUF001 -- Turkish copy.
    write_offer(
        operator,
        typed_firm(operator, "IŞIK ENERJİ"),
        plant_name="ÇİĞDEM GES",
        legal_name="Başka A.Ş.",
    )
    with pytest.raises(IntegrityError), transaction.atomic():
        Offer.objects.filter(state=OfferState.DRAFT).update(
            state=OfferState.OPEN,
            issued_on=date(2026, 12, 24),
            seller_name="Deniz",
            seller_mailbox="deniz@posta.example",
        )


def test_an_offer_of_a_removed_plant_concerns_its_own_company_only(
    operator: User, firm: Firm
) -> None:
    offer = sent_offer(operator, firm)
    Plant.objects.all().delete()
    Region.objects.all().delete()
    offer.refresh_from_db()
    assert offer.plant_id is None
    other, _user = firm_with_team("Göl Örnek")
    plant_of(other)
    planned_offer(operator, other, NOON, legal_name="Göl Örnek A.Ş.")
    answer(operator, offer.mail, OfferAnswer.ACCEPTED, date(2026, 12, 24))
    plant_of(firm)
    with pytest.raises(ConflictError, match="2026-13"):
        plan(operator, write_offer(operator, firm), NOON)


def test_who_wants_no_more_mail_may_still_accept(operator: User, firm: Firm) -> None:
    offer = sent_offer(operator, firm)
    answer(operator, offer.mail, OfferAnswer.NO_MORE_MAIL)
    offer = Offer.objects.get()
    assert (offer.state, answer_of(offer)) == (OfferState.OPEN, OfferAnswer.NO_MORE_MAIL)
    assert MailRefusal.objects.get().recipient.mail == offer.mail


def test_a_refusal_by_link_makes_the_open_answer_page_old(
    operator: User, firm: Firm, mailbox: type[Mailbox]
) -> None:
    offer = sent_offer(operator, firm)
    message, opened = mailbox.sent[0], offer.mail.revision
    assert isinstance(message, EmailMultiAlternatives)
    address = offer.mail.recipients.get().address
    for _press in range(2):
        refuse_by_link(token_of(message), address, LEAVES)
    with pytest.raises(ConflictError, match="Open it again"):
        offer_operations.record_answer(
            Platform(operator),
            offer.mail_id,
            opened,
            OfferAnswer.NONE,
            None,
            "Aradım",  # noqa: RUF001 -- Turkish copy.
        )
    offer.mail.refresh_from_db()
    assert offer_operations.answer_of(offer) == OfferAnswer.NO_MORE_MAIL
    # The second press changed nothing.
    assert offer.mail.revision == opened + 1


def test_an_acceptance_is_kept_word_for_word(operator: User, firm: Firm) -> None:
    offer = sent_offer(operator, firm)
    answer(operator, offer.mail, OfferAnswer.ACCEPTED, date(2026, 12, 24), "Fatura ocakta")
    offer.refresh_from_db()
    assert (offer.state, offer.accepted_by, offer.accepted_role) == (
        "accepted",
        "Ayşe Gök",
        "Genel Müdür",
    )
    assert (offer.accepted_on, offer.acceptance) == (date(2026, 12, 24), SENTENCE)
    offer.mail.refresh_from_db()
    assert (offer.mail.outcome, offer.mail.note) == ("answered", "Fatura ocakta")


def test_an_acceptance_holds_the_plant_after_the_offer_would_have_ended(
    operator: User, firm: Firm, monkeypatch: pytest.MonkeyPatch
) -> None:
    offer = sent_offer(operator, firm, valid_until=date(2026, 12, 29))
    answer(operator, offer.mail, OfferAnswer.ACCEPTED, date(2026, 12, 24))
    later = local("2026-12-30 11:00")
    at(monkeypatch, later)
    with pytest.raises(ConflictError, match="2026-13"):
        plan(operator, write_offer(operator, firm), later)


@pytest.mark.parametrize(("on", "late"), [(date(2026, 12, 29), False), (date(2026, 12, 30), True)])
def test_an_acceptance_after_the_last_day_counts_and_says_so(
    operator: User, firm: Firm, monkeypatch: pytest.MonkeyPatch, on: date, late: bool
) -> None:
    offer = sent_offer(operator, firm, valid_until=date(2026, 12, 29))
    at(monkeypatch, local("2026-12-30 11:00"))
    answer(operator, offer.mail, OfferAnswer.ACCEPTED, on)
    offer.refresh_from_db()
    assert (offer.state, offer.accepted_on) == ("accepted", on)
    extension = (
        "Kabulünüz 29 Aralık 2026 gününden sonra ulaştı; "  # noqa: RUF001 -- Turkish copy.
        "teklifi 30 Aralık 2026 gününe kadar uzattık."  # noqa: RUF001 -- Turkish copy.
    )
    assert (extension in confirmation(offer)) == late


@pytest.mark.parametrize(
    ("promised", "typed", "right", "open_until"),
    [
        (None, date(2027, 3, 15), date(2027, 2, 3), "3 Şubat 2027"),
        (date(2027, 2, 10), date(2027, 2, 10), date(2027, 2, 3), "10 Şubat 2027"),
        (date(2027, 2, 10), date(2027, 3, 15), date(2027, 2, 3), "10 Şubat 2027"),
    ],
)
def test_a_mistyped_day_of_an_acceptance_leaves_with_its_correction(
    operator: User,
    firm: Firm,
    monkeypatch: pytest.MonkeyPatch,
    promised: date | None,
    typed: date,
    right: date,
    open_until: str,
) -> None:
    offer = sent_offer(operator, firm)
    if promised:
        answer(operator, offer.mail, OfferAnswer.TALKING, open_until=promised)
    at(monkeypatch, local("2027-03-20 11:00"))
    answer(operator, offer.mail, OfferAnswer.ACCEPTED, typed)
    answer(operator, offer.mail, OfferAnswer.ACCEPTED, right)
    offer.refresh_from_db()
    assert f"teklifi {open_until} gününe kadar uzattık." in confirmation(offer)  # noqa: RUF001 -- Turkish copy.
    answer(operator, offer.mail, OfferAnswer.NONE)
    offer.refresh_from_db()
    assert offer.extended_until == promised


def test_an_acceptance_after_the_period_needs_a_new_offer(
    operator: User, firm: Firm, monkeypatch: pytest.MonkeyPatch
) -> None:
    offer = sent_offer(
        operator,
        firm,
        starts_on=date(2026, 12, 25),
        ends_on=date(2026, 12, 30),
        valid_until=date(2026, 12, 29),
    )
    at(monkeypatch, local("2026-12-31 11:00"))
    with pytest.raises(DomainError, match="Send a new offer"):
        answer(operator, offer.mail, OfferAnswer.ACCEPTED, date(2026, 12, 31))
    offer.refresh_from_db()
    assert (offer.state, offer.extended_until) == (OfferState.OPEN, None)
    answer(operator, offer.mail, OfferAnswer.ACCEPTED, date(2026, 12, 30))


@pytest.mark.parametrize(
    ("result", "day"),
    [
        (OfferAnswer.ACCEPTED, {"on": date(2026, 12, 30)}),
        (OfferAnswer.TALKING, {"open_until": date(2027, 1, 10)}),
    ],
)
@pytest.mark.parametrize("known", [True, False])
def test_an_ended_offer_is_not_kept_open_over_the_next_one(
    operator: User,
    firm: Firm,
    monkeypatch: pytest.MonkeyPatch,
    known: bool,
    result: OfferAnswer,
    day: dict[str, Any],
) -> None:
    to = firm if known else typed_firm(operator)
    offer = sent_offer(operator, to, valid_until=date(2026, 12, 29))
    later = local("2026-12-30 11:00")
    at(monkeypatch, later)
    planned_offer(operator, to, later)
    with pytest.raises(ConflictError, match="2026-14 holds this plant"):
        answer(operator, offer.mail, result, **day)
    offer.refresh_from_db()
    assert (offer.state, offer.extended_until) == (OfferState.OPEN, None)
    with pytest.raises(IntegrityError), transaction.atomic():
        Offer.objects.filter(pk=offer.pk).update(extended_until=date(2026, 12, 30))


def test_an_extended_offer_binds_to_the_end_of_its_later_day(
    operator: User, firm: Firm, monkeypatch: pytest.MonkeyPatch
) -> None:
    offer = sent_offer(operator, firm, valid_until=date(2026, 12, 29))
    answer(operator, offer.mail, OfferAnswer.TALKING, open_until=date(2027, 1, 10))
    next_offer = write_offer(operator, firm)
    last_minute = local("2027-01-10 23:59")
    at(monkeypatch, last_minute)
    with pytest.raises(ConflictError, match="2026-13"):
        plan(operator, next_offer, last_minute)
    midnight = local("2027-01-11 00:00")
    at(monkeypatch, midnight)
    assert plan(operator, next_offer, midnight)


@pytest.mark.parametrize(
    ("until", "refusal"),
    [
        (date(2026, 12, 28), "Choose 30 December 2026 or a later day."),
        (date(2027, 12, 31), None),
        (date(2028, 1, 1), "The period ends on 31 December 2027"),
    ],
)
def test_the_last_day_moves_forward_and_not_past_the_period(
    operator: User,
    firm: Firm,
    monkeypatch: pytest.MonkeyPatch,
    until: date,
    refusal: str | None,
) -> None:
    offer = sent_offer(operator, firm, valid_until=date(2026, 12, 29))
    at(monkeypatch, local("2026-12-30 11:00"))
    if refusal is None:
        answer(operator, offer.mail, OfferAnswer.TALKING, open_until=until)
    else:
        with pytest.raises(DomainError, match=refusal):
            answer(operator, offer.mail, OfferAnswer.TALKING, open_until=until)
    offer.refresh_from_db()
    assert offer.last_day == (until if refusal is None else date(2026, 12, 29))


def test_a_mistyped_promise_is_corrected_down_to_the_day_on_the_paper(
    operator: User, firm: Firm
) -> None:
    offer = sent_offer(operator, firm, valid_until=date(2026, 12, 29))
    for until in (date(2027, 12, 10), date(2027, 1, 10), date(2026, 12, 29)):
        answer(operator, offer.mail, OfferAnswer.TALKING, open_until=until)
        offer.refresh_from_db()
        assert offer.last_day == until
    assert offer.extended_until is None
    with pytest.raises(DomainError, match=r"Choose 29 December 2026 or a later day\."):
        answer(operator, offer.mail, OfferAnswer.TALKING, open_until=date(2026, 12, 28))


def test_talking_about_an_ended_offer_promises_no_day(
    operator: User, firm: Firm, monkeypatch: pytest.MonkeyPatch
) -> None:
    offer = sent_offer(operator, firm, valid_until=date(2026, 12, 29))
    at(monkeypatch, local("2026-12-30 11:00"))
    answer(operator, offer.mail, OfferAnswer.TALKING, open_until=date(2026, 12, 29))
    offer.refresh_from_db()
    assert (offer.state, offer.extended_until) == (OfferState.TALKING, None)


def test_a_corrected_answer_keeps_the_promised_day(
    operator: User, firm: Firm, mailbox: type[Mailbox], monkeypatch: pytest.MonkeyPatch
) -> None:
    offer = sent_offer(operator, firm, valid_until=date(2026, 12, 30))
    answer(operator, offer.mail, OfferAnswer.TALKING, open_until=date(2027, 1, 10))
    answer(operator, offer.mail, OfferAnswer.NONE)
    at(monkeypatch, WEEK_LATER)
    reminder = reminder_of(operator, offer)
    plan(operator, reminder.submission, WEEK_LATER)
    queue.send_outreach_mail(reminder.pk, WEEK_LATER + timedelta(minutes=5))
    assert "teklif 10 Ocak 2027 Pazar günü sonuna kadar geçerli." in str(mailbox.sent[1].body)


def test_one_page_extends_while_another_records_a_no(operator: User, firm: Firm) -> None:
    offer = sent_offer(operator, firm)
    revision = offer.mail.revision

    def extend() -> None:
        until = date(2027, 2, 28)
        answer(operator, offer.mail, OfferAnswer.TALKING, open_until=until, revision=revision)

    def decline() -> None:
        with pytest.raises(ConflictError, match="Open it again"):
            answer(operator, offer.mail, OfferAnswer.DECLINED, revision=revision)

    behind_open_transaction(extend, decline, expect_waiter="blocks")
    offer.refresh_from_db()
    assert (offer.state, offer.last_day) == (OfferState.TALKING, date(2027, 2, 28))


def confirm(operator: User, offer: Offer, revision: int | None = None) -> date | None:
    offer.mail.refresh_from_db()
    revision = offer.mail.revision if revision is None else revision
    offer_operations.record_confirmation(Platform(operator), offer.mail_id, revision)
    offer.refresh_from_db()
    return offer.confirmed_on


def test_a_confirmation_holds_for_what_it_said(
    operator: User, firm: Firm, monkeypatch: pytest.MonkeyPatch
) -> None:
    offer = sent_offer(operator, firm)
    answer(operator, offer.mail, OfferAnswer.ACCEPTED, date(2026, 12, 24))
    assert confirm(operator, offer) == date(2026, 12, 24)
    at(monkeypatch, WEEK_LATER)
    assert confirm(operator, offer) == date(2026, 12, 24)
    seen_before = offer.mail.revision
    answer(operator, offer.mail, OfferAnswer.ACCEPTED, date(2026, 12, 24), "Fatura ocakta")
    assert Offer.objects.get().confirmed_on == date(2026, 12, 24)
    answer(operator, offer.mail, OfferAnswer.ACCEPTED, date(2026, 12, 25))
    assert Offer.objects.get().confirmed_on is None
    with pytest.raises(ConflictError, match="Open it again"):
        confirm(operator, offer, seen_before)
    assert confirm(operator, offer) == date(2026, 12, 31)
    answer(operator, offer.mail, OfferAnswer.DECLINED)
    assert Offer.objects.get().confirmed_on is None


def test_the_confirmation_says_what_is_stored(operator: User, firm: Firm) -> None:
    offer = sent_offer(operator, firm)
    answer(operator, offer.mail, OfferAnswer.ACCEPTED, date(2026, 12, 24))
    offer.refresh_from_db()
    assert confirmation(offer).split("\n") == [
        "Sayın Ayşe Gök,",  # noqa: RUF001 -- Turkish copy.
        "",
        "Kabulünüzü aldık, teşekkür ederiz. Teyit ederiz:",  # noqa: RUF001 -- Turkish copy.
        "",
        "Teklif 2026-13 · Örnek GES",
        "Dönem: 1 Ocak – 31 Aralık 2027",  # noqa: RUF001 -- Turkish copy.
        "Bedel: 84.000 TL + KDV",
        "Kabul eden: Ayşe Gök, Genel Müdür, 24 Aralık 2026",  # noqa: RUF001 -- Turkish copy.
        "",
        "Teklif ve hizmet koşulları ektedir. Bir yanlışlık varsa lütfen sekiz gün içinde yazın.",  # noqa: RUF001 -- Turkish copy.
        "",
        (
            "Fatura için şunları yazar mısınız: unvan ve adres, vergi dairesi ve numarası, "  # noqa: RUF001 -- Turkish copy.
            "faturada yazacak sipariş numarası (varsa), ödeme gününüz."  # noqa: RUF001 -- Turkish copy.
        ),
    ]


def paper_of(submission: UUID) -> str:
    drafts = list(operations.drafts(submission))
    return operations.offer(drafts, SenderDetails.objects.get(), timezone.now()).composed.text


def test_a_new_offer_names_the_one_it_replaces(
    operator: User, firm: Firm, monkeypatch: pytest.MonkeyPatch
) -> None:
    older = sent_offer(operator, firm)
    answer(operator, older.mail, OfferAnswer.NEW_TERMS)
    newer = sent_offer(operator, firm)
    assert newer.replaces == older
    answer(operator, newer.mail, OfferAnswer.DECLINED)
    draft = write_offer(operator, firm)
    assert "(No 2026-15) ekte sunuyoruz; 2026-14 sayılı teklifin yerini alır." in paper_of(draft)  # noqa: RUF001 -- Turkish copy.
    (mail,) = plan(operator, draft, NOON)
    assert mail.offer.replaces == newer
    operations.stop(Platform(operator), [mail.pk])
    assert Offer.objects.get(mail=mail).replaces is None


@pytest.mark.parametrize(
    ("result", "changes"),
    [
        (OfferAnswer.UNDELIVERED, {}),
        (OfferAnswer.DECLINED, {"starts_on": date(2028, 1, 1), "ends_on": date(2028, 12, 31)}),
    ],
    ids=["never-seen", "next-year"],
)
def test_an_offer_replaces_only_what_the_firm_read_for_the_same_days(
    operator: User, firm: Firm, result: OfferAnswer, changes: dict[str, Any]
) -> None:
    offer = sent_offer(operator, firm)
    answer(operator, offer.mail, result)
    assert "yerini alır" not in paper_of(write_offer(operator, firm, **changes))  # noqa: RUF001 -- Turkish copy.


def test_the_owner_does_not_read_of_the_offer_to_an_adviser(operator: User, firm: Firm) -> None:
    adviser = sent_offer(operator, typed_firm(operator, "Örnek Danışmanlık"))  # noqa: RUF001 -- Turkish copy.
    answer(operator, adviser.mail, OfferAnswer.DECLINED)
    assert "yerini alır" not in paper_of(write_offer(operator, firm))  # noqa: RUF001 -- Turkish copy.
    assert planned_offer(operator, firm, NOON).replaces is None


@pytest.mark.parametrize("known", [True, False])
@pytest.mark.parametrize(
    ("legal_name", "named"),
    [("ÖRNEK ENERJİ ÜRETİM A.Ş.", True), ("Örnek Danışmanlık A.Ş.", False)],  # noqa: RUF001 -- Turkish copy.
    ids=["same-company", "its-adviser"],
)
def test_an_offer_to_a_colleague_is_replaced_under_the_same_legal_name(
    operator: User, firm: Firm, known: bool, legal_name: str, named: bool
) -> None:
    to = firm if known else typed_firm(operator)
    earlier = sent_offer(operator, to, legal_name=legal_name)
    answer(operator, earlier.mail, OfferAnswer.DECLINED)
    OutreachRecipient.objects.filter(mail_id=earlier.mail_id).update(address="can@firma.example")
    assert planned_offer(operator, to, NOON).replaces == (earlier if named else None)


def test_a_person_reads_which_offer_is_replaced_after_the_firm_registers(
    operator: User, firm: Firm
) -> None:
    before = Firm("Örnek")
    add_contact(operator, before, team(firm)[0].address)
    earlier = sent_offer(operator, before)
    answer(operator, earlier.mail, OfferAnswer.DECLINED)
    assert planned_offer(operator, firm, NOON).replaces == earlier


@pytest.mark.parametrize("answered", [True, False])
def test_an_offer_that_may_not_have_left_is_named_only_after_an_answer(
    operator: User, firm: Firm, mailbox: type[Mailbox], answered: bool
) -> None:
    earlier = planned_offer(operator, firm, NOON)

    def lose_the_answer() -> None:
        raise ConnectionResetError

    mailbox.on_send = lose_the_answer
    queue.send_outreach_mail(earlier.mail_id, LEAVES)
    if answered:
        answer(operator, earlier.mail, OfferAnswer.NEW_TERMS)
    named = "2026-13 sayılı teklifin yerini alır" in paper_of(write_offer(operator, firm))  # noqa: RUF001 -- Turkish copy.
    assert named == answered


@pytest.mark.parametrize("on", [date(2026, 12, 23), date(2026, 12, 25)])
def test_an_acceptance_comes_after_the_offer_and_not_tomorrow(
    operator: User, firm: Firm, on: date
) -> None:
    offer = sent_offer(operator, firm)
    with pytest.raises(DomainError, match="between"):
        answer(operator, offer.mail, OfferAnswer.ACCEPTED, on)


def test_an_ended_offer_frees_the_plant_and_cannot_return_over_a_new_one(
    operator: User, firm: Firm
) -> None:
    offer = sent_offer(operator, firm)
    answer(operator, offer.mail, OfferAnswer.NEW_TERMS)
    planned_offer(operator, firm, NOON)
    with pytest.raises(ConflictError, match="2026-14"):
        answer(operator, offer.mail, OfferAnswer.TALKING)


def test_a_reminder_goes_once_after_seven_days_into_the_same_thread(
    operator: User, firm: Firm, mailbox: type[Mailbox], monkeypatch: pytest.MonkeyPatch
) -> None:
    offer = sent_offer(operator, firm)
    at(monkeypatch, local("2026-12-31 13:56"))
    with pytest.raises(DomainError, match="seven days"):
        reminder_of(operator, offer)
    at(monkeypatch, WEEK_LATER)
    reminder = reminder_of(operator, offer)
    assert reminder_of(operator, offer) == reminder
    plan(operator, reminder.submission, WEEK_LATER)
    queue.send_outreach_mail(reminder.pk, WEEK_LATER + timedelta(minutes=5))
    first, second = mailbox.sent
    assert first.extra_headers["Message-ID"]
    assert second.extra_headers["In-Reply-To"] == first.extra_headers["Message-ID"]
    assert second.extra_headers["References"] == first.extra_headers["Message-ID"]
    assert second.subject == f"Re: {first.subject}"
    assert second.attachments == first.attachments
    assert "Yıllık bedel 84.000 TL + KDV; teklif 31 Ocak 2027 Pazar günü sonuna" in str(second.body)  # noqa: RUF001 -- Turkish copy.
    assert "24 Aralık 2026 günü Örnek GES" in str(second.body)  # noqa: RUF001 -- Turkish copy.
    assert f"cümleyi {MAILBOX} adresine yazmanız yeterli." in str(second.body)  # noqa: RUF001 -- Turkish copy.
    assert reminder_of(operator, offer) == reminder
    answer(operator, offer.mail, OfferAnswer.TALKING)
    assert held(reminder) == ("sent", "")


def test_a_reminder_ends_with_the_plant(
    operator: User, firm: Firm, mailbox: type[Mailbox], monkeypatch: pytest.MonkeyPatch
) -> None:
    offer = sent_offer(operator, firm)
    at(monkeypatch, WEEK_LATER)
    reminder = reminder_of(operator, offer)
    plan(operator, reminder.submission, WEEK_LATER)
    region = Plant.objects.get().region
    region.deleted_at = WEEK_LATER
    region.save(update_fields=["deleted_at"])
    queue.send_outreach_mail(reminder.pk, WEEK_LATER + timedelta(minutes=5))
    assert len(mailbox.sent) == 1
    assert held(reminder) == ("draft", HeldBack.PLANT_GONE)


def test_an_answer_recorded_while_a_reminder_waits_ends_it(
    operator: User, firm: Firm, mailbox: type[Mailbox], monkeypatch: pytest.MonkeyPatch
) -> None:
    offer = sent_offer(operator, firm)
    at(monkeypatch, WEEK_LATER)
    reminder = reminder_of(operator, offer)
    plan(operator, reminder.submission, WEEK_LATER)
    answer(operator, offer.mail, OfferAnswer.TALKING)
    queue.send_outreach_mail(reminder.pk, WEEK_LATER + timedelta(minutes=5))
    assert len(mailbox.sent) == 1
    assert not OutreachMail.objects.filter(pk=reminder.pk).exists()


def test_a_reminder_checks_its_offer_just_before_it_leaves(
    operator: User, firm: Firm, mailbox: type[Mailbox], monkeypatch: pytest.MonkeyPatch
) -> None:
    offer = sent_offer(operator, firm)
    at(monkeypatch, WEEK_LATER)
    reminder = reminder_of(operator, offer)
    plan(operator, reminder.submission, WEEK_LATER)
    Offer.objects.filter(pk=offer.pk).update(state=OfferState.DECLINED)
    queue.send_outreach_mail(reminder.pk, WEEK_LATER + timedelta(minutes=5))
    assert len(mailbox.sent) == 1
    assert held(reminder) == ("draft", HeldBack.OFFER_ANSWERED)
    offer.refresh_from_db()
    assert offer.number == "2026-13"


def test_a_reminder_leaves_only_from_the_mailbox_of_its_offer(
    operator: User, firm: Firm, mailbox: type[Mailbox], monkeypatch: pytest.MonkeyPatch
) -> None:
    offer = sent_offer(operator, firm)
    at(monkeypatch, WEEK_LATER)
    reminder = reminder_of(operator, offer)
    elsewhere = override_settings(PYRACAST_OUTREACH_FROM_EMAIL="ela@posta.example")
    with elsewhere, pytest.raises(DomainError, match="another mailbox"):
        plan(operator, reminder.submission, WEEK_LATER)
    plan(operator, reminder.submission, WEEK_LATER)
    with elsewhere:
        queue.send_outreach_mail(reminder.pk, WEEK_LATER + timedelta(minutes=5))
    assert len(mailbox.sent) == 1
    assert held(reminder) == ("draft", HeldBack.NOT_CONNECTED)


def test_an_ended_offer_gets_no_reminder(
    operator: User, firm: Firm, monkeypatch: pytest.MonkeyPatch
) -> None:
    offer = sent_offer(operator, firm, valid_until=date(2026, 12, 30))
    at(monkeypatch, WEEK_LATER)
    with pytest.raises(DomainError, match="seven days"):
        reminder_of(operator, offer)


def test_a_mail_the_server_refused_gives_the_offer_a_new_number(
    operator: User, firm: Firm, mailbox: type[Mailbox]
) -> None:
    offer = planned_offer(operator, firm, NOON)

    def refuse() -> None:
        raise NotSentError("not taken")

    mailbox.on_send = refuse
    moment = LEAVES
    while held(offer.mail)[0] != "draft":
        queue.send_outreach_mail(offer.mail_id, moment)
        moment += timedelta(hours=1)
        assert moment < LEAVES + timedelta(days=2)
    offer.refresh_from_db()
    assert (offer.state, offer.number) == ("draft", "2026-14")


@pytest.mark.parametrize("result", [OfferAnswer.ACCEPTED, OfferAnswer.UNDELIVERED])
def test_a_late_failure_leaves_an_answered_offer_alone(
    operator: User, firm: Firm, mailbox: type[Mailbox], result: OfferAnswer
) -> None:
    offer = planned_offer(operator, firm, NOON)
    day = date(2026, 12, 24) if result == OfferAnswer.ACCEPTED else None

    def answer_first() -> None:
        queue.send_outreach_mail(offer.mail_id, LEAVES + queue.LEASE_DURATION + MINUTE)
        assert held(offer.mail) == ("uncertain", "")
        answer(operator, offer.mail, result, day)
        raise NotSentError(code=MailFailure.CREDENTIALS_REJECTED)

    mailbox.on_send = answer_first
    queue.send_outreach_mail(offer.mail_id, LEAVES)
    assert held(offer.mail) == ("uncertain", "")
    offer.refresh_from_db()
    assert (offer.state, offer.number) == (result, "2026-13")
    # What the failure says about the mailbox holds all the same.
    assert SenderDetails.objects.get().mailbox_refused_at is not None


def test_a_late_failure_takes_a_promised_day_back_with_the_offer(
    operator: User, firm: Firm, mailbox: type[Mailbox]
) -> None:
    offer = planned_offer(operator, firm, NOON)

    def promise_first() -> None:
        queue.send_outreach_mail(offer.mail_id, LEAVES + queue.LEASE_DURATION + MINUTE)
        answer(operator, offer.mail, OfferAnswer.TALKING, open_until=date(2027, 2, 28))
        answer(operator, offer.mail, OfferAnswer.NONE)
        raise NotSentError(code=MailFailure.CREDENTIALS_REJECTED)

    mailbox.on_send = promise_first
    queue.send_outreach_mail(offer.mail_id, LEAVES)
    offer.refresh_from_db()
    assert (offer.state, offer.extended_until) == (OfferState.DRAFT, None)


def test_after_a_restore_a_planned_offer_may_have_left(operator: User, firm: Firm) -> None:
    offer = planned_offer(operator, firm, NOON)
    hold_after_restore("recovery", LEAVES)
    assert held(offer.mail)[0] == "uncertain"
    offer.refresh_from_db()
    assert (offer.state, offer.number) == ("open", "2026-13")
    Membership.objects.update(role=WorkspaceRole.VIEWER)
    recipient = offer.mail.recipients.get()
    assert recipient.member_id is not None
    erase_account(recipient.member_id, execute=True)
    assert Offer.objects.get() == offer
    assert OutreachFile.objects.exists()


def test_a_second_restore_of_one_archive_gives_no_number_again(
    operator: User, firm: Firm, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_offer(operator, firm)
    given = []
    for moment in (NOON, NOON + timedelta(hours=2)):
        at(monkeypatch, moment)
        # What the archive holds.
        OfferCounter.objects.update(last=13)
        queue.settle_after_restore(moment)
        submission = write_offer(operator, firm)
        given.append(Offer.objects.get(mail__submission=submission).counter)
        Offer.objects.filter(counter=given[-1]).delete()
    assert 13 < given[0] < given[1]


def test_a_copy_to_the_operator_has_the_pdf_and_binds_nobody(
    operator: User, firm: Firm, mailbox: type[Mailbox]
) -> None:
    submission = write_offer(operator, firm)
    copy = operations.send_copy(Platform(operator), submission, seen(submission, NOON))
    assert copy is not None
    queue.send_outreach_mail(copy.pk, NOON)
    (message,) = mailbox.sent
    assert message.to == [operator.email]
    assert len(message.attachments) == 1
    assert Offer.objects.get().state == OfferState.DRAFT


def test_a_copy_that_is_leaving_is_not_deleted(
    operator: User, firm: Firm, mailbox: type[Mailbox]
) -> None:
    access, submission = Platform(operator), write_offer(operator, firm)
    old = operations.send_copy(access, submission, seen(submission, NOON))
    assert old is not None

    def change_the_price() -> None:
        terms = terms_for(firm, net_price=Decimal(90000))
        offer_operations.rewrite_offer(access, submission, terms)
        operations.send_copy(access, submission, seen(submission, NOON))

    mailbox.on_send = change_the_price
    queue.send_outreach_mail(old.pk, NOON)
    assert held(old) == ("sent", "")


def test_a_copy_of_the_old_price_gives_way_to_the_new_one(
    operator: User, firm: Firm, mailbox: type[Mailbox]
) -> None:
    access, submission = Platform(operator), write_offer(operator, firm)
    old = operations.send_copy(access, submission, seen(submission, NOON))
    offer_operations.rewrite_offer(access, submission, terms_for(firm, net_price=Decimal(90000)))
    new = operations.send_copy(access, submission, seen(submission, NOON))
    assert old is not None
    assert new is not None
    for copy in (old, new):
        queue.send_outreach_mail(copy.pk, NOON)
    (message,) = mailbox.sent
    assert "90.000 TL + KDV" in str(message.body)


def test_an_offer_without_recipients_creates_no_draft(operator: User, firm: Firm) -> None:
    submission = uuid4()
    with pytest.raises(DomainError, match="Choose at least one person"):
        offer_operations.write_offer(Platform(operator), submission, [], terms_for(firm))
    assert not OutreachMail.objects.filter(submission=submission).exists()


def test_an_acceptance_naming_another_offer_is_refused(operator: User, firm: Firm) -> None:
    first = sent_offer(operator, firm)
    second = sent_offer(operator, firm, plant=plant_of(firm, "İkinci GES", latitude=40))
    reply = f"{first.number} sayılı teklifi ve hizmet koşullarını kabul ediyoruz."  # noqa: RUF001 -- Turkish copy.
    with pytest.raises(DomainError, match=f"{first.number}.*{second.number}") as raised:
        offer_operations.record_answer(
            Platform(operator),
            second.mail_id,
            second.mail.revision,
            OfferAnswer.ACCEPTED,
            Acceptance("Ayşe Gök", "Genel Müdür", date(2026, 12, 24), reply),
            "",
        )
    assert raised.value.field == "acceptance"
    second.refresh_from_db()
    assert second.state == OfferState.OPEN

    # The matching offer accepts the exact same sentence.
    offer_operations.record_answer(
        Platform(operator),
        first.mail_id,
        first.mail.revision,
        OfferAnswer.ACCEPTED,
        Acceptance("Ayşe Gök", "Genel Müdür", date(2026, 12, 24), reply),
        "",
    )
    first.refresh_from_db()
    assert first.state == OfferState.ACCEPTED

    # A date or nonexistent number is not mistaken for another offer, nor is naming both.
    for text in (
        "2026-2027 ve 2026-13-01 için kabul ediyoruz.",
        f"{first.number} yerine {second.number} sayılı teklifi kabul ediyoruz.",  # noqa: RUF001 -- Turkish copy.
    ):
        second.mail.refresh_from_db()
        offer_operations.record_answer(
            Platform(operator),
            second.mail_id,
            second.mail.revision,
            OfferAnswer.ACCEPTED,
            Acceptance("Ayşe Gök", "Genel Müdür", date(2026, 12, 24), text),
            "",
        )
    second.refresh_from_db()
    assert second.state == OfferState.ACCEPTED


def test_a_renamed_registered_plant_holds_the_offer_before_and_after_planning(
    operator: User, firm: Firm, mailbox: type[Mailbox]
) -> None:
    plant = Plant.objects.get()
    # Renamed before planning: planning is refused with a plain reason naming the new name.
    sub_before = write_offer(operator, firm)
    Plant.objects.filter(pk=plant.pk).update(name="Yeni Ad GES")
    with pytest.raises(DomainError, match="Yeni Ad GES"):
        plan(operator, sub_before, NOON)

    # Saving the offer again picks up the new name and lets it be planned.
    plant.refresh_from_db()
    offer_operations.rewrite_offer(Platform(operator), sub_before, terms_for(firm, plant=plant))
    (planned,) = plan(operator, sub_before, NOON)
    number_before = Offer.objects.get(mail=planned).number

    # Renamed during the five-minute wait: the worker holds it back with a plain reason.
    Plant.objects.filter(pk=plant.pk).update(name="Son Ad GES")
    queue.send_outreach_mail(planned.pk, LEAVES)
    planned.refresh_from_db()
    assert held(planned) == ("draft", HeldBack.PLANT_GONE)
    assert planned.held_back_detail == "Son Ad GES"
    assert Offer.objects.get(mail=planned).number != number_before
    assert not mailbox.sent
    assert "Son Ad GES" in MailRow(planned, LEAVES).reason

    # Saving the held draft again clears the held-back status and sends with the new name.
    plant.refresh_from_db()
    offer_operations.rewrite_offer(Platform(operator), sub_before, terms_for(firm, plant=plant))
    planned.refresh_from_db()
    assert (planned.held_back, planned.held_back_detail) == ("", "")
    (replanned,) = plan(operator, sub_before, LEAVES)
    queue.send_outreach_mail(replanned.pk, LEAVES + timedelta(minutes=5))
    assert held(replanned) == ("sent", "")
    assert "Son Ad GES" in mailbox.sent[-1].subject
