"""What the platform operator types about an invoice; every step stands in the offer's history."""

from dataclasses import dataclass
from datetime import date

from django.contrib.admin.models import CHANGE
from django.contrib.auth.models import User
from django.db import transaction
from django.utils import timezone

from pyracast.accounts.authorization import Platform
from pyracast.outreach.models import Invoice, Offer, OfferState, OutreachMail
from pyracast.outreach.offer_operations import refuse_old_page
from pyracast.outreach.offers import istanbul_day
from pyracast.outreach.operations import _log, _operator


@dataclass(frozen=True)
class InvoiceFacts:
    number: str
    issued_on: date
    due_on: date
    order_number: str
    note: str


@dataclass(frozen=True)
class Payment:
    paid_on: date | None
    promised_on: date | None
    note: str


def _begin(access: Platform, mail_id: int, revision: int) -> tuple[User, Offer]:
    """The accepted offer, locked after its mail; from here on every other open page is old."""
    operator = _operator(access)
    mail = OutreachMail.objects.select_for_update().get(pk=mail_id)
    offer = Offer.objects.select_for_update().get(mail=mail, state=OfferState.ACCEPTED)
    refuse_old_page(mail, revision)
    mail.revision += 1
    mail.save(update_fields=["revision"])
    return operator, offer


@transaction.atomic
def write_invoice(access: Platform, mail_id: int, revision: int, facts: InvoiceFacts) -> None:
    operator, offer = _begin(access, mail_id, revision)
    invoice = Invoice.objects.create(
        offer=offer,
        number=facts.number,
        issued_on=facts.issued_on,
        due_on=facts.due_on,
        order_number=facts.order_number,
        note=facts.note,
    )
    _log(operator, offer.mail, CHANGE, f"{invoice} of {invoice.issued_on}, due {invoice.due_on}.")


@transaction.atomic
def record_payment(access: Platform, mail_id: int, revision: int, payment: Payment) -> None:
    operator, offer = _begin(access, mail_id, revision)
    invoice = Invoice.objects.select_for_update().get(offer=offer, cancelled_on=None)
    invoice.paid_on, invoice.promised_on = payment.paid_on, payment.promised_on
    invoice.note = payment.note
    invoice.save(update_fields=["paid_on", "promised_on", "note"])
    state = f"paid on {payment.paid_on}" if payment.paid_on else "not paid"
    promised = f", promised until {payment.promised_on}" if payment.promised_on else ""
    _log(operator, offer.mail, CHANGE, f"{invoice}: {state}{promised}.")


@transaction.atomic
def cancel_invoice(access: Platform, mail_id: int, revision: int) -> None:
    operator, offer = _begin(access, mail_id, revision)
    invoice = Invoice.objects.select_for_update().get(offer=offer, cancelled_on=None)
    invoice.cancelled_on = istanbul_day(timezone.now())
    invoice.save(update_fields=["cancelled_on"])
    _log(operator, offer.mail, CHANGE, f"Cancelled {invoice}.")
