"""How each kind of mail is composed; the offer's mail and its PDF come from one document."""

from datetime import datetime

from pyracast.outreach import mailbox
from pyracast.outreach.composition import AttachedFile, Composed, compose
from pyracast.outreach.models import (
    ContactReason,
    Offer,
    OutreachKind,
    OutreachMail,
    SenderDetails,
)
from pyracast.outreach.offer_document import OfferDocument, Seller, day
from pyracast.outreach.offer_pdf import draw
from pyracast.outreach.offers import istanbul_day


def seller_of(sender: SenderDetails | None) -> Seller:
    if sender is None:
        return Seller("", "", mailbox.address())
    return Seller(sender.name, sender.phone, mailbox.address(), sender.registration_number)


def document_of(offer: Offer, sender: SenderDetails | None, now: datetime) -> OfferDocument:
    """A draft as it would be sent now; an issued offer as it was sent."""
    if offer.issued_on is None:
        issued_on, seller = istanbul_day(now), seller_of(sender)
    else:
        issued_on = offer.issued_on
        seller = Seller(
            offer.seller_name,
            offer.seller_phone,
            offer.seller_mailbox,
            offer.seller_registration,
        )
    return OfferDocument(
        number=offer.number,
        issued_on=issued_on,
        seller=seller,
        legal_name=offer.legal_name,
        plant_name=offer.plant_name,
        net_price=offer.net_price,
        vat_rate=offer.vat_rate,
        total_price=offer.total_price,
        starts_on=offer.starts_on,
        ends_on=offer.ends_on,
        valid_until=offer.valid_until,
        terms_version=offer.terms_version,
    )


def _greeting(mail: OutreachMail) -> str:
    general = mail.contact is not None and mail.contact.reason == ContactReason.GENERAL_ADDRESS
    return "Merhaba," if general or not mail.recipient_name else f"Sayın {mail.recipient_name},"  # noqa: RUF001 -- Turkish copy.


def compose_offer(
    mail: OutreachMail, document: OfferDocument, sender: SenderDetails | None
) -> Composed:
    facts = {"greeting": _greeting(mail), "offer": document}
    return compose(mail.subject, mail.message, sender, template="offer", facts=facts)


def _compose_reminder(mail: OutreachMail, sender: SenderDetails | None, now: datetime) -> Composed:
    offer = mail.reminded_offer
    assert offer.mail.finished_at is not None  # noqa: S101 -- only a sent offer is reminded of.
    facts = {
        "greeting": _greeting(mail),
        "offer": document_of(offer, sender, now),
        "sent_on": day(istanbul_day(offer.mail.finished_at)),
    }
    return compose(mail.subject, "", sender, template="offer_reminder", facts=facts)


def compose_mail(mail: OutreachMail, sender: SenderDetails | None, now: datetime) -> Composed:
    if mail.kind == OutreachKind.OFFER:
        document = document_of(mail.offer, sender, now)
        composed = compose_offer(mail, document, sender)
        pdf = AttachedFile(document.file_name, draw(document))
        return Composed(composed.text, composed.html, (pdf,))
    if mail.kind == OutreachKind.REMINDER:
        return _compose_reminder(mail, sender, now)
    return compose(mail.subject, mail.message, sender)
