from datetime import date

from django.contrib.auth.models import User

from pyracast.accounts.authorization import Platform
from pyracast.outreach import invoice_operations, offer_operations
from pyracast.outreach.invoice_operations import InvoiceFacts, Payment
from pyracast.outreach.models import Invoice, Offer, OutreachMail


def revision_of(offer: Offer) -> int:
    return OutreachMail.objects.get(pk=offer.mail_id).revision


def confirm(operator: User, offer: Offer) -> None:
    offer_operations.record_confirmation(Platform(operator), offer.mail_id, revision_of(offer))


def write_invoice(operator: User, offer: Offer, number: str, issued_on: date, due: date) -> Invoice:
    facts = InvoiceFacts(number, issued_on, due, order_number="", note="")
    invoice_operations.write_invoice(Platform(operator), offer.mail_id, revision_of(offer), facts)
    return Invoice.objects.get(offer=offer, cancelled_on=None)


def pay(
    operator: User, offer: Offer, paid_on: date | None = None, *, promised_on: date | None = None
) -> None:
    payment = Payment(paid_on, promised_on, note="")
    invoice_operations.record_payment(
        Platform(operator), offer.mail_id, revision_of(offer), payment
    )


def cancel(operator: User, offer: Offer) -> None:
    invoice_operations.cancel_invoice(Platform(operator), offer.mail_id, revision_of(offer))
