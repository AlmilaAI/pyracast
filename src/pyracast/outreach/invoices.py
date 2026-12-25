"""What becomes of the invoice of an accepted offer. It is written and paid elsewhere; here stands
only what tells us whether to ask for the money."""

from dataclasses import dataclass
from datetime import date, timedelta

from pyracast.outreach.models import Invoice, Offer

PAYMENT_TIME = timedelta(days=30)
# Look at the bank and write, telephone, decide: days after the day the money was due.
WRITE, TELEPHONE, DECIDE = timedelta(days=7), timedelta(days=21), timedelta(days=45)


def valid_invoice(offer: Offer) -> Invoice | None:
    return Invoice.objects.filter(offer=offer, cancelled_on=None).first()


@dataclass(frozen=True)
class Lateness:
    days: int
    step: timedelta
    step_began: date


def lateness(invoice: Invoice, today: date) -> Lateness | None:
    """None until a week after the later of the due day and the day the firm promised."""
    expected = max(invoice.due_on, invoice.promised_on or invoice.due_on)
    late = today - expected
    if invoice.paid_on is not None or late < WRITE:
        return None
    step = max(step for step in (WRITE, TELEPHONE, DECIDE) if step <= late)
    return Lateness(late.days, step, expected + step)
