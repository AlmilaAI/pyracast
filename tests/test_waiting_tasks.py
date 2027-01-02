from collections.abc import Callable, Iterator
from datetime import date, datetime, timedelta
from typing import Any

import pytest
from allauth.account.models import EmailAddress
from django.contrib.auth.models import User
from django.core import mail
from django.db import connection
from django.test import Client, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone, translation
from pytest_django.fixtures import DjangoAssertNumQueries

from pyracast.accounts.authorization import Platform
from pyracast.accounts.models import OutboundMail, Tenant
from pyracast.errors import ConflictError, DomainError
from pyracast.mail.errors import PermanentlyNotSentError
from pyracast.notifications import outbox, runtime
from pyracast.notifications.models import ReminderRecipient, ReminderSchedule
from pyracast.orchestration.restore_hold import hold_after_restore
from pyracast.outreach import departure, invoice_operations, queue, waiting_mail
from pyracast.outreach.invoice_operations import InvoiceFacts
from pyracast.outreach.models import Invoice, Offer, OutreachMail, ProofRequest, RefusalSource
from pyracast.outreach.offer_operations import OfferAnswer
from pyracast.outreach.people import Firm
from pyracast.outreach.proof_preview import Selection
from pyracast.outreach.proof_release import Action, Authority, close_request, review_request
from pyracast.outreach.refusals import record_recipient_refusals
from pyracast.outreach.waiting import WaitingLine, waiting, waiting_lines
from pyracast.outreach.waiting_mail import tell_what_waits
from pyracast.plants.models import Plant
from pyracast.regions.models import Region, RegionStatus
from pyracast.regions.review import set_review_status
from tests.support.invoices import cancel, confirm, pay, revision_of, write_invoice
from tests.support.mail_returns import came_back, mailed_system, sent_on_day
from tests.support.notifications import save_forecast_schedule
from tests.support.offers import answer, planned_offer, plant_of, typed_firm
from tests.support.outbox import deliver_mail
from tests.support.outreach import (
    CONNECTED,
    NOON,
    Mailbox,
    firm_with_team,
    local,
    platform_operator,
    sender,
)

pytestmark = pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])
TODAY = NOON.date()
ACCEPTED = "Accepted: send the confirmation"
type At = Callable[[str], datetime]


