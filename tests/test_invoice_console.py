from collections.abc import Iterator
from datetime import date, timedelta
from html import unescape
from typing import Any

import pytest
from django.contrib.auth.models import User
from django.test import Client, override_settings
from django.urls import reverse
from django.utils import timezone

from pyracast.notifications.models import ReminderRecipient, ReminderSchedule
from pyracast.orchestration.restore_hold import hold_after_restore
from pyracast.outreach import departure, offer_letters, queue
from pyracast.outreach.models import Invoice, Offer, OutreachMail
from pyracast.outreach.offer_operations import OfferAnswer
from pyracast.outreach.people import Firm
from pyracast.regions.models import Region, RegionStatus
from pyracast.regions.review import set_review_status
from tests.support.api import verified_admin
from tests.support.invoices import cancel, confirm, revision_of, write_invoice
from tests.support.offers import answer, planned_offer, plant_of
from tests.support.outreach import CONNECTED, NOON, Mailbox, firm_with_team, local, sender
from tests.support.passkeys import PasskeyDevice
from tests.support.step_up import with_proof

pytestmark = pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])
TODAY = NOON.date()
TURKISH = {"accept-language": "tr"}


@pytest.fixture(autouse=True)
def mailbox(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    Mailbox.reset()
    monkeypatch.setattr(timezone, "now", lambda: NOON)
    with override_settings(**CONNECTED):
        yield


@pytest.fixture
def console() -> Client:
    client, user = verified_admin()
    User.objects.filter(pk=user.pk).update(email="deniz@operator.example")
    factor = PasskeyDevice().seed(user, "Phone")
    with_proof(client, user, "mfa", age=0, reauthenticated=True, type=factor.type, id=factor.pk)
    user.refresh_from_db()
    sender(user)
    return client


@pytest.fixture
def firm() -> Firm:
    firm, _user = firm_with_team()
    plant_of(firm)
    return firm


def operator() -> User:
    return User.objects.get(email="deniz@operator.example")


def accepted(firm: Firm, **changes: Any) -> Offer:
    offer = planned_offer(operator(), firm, NOON, **changes)
    queue.send_outreach_mail(offer.mail_id, NOON + timedelta(minutes=5))
    answer(operator(), offer.mail, OfferAnswer.ACCEPTED, TODAY)
    return offer


def url(name: str, offer: Offer) -> str:
    return reverse(f"admin:workspace_email_{name}", args=(offer.mail_id,))


def text(response: Any, status: int = 200) -> str:
    assert response.status_code == status, response.content[:400]
    return " ".join(unescape(response.content.decode()).split())


def typed(offer: Offer, **changes: str) -> dict[str, str]:
    return {
        "invoice-revision": str(revision_of(offer)),
        "invoice-number": "PYR2026000000001",
        "invoice-issued_on": "2026-12-24",
        "invoice-due_on": "2027-01-23",
        "invoice-order_number": "SAS-4711",
        "invoice-note": "",
    } | {f"invoice-{field}": value for field, value in changes.items()}


def test_an_invoice_is_typed_paid_and_cancelled_on_the_page_of_its_offer(
    console: Client, firm: Firm
) -> None:
    offer = accepted(firm)
    page = url("offer_answer", offer)
    opened = console.get(page, headers=TURKISH)
    assert "Kestiğiniz faturayı girin" in text(opened)  # noqa: RUF001 -- Turkish copy.
    assert opened.context["invoice"].form["due_on"].value() == date(2027, 1, 23)
    console.post(url("invoice", offer), typed(offer))
    standing = text(console.get(page, headers=TURKISH))
    assert "Fatura PYR2026000000001" in standing
    assert "Henüz ödenmedi" in standing
    assert "100.800 TL, KDV dahil" in standing
    assert "SAS-4711" in standing
    assert "Yanıtı değiştirmek için önce faturayı iptal edin." in standing  # noqa: RUF001 -- Turkish copy.

    promise = {"payment-revision": revision_of(offer), "payment-promised_on": "2027-02-20"}
    console.post(url("invoice_payment", offer), promise)
    assert "20 Şubat 2027" in text(console.get(page, headers=TURKISH))
    paid = {
        "payment-revision": revision_of(offer),
        "payment-paid_on": "2026-12-24",
        "payment-note": "200 TL eksik",
    }
    console.post(url("invoice_payment", offer), paid)
    invoice = Invoice.objects.get()
    assert (invoice.paid_on, invoice.promised_on, invoice.note) == (TODAY, None, "200 TL eksik")
    after = text(console.get(page, headers=TURKISH))
    assert "Ödendi" in after
    assert "Ödemeyi değiştir" in after

    console.post(url("invoice_cancellation", offer), {"revision": revision_of(offer)})
    gone = text(console.get(page, headers=TURKISH))
    assert "PYR2026000000001 sayılı fatura 24 Aralık 2026 günü iptal edildi" in gone  # noqa: RUF001 -- Turkish copy.
    assert "Kestiğiniz faturayı girin" in gone  # noqa: RUF001 -- Turkish copy.


def test_what_was_typed_wrong_is_told_on_the_same_page(console: Client, firm: Firm) -> None:
    offer = accepted(firm)
    wrong = console.post(url("invoice", offer), typed(offer, due_on="2026-12-01"))
    assert "The due day does not come before the invoice." in text(wrong, 400)
    assert 'value="PYR2026000000001"' in text(wrong, 400)
    assert not Invoice.objects.exists()
    console.post(url("invoice", offer), typed(offer))
    later = {"payment-revision": revision_of(offer), "payment-paid_on": "2026-12-25"}
    refused = text(console.post(url("invoice_payment", offer), later), 400)
    assert "This day has not come yet." in refused
    declined = {"revision": revision_of(offer), "answer": "declined"}
    response = console.post(url("offer_answer", offer), declined)
    assert "Cancel the invoice first." in str(response.context["form"].errors["answer"])


def test_a_page_opened_before_the_invoice_changed_shows_the_form_that_is_due_now(
    console: Client, firm: Firm
) -> None:
    offer = accepted(firm)
    opened = typed(offer)
    write_invoice(operator(), offer, "PYR-1", TODAY, date(2027, 1, 24))
    refused = console.post(url("invoice", offer), opened)
    assert "Open it again." in text(refused, 400)
    assert 'name="payment-paid_on"' in text(refused, 400)
    payment = {"payment-revision": revision_of(offer), "payment-paid_on": "2026-12-24"}
    cancel(operator(), offer)
    refused = console.post(url("invoice_payment", offer), payment)
    assert "Open it again." in text(refused, 400)
    assert 'name="invoice-number"' in text(refused, 400)


def test_the_invoice_of_a_deleted_workspace_can_still_be_paid(console: Client, firm: Firm) -> None:
    offer = accepted(firm)
    write_invoice(operator(), offer, "PYR-1", TODAY, date(2027, 1, 24))
    Offer.objects.update(plant=None)
    OutreachMail.objects.update(tenant=None)
    assert "Invoice PYR-1" in text(console.get(url("offer_answer", offer)))
    paid = {"payment-revision": revision_of(offer), "payment-paid_on": "2026-12-24"}
    assert console.post(url("invoice_payment", offer), paid).status_code == 302
    assert Invoice.objects.get().paid_on == TODAY


def test_an_offer_that_was_not_accepted_takes_no_invoice(console: Client, firm: Firm) -> None:
    offer = planned_offer(operator(), firm, NOON)
    queue.send_outreach_mail(offer.mail_id, NOON + timedelta(minutes=5))
    assert "Invoice" not in text(console.get(url("offer_answer", offer)))
    assert console.post(url("invoice", offer), typed(offer)).status_code == 404


def test_a_late_invoice_shows_its_step_and_the_text_to_send(
    console: Client, firm: Firm, monkeypatch: pytest.MonkeyPatch
) -> None:
    offer = accepted(firm)
    write_invoice(operator(), offer, "PYR-1", TODAY, date(2027, 1, 24))
    monkeypatch.setattr(timezone, "now", lambda: local("2027-02-01 10:00"))
    page = text(console.get(url("offer_answer", offer), headers=TURKISH))
    assert "PYR-1 sayılı fatura 8 gün gecikti: önce hesaba bakın" in page  # noqa: RUF001 -- Turkish copy.
    assert (
        "PYR-1 sayılı, 24 Ocak 2027 vadeli faturamızın ödemesini hesabımızda göremedik." in page  # noqa: RUF001 -- Turkish copy.
    )
    assert "Hizmetiniz aynen sürüyor." in page

    # Once the offer ended early (or its period is over), the letter drops that assurance.
    offer.ended_on = date(2027, 1, 20)
    offer.end_asked_by = "Ayşe Gök, 20 Ocak"
    offer.save(update_fields=["ended_on", "end_asked_by"])
    ended_page = text(console.get(url("offer_answer", offer), headers=TURKISH))
    assert (
        "PYR-1 sayılı, 24 Ocak 2027 vadeli faturamızın ödemesini hesabımızda göremedik."  # noqa: RUF001 -- Turkish copy.
        in ended_page
    )
    assert "Hizmetiniz aynen sürüyor." not in ended_page

    offer.ended_on = None
    offer.end_asked_by = ""
    offer.save(update_fields=["ended_on", "end_asked_by"])
    monkeypatch.setattr(timezone, "now", lambda: local("2028-01-15 10:00"))
    assert "Hizmetiniz aynen sürüyor." not in offer_letters.late_invoice(offer.invoices.get())


@pytest.fixture
def restored() -> None:
    """Before the session begins: a restore ends every session."""
    hold_after_restore("postgres/2026/12/24/20261224T030501Z-hourly-0123.dump", NOON)


def test_the_overview_stays_without_an_empty_list(console: Client, firm: Firm) -> None:
    empty = text(console.get(reverse("admin:index"), headers=TURKISH))
    assert "Bugün elinizi bekleyenler" not in empty
    assert "geçerli teklifi olmayan santraller" not in empty


@pytest.mark.usefixtures("restored")
def test_the_overview_begins_with_what_waits(
    console: Client, firm: Firm, monkeypatch: pytest.MonkeyPatch
) -> None:
    overview = reverse("admin:index")
    offer = accepted(firm, ends_on=date(2027, 2, 28))
    listed = text(console.get(overview, headers=TURKISH))
    assert listed.index("Bugün elinizi bekleyenler") < listed.index("Hizmet sağlığı")  # noqa: RUF001 -- Turkish copy.
    assert "Veritabanı 24 Aralık 2026 06:05 anına döndü." in listed  # noqa: RUF001 -- Turkish copy.
    assert f'href="{reverse("admin:workspace_emails")}">Veritabanı' in listed  # noqa: RUF001 -- Turkish copy.
    assert f'href="{url("offer_answer", offer)}">Kabul edildi: teyidi gönderin' in listed
    assert "Örnek GES · Örnek Enerji · 24 Aralık 2026 gününden beri" in listed  # noqa: RUF001 -- Turkish copy.
    confirm(operator(), offer)
    monkeypatch.setattr(departure, "RELIGIOUS_HOLIDAYS", {})
    renewal = text(console.get(overview))
    people = reverse("admin:workspace_email_people")
    assert f'href="{people}?firm={firm.tenant_id}">The paid year ends on' in renewal
    assert '<p class="row-title-plain">The religious holidays of 2027' in renewal


def test_the_overview_lists_plants_that_get_our_forecast_without_an_offer(
    console: Client, firm: Firm
) -> None:
    region = Region.objects.get()
    set_review_status(region, RegionStatus.APPROVED, now=NOON)
    schedule = ReminderSchedule.objects.create(region=region, enabled=True, effective_from=NOON)
    address = "filer@plan.example"
    ReminderRecipient.objects.create(schedule=schedule, address=address, key=address)
    listed = text(console.get(reverse("admin:index"), headers=TURKISH))
    assert "Tahminimizi alan, geçerli teklifi olmayan santraller" in listed
    assert f'href="{reverse("admin:workspace_plant", args=(region.pk,))}">Örnek GES</a>' in listed
