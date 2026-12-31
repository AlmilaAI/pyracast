from collections.abc import Iterator
from datetime import date, timedelta
from decimal import Decimal
from html import unescape
from io import BytesIO
from typing import Any
from uuid import uuid4

import pytest
from django.contrib.auth.models import User
from django.test import Client, override_settings
from django.urls import reverse
from django.utils import timezone
from pypdf import PdfReader

from pyracast.accounts.authorization import Platform
from pyracast.outreach import offer_operations, queue, refusals
from pyracast.outreach.models import (
    Contact,
    Offer,
    OfferState,
    OutreachMail,
    RecipientRole,
    RefusalSource,
    SenderDetails,
)
from pyracast.outreach.people import Addressee, Firm, offered, team
from pyracast.platform_admin.outreach_forms import SenderForm
from pyracast.platform_admin.outreach_offer_forms import LiraField, OfferForm
from tests.support.api import verified_admin
from tests.support.offers import SENTENCE, planned_offer, plant_of, terms_for, typed_firm
from tests.support.outreach import (
    CONNECTED,
    NOON,
    Mailbox,
    add_contact,
    firm_with_team,
    local,
    plan,
    sender,
)
from tests.support.passkeys import PasskeyDevice
from tests.support.step_up import with_proof

pytestmark = pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])
LEAVES = NOON + timedelta(minutes=5)
WEEK_LATER = local("2026-12-31 14:30")
TURKISH = {"accept-language": "tr"}
FORM = {
    "legal_name": "Örnek Enerji Üretim A.Ş.",
    "price": "84.000",
    "starts_on": "2027-01-01",
    "ends_on": "2027-12-31",
    "valid_until": "2027-01-31",
}


