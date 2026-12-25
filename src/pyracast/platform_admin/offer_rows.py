"""How the console shows an offer in its lists and pages."""

from dataclasses import dataclass
from datetime import datetime

from django.utils import timezone
from django.utils.translation import gettext as _
from django.utils.translation import pgettext

from pyracast.outreach.models import HOLDING, LAST_DAY, TRANSMITTED, UNSETTLED, Offer, OfferState
from pyracast.outreach.offer_document import lira
from pyracast.outreach.offer_operations import reminder_due
from pyracast.outreach.offers import istanbul_day


@dataclass(frozen=True)
class State:
    badge: str
    label: str


def offer_state(offer: Offer, now: datetime) -> State:
    if offer.state in UNSETTLED and offer.last_day < istanbul_day(now):
        return State("not-configured", pgettext("offer", "Expired"))
    return {
        OfferState.DRAFT: State("pending", _("Draft")),
        OfferState.OPEN: State("waiting", _("No answer recorded")),
        OfferState.TALKING: State("waiting", _("Talking")),
        OfferState.ACCEPTED: State("approved", pgettext("offer", "Accepted")),
        OfferState.DECLINED: State("not-configured", pgettext("offer", "Declined")),
        OfferState.NEW_TERMS: State("not-configured", _("Ended for new terms")),
        OfferState.UNDELIVERED: State("failed", _("Did not arrive")),
    }[OfferState(offer.state)]


@dataclass(frozen=True)
class OfferRow:
    offer: Offer
    now: datetime

    @property
    def state(self) -> State:
        return offer_state(self.offer, self.now)

    @property
    def price(self) -> str:
        return lira(self.offer.net_price)

    @property
    def reminder_due(self) -> bool:
        return reminder_due(self.offer, self.now)


def binding_offers() -> list[OfferRow]:
    """What a firm may still accept, or has accepted for a period that is not over."""
    now = timezone.now()
    offers = (
        Offer.objects.filter(state__in=HOLDING, mail__status__in=TRANSMITTED)
        .select_related("mail")
        .order_by(LAST_DAY, "pk")
    )
    return [OfferRow(offer, now) for offer in offers if offer.binds(istanbul_day(now))]
