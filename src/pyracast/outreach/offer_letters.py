"""What the operator sends by hand from the mailbox, in the thread the firm already reads."""

from django.template.loader import render_to_string
from django.utils import timezone

from pyracast.outreach.models import Invoice, Offer
from pyracast.outreach.offer_document import day
from pyracast.outreach.offer_mail import document_of
from pyracast.outreach.people import greeting_of_mail


def _letter(template: str, offer: Offer, **facts: str) -> str:
    document = document_of(offer, None, timezone.now())
    return render_to_string(f"offer/{template}.txt", {"offer": document, **facts}).strip()


def _named_greeting(name: str) -> str:
    return f"Sayın {name}," if name.strip() else "Merhaba,"  # noqa: RUF001 -- Turkish copy.


def confirmation(offer: Offer) -> str:
    assert offer.accepted_on is not None  # noqa: S101 -- only an acceptance is confirmed.
    late = offer.accepted_on > offer.valid_until
    return _letter(
        "confirmation",
        offer,
        greeting=_named_greeting(offer.accepted_by),
        accepted=f"{offer.accepted_by}, {offer.accepted_role}, {day(offer.accepted_on)}",
        open_until=day(max(offer.last_day, offer.accepted_on)) if late else "",
    )


def late_invoice(invoice: Invoice) -> str:
    return _letter(
        "late_invoice",
        invoice.offer,
        greeting=_named_greeting(invoice.offer.accepted_by),
        invoice=invoice.number,
        due=day(invoice.due_on),
    )


def extension(offer: Offer) -> str:
    return _letter(
        "extension",
        offer,
        greeting=greeting_of_mail(offer.mail),
        open_until=day(offer.last_day, weekday=True),
    )