@pytest.fixture(autouse=True)
def mailbox(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(timezone, "now", lambda: NOON)
    Mailbox.reset()
    with override_settings(**CONNECTED), translation.override("en"):
        yield


@pytest.fixture
def at(monkeypatch: pytest.MonkeyPatch) -> At:
    def move(text: str) -> datetime:
        moment = local(text)
        monkeypatch.setattr(timezone, "now", lambda: moment)
        return moment

    return move


@pytest.fixture
def operator() -> User:
    user = platform_operator()
    EmailAddress.objects.create(user=user, email=user.email, primary=True, verified=True)
    sender(user)
    return user


@pytest.fixture
def firm() -> Firm:
    firm, _user = firm_with_team()
    plant_of(firm)
    return firm


def sent_offer(operator: User, firm: Firm, **changes: Any) -> Offer:
    offer = planned_offer(operator, firm, NOON, **changes)
    queue.send_outreach_mail(offer.mail_id, NOON + timedelta(minutes=5))
    return offer


def accepted_offer(operator: User, firm: Firm, **changes: Any) -> Offer:
    offer = sent_offer(operator, firm, **changes)
    answer(operator, offer.mail, OfferAnswer.ACCEPTED, TODAY)
    return offer


def texts(day: str) -> list[str]:
    return [line.text for line in waiting(local(f"{day} 10:00")).lines]


def forecast_mail(region: Region, *addresses: str) -> None:
    set_review_status(region, RegionStatus.APPROVED, now=NOON)
    schedule = ReminderSchedule.objects.create(region=region, enabled=True, effective_from=NOON)
    for address in addresses:
        ReminderRecipient.objects.create(schedule=schedule, address=address, key=address)


def test_plants_we_only_study_make_no_line_no_mail_and_no_list(operator: User, at: At) -> None:
    study = Firm("Study", Tenant.objects.create(name="Study").pk)
    for number in range(49):
        plant = plant_of(study, f"Study {number}", latitude=36 + number / 10)
        forecast_mail(plant.region, *([operator.email] if number % 2 else []))
    for day in ("2026-12-28", "2027-11-30"):
        now = at(f"{day} 10:00")
        assert waiting(now).lines == []
        assert waiting(now).without_an_offer == []
        tell_what_waits(now)
    assert not OutboundMail.objects.exists()


def test_a_yes_asks_for_its_confirmation_its_invoice_and_its_money(
    operator: User, firm: Firm
) -> None:
    offer = accepted_offer(operator, firm)
    (line,) = waiting(NOON).lines
    assert (line.text, line.since, line.offer) == (ACCEPTED, TODAY, offer)
    confirm(operator, offer)
    assert texts("2026-12-24") == []
    assert texts("2026-12-25") == ["Confirmed: write the invoice"]
    write_invoice(operator, offer, "PYR-1", TODAY, date(2027, 1, 24))
    assert texts("2026-12-25") == texts("2027-01-30") == []
    assert texts("2027-01-31") == ["Invoice PYR-1 is 7 days late: look in the bank first"]
    assert texts("2027-02-14") == ["Invoice PYR-1 is 21 days late: telephone"]
    assert texts("2027-03-10") == ["Invoice PYR-1 is 45 days late: decide what to do"]
    pay(operator, offer, TODAY)
    assert texts("2027-03-10") == []


def test_an_acceptance_without_its_confirmation_does_not_hide_a_late_invoice(
    operator: User, firm: Firm, at: At
) -> None:
    offer = accepted_offer(operator, firm)
    write_invoice(operator, offer, "PYR-1", TODAY, date(2027, 1, 24))
    assert texts("2026-12-25") == [ACCEPTED]
    assert tell(at, "2026-12-25 10:00") == 1
    late = "Invoice PYR-1 is 8 days late: look in the bank first"
    assert texts("2027-02-01") == [ACCEPTED, late]
    assert tell(at, "2027-02-01 10:00") == 1
    assert late in str(mail.outbox[-1].body)


def test_a_promised_day_moves_the_late_line(operator: User, firm: Firm) -> None:
    offer = accepted_offer(operator, firm)
    confirm(operator, offer)
    write_invoice(operator, offer, "PYR-1", TODAY, date(2027, 1, 24))
    pay(operator, offer, promised_on=date(2027, 2, 20))
    assert texts("2027-02-26") == []
    assert texts("2027-02-27") == ["Invoice PYR-1 is 7 days late: look in the bank first"]
    pay(operator, offer, promised_on=date(2027, 1, 10))
    assert texts("2027-01-30") == []
    assert len(texts("2027-01-31")) == 1


def test_a_returned_invoice_is_cancelled_and_the_days_of_the_new_one_start_again(
    operator: User, firm: Firm
) -> None:
    offer = accepted_offer(operator, firm)
    confirm(operator, offer)
    first = write_invoice(operator, offer, "PYR-1", TODAY, date(2027, 1, 24))
    cancel(operator, offer)
    first.refresh_from_db()
    assert (str(first), first.cancelled_on) == ("Invoice PYR-1", TODAY)
    assert texts("2027-02-01") == ["Confirmed: write the invoice"]
    write_invoice(operator, offer, "PYR-2", date(2027, 2, 1), date(2027, 3, 3))
    assert texts("2027-03-09") == []
    assert texts("2027-03-10") == ["Invoice PYR-2 is 7 days late: look in the bank first"]


def test_a_returned_invoice_is_asked_for_again_by_mail(operator: User, firm: Firm, at: At) -> None:
    offer = accepted_offer(operator, firm)
    confirm(operator, offer)
    assert tell(at, "2026-12-25 10:00") == 1
    write_invoice(operator, offer, "PYR-1", TODAY, date(2027, 1, 24))
    at("2027-01-05 14:00")
    cancel(operator, offer)
    assert texts("2027-01-05") == []
    (line,) = waiting(local("2027-01-06 10:00")).lines
    assert (line.text, line.since) == ("Confirmed: write the invoice", date(2027, 1, 6))
    assert tell(at, "2027-01-06 10:00") == 1


def test_a_late_invoice_names_the_other_open_ones_of_its_firm(operator: User, firm: Firm) -> None:
    other_firm, _user = firm_with_team("Göl Örnek")
    offers = [
        accepted_offer(operator, firm),
        accepted_offer(operator, firm, plant=plant_of(firm, "Second", latitude=40)),
        accepted_offer(operator, firm, plant=plant_of(firm, "Third", latitude=41)),
        accepted_offer(operator, other_firm, plant=plant_of(other_firm, "Göl GES", latitude=38)),
    ]
    for number, offer in enumerate(offers, 1):
        confirm(operator, offer)
        due = date(2027, 1, 24) if number == 1 else date(2027, 6, 1)
        write_invoice(operator, offer, f"PYR-{number}", TODAY, due)
    pay(operator, offers[2], TODAY)
    (line,) = waiting(local("2027-02-01 10:00")).lines
    assert line.also_open == "This company's other open invoices: PYR-2; together 100.800 TL"


def test_a_payer_is_its_workspace_under_every_name_and_no_namesake(
    operator: User, firm: Firm
) -> None:
    namesake = typed_firm(operator, firm.name)
    renamed = Firm("Renamed", firm.tenant_id)
    offers = [
        accepted_offer(operator, firm),
        accepted_offer(operator, renamed, plant=plant_of(firm, "Second", latitude=40)),
        accepted_offer(operator, namesake, plant_name="Third", legal_name="Third"),
    ]
    for number, offer in enumerate(offers, 1):
        write_invoice(operator, offer, f"PYR-{number}", TODAY, date(2027, 1, 24))

    def named() -> list[str]:
        lines = waiting(local("2027-02-01 10:00")).lines
        return [line.also_open for line in lines if line.task == "late"]

    beside = "This company's other open invoices: {}; together 100.800 TL"
    assert named() == [beside.format("PYR-2"), beside.format("PYR-1"), ""]
    Region.objects.update(deleted_at=NOON)
    Offer.objects.update(plant=None)
    Plant.objects.all().delete()
    OutreachMail.objects.update(tenant=None)
    assert named() == ["", "", ""]


def test_other_open_invoices_keep_owners_in_one_workspace_apart(operator: User, firm: Firm) -> None:
    offers = [
        accepted_offer(operator, firm, legal_name="Sahip A Enerji A.Ş."),
        accepted_offer(
            operator,
            firm,
            plant=plant_of(firm, "Second", latitude=40),
            legal_name="Sahip B Enerji A.Ş.",
        ),
        accepted_offer(
            operator,
            firm,
            plant=plant_of(firm, "Third", latitude=41),
            legal_name="SAHİP A ENERJİ A.Ş.",
        ),
    ]
    for number, offer in enumerate(offers, 1):
        write_invoice(operator, offer, f"PYR-{number}", TODAY, date(2027, 1, 24))

    lines = [line for line in waiting(local("2027-02-01 10:00")).lines if line.task == "late"]
    beside = "This company's other open invoices: {}; together 100.800 TL"
    assert [line.also_open for line in lines] == [
        beside.format("PYR-3"),
        "",
        beside.format("PYR-1"),
    ]


def test_an_offer_without_an_answer_asks_for_a_reminder_and_then_for_a_call(
    operator: User, firm: Firm
) -> None:
    offer = sent_offer(operator, firm)
    assert texts("2026-12-30") == []
    assert texts("2027-01-01") == ["No answer for seven days: prepare the reminder"]
    # 31 January is a Sunday.
    assert texts("2027-01-26") == ["No answer for seven days: prepare the reminder"]
    call = ["The offer ends on 31 January 2027: telephone"]
    assert texts("2027-01-27") == texts("2027-01-31") == call
    assert texts("2027-02-01") == []
    answer(operator, offer.mail, OfferAnswer.TALKING, open_until=date(2027, 2, 28))
    assert texts("2027-01-27") == []
    assert texts("2027-02-26") == ["The offer ends on 28 February 2027: telephone"]
    answer(operator, offer.mail, OfferAnswer.DECLINED)
    assert texts("2027-02-26") == []


def test_nobody_is_asked_to_write_to_a_person_who_refused(operator: User, firm: Firm) -> None:
    offer = sent_offer(operator, firm)
    record_recipient_refusals(
        list(offer.mail.recipients.all()), RefusalSource.TOLD, NOON, recorded_by=operator.pk
    )
    entry = ["Enter 1 refusal in İYS by 29 December 2026"]
    assert texts("2027-01-05") == texts("2027-01-29") == entry


def paid_year(operator: User, firm: Firm) -> Offer:
    offer = accepted_offer(operator, firm)
    confirm(operator, offer)
    write_invoice(operator, offer, "PYR-1", TODAY, date(2027, 1, 24))
    pay(operator, offer, TODAY)
    return offer


def test_a_paid_year_asks_for_the_next_offer(operator: User, firm: Firm, at: At) -> None:
    paid_year(operator, firm)
    renewal = ["The paid year ends on 31 December 2027: write the next offer"]
    assert texts("2027-10-16") == []
    assert texts("2027-10-17") == renewal
    now = at("2027-11-01 11:00")
    year = {"starts_on": date(2028, 1, 1), "ends_on": date(2028, 12, 31)}
    following = planned_offer(operator, firm, now, valid_until=date(2027, 12, 15), **year)
    assert texts("2027-11-01") == renewal
    queue.send_outreach_mail(following.mail_id, now + timedelta(minutes=5))
    assert texts("2027-11-01") == []
    answer(operator, following.mail, OfferAnswer.UNDELIVERED)
    assert texts("2027-11-01") == renewal
    assert renewal[0] not in texts("2028-01-01")


def test_a_next_offer_that_ran_out_unanswered_is_asked_for_again(
    operator: User, firm: Firm, at: At
) -> None:
    paid_year(operator, firm)
    now = at("2027-11-01 11:00")
    year = {"starts_on": date(2028, 1, 1), "ends_on": date(2028, 12, 31)}
    following = planned_offer(operator, firm, now, valid_until=date(2027, 12, 1), **year)
    queue.send_outreach_mail(following.mail_id, now + timedelta(minutes=5))
    renewal = "The paid year ends on 31 December 2027: write the next offer"
    assert renewal not in texts("2027-12-01")
    again = {line.text: line.since for line in waiting_lines(local("2027-12-06 10:00"))}
    assert again[renewal] == date(2027, 12, 2)
    answer(operator, following.mail, OfferAnswer.DECLINED)
    assert renewal not in texts("2027-12-06")


@pytest.mark.parametrize("typed", [True, False])
def test_a_removed_plant_keeps_its_invoice_and_needs_no_next_offer(
    operator: User, firm: Firm, typed: bool
) -> None:
    offer = paid_year(operator, typed_firm(operator) if typed else firm)
    pay(operator, offer)
    Region.objects.update(deleted_at=NOON)
    assert (
        "The paid year ends on 31 December 2027: write the next offer" in texts("2027-10-20")
    ) == typed
    Offer.objects.update(plant=None)
    Plant.objects.all().delete()
    assert Invoice.objects.get().offer == offer
    assert len(texts("2027-10-20")) == 1 + typed


@pytest.mark.parametrize(
    ("archive", "moment"),
    [
        ("postgres/2026/12/24/20261224T030501Z-hourly-0123456789abcdef.dump", "06:05"),
        ("postgres/by-hand.dump", "13:52"),
    ],
)
def test_a_restore_is_told_for_seven_days(archive: str, moment: str) -> None:
    hold_after_restore(archive, NOON)
    told = (
        f"The database went back to 24 December 2026 {moment}. Look in the inbox, the sent folder "
        "and the bank for what came since."
    )
    assert texts("2026-12-24") == texts("2026-12-31") == [told]
    assert texts("2027-01-01") == []


def test_a_year_without_its_religious_holidays_says_so() -> None:
    assert texts("2027-12-31") == []
    missing = (
        "The religious holidays of 2029 are not entered; mails may leave and last days may fall "
        "on them"
    )
    # A year ahead: offers end that late.
    assert texts("2028-01-01") == texts("2029-06-01") == [missing]
    # Until then the fixed holidays count.
    assert departure.workday_after(date(2028, 12, 29)) == date(2029, 1, 2)


@pytest.mark.parametrize("typed", [True, False])
def test_a_plant_whose_firm_gets_our_forecast_is_listed_until_it_accepts(
    operator: User, firm: Firm, typed: bool
) -> None:
    plant = Plant.objects.select_related("region").get()
    forecast_mail(plant.region, "filer@plan.example")
    assert waiting(NOON).without_an_offer == [plant]
    if typed:
        offer = sent_offer(operator, typed_firm(operator, firm.name.upper()))
    else:
        offer = sent_offer(operator, firm)
    assert waiting(NOON).without_an_offer == [plant]
    answer(operator, offer.mail, OfferAnswer.ACCEPTED, TODAY)
    assert waiting(NOON).without_an_offer == []
    assert waiting(local("2028-01-01 10:00")).without_an_offer == [plant]


def test_a_plant_is_no_longer_listed_once_its_forecasts_are_turned_off(
    operator: User, firm: Firm
) -> None:
    plant = Plant.objects.select_related("region").get()
    forecast_mail(plant.region, "filer@plan.example")
    assert waiting(NOON).without_an_offer == [plant]
    Region.objects.update(delivery_ends_at=NOON + timedelta(hours=10))
    assert waiting(NOON).without_an_offer == []


def test_the_list_takes_as_many_queries_for_many_plants_as_for_one(
    operator: User, firm: Firm, django_assert_num_queries: DjangoAssertNumQueries
) -> None:
    accepted_offer(operator, firm)
    forecast_mail(Region.objects.get(), "filer@plan.example")
    sent_offer(operator, firm, plant=plant_of(firm, "First", latitude=36))
    with CaptureQueriesContext(connection) as alone:
        waiting(NOON)
    for number in range(3):
        plant = plant_of(firm, f"Plant {number}", latitude=37 + number)
        forecast_mail(plant.region, f"filer{number}@plan.example")
        sent_offer(operator, firm, plant=plant)
    with django_assert_num_queries(len(alone)):
        assert len(waiting(NOON).without_an_offer) == 3


def tell(at: At, moment: str) -> int:
    now = at(moment)
    tell_what_waits(now)
    return deliver_mail(now)


def test_new_lines_give_one_mail_and_a_day_without_one_none(
    operator: User, firm: Firm, at: At
) -> None:
    accepted_offer(operator, firm)
    accepted_offer(operator, firm, plant=plant_of(firm, "Second", latitude=40))
    assert tell(at, "2026-12-25 09:44") == 0
    assert tell(at, "2026-12-25 09:46") == 1
    (message,) = mail.outbox
    assert (message.subject, message.to) == ("2 tasks wait for you", [operator.email])
    assert str(message.body).count(ACCEPTED) == 2
    assert "Second · Örnek Enerji" in str(message.body)
    assert "/admin/" in str(message.body)
    at("2026-12-24 13:52")
    sent_offer(operator, firm, plant=plant_of(firm, "Third", latitude=41))
    assert tell(at, "2026-12-25 10:30") == tell(at, "2026-12-28 10:00") == 0
    # A week after the third offer left; 1 January is a holiday, then comes the weekend.
    assert tell(at, "2027-01-01 10:00") == tell(at, "2027-01-02 10:00") == 0
    # The server was down on Monday.
    assert tell(at, "2027-01-05 10:00") == 1
    assert mail.outbox[-1].subject == "3 tasks wait for you"
    # What was told last week is still remembered when other finished mail is gone.
    outbox.purge_finished_mail(local("2027-02-01 00:00"), 100)
    assert OutboundMail.objects.count() == 1
    assert tell(at, "2027-01-20 10:00") == 0


def test_the_morning_list_names_once_a_workspace_whose_administrator_no_mail_reaches(
    operator: User, at: At
) -> None:
    system = mailed_system()
    schedule = save_forecast_schedule(system, [], include=True)
    came_back(operator, sent_on_day(schedule, 0), system.member.email)
    assert tell(at, "2026-11-11 10:00") == 1
    (message,) = mail.outbox
    assert "No email reaches the workspace administrator." in str(message.body)
    assert system.tenant.name in str(message.body)
    assert tell(at, "2026-11-12 10:00") == 0


def test_the_morning_list_leaves_with_the_other_mail_of_the_dispatcher(
    operator: User, firm: Firm, at: At
) -> None:
    accepted_offer(operator, firm)
    runtime._tell_what_waits(at("2026-12-25 10:00"))
    assert OutboundMail.objects.get().recipient == operator.email


def test_two_dispatchers_at_once_write_one_list(
    operator: User, firm: Firm, at: At, monkeypatch: pytest.MonkeyPatch
) -> None:
    accepted_offer(operator, firm)
    now = at("2026-12-25 10:00")

    def meanwhile(moment: datetime) -> list[WaitingLine]:
        monkeypatch.setattr(waiting_mail, "waiting_lines", waiting_lines)
        tell_what_waits(moment)
        return waiting_lines(moment)

    monkeypatch.setattr(waiting_mail, "waiting_lines", meanwhile)
    tell_what_waits(now)
    assert OutboundMail.objects.count() == 1


def test_only_an_active_platform_administrator_gets_the_list(
    operator: User, firm: Firm, at: At
) -> None:
    accepted_offer(operator, firm)
    User.objects.create_user("staff", "staff@operator.example", is_staff=True)
    now = at("2026-12-25 10:00")
    tell_what_waits(now)
    assert OutboundMail.objects.get().recipient == operator.email
    User.objects.filter(pk=operator.pk).update(is_active=False)
    assert deliver_mail(now) == 0
    assert OutboundMail.objects.get().last_error == "recipient_unavailable"
    assert tell(at, "2026-12-28 10:00") == 0
    assert OutboundMail.objects.count() == 1


def test_what_was_done_before_the_mail_leaves_is_not_told(
    operator: User, firm: Firm, at: At
) -> None:
    offer = accepted_offer(operator, firm)
    now = at("2026-12-25 10:00")
    tell_what_waits(now)
    confirm(operator, offer)
    assert deliver_mail(now) == 0
    assert OutboundMail.objects.get().last_error == "subject_unavailable"


def test_a_list_that_did_not_leave_is_told_on_the_next_working_day(
    operator: User, firm: Firm, at: At, monkeypatch: pytest.MonkeyPatch
) -> None:
    accepted_offer(operator, firm)

    def refused(*_args: Any, **_kwargs: Any) -> None:
        raise PermanentlyNotSentError

    with monkeypatch.context() as down:
        down.setattr(outbox, "send", refused)
        assert tell(at, "2026-12-25 10:00") == 0
    assert OutboundMail.objects.get().status == "failed"
    assert tell(at, "2026-12-25 10:05") == 0
    assert tell(at, "2026-12-28 10:00") == 1


def test_an_acceptance_stands_while_its_invoice_is_valid(operator: User, firm: Firm) -> None:
    offer = accepted_offer(operator, firm)
    write_invoice(operator, offer, "PYR-1", TODAY, date(2027, 1, 24))
    with pytest.raises(DomainError, match="Cancel the invoice first"):
        answer(operator, offer.mail, OfferAnswer.DECLINED)
    offer.refresh_from_db()
    assert offer.state == "accepted"
    pay(operator, offer, TODAY)
    paid = "accepted offer until 31 December 2027 and its invoice is paid. If the company"
    with pytest.raises(DomainError, match=paid):
        answer(operator, offer.mail, OfferAnswer.DECLINED)
    pay(operator, offer, None)
    answer(operator, offer.mail, OfferAnswer.ACCEPTED, TODAY, "Name corrected")
    cancel(operator, offer)
    answer(operator, offer.mail, OfferAnswer.DECLINED)
    offer.refresh_from_db()
    assert offer.state == "declined"


def test_two_open_pages_write_one_invoice(operator: User, firm: Firm) -> None:
    offer = accepted_offer(operator, firm)
    opened = revision_of(offer)
    write_invoice(operator, offer, "PYR-1", TODAY, date(2027, 1, 24))
    facts = InvoiceFacts("PYR-2", TODAY, date(2027, 1, 24), order_number="", note="")
    with pytest.raises(ConflictError):
        invoice_operations.write_invoice(Platform(operator), offer.mail_id, opened, facts)
    assert Invoice.objects.get().number == "PYR-1"


def request_comparison(name: str = "Copper Vale GES") -> ProofRequest:
    request = {
        "email": "planner@fiction.example",
        "plant_name": name,
        "province": "Bursa",
        "role": "trading_desk",
        "kvkk_notice_version": "2026-12-30",
        "kvkk_acknowledged": True,
    }
    client = Client()
    response = client.post("/api/proof-requests/", request, content_type="application/json")
    assert response.status_code == 202
    return ProofRequest.objects.latest("pk")


def test_comparison_requests_reach_platform_operators_without_requester_information(
    operator: User,
    at: At,
) -> None:
    at("2026-12-30 10:00")
    request_comparison()
    assert tell(at, "2026-12-30 10:01") == 1
    (message,) = mail.outbox
    assert message.to == [operator.email]
    assert isinstance(message, mail.EmailMultiAlternatives)
    assert "1 plant comparison request awaits a reply" in str(message.body)
    for value in ("planner@fiction.example", "Copper Vale", "Bursa"):
        assert value not in str(message.body)
        assert value not in str(message.alternatives)
    request_comparison("South Vale")
    assert tell(at, "2026-12-31 10:00") == 1
    assert "2 plant comparison requests await a reply" in str(mail.outbox[-1].body)
    with translation.override("tr"):
        assert texts("2026-12-31") == [
            "2 santral karşılaştırma talebi yanıt bekliyor"  # noqa: RUF001 -- Turkish copy.
        ]


def test_closing_the_newest_request_does_not_repeat_the_others(operator: User, at: At) -> None:
    at("2026-12-30 10:00")
    request_comparison()
    newest = request_comparison("South Vale")
    assert tell(at, "2026-12-30 10:01") == 1
    close_request(
        Platform(operator), newest.pk, newest.revision, Action.DECLINE, "unsupported_plant"
    )
    assert tell(at, "2026-12-31 10:00") == 0


def review_comparison(
    operator: User, row: ProofRequest, action: Action, first: date, last: date
) -> None:
    row.refresh_from_db()
    review_request(
        Platform(operator),
        row,
        row.revision,
        Selection(None, first, last),
        action,
        authority=Authority("phone_callback", "Called the office.", ""),
        preview_digest="",
        ttl_days=14,
    )


def test_verification_alone_is_not_new_even_after_an_intervening_mail(
    operator: User, at: At
) -> None:
    at("2026-12-30 10:00")
    row = request_comparison()
    assert tell(at, "2026-12-30 10:01") == 1
    review_comparison(operator, row, Action.WAIT, date(2026, 11, 1), date(2026, 11, 30))
    request_comparison("South Vale")
    assert tell(at, "2026-12-31 10:00") == 1
    review_comparison(operator, row, Action.VERIFY, date(2026, 11, 1), date(2026, 11, 30))
    assert tell(at, "2027-01-04 10:00") == 0


def test_a_new_settled_month_brings_a_waiting_request_back_once(operator: User, at: At) -> None:
    at("2026-12-30 10:00")
    row = request_comparison()
    assert tell(at, "2026-12-30 10:01") == 1

    review_comparison(operator, row, Action.WAIT, date(2026, 11, 1), date(2026, 11, 30))
    assert tell(at, "2026-12-31 10:00") == 0
    assert tell(at, "2027-02-17 10:00") == 1
    assert tell(at, "2027-02-18 10:00") == 0
    review_comparison(operator, row, Action.VERIFY, date(2027, 1, 1), date(2027, 1, 31))
    assert tell(at, "2027-02-19 10:00") == 0
    assert texts("2027-02-19") == ["1 plant comparison request awaits a reply"]


def test_unknown_settlement_calendar_never_hides_a_waiting_request(operator: User, at: At) -> None:
    at("2027-12-30 10:00")
    row = request_comparison()
    review_comparison(operator, row, Action.WAIT, date(2027, 11, 1), date(2027, 11, 30))
    assert not any("comparison request" in line for line in texts("2027-12-31"))
    assert "1 plant comparison request awaits a reply" in texts("2028-01-01")


@pytest.mark.parametrize("close_newest", [True, False])
def test_morning_mail_remembers_the_list_at_delivery(
    operator: User, at: At, close_newest: bool
) -> None:
    at("2026-12-30 10:00")
    request_comparison()
    assert tell(at, "2026-12-30 10:01") == 1
    newest = request_comparison("South Vale")
    now = at("2026-12-31 10:00")
    tell_what_waits(now)
    if close_newest:
        close_request(
            Platform(operator), newest.pk, newest.revision, Action.DECLINE, "unsupported_plant"
        )
        assert deliver_mail(now) == 0
    else:
        request_comparison("North Vale")
        assert deliver_mail(now) == 1
        assert "3 plant comparison requests" in str(mail.outbox[-1].body)
    assert tell(at, "2027-01-04 10:00") == 0
