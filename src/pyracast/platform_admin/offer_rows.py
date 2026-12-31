"""How the console shows an offer in its lists and pages."""

from dataclasses import dataclass
from datetime import datetime

from django.utils import timezone
from django.utils.translation import gettext as _
from django.utils.translation import pgettext

from pyracast.outreach import offer_letters
from pyracast.outreach.models import (
    HOLDING,
    LAST_DAY,
    TRANSMITTED,
    UNSETTLED,
    Invoice,
    Offer,
    OfferState,
)
from pyracast.outreach.offer_document import lira
from pyracast.outreach.offer_operations import reminder_blocked_reason, reminder_due
from pyracast.outreach.offers import istanbul_day
from pyracast.outreach.waiting import WaitingLine, every_invoice, late_line
from pyracast.platform_admin.outreach_invoice_forms import InvoiceForm, PaymentForm


@dataclass(frozen=True)
class State:
    badge: str
    label: str


def offer_state(offer: Offer, now: datetime) -> State:
    if offer.state in UNSETTLED and offer.last_day < istanbul_day(now):
        return State("not-configured", pgettext("offer", "Expired"))
    if offer.ended_on is not None and offer.ended_on < istanbul_day(now):
        return State("not-configured", pgettext("offer", "Ended"))
    return {
        OfferState.DRAFT: State("pending", _("Draft")),
        OfferState.OPEN: State("waiting", _("No answer recorded")),
        OfferState.TALKING: State("waiting", _("Talking")),
        OfferState.ACCEPTED: State("approved", pgettext("offer", "Accepted")),
        OfferState.DECLINED: State("not-configured", pgettext("offer", "Declined")),
        OfferState.NEW_TERMS: State("not-configured", _("Ended for new terms")),
        OfferState.UNDELIVERED: State("failed", _("Did not arrive")),
        OfferState.CLOSED: State("not-configured", _("Closed: deleted for good")),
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

    @property
    def reminder_blocked(self) -> str:
        return reminder_blocked_reason(self.offer, self.now)


def binding_offers() -> list[OfferRow]:
    """What a firm may still accept, or has accepted for a period that is not over."""
    now = timezone.now()
    offers = (
        Offer.objects.filter(state__in=HOLDING, mail__status__in=TRANSMITTED)
        .select_related("mail")
        .order_by(LAST_DAY, "pk")
    )
    return [OfferRow(offer, now) for offer in offers if offer.binds(istanbul_day(now))]


@dataclass(frozen=True)
class InvoicePanel:
    """The invoice of an accepted offer: the form for it, or what became of it."""

    invoice: Invoice | None
    late: WaitingLine | None
    cancelled: list[Invoice]
    form: InvoiceForm | PaymentForm

    @property
    def state(self) -> State:
        if self.invoice is not None and self.invoice.paid_on is not None:
            return State("approved", pgettext("invoice", "Paid"))
        if self.late is not None:
            return State("failed", pgettext("invoice", "Late"))
        return State("waiting", pgettext("invoice", "Not paid yet"))

    @property
    def amount(self) -> str:
        return lira(self.invoice.offer.total_price) if self.invoice else ""

    @property
    def letter(self) -> str:
        return offer_letters.late_invoice(self.invoice) if self.invoice and self.late else ""


def invoice_panel(offer: Offer, form: InvoiceForm | PaymentForm | None) -> InvoicePanel | None:
    """`form`, when given, is one that was sent and refused; another open page may have changed
    which form the offer needs now."""
    if offer.state != OfferState.ACCEPTED:
        return None
    invoices = every_invoice()
    written = [invoice for invoice in invoices if invoice.offer_id == offer.pk]
    invoice = next((invoice for invoice in written if invoice.cancelled_on is None), None)
    cancelled = [invoice for invoice in written if invoice.cancelled_on is not None]
    revision = offer.mail.revision
    if invoice is None:
        form = form if isinstance(form, InvoiceForm) else InvoiceForm(revision=revision)
        return InvoicePanel(None, None, cancelled, form)
    recorded = {field: getattr(invoice, field) for field in ("paid_on", "promised_on", "note")}
    late = late_line(invoice, invoices, istanbul_day(timezone.now()))
    form = form if isinstance(form, PaymentForm) else PaymentForm(revision=revision, **recorded)
    return InvoicePanel(invoice, late, cancelled, form)
