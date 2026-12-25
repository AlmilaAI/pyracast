"""How each kind of mail is composed; the offer's mail and its PDF come from one document."""

from dataclasses import replace
from datetime import datetime

from pyracast.outreach import mailbox
from pyracast.outreach.composition import AttachedFile, Composed, compose
from pyracast.outreach.models import Offer, OutreachKind, OutreachMail, SenderDetails
from pyracast.outreach.offer_document import OfferDocument, Seller, day
from pyracast.outreach.offer_pdf import draw
from pyracast.outreach.offer_terms import TERMS_VERSION
from pyracast.outreach.offers import istanbul_day, offer_to_replace
from pyracast.outreach.people import greeting, regions_mailing_their_firm
from pyracast.outreach.plans import reads_plan


def seller_of(sender: SenderDetails | None) -> Seller:
    if sender is None:
        return Seller("", "", mailbox.address())
    return Seller(
        sender.name, sender.phone, mailbox.address(), sender.registration_number, sender.address
    )


def document_of(offer: Offer, sender: SenderDetails | None, now: datetime) -> OfferDocument:
    """A draft as it would be sent now; an issued offer as it was sent."""
    if offer.issued_on is None:
        issued_on, seller, terms_version = istanbul_day(now), seller_of(sender), TERMS_VERSION
        replaced = offer_to_replace(offer)
    else:
        issued_on, terms_version = offer.issued_on, offer.terms_version
        replaced = offer.replaces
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
        terms_version=terms_version,
        reads_plan=reads_plan(offer.plant, offer.starts_on),
        # Not where the forecasts are off: the offer says that they end without a yes.
        mails_the_firm=offer.plant is not None
        and offer.plant.region.delivery_ends_at is None
        and offer.plant.region_id in regions_mailing_their_firm([offer.plant.region_id]),
        replaces=replaced.number if replaced else "",
    )


def compose_offer(
    mail: OutreachMail, document: OfferDocument, sender: SenderDetails | None
) -> Composed:
    facts = {"greeting": greeting(mail.recipient_name, mail.contact), "offer": document}
    return compose(mail, sender, template="offer", facts=facts)


def _compose_reminder(mail: OutreachMail, sender: SenderDetails | None, now: datetime) -> Composed:
    offer = mail.reminded_offer
    assert offer.mail.finished_at is not None  # noqa: S101 -- only a sent offer is reminded of.
    facts = {
        "greeting": greeting(mail.recipient_name, mail.contact),
        "offer": replace(document_of(offer, sender, now), valid_until=offer.last_day),
        "sent_on": day(istanbul_day(offer.mail.finished_at)),
    }
    composed = compose(mail, sender, template="offer_reminder", facts=facts)
    # The bytes that left with the offer, never a new drawing.
    files = tuple(AttachedFile(file.name, bytes(file.content)) for file in offer.mail.files.all())
    return replace(composed, files=files)


def compose_mail(mail: OutreachMail, sender: SenderDetails | None, now: datetime) -> Composed:
    if mail.kind == OutreachKind.OFFER:
        document = document_of(mail.offer, sender, now)
        composed = compose_offer(mail, document, sender)
        pdf = AttachedFile(document.file_name, draw(document))
        return replace(composed, files=(pdf,))
    if mail.kind == OutreachKind.REMINDER:
        return _compose_reminder(mail, sender, now)
    return compose(mail, sender)
