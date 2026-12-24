"""What holds for every offer: its number, the plant and period it takes, and when its mails may
leave. The worker uses these rules too, so nothing here draws a PDF."""

from datetime import date, datetime

from django.db.models import Q
from django.utils import timezone
from django.utils.translation import gettext as _

from pyracast.errors import ConflictError, ErrorCode
from pyracast.outreach import departure
from pyracast.outreach.models import (
    HOLDING,
    HeldBack,
    Offer,
    OfferCounter,
    OfferState,
    OutreachKind,
    OutreachMail,
)
from pyracast.outreach.offer_document import Seller

# The last number given by hand before the console gave them.
_GIVEN_BY_HAND = {2026: 12}
# More than anyone takes between a backup and the restore that forgets them.
_SKIPPED_AFTER_RESTORE = 50


def istanbul_day(moment: datetime) -> date:
    return departure.local(moment).date()


def take_number(*, skip: int = 0) -> tuple[int, int]:
    year = istanbul_day(timezone.now()).year
    counter, _created = OfferCounter.objects.select_for_update().get_or_create(
        year=year, defaults={"last": _GIVEN_BY_HAND.get(year, 0)}
    )
    counter.last += 1 + skip
    counter.save(update_fields=["last"])
    return counter.year, counter.last


def skip_numbers_after_restore() -> None:
    take_number(skip=_SKIPPED_AFTER_RESTORE)


def offer_of(mail: OutreachMail) -> Offer | None:
    """The locked offer the mail carries or reminds of; a copy to the operator has none. A mail
    is always locked before its offer."""
    if mail.copy_of_id is not None or mail.kind == OutreachKind.OWN_TEXT:
        return None
    return Offer.objects.select_for_update().filter(Q(mail=mail) | Q(reminder=mail)).first()


def obstacle(mail: OutreachMail, now: datetime) -> HeldBack | None:
    offer = offer_of(mail)
    if offer is None:
        return None
    if offer.valid_until < istanbul_day(now):
        return HeldBack.OFFER_EXPIRED
    if mail.kind == OutreachKind.REMINDER:
        answered = offer.state != OfferState.OPEN or offer.mail.outcome != ""
        return HeldBack.OFFER_ANSWERED if answered else None
    return None if _plant_is_the_firms(offer, mail) else HeldBack.PLANT_GONE


def _plant_is_the_firms(offer: Offer, mail: OutreachMail) -> bool:
    if offer.plant is None:
        return offer.typed_firm != ""
    region = offer.plant.region
    return region.tenant_id == mail.tenant_id and region.deleted_at is None


def refuse_second_offer(offer: Offer) -> None:
    """The database holds the same rule; this names the offer in the way."""
    same_plant = (
        Q(plant=offer.plant_id)
        if offer.plant_id is not None
        else Q(typed_firm=offer.typed_firm, plant_name__iexact=offer.plant_name)
    )
    other = (
        Offer.objects.filter(same_plant, state__in=HOLDING)
        .exclude(pk=offer.pk)
        .filter(starts_on__lte=offer.ends_on, ends_on__gte=offer.starts_on)
        .filter(Q(state=OfferState.ACCEPTED) | Q(valid_until__gte=offer.issued_on))
    )
    if offer.state != OfferState.ACCEPTED:
        other = other.filter(issued_on__lte=offer.valid_until)
    if found := other.first():
        raise ConflictError(
            ErrorCode.CONFLICT,
            _("Offer %(number)s holds this plant for an overlapping period. Record its end first.")
            % {"number": found.number},
        )


def issue(offer: Offer, issued_on: date, seller: Seller) -> None:
    """From here on the offer binds as soon as its mail leaves."""
    offer.issued_on, offer.state = issued_on, OfferState.OPEN
    offer.seller_name, offer.seller_phone = seller.name, seller.phone
    offer.seller_registration, offer.seller_mailbox = seller.registration, seller.mailbox
    refuse_second_offer(offer)
    offer.save()


def withdraw_unsent(mail: OutreachMail) -> None:
    """Its mail did not leave: a draft again, under a number nobody has seen."""
    offer = offer_of(mail)
    if offer is None or mail.kind != OutreachKind.OFFER:
        return
    offer.year, offer.counter = take_number()
    offer.issued_on, offer.state = None, OfferState.DRAFT
    offer.seller_name = offer.seller_phone = ""
    offer.seller_registration = offer.seller_mailbox = ""
    offer.save()
