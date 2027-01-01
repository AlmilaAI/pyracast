from collections.abc import Iterator
from dataclasses import replace
from datetime import date, datetime, timedelta
from html import unescape
from typing import Any
from uuid import uuid4

import pytest
from allauth.account.models import EmailAddress
from django.contrib.auth.models import User
from django.core import mail
from django.db import IntegrityError, transaction
from django.test import Client, override_settings
from django.urls import reverse
from django.utils import timezone, translation

from pyracast.accounts.authorization import Platform
from pyracast.accounts.models import Membership, Tenant, WorkspaceRole
from pyracast.errors import ConflictError, DomainError, ErrorCode
from pyracast.notifications.models import ReminderRecipient, ReminderSchedule
from pyracast.outreach import last_mail_letters, offer_operations, queue
from pyracast.outreach.comparisons import Compared
from pyracast.outreach.figures import Hour, Month, compare
from pyracast.outreach.forecast_delivery import turn_off_tonight
from pyracast.outreach.last_mail_letters import end_letter, trial_letter
from pyracast.outreach.last_mail_operations import first_told_day, tell, tell_refusal
from pyracast.outreach.models import Invoice, LastMailDay, Offer, OfferState, OutreachMail
from pyracast.outreach.offer_letters import extension
from pyracast.outreach.offer_mail import document_of
from pyracast.outreach.offer_operations import EarlyEnd, OfferAnswer, answer_of
from pyracast.outreach.people import Firm, team
from pyracast.outreach.waiting import waiting
from pyracast.outreach.waiting_mail import tell_what_waits
from pyracast.plants.models import Plant
from pyracast.platform_admin.offer_rows import offer_state
from pyracast.platform_admin.outreach_offer_forms import OfferForm
from pyracast.regions.models import Region, RegionStatus
from pyracast.regions.review import set_review_status
from tests.support.api import verified_admin
from tests.support.figures import month
from tests.support.invoices import confirm, pay, revision_of, write_invoice
from tests.support.last_mail import named_day
from tests.support.offers import (
    SENTENCE,
    answer,
    planned_offer,
    plant_of,
    typed_firm,
    write_offer,
)
from tests.support.outbox import deliver_mail
from tests.support.outreach import (
    CONNECTED,
    MAILBOX,
    NOON,
    Mailbox,
    firm_with_team,
    local,
    plan,
    platform_operator,
    sender,
)
from tests.support.passkeys import PasskeyDevice
from tests.support.step_up import with_proof

pytestmark = pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])
TODAY = NOON.date()
DAY = timedelta(days=1)
ASKED = "Ms Gök, by email on 24 December"
# A paid period that leaves the offer room to stay open.
LATER = {"starts_on": date(2027, 3, 15), "ends_on": date(2028, 3, 14)}


