"""What the operator sends by hand from the mailbox, in the thread the firm already reads."""

from django.template.loader import render_to_string
from django.utils import timezone

from pyracast.outreach.models import Invoice, Offer
from pyracast.outreach.offer_document import day
from pyracast.outreach.offer_mail import document_of
from pyracast.outreach.people import greeting


def _letter(template: str, offer: Offer, **facts: str) -> str:
    document = document_of(offer, None, timezone.now())
    return render_to_string(f"offer/{template}.txt", {"offer": document, **facts}).strip()


def confirmation(offer: Offer) -> str:
    assert offer.accepted_on is not None  # noqa: S101 -- only an acceptance is confirmed.
    late = offer.accepted_on > offer.valid_until
    return _letter(
        "confirmation",
        offer,
        greeting=greeting(offer.accepted_by, None),
        accepted=f"{offer.accepted_by}, {offer.accepted_role}, {day(offer.accepted_on)}",
        open_until=day(max(offer.last_day, offer.accepted_on)) if late else "",
    )


def late_invoice(invoice: Invoice) -> str:
    return _letter(
        "late_invoice",
        invoice.offer,
        greeting=greeting(invoice.offer.accepted_by, None),
        invoice=invoice.number,
        due=day(invoice.due_on),
    )


def extension(offer: Offer) -> str:
    return _letter(
        "extension",
        offer,
        greeting=greeting(offer.mail.recipient_name, offer.mail.contact),
        open_until=day(offer.last_day, weekday=True),
    )