@pytest.fixture(autouse=True)
def mailbox(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    Mailbox.reset()
    monkeypatch.setattr(timezone, "now", lambda: NOON)
    with override_settings(**CONNECTED):
        yield


@pytest.fixture
def firm() -> Firm:
    firm, _user = firm_with_team()
    plant_of(firm)
    return firm


@pytest.fixture
def console() -> Client:
    client, user = verified_admin()
    User.objects.filter(pk=user.pk).update(email="deniz@operator.example")
    factor = PasskeyDevice().seed(user, "Phone")
    with_proof(client, user, "mfa", age=0, reauthenticated=True, type=factor.type, id=factor.pk)
    user.refresh_from_db()
    sender(user)
    return client


def operator() -> User:
    return User.objects.get(email="deniz@operator.example")


def url(name: str, *args: object) -> str:
    return reverse(f"admin:workspace_{name}", args=args)


def text(response: Any, status: int = 200) -> str:
    assert response.status_code == status, response.content[:400]
    return " ".join(unescape(response.content.decode()).split())


def write(client: Client, firm: Firm, **changes: Any) -> Any:
    page = client.get(url("email_offer"), {"firm": str(firm.tenant_id), "to": team(firm)[0].key})
    plant = page.context["form"].initial["plant"]
    query = f"?firm={firm.tenant_id}&to={team(firm)[0].key}"
    data = (
        {
            "submission": str(uuid4()),
            "plant": plant,
            "people": page.context["people"],
        }
        | FORM
        | changes
    )
    return client.post(url("email_offer") + query, data)


def sent(console: Client, firm: Firm, **changes: Any) -> Offer:
    offer = planned_offer(operator(), firm, timezone.now(), **changes)
    queue.send_outreach_mail(offer.mail_id, timezone.now() + timedelta(minutes=5))
    return offer


def test_an_offer_goes_from_the_form_to_its_acceptance(console: Client, firm: Firm) -> None:
    query = {"firm": str(firm.tenant_id), "to": team(firm)[0].key}
    page = text(console.get(url("email_text"), query, headers=TURKISH))
    assert "Bedel, dönem ve koşullar; PDF ekli" in page
    form = text(console.get(url("email_offer"), query, headers=TURKISH))
    assert "Yüzde 20 KDV eklenir. Tek fatura, 30 gün vade." in form
    assert "Bu tarihe kadar tekliften dönemezsiniz." in form
    written = write(console, firm)
    submission = OutreachMail.objects.get().submission
    assert written.headers["Location"] == url("email_look", submission)

    look = console.get(url("email_look", submission), headers=TURKISH)
    assert "Pyracast-Teklif-2026-13.pdf" in text(look)
    assert "Gidince teklif 31 Ocak 2027 gününe kadar sizi bağlar." in text(look)
    file = console.get(url("email_draft_file", submission))
    assert file.headers["Content-Type"] == "application/pdf"
    assert "84.000 TL" in PdfReader(BytesIO(file.content)).pages[0].extract_text()
    console.post(url("email_look", submission), {"seen": look.context["seen"], "when": "soon"})
    offer = Offer.objects.get()
    assert offer.state == OfferState.OPEN
    queue.send_outreach_mail(offer.mail_id, LEAVES)

    index = text(console.get(url("emails"), headers=TURKISH))
    assert "Sizi bağlayan teklifler" in index
    assert "84.000 TL + KDV" in index
    assert "31 Ocak 2027 gününe kadar geçerli" in index
    assert console.get(url("email", offer.mail_id)).headers["Location"] == url(
        "email_offer_answer", offer.mail_id
    )
    assert console.get(url("email_file", offer.mail_id)).content == file.content
    accepted = {
        "revision": offer.mail.revision,
        "answer": "accepted",
        "accepted_by": "Ayşe Gök",
        "accepted_role": "Genel Müdür",
        "accepted_on": "2026-12-24",
        "acceptance": SENTENCE,
    }
    console.post(url("email_offer_answer", offer.mail_id), accepted)
    offer.refresh_from_db()
    assert (offer.state, offer.accepted_role) == ("accepted", "Genel Müdür")
    page = text(console.get(url("email_offer_answer", offer.mail_id), headers=TURKISH))
    assert "Kabul edildi" in page
    assert SENTENCE in page
    assert "Sizi bağlayan teklifler" in text(console.get(url("emails"), headers=TURKISH))
    # A page opened before the acceptance cannot take it back.
    old = {"revision": accepted["revision"], "answer": "", "note": "Aradım"}  # noqa: RUF001 -- Turkish copy.
    refused = console.post(url("email_offer_answer", offer.mail_id), old, headers=TURKISH)
    assert "Bu sayfayı açtıktan sonra yanıt değişti." in text(refused, 400)  # noqa: RUF001 -- Turkish copy.
    offer.refresh_from_db()
    assert offer.state == "accepted"


def test_an_acceptance_without_its_evidence_is_not_saved(console: Client, firm: Firm) -> None:
    offer = sent(console, firm)
    answer = {"revision": offer.mail.revision, "answer": "accepted"}
    response = console.post(url("email_offer_answer", offer.mail_id), answer)
    assert text(response, 400).count("Needed for an acceptance.") >= 4
    offer.refresh_from_db()
    assert offer.state == OfferState.OPEN


def test_an_acceptance_after_the_period_is_told_at_its_field(
    console: Client, firm: Firm, monkeypatch: pytest.MonkeyPatch
) -> None:
    offer = sent(
        console,
        firm,
        starts_on=date(2026, 12, 24),
        ends_on=date(2026, 12, 30),
        valid_until=date(2026, 12, 25),
    )
    monkeypatch.setattr(timezone, "now", lambda: WEEK_LATER)
    data = {
        "revision": offer.mail.revision,
        "answer": "accepted",
        "accepted_by": "Ayşe Gök",
        "accepted_role": "Genel Müdür",
        "accepted_on": "2026-12-31",
        "acceptance": SENTENCE,
    }
    page = url("email_offer_answer", offer.mail_id)
    response = console.post(page, data, headers=TURKISH)
    assert "Dönem bu yanıttan önce, 30 Aralık 2026 günü bitti. Yeni teklif gönderin." in text(  # noqa: RUF001 -- Turkish copy.
        response, 400
    )
    assert "Süresi doldu" in text(console.get(page, headers=TURKISH))
    # The next offer does not start from dates that have passed.
    query = {"firm": str(firm.tenant_id), "to": team(firm)[0].key}
    initial = console.get(url("email_offer"), query).context["form"].initial
    assert initial["valid_until"] == date(2027, 1, 30)


def test_an_offer_is_kept_open_to_a_later_day(console: Client, firm: Firm) -> None:
    offer = sent(console, firm)
    page = url("email_offer_answer", offer.mail_id)
    opened = text(console.get(page, headers=TURKISH))
    assert "Teklifi hangi güne kadar açık tutuyoruz?" in opened  # noqa: RUF001 -- Turkish copy.
    assert "Sipariş formu ya da “satın almada” yanıtı buraya girer." in opened  # noqa: RUF001 -- Turkish copy.
    assert "Kaydetmeden önce imza yetkilisini sorun." in opened
    assert console.get(page).context["form"]["open_until"].value() == date(2027, 1, 31)
    revision = offer.mail.revision
    talking = {"revision": revision, "answer": "talking", "open_until": "2027-01-31"}
    console.post(page, talking)
    unpromised = text(console.get(page, headers=TURKISH))
    assert "Yeni günü firmaya yazın" not in unpromised  # noqa: RUF001 -- Turkish copy.
    assert "daha erken bir gün seçmeyin" not in unpromised
    refused = console.post(page, talking | {"revision": revision + 1, "open_until": "2027-01-30"})
    assert "Choose 31 January 2027 or a later day." in text(refused, 400)
    console.post(page, talking | {"revision": revision + 1, "open_until": "2027-02-28"})
    after = text(console.get(page, headers=TURKISH))
    assert "Yeni günü firmaya yazın" in after  # noqa: RUF001 -- Turkish copy.
    assert (
        "2026-13 sayılı teklifimizi 28 Şubat 2027 Pazar günü sonuna kadar uzattık. Bedel ve "  # noqa: RUF001 -- Turkish copy.
        "koşullar aynı." in after  # noqa: RUF001 -- Turkish copy.
    )
    assert "PDF’te 31 Ocak 2027 yazıyor" in after  # noqa: RUF001 -- Turkish copy.
    assert "Firmaya 28 Şubat 2027 gününü yazdıysanız daha erken bir gün seçmeyin." in after  # noqa: RUF001 -- Turkish copy.
    assert "28 Şubat 2027 gününe kadar geçerli" in text(console.get(url("emails"), headers=TURKISH))


def test_an_acceptance_is_confirmed_by_hand(console: Client, firm: Firm) -> None:
    offer = sent(console, firm)
    page = url("email_offer_answer", offer.mail_id)
    press = url("email_offer_confirmation", offer.mail_id)
    accepted = {
        "revision": offer.mail.revision,
        "answer": "accepted",
        "accepted_by": "Mehmet Kaya",
        "accepted_role": "Genel Müdür",
        "accepted_on": "2026-12-24",
        "acceptance": SENTENCE,
    }
    console.post(page, accepted)
    waiting = text(console.get(page, headers=TURKISH))
    assert "Gönderilecek teyit" in waiting
    assert "Sayın Mehmet Kaya, Kabulünüzü aldık, teşekkür ederiz." in waiting  # noqa: RUF001 -- Turkish copy.
    # It goes to who accepted and to whom we wrote.
    assert "<span>Mehmet Kaya</span>" in waiting
    assert "<span>Ayşe Gök</span>" in waiting
    old = console.post(press, {"revision": offer.mail.revision}, follow=True, headers=TURKISH)
    assert "Bu sayfayı açtıktan sonra yanıt değişti." in text(old)  # noqa: RUF001 -- Turkish copy.
    assert "Teyidi gönderdim" in text(old)
    done = console.post(press, {"revision": offer.mail.revision + 1}, follow=True, headers=TURKISH)
    assert "24 Aralık 2026 günü teyit edildi" in text(done)  # noqa: RUF001 -- Turkish copy.
    assert "Teyidi gönderdim" not in text(done)


def test_an_offer_that_may_have_left_is_told_apart_until_its_answer(
    console: Client, firm: Firm
) -> None:
    offer = sent(console, firm)
    OutreachMail.objects.filter(pk=offer.mail_id).update(status="uncertain")
    assert "Not known" in text(console.get(url("emails_sent")))
    page = url("email_offer_answer", offer.mail_id)
    console.post(page, {"revision": offer.mail.revision, "answer": "talking"})
    offer.refresh_from_db()
    assert offer.state == OfferState.TALKING
    assert "Not known" not in text(console.get(url("emails_sent")))


def test_the_copy_of_an_offer_shows_that_it_left(console: Client, firm: Firm) -> None:
    write(console, firm)
    submission = OutreachMail.objects.get().submission
    page = url("email_look", submission)
    console.post(
        page, {"seen": console.get(page).context["seen"], "when": "soon", "action": "copy"}
    )
    copy = OutreachMail.objects.get(copy_of__isnull=False)
    queue.send_outreach_mail(copy.pk, LEAVES)
    assert "Size gelen kopya: Gönderildi, " in text(console.get(page, headers=TURKISH))


def test_a_company_without_a_workspace_types_its_plant(console: Client) -> None:
    typed = typed_firm(operator())
    contact = Contact.objects.get()
    query = f"?name={typed.name}&to=contact-{contact.pk}"
    shown = console.get(url("email_offer") + query)
    form = shown.context["form"]
    assert "plant" not in form.initial
    data = FORM | {
        "submission": str(uuid4()),
        "plant_name": "Göl GES",
        "people": shown.context["people"],
    }
    console.post(url("email_offer") + query, data)
    offer = Offer.objects.get()
    assert (offer.plant_name, offer.plant) == ("Göl GES", None)
    assert offer.typed_firm_key


def test_letters_pasted_in_two_parts_become_one(console: Client) -> None:
    contact_of = typed_firm(operator())
    query = f"?name={contact_of.name}&to=contact-{Contact.objects.get().pk}"
    shown = console.get(url("email_offer") + query)
    data = FORM | {
        "submission": str(uuid4()),
        "legal_name": "C\u0327ig\u0306dem A.S\u0327.",
        "people": shown.context["people"],
    }
    console.post(url("email_offer") + query, data | {"plant_name": "Go\u0308l  GES"})
    offer = Offer.objects.get()
    assert (offer.plant_name, offer.legal_name) == ("Göl GES", "Çiğdem A.Ş.")
    file = console.get(url("email_draft_file", offer.mail.submission))
    assert "Göl GES için · Çiğdem A.Ş." in PdfReader(BytesIO(file.content)).pages[0].extract_text()


def test_a_note_is_saved_without_the_answer_beside_it(console: Client, firm: Firm) -> None:
    offer = sent(console, firm)
    page = url("email_offer_answer", offer.mail_id)
    assert "Change the answer" not in text(console.get(page))
    revision = offer.mail.revision
    console.post(page, {"revision": revision, "answer": "talking", "note": "Aradım"})  # noqa: RUF001 -- Turkish copy.
    assert "Change the answer" in text(console.get(page))
    slipped = {"revision": revision, "answer": "declined", "note": "Ocakta", "action": "note"}
    console.post(page, slipped)
    row = OutreachMail.objects.get()
    assert (Offer.objects.get().state, row.note) == (OfferState.TALKING, "Ocakta")
    long = console.post(page, slipped | {"note": "x" * 2001})
    assert "data-error-summary" in text(long, 400)
    assert OutreachMail.objects.get().note == "Ocakta"
    console.post(page, slipped | {"revision": row.revision, "action": ""})
    assert Offer.objects.get().state == OfferState.DECLINED


def test_a_sent_offer_has_no_draft_pages(console: Client, firm: Firm) -> None:
    offer = sent(console, firm)
    submission = offer.mail.submission
    assert console.get(url("email_offer_edit", submission)).headers["Location"] == url(
        "email", offer.mail_id
    )
    assert console.get(url("email_draft_file", submission)).status_code == 404


def test_the_next_offer_starts_from_the_last(console: Client, firm: Firm) -> None:
    write(console, firm, price="96.000,50", valid_until="2027-01-15")
    other, _user = firm_with_team("Göl Örnek")
    plant_of(other, "Göl GES")
    query = {"firm": str(other.tenant_id), "to": team(other)[0].key}
    initial = console.get(url("email_offer"), query).context["form"].initial
    assert (initial["price"], initial["valid_until"]) == ("96.000,50", date(2027, 1, 15))
    assert "legal_name" not in initial
    again = console.get(url("email_offer"), {"firm": str(firm.tenant_id), "to": team(firm)[0].key})
    assert again.context["form"].initial["legal_name"] == FORM["legal_name"]


@pytest.mark.parametrize(
    ("now", "starts_on", "ends_on"),
    [
        ("2026-12-31 23:55", date(2027, 1, 1), date(2027, 12, 31)),
        ("2027-01-01 00:05", date(2027, 2, 1), date(2028, 1, 31)),
        ("2027-01-29 10:00", date(2027, 3, 1), date(2028, 2, 29)),
    ],
)
def test_a_new_offer_does_not_propose_a_period_a_year_away(
    console: Client,
    firm: Firm,
    monkeypatch: pytest.MonkeyPatch,
    now: str,
    starts_on: date,
    ends_on: date,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: local(now))
    query = {"firm": str(firm.tenant_id), "to": team(firm)[0].key}
    initial = console.get(url("email_offer"), query).context["form"].initial
    assert (initial["starts_on"], initial["ends_on"]) == (starts_on, ends_on)


def test_the_plant_of_another_company_cannot_be_offered(console: Client, firm: Firm) -> None:
    other, _user = firm_with_team("Göl Örnek")
    response = write(console, firm, plant=plant_of(other).pk)
    assert response.status_code == 400
    assert not Offer.objects.exists()


def test_a_draft_offer_is_changed_on_its_own_page(console: Client, firm: Firm) -> None:
    write(console, firm)
    submission = OutreachMail.objects.get().submission
    assert console.get(url("email_edit", submission)).status_code == 404
    page = console.get(url("email_offer_edit", submission))
    assert "Step 2 of 3 · Ayşe Gök · Örnek Enerji" in text(page)
    assert 'value="84.000"' in text(page)
    plant = page.context["form"].initial["plant"]
    console.post(
        url("email_offer_edit", submission),
        FORM | {"submission": submission, "plant": getattr(plant, "pk", plant), "price": "90.000"},
    )
    assert Offer.objects.get().total_price == Decimal(108000)


def test_the_offer_page_names_the_person_and_the_company(console: Client, firm: Firm) -> None:
    query = {"firm": str(firm.tenant_id), "to": team(firm)[0].key}
    page = text(console.get(url("email_offer"), query))
    assert "Step 2 of 3 · Ayşe Gök · Örnek Enerji" in page


def test_an_offer_goes_to_one_company(console: Client, firm: Firm) -> None:
    other = typed_firm(operator(), "Başka Enerji")
    empty = console.get(url("email_offer"), {"firm": str(firm.tenant_id)}, follow=True)
    assert "An offer goes to one company." in text(empty)
    contact = other.contacts()[0]
    two_firms = (
        f"{url('email_offer')}?firm={firm.tenant_id}&to={team(firm)[0].key}"
        f"&name={other.name}&to=contact-{contact.pk}"
    )
    response = console.get(two_firms, follow=True)
    assert "An offer goes to one company." in text(response)


def test_a_reminder_needs_a_look_at_the_inbox(
    console: Client, firm: Firm, monkeypatch: pytest.MonkeyPatch
) -> None:
    offer = sent(console, firm)
    assert "Prepare the reminder" not in text(console.get(url("emails")))
    monkeypatch.setattr(timezone, "now", lambda: WEEK_LATER)
    assert "Hatırlatmayı hazırla" in text(console.get(url("emails"), headers=TURKISH))  # noqa: RUF001 -- Turkish copy.
    response = console.post(url("email_reminder", offer.mail_id), follow=True, headers=TURKISH)
    look = text(response)
    assert "Gelen kutuma baktım, yanıt yok" in look  # noqa: RUF001 -- Turkish copy.
    assert url("email_offer_answer", offer.mail_id) in look
    assert "Pyracast-Teklif-2026-13.pdf" in look
    reminder = OutreachMail.objects.get(kind="reminder")
    address = url("email_look", reminder.submission)
    pressed = {"seen": response.context["seen"], "when": "soon"}
    looked_at = console.get(url("email_draft_file", reminder.submission)).content
    assert looked_at == console.get(url("email_file", offer.mail_id)).content
    assert "Look in your inbox first." in text(console.post(address, pressed), 400)
    console.post(address, pressed | {"inbox_checked": "on"})
    reminder.refresh_from_db()
    assert reminder.status == "planned"
    frozen = console.get(url("email_file", offer.mail_id)).content
    assert console.get(url("email_file", reminder.pk)).content == frozen
    waiting = text(console.get(url("email", reminder.pk)))
    assert "record the answer there" in waiting


def test_a_reminder_that_comes_too_early_is_refused_in_words(console: Client, firm: Firm) -> None:
    offer = sent(console, firm)
    response = console.post(url("email_reminder", offer.mail_id), follow=True)
    assert "seven days after an offer" in text(response)


@pytest.mark.parametrize(
    ("typed", "price"),
    [
        ("84.000", "84000"),
        ("84,000", "84000"),
        ("84000", "84000"),
        ("84.000,50 TL", "84000.50"),
        ("84,000.50", "84000.50"),
        ("1.250.000", "1250000"),
        ("9.999.999,99", "9999999.99"),
        ("84.000TL ", "84000"),
        ("", None),
        ("84.0", None),
        ("8.40.000", None),
        ("84.000.50", None),
        ("99", None),
        ("10.000.000", None),
        ("-84.000", None),
    ],
)
def test_a_price_is_read_as_it_is_written(typed: str, price: str | None) -> None:
    form = OfferForm(Firm("Göl Örnek"), {"price": typed})
    assert isinstance(form.fields["price"], LiraField)
    assert ("price" in form.errors) is (price is None)
    if price:
        assert form.cleaned_data["price"] == Decimal(price)


@pytest.mark.parametrize(
    ("changes", "field"),
    [
        ({"ends_on": "2027-01-01"}, "ends_on"),
        ({"ends_on": "2031-01-01"}, "ends_on"),
        ({"valid_until": "2026-12-23"}, "valid_until"),
        ({"valid_until": "2027-08-01"}, "valid_until"),
        ({"ends_on": "2027-01-15"}, "valid_until"),
        ({"opening": "Hatayı %40 azaltır."}, "opening"),  # noqa: RUF001 -- Turkish copy.
        ({"opening": "Hatayı yüzde kırk azaltır."}, "opening"),  # noqa: RUF001 -- Turkish copy.
        ({"plant_name": "Göl GES %40"}, "plant_name"),
        ({"opening": "Bedel 70.000 TL olur."}, "opening"),
        ({"opening": "Bedel 70.000TL olur."}, "opening"),
        ({"opening": "Bedel yetmiş bin lira olur."}, "opening"),
        ({"opening": "Tahmin her gün 09:00'da gelir."}, "opening"),
    ],
)
def test_an_offer_that_cannot_hold_is_refused_at_its_field(
    changes: dict[str, str], field: str
) -> None:
    data = FORM | {"submission": str(uuid4()), "plant_name": "Göl GES"} | changes
    form = OfferForm(Firm("Göl Örnek"), data)
    assert list(form.errors) == [field]


def test_undrawable_pdf_characters_are_refused_at_the_form(console: Client, firm: Firm) -> None:
    for field, bad, char in (
        ("plant_name", "Güneş Ⅱ GES", "Ⅱ"),
        ("legal_name", "Güneş Ⅱ A.Ş.", "Ⅱ"),
    ):
        data = FORM | {"submission": str(uuid4()), "plant_name": "Göl GES", field: bad}
        form = OfferForm(Firm("Göl Örnek"), data)
        assert list(form.errors) == [field]
        assert char in str(form.errors[field])

    # The opening stands in the mail alone.
    data = FORM | {"submission": str(uuid4()), "plant_name": "Göl GES", "opening": "Merhaba ☀"}
    assert OfferForm(Firm("Göl Örnek"), data).is_valid()

    # A registered plant record with an undrawable character is refused on the plant field.
    bad_plant = plant_of(firm, "Güneş Ⅱ GES", latitude=38.2)
    registered = OfferForm(firm, FORM | {"submission": str(uuid4()), "plant": str(bad_plant.pk)})
    assert list(registered.errors) == ["plant"]
    assert "Ⅱ" in str(registered.errors["plant"])

    # Sender form refuses undrawable characters on seller fields.
    sender_form = SenderForm(
        {
            "name": "Deniz Ⅱ",
            "phone": "0500 000 00 00",
            "address": "Örnek Mah. No: 1",
            "registration_number": "123",
        }
    )
    assert list(sender_form.errors) == ["name"]
    assert "Ⅱ" in str(sender_form.errors["name"])

    # An existing seller record with an undrawable character blocks creating an offer.
    SenderDetails.objects.filter(pk=1).update(name="Deniz Ⅱ")
    member = team(firm)[0]
    good_plant = plant_of(firm, "Temiz GES", latitude=38.3)
    offer_url = f"{reverse('admin:workspace_email_offer')}?firm={firm.tenant_id}&to={member.key}"
    opened = console.get(offer_url)
    response = console.post(
        offer_url,
        FORM
        | {
            "submission": str(uuid4()),
            "people": opened.context["people"],
            "plant": str(good_plant.pk),
        },
    )
    assert response.status_code == 400
    assert "Ⅱ" in response.content.decode()
    assert not Offer.objects.exists()


def test_confirmation_recipients_leave_out_who_refuses_company_mail(
    console: Client, firm: Firm
) -> None:
    operator = User.objects.get(is_superuser=True)
    add_contact(operator, firm, "bob@ornek.example", name="Bob Signer")
    by_addr = {person.address: person for person in offered(firm).everyone}
    alice = team(firm)[0]
    bob = by_addr["bob@ornek.example"]

    sub = uuid4()
    offer_operations.write_offer(
        Platform(operator),
        sub,
        [Addressee(alice, RecipientRole.TO), Addressee(bob, RecipientRole.TO)],
        terms_for(firm),
    )
    (mail,) = plan(operator, sub, NOON)
    queue.send_outreach_mail(mail.pk, LEAVES)

    # Alice refuses company mail; Bob accepts.
    refusals.record_recipient_refusals(
        [mail.recipients.get(address=alice.address)], RefusalSource.LINK, LEAVES
    )
    offer_operations.record_answer(
        Platform(operator),
        mail.pk,
        mail.revision,
        offer_operations.OfferAnswer.ACCEPTED,
        offer_operations.Acceptance("Bob Signer", "Director", date(2026, 12, 24), SENTENCE),
        "",
    )
    page = console.get(reverse("admin:workspace_email_offer_answer", args=(mail.pk,)))
    assert [p.address for p in page.context["confirmation_to"]] == ["bob@ornek.example"]
    assert page.context["acceptor_in_to"] is True
    confirmation_section = (
        page.content.decode().split("Confirmation to send", 1)[1].split("</section>", 1)[0]
    )
    assert "bob@ornek.example" in confirmation_section
    assert alice.address not in confirmation_section