@pytest.fixture(autouse=True)
def mailbox(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(timezone, "now", lambda: NOON)
    Mailbox.reset()
    with override_settings(**CONNECTED), translation.override("en"):
        yield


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


def sent_offer(operator: User, firm: Firm, **changes: Any) -> Offer:
    offer = planned_offer(operator, firm, timezone.now(), **changes)
    queue.send_outreach_mail(offer.mail_id, timezone.now() + timedelta(minutes=5))
    return offer


def accepted_offer(operator: User, firm: Firm, **changes: Any) -> Offer:
    offer = sent_offer(operator, firm, **changes)
    answer(operator, offer.mail, OfferAnswer.ACCEPTED, TODAY)
    offer.refresh_from_db()
    return offer


def end_early(operator: User, offer: Offer, on: date) -> None:
    offer_operations.record_answer(
        Platform(operator),
        offer.mail_id,
        revision_of(offer),
        OfferAnswer.ENDED,
        None,
        "",
        end=EarlyEnd(on, ASKED),
    )
    offer.refresh_from_db()


def mailed(plant: Plant, language: str = "en", address: str = "filer@plan.example") -> None:
    set_review_status(plant.region, RegionStatus.APPROVED, now=NOON)
    schedule = ReminderSchedule.objects.create(
        region=plant.region, enabled=True, effective_from=NOON, language=language
    )
    ReminderRecipient.objects.create(schedule=schedule, address=address, key=address)


def without_a_plan(hour: Hour) -> Hour:
    return replace(hour, plan=None)


def only_the_first_two_weeks(hour: Hour) -> Hour:
    return hour if hour.day.day <= 14 else replace(hour, production=None)


def compared_months(monkeypatch: pytest.MonkeyPatch, months: list[Month]) -> None:
    monkeypatch.setattr(
        last_mail_letters,
        "compare_plant",
        lambda plant, now: Compared(plant, now, compare(months), public=True),
    )


def test_plants_we_only_study_never_get_a_last_day(
    operator: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant = Tenant.objects.create(name="Study")
    study = Firm("Study", tenant.pk)
    second = User.objects.create_user("second", f"second@{MAILBOX.partition('@')[2]}")
    EmailAddress.objects.create(user=second, email=second.email, primary=True, verified=True)
    Membership.objects.create(tenant=tenant, user=second, role=WorkspaceRole.VIEWER)
    for number in range(49):
        plant = plant_of(study, f"Study {number}", latitude=36 + number / 10)
        if number % 2:
            mailed(plant, address=operator.email)
        else:
            set_review_status(plant.region, RegionStatus.APPROVED, now=NOON)

    for day in ("2026-12-28", "2027-11-30"):
        now = local(f"{day} 10:00")
        monkeypatch.setattr(timezone, "now", lambda now=now: now)
        assert (waiting(now).lines, waiting(now).stopped) == ([], [])
        for plant in Plant.objects.select_related("region__tenant"):
            assert tell_refusal(plant.region, now)
    assert not LastMailDay.objects.exists()
    assert not Region.objects.filter(delivery_ends_at__isnull=False).exists()


def open_day() -> date:
    return LastMailDay.objects.get(closed_as="").day


@pytest.mark.parametrize(
    ("valid_until", "last_mail"),
    [
        pytest.param("2027-01-17", "2027-01-18", id="to-a-sunday"),
        pytest.param("2027-01-19", "2027-01-20", id="to-a-tuesday"),
        pytest.param("2027-03-05", "2027-03-15", id="before-a-holiday"),
        pytest.param("2027-01-08", "2027-01-12", id="earlier-than-the-day"),
    ],
)
def test_the_last_day_follows_the_offer_and_never_comes_back(
    operator: User, firm: Firm, valid_until: str, last_mail: str
) -> None:
    row = named_day(Plant.objects.get(), operator, date(2027, 1, 12))

    sent_offer(operator, firm, valid_until=date.fromisoformat(valid_until), **LATER)

    assert open_day() == date.fromisoformat(last_mail)
    row.refresh_from_db()
    assert row.closed_as == ("" if row.day == open_day() else "moved")


def test_an_offer_kept_open_twice_moves_the_day_twice(operator: User, firm: Firm) -> None:
    named_day(Plant.objects.get(), operator, date(2027, 1, 12), told=False)
    offer = sent_offer(operator, firm, valid_until=date(2027, 1, 17), **LATER)
    for until, last_mail in (
        (date(2027, 1, 29), date(2027, 2, 1)),
        (date(2027, 2, 7), date(2027, 2, 8)),
        (date(2027, 2, 1), date(2027, 2, 8)),
    ):
        answer(operator, offer.mail, OfferAnswer.TALKING, open_until=until)
        assert open_day() == last_mail
    assert LastMailDay.objects.filter(closed_as="moved").count() == 3
    assert LastMailDay.objects.get(closed_as="").trial

    answer(operator, offer.mail, OfferAnswer.DECLINED)
    assert open_day() == date(2027, 2, 8)
    answer(operator, offer.mail, OfferAnswer.ACCEPTED, TODAY)
    assert not LastMailDay.objects.filter(closed_as="").exists()
    assert LastMailDay.objects.filter(closed_as="accepted").count() == 1


def test_an_offer_moves_only_the_day_of_its_own_plant(operator: User, firm: Firm) -> None:
    offered, other = Plant.objects.get(), plant_of(firm, "Göl GES", latitude=38.1)
    for plant in (offered, other):
        named_day(plant, operator, date(2027, 1, 12))

    sent_offer(operator, firm, plant=offered, **LATER)

    days = dict(LastMailDay.objects.filter(closed_as="").values_list("plant", "day"))
    assert days == {offered.pk: date(2027, 2, 1), other.pk: date(2027, 1, 12)}


def test_a_plant_without_a_day_gets_none_from_an_offer(operator: User, firm: Firm) -> None:
    accepted_offer(operator, firm)
    assert not LastMailDay.objects.exists()


def test_a_typed_offer_moves_the_day_of_the_plant_it_means(operator: User, firm: Firm) -> None:
    plant = Plant.objects.select_related("region").get()
    set_review_status(plant.region, RegionStatus.APPROVED, now=NOON)
    named_day(plant, operator, date(2027, 1, 12))
    sent_offer(operator, typed_firm(operator, firm.name.upper()), **LATER)
    assert open_day() == date(2027, 2, 1)


@pytest.mark.parametrize("typed", [False, True])
def test_no_draft_from_before_the_trial_bills_its_days(
    operator: User, firm: Firm, typed: bool
) -> None:
    plant = Plant.objects.select_related("region").get()
    set_review_status(plant.region, RegionStatus.APPROVED, now=NOON)
    receiver = typed_firm(operator, firm.name.upper()) if typed else firm
    draft = write_offer(operator, receiver)
    named_day(plant, operator, date(2027, 1, 12), told=False)

    with pytest.raises(DomainError, match="not on 1 January 2027"):
        plan(operator, draft, NOON)

    assert Offer.objects.get().state == OfferState.DRAFT
    assert open_day() == date(2027, 1, 12)


def test_an_offer_on_trial_stays_open_only_until_its_paid_period(
    operator: User, firm: Firm
) -> None:
    offer = sent_offer(operator, firm, starts_on=date(2027, 2, 8))
    named_day(Plant.objects.get(), operator, date(2027, 2, 1), told=False)

    with pytest.raises(DomainError, match="not on 8 February 2027"):
        answer(operator, offer.mail, OfferAnswer.TALKING, open_until=date(2027, 2, 8))
    assert open_day() == date(2027, 2, 1)

    answer(operator, offer.mail, OfferAnswer.TALKING, open_until=date(2027, 2, 7))
    assert open_day() == date(2027, 2, 8)


def test_an_answer_about_an_older_offer_is_recorded_during_a_trial(
    operator: User, firm: Firm
) -> None:
    offer = sent_offer(operator, firm)
    named_day(Plant.objects.get(), operator, date(2027, 2, 1), told=False)
    answer(operator, offer.mail, OfferAnswer.TALKING)
    offer.refresh_from_db()
    assert offer.state == OfferState.TALKING


def test_the_told_day_lies_after_the_offers(operator: User, firm: Firm) -> None:
    plant = Plant.objects.select_related("region__tenant").get()
    mailed(plant)
    assert first_told_day(plant.region, None, NOON) == date(2027, 1, 4)
    offer = sent_offer(operator, firm)
    day = first_told_day(plant.region, None, NOON)
    assert day == date(2027, 2, 1)

    assert end_letter(plant.region, plant.name, day, NOON) == (
        "The last forecast email for Örnek GES comes on Monday 1 February and covers Tuesday 2 "
        "February. From then on you need a forecast of your own. Your sign-in, past days and "
        "files stay open; no data is deleted.\n\n"
        f"To go on, it is enough to accept offer {offer.number} by the end of Sunday 31 January. "
        "If the decision is still open, write and we will extend it. My telephone: 0500 000 00 00"
    )
    assert tell(Platform(operator), plant.region_id, None, day).day == day


def test_the_letters_are_in_the_language_of_the_emails(
    operator: User, firm: Firm, monkeypatch: pytest.MonkeyPatch
) -> None:
    plant = Plant.objects.select_related("region__tenant").get()
    mailed(plant, "tr")
    day = date(2027, 2, 1)
    compared_months(monkeypatch, [month(date(2026, 11, 1))])
    letter = trial_letter(plant.region, plant, day, NOON)
    assert letter.startswith(
        "Örnek GES için ücretsiz deneme başladı. Son tahmin e-postası 1 Şubat Pazartesi günü "  # noqa: RUF001
        "gelir; süre sonunda ücret doğmaz.\n\nDeneme boyunca günlük tahmin e-postasını "  # noqa: RUF001
    )
    assert "döneminin saat saat karşılaştırmasını da ayrı bir e-postayla" in letter  # noqa: RUF001
    assert "satın alma biriminiz bizden hangi belgeleri ister?" in letter  # noqa: RUF001
    assert end_letter(plant.region, plant.name, day, NOON).endswith(
        "\n\nDevam etmek isterseniz yazın, teklifimizi gönderelim."  # noqa: RUF001
    )
    offer = sent_offer(operator, firm)
    assert (
        f"{offer.number} sayılı teklifi 31 Ocak Pazar günü sonuna kadar kabul etmeniz yeterli."  # noqa: RUF001
        in end_letter(plant.region, plant.name, day, NOON)
    )


@pytest.mark.parametrize(
    ("months", "promised"),
    [
        (
            [month(date(2026, 10, 1)), month(date(2026, 11, 1))],
            "Ekim - Kasım 2026 döneminin saat saat karşılaştırmasını",  # noqa: RUF001
        ),
        ([month(date(2026, 11, 1), change=without_a_plan)], None),
        ([month(date(2026, 11, 1), change=only_the_first_two_weeks)], None),
    ],
    ids=["compared", "no plan", "short record"],
)
def test_the_trial_letter_promises_a_comparison_only_where_there_is_one(
    firm: Firm, monkeypatch: pytest.MonkeyPatch, months: list[Month], promised: str | None
) -> None:
    plant = Plant.objects.select_related("region__tenant").get()
    mailed(plant, "tr")
    compared_months(monkeypatch, months)

    letter = trial_letter(plant.region, plant, date(2027, 2, 1), NOON)

    if promised:
        assert promised.replace(" - ", " – ") in letter  # noqa: RUF001 -- An en dash.
    else:
        assert "karşılaştırmasını" not in letter  # noqa: RUF001


def test_a_plant_that_takes_too_long_to_read_gets_a_trial_letter_without_the_promise(
    firm: Firm, monkeypatch: pytest.MonkeyPatch
) -> None:
    plant = Plant.objects.select_related("region__tenant").get()
    mailed(plant, "tr")

    def too_long(plant: Plant, now: datetime) -> Compared:
        raise DomainError(ErrorCode.INVALID_REQUEST, "Too long.", status=503)

    monkeypatch.setattr(last_mail_letters, "compare_plant", too_long)

    letter = trial_letter(plant.region, plant, date(2027, 2, 1), NOON)

    assert "karşılaştırmasını" not in letter  # noqa: RUF001


@pytest.fixture
def console(operator: User) -> Client:
    client, user = verified_admin()
    factor = PasskeyDevice().seed(user, "Phone")
    with_proof(client, user, "mfa", age=0, reauthenticated=True, type=factor.type, id=factor.pk)
    return client


def shown(response: Any, status: int = 200) -> str:
    assert response.status_code == status, response.content[:400]
    return " ".join(unescape(response.content.decode()).split())


def test_the_offer_of_a_plant_on_trial_starts_after_its_last_day(
    console: Client, operator: User, firm: Firm
) -> None:
    named_day(Plant.objects.get(), operator, date(2027, 1, 12), told=False)
    query = {"firm": str(firm.tenant_id), "to": team(firm)[0].key}
    form = console.get(reverse("admin:workspace_email_offer"), query).context["form"]
    initial = form.initial
    assert initial["valid_until"] == TODAY + 30 * DAY
    assert (initial["starts_on"], initial["ends_on"]) == (date(2027, 1, 24), date(2028, 1, 23))

    typed = {
        "submission": str(uuid4()),
        "plant": initial["plant"],
        "legal_name": "Örnek Enerji",
        "price": "84.000",
        "ends_on": "2027-12-31",
        "valid_until": "2027-01-31",
    }
    early = OfferForm(firm, typed | {"starts_on": "2027-01-31"})
    assert "on trial" in str(early.errors["starts_on"])
    assert OfferForm(firm, typed | {"starts_on": "2027-02-01"}).is_valid()
    LastMailDay.objects.update(closed_as="withdrawn", closed_at=NOON)
    assert OfferForm(firm, typed | {"starts_on": "2027-01-01"}).is_valid()


@pytest.mark.parametrize(
    ("valid_until", "starts_on", "ends_on"),
    [
        (date(2027, 2, 28), date(2027, 3, 1), date(2028, 2, 29)),
        (date(2028, 2, 28), date(2028, 2, 29), date(2029, 2, 28)),
    ],
)
def test_a_year_of_an_offer_on_trial_ends_the_day_before_its_anniversary(
    console: Client,
    operator: User,
    firm: Firm,
    valid_until: date,
    starts_on: date,
    ends_on: date,
) -> None:
    write_offer(operator, firm)
    Offer.objects.update(valid_until=valid_until, ends_on=ends_on)
    named_day(Plant.objects.get(), operator, date(2027, 1, 12), told=False)
    query = {"firm": str(firm.tenant_id), "to": team(firm)[0].key}
    form = console.get(reverse("admin:workspace_email_offer"), query).context["form"]
    assert (form.initial["starts_on"], form.initial["ends_on"]) == (starts_on, ends_on)


def test_an_offer_ends_early_and_stays_accepted_and_paid(
    console: Client, operator: User, firm: Firm
) -> None:
    plant = Plant.objects.select_related("region__tenant").get()
    mailed(plant)
    offer = accepted_offer(operator, firm)
    confirm(operator, offer)
    write_invoice(operator, offer, "PYR-1", TODAY, date(2027, 1, 24))
    page = reverse("admin:workspace_email_offer_answer", args=(offer.mail_id,))
    assert "Cancel the invoice first" in shown(console.get(page))
    pay(operator, offer, TODAY)
    assert "Cancel the invoice first" not in shown(console.get(page))
    last = date(2027, 3, 31)
    assert "record its end on the offer's page first" in tell_refusal(plant.region, NOON)

    end_early(operator, offer, last)

    assert tell_refusal(plant.region, NOON) == ""
    assert (offer.state, offer.ended_on, offer.end_asked_by) == ("accepted", last, ASKED)
    assert (offer.accepted_by, offer.confirmed_on) == ("Ayşe Gök", TODAY)
    assert answer_of(offer) == OfferAnswer.ENDED
    assert Invoice.objects.get().cancelled_on is None
    assert waiting(local("2027-03-31 10:00")).without_an_offer == []
    assert waiting(local("2027-04-01 10:00")).without_an_offer == [plant]
    assert waiting(local("2027-11-30 10:00")).lines == []
    # The told day lies on the last covered one at the earliest.
    assert first_told_day(plant.region, None, NOON) == last

    answer(operator, offer.mail, OfferAnswer.ACCEPTED, TODAY)
    offer.refresh_from_db()
    assert (offer.ended_on, offer.end_asked_by) == (None, "")


def test_the_forecasts_go_on_until_an_early_end(
    operator: User, firm: Firm, monkeypatch: pytest.MonkeyPatch
) -> None:
    plant = Plant.objects.select_related("region").get()
    mailed(plant)
    offer = accepted_offer(operator, firm)
    end_early(operator, offer, date(2027, 1, 14))

    def stop(moment: datetime) -> None:
        monkeypatch.setattr(timezone, "now", lambda: moment)
        turn_off_tonight(Platform(operator), plant.region_id, ASKED)

    with pytest.raises(ConflictError, match="until 14 January 2027"):
        stop(local("2027-01-13 14:00"))
    stop(local("2027-01-14 14:00"))
    assert Region.objects.get().delivery_ends_at == local("2027-01-15 00:00")

    end_early(operator, offer, date(2027, 1, 13))
    assert Region.objects.get().delivery_ends_at == local("2027-01-15 00:00")
    end_early(operator, offer, date(2027, 1, 29))
    assert Region.objects.get().delivery_ends_at is None

    stop(local("2027-01-29 14:00"))
    monkeypatch.setattr(timezone, "now", lambda: local("2027-02-10 14:00"))
    end_early(operator, offer, date(2027, 2, 9))
    assert Region.objects.get().delivery_ends_at == local("2027-01-30 00:00")


def test_a_later_end_takes_the_told_day_away(operator: User, firm: Firm) -> None:
    plant = Plant.objects.get()
    offer = accepted_offer(operator, firm)
    end_early(operator, offer, date(2027, 1, 14))
    row = named_day(plant, operator, date(2027, 1, 14))

    end_early(operator, offer, date(2027, 1, 13))
    assert open_day() == row.day
    end_early(operator, offer, date(2027, 1, 29))

    row.refresh_from_db()
    assert row.closed_as == "accepted"


def test_a_new_offer_takes_the_days_an_early_end_left(operator: User, firm: Firm) -> None:
    old = accepted_offer(operator, firm)
    later = {"starts_on": date(2027, 4, 1), "ends_on": date(2028, 3, 31)}
    with pytest.raises(ConflictError, match="Record its end first"):
        sent_offer(operator, firm, **later)
    end_early(operator, old, date(2027, 3, 31))

    new = sent_offer(operator, firm, **later)

    answer(operator, new.mail, OfferAnswer.ACCEPTED, TODAY)
    with pytest.raises(ConflictError):
        answer(operator, old.mail, OfferAnswer.ACCEPTED, TODAY)


def test_an_offer_left_before_its_first_day_holds_no_day(operator: User, firm: Firm) -> None:
    old = accepted_offer(operator, firm)
    confirm(operator, old)
    end_early(operator, old, TODAY)
    assert waiting(NOON + 2 * DAY).lines == []
    assert sent_offer(operator, firm).state == OfferState.OPEN


@pytest.mark.parametrize("on", [TODAY - DAY, date(2028, 1, 1)])
def test_an_early_end_lies_between_the_yes_and_the_end(
    operator: User, firm: Firm, on: date
) -> None:
    offer = accepted_offer(operator, firm)
    with pytest.raises(DomainError, match="Choose a day between"):
        end_early(operator, offer, on)


def test_only_an_accepted_offer_ends_early(operator: User, firm: Firm) -> None:
    offer = sent_offer(operator, firm)
    with pytest.raises(ConflictError, match="Only an accepted offer"):
        end_early(operator, offer, TODAY)
    with pytest.raises(IntegrityError), transaction.atomic():
        Offer.objects.update(ended_on=TODAY, end_asked_by=ASKED)


def test_the_offer_page_records_the_early_end(console: Client, operator: User, firm: Firm) -> None:
    offer = sent_offer(operator, firm)
    page = reverse("admin:workspace_email_offer_answer", args=(offer.mail_id,))
    assert "it ends early" not in shown(console.get(page))
    answer(operator, offer.mail, OfferAnswer.ACCEPTED, TODAY)
    assert "They accepted, and it ends early" in shown(console.get(page))

    pressed = {
        "revision": OutreachMail.objects.get(pk=offer.mail_id).revision,
        "answer": "ended",
        "acceptance": SENTENCE,
    }
    assert "Needed for an early end." in shown(console.post(page, pressed), 400)
    pressed |= {"ended_on": "2027-01-31", "end_asked_by": ASKED}
    assert "Ended on 31 January 2027" in shown(console.post(page, pressed, follow=True))
    offer.refresh_from_db()
    assert (offer.acceptance, offer.end_asked_by) == (SENTENCE, ASKED)
    assert "Confirmation to send" not in shown(console.get(page))
    assert offer_state(offer, local("2027-01-31 10:00")).label == "Accepted"
    assert offer_state(offer, local("2027-02-01 10:00")).label == "Ended"


def test_an_offer_extension_does_not_promise_forecast_emails(operator: User, firm: Firm) -> None:
    plant = Plant.objects.select_related("region").get()
    mailed(plant)
    offer = sent_offer(operator, firm)
    assert "Bedel ve koşullar aynı. Karar için" in extension(offer)  # noqa: RUF001 -- Turkish copy.
    assert "e-postaları" not in extension(offer)  # noqa: RUF001 -- Turkish copy.


def test_a_yes_that_fits_two_plants_asks_whose_last_day_falls_away(
    console: Client, operator: User, firm: Firm
) -> None:
    offer = sent_offer(operator, typed_firm(operator, firm.name.upper()))
    twin = Tenant.objects.create(name=firm.name)
    plants = [
        Plant.objects.select_related("region").get(),
        plant_of(Firm(twin.name, twin.pk), latitude=38.1),
    ]
    for plant in plants:
        set_review_status(plant.region, RegionStatus.APPROVED, now=NOON)
        named_day(plant, operator, date(2027, 1, 12))

    answer(operator, offer.mail, OfferAnswer.ACCEPTED, TODAY)

    page = console.get(reverse("admin:workspace_email_offer_answer", args=(offer.mail_id,)))
    assert [region.pk for region in page.context["ending_plants"]] == [
        plant.region_id for plant in plants
    ]
    assert LastMailDay.objects.filter(closed_as="").count() == 2


def test_overview_and_our_own_mail_lead_to_the_plant(
    console: Client, operator: User, firm: Firm
) -> None:
    plant, off = Plant.objects.select_related("region").get(), plant_of(firm, "Göl", latitude=38.1)
    for each in (plant, off):
        mailed(each)
    named_day(plant, operator, TODAY)
    Region.objects.filter(pk=off.region_id).update(delivery_ends_at=local("2026-12-24 00:00"))
    links = [
        reverse("admin:workspace_plant_last_mail", args=(plant.region_id,)),
        reverse("admin:workspace_plant", args=(off.region_id,)),
    ]
    page = shown(console.get(reverse("admin:index")))
    assert f'href="{links[0]}">Today is the last forecast email: stop, or give more time' in page
    assert f'href="{links[1]}">Stopped last night: look in the inbox' in page
    assert "Plants whose forecasts are off" in page

    EmailAddress.objects.create(user=operator, email=operator.email, primary=True, verified=True)
    morning = local("2026-12-24 10:00")
    tell_what_waits(morning)
    deliver_mail(morning)
    text = str(mail.outbox[-1].body)
    assert "Today is the last forecast email: stop, or give more time" in text
    assert "Örnek GES" in text


def test_accepting_a_typed_offer_locks_its_single_plant_across_renames(
    operator: User, firm: Firm
) -> None:
    plant = Plant.objects.select_related("region").get()
    mailed(plant)
    typed = typed_firm(operator, firm.name.upper())
    offer = sent_offer(operator, typed)
    assert offer.plant_id is None

    answer(operator, offer.mail, OfferAnswer.ACCEPTED, TODAY)
    offer = Offer.objects.get(pk=offer.pk)
    assert offer.plant_id == plant.pk
    assert offer.typed_firm_key == ""
    write_invoice(operator, offer, "PYR-1", TODAY, date(2027, 1, 24))
    pay(operator, offer, TODAY)

    # Rename the registered plant; stop check and second offers still find the acceptance.
    Plant.objects.filter(pk=plant.pk).update(name="Yeni Ad GES")
    Region.objects.filter(pk=plant.region_id).update(name="Yeni Ad GES")
    plant.refresh_from_db()
    with pytest.raises(ConflictError, match=offer.number):
        turn_off_tonight(Platform(operator), plant.region_id, ASKED)
    with pytest.raises(ConflictError, match=offer.number):
        plan(operator, write_offer(operator, firm, plant=plant), NOON)
    with pytest.raises(ConflictError, match=offer.number):
        plan(operator, write_offer(operator, typed, plant_name="Yeni Ad GES"), NOON)

    # Papers keep the sent plant name and typed-plant copy rules.
    offer = Offer.objects.select_related("mail", "plant__region").get(pk=offer.pk)
    doc = document_of(offer, None, NOON)
    assert (doc.plant_name, doc.reads_plan) == ("Örnek GES", False)

    # Deleting the plant drops renewal tasks while keeping the sent name on the offer.
    Region.objects.filter(pk=plant.region_id).update(deleted_at=NOON)
    assert all(line.task != "renew" for line in waiting(local("2027-11-15 10:00")).lines)
    Plant.objects.filter(pk=plant.pk).delete()
    offer.refresh_from_db()
    assert (offer.plant_id, offer.plant_name) == (None, "Örnek GES")
    assert all(line.task != "renew" for line in waiting(local("2027-11-15 10:00")).lines)


@pytest.mark.parametrize("plant_deleted", [False, True])
def test_correcting_a_typed_acceptance_restores_its_typed_key(
    operator: User, firm: Firm, plant_deleted: bool
) -> None:
    plant = Plant.objects.select_related("region").get()
    set_review_status(plant.region, RegionStatus.APPROVED, now=NOON)
    offer = sent_offer(operator, typed_firm(operator, firm.name.upper()))
    answer(operator, offer.mail, OfferAnswer.ACCEPTED, TODAY)
    offer = Offer.objects.get(pk=offer.pk)
    assert offer.plant_id == plant.pk
    if plant_deleted:
        plant.delete()

    answer(operator, offer.mail, OfferAnswer.DECLINED)
    offer = Offer.objects.get(pk=offer.pk)
    assert offer.plant_id is None
    assert offer.typed_firm_key != ""
