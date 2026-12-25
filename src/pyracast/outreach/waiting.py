"""What waits for us today. Every line follows from an offer, its invoice, a restore or the
calendar, and is gone once the missing fact is typed; nothing here stores that somebody saw it."""

import re
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from enum import StrEnum

from django.utils.formats import date_format
from django.utils.translation import gettext as _
from django.utils.translation import ngettext

from pyracast.orchestration.models import RestoreHold
from pyracast.outreach import departure
from pyracast.outreach.forecast_delivery import turned_on_by_a_restore
from pyracast.outreach.invoices import DECIDE, TELEPHONE, WRITE, lateness
from pyracast.outreach.models import (
    TRANSMITTED,
    UNSETTLED,
    Invoice,
    Offer,
    OfferState,
    OutreachMail,
)
from pyracast.outreach.offer_document import lira
from pyracast.outreach.offer_operations import REMIND_AFTER, reminder_due
from pyracast.outreach.offers import MAIL_BODY, concern_one_plant, istanbul_day
from pyracast.outreach.people import regions_mailing_their_firm
from pyracast.outreach.refusals import refused_among
from pyracast.outreach.wording import name_key
from pyracast.plants.models import Plant
from pyracast.regions.models import approved_at_current_revision

TELEPHONE_WORKDAYS = 3
RENEW_BEFORE = timedelta(days=75)
AFTER_RESTORE = timedelta(days=7)
# The moment of its dump stands in the name of an archive.
_DUMPED_AT = re.compile(r"\d{8}T\d{6}Z")


class Task(StrEnum):
    CONFIRM = "confirm"
    INVOICE = "invoice"
    LATE = "late"
    REMIND = "remind"
    TELEPHONE = "telephone"
    RENEW = "renew"
    AFTER_RESTORE = "restore"
    HOLIDAYS = "holidays"


@dataclass(frozen=True)
class WaitingLine:
    task: Task
    since: date
    text: str
    offer: Offer | None = None
    also_open: str = ""
    turned_on: Sequence[Plant] = ()

    @property
    def turned_on_note(self) -> str:
        return ngettext(
            "The forecasts of %(count)s plant had been turned off and are on again. Turn them off "
            "if the company still wants none:",
            "The forecasts of %(count)s plants had been turned off and are on again. Turn them off "
            "where the company still wants none:",
            len(self.turned_on),
        ) % {"count": len(self.turned_on)}

    @property
    def key(self) -> str:
        """The same on every day the line stands; another one once a new step or period begins."""
        return f"{self.task}:{self.offer.pk if self.offer else ''}:{self.since.isoformat()}"


def _day(value: date) -> str:
    return date_format(value, "j F Y")


def _payer(mail: OutreachMail) -> object:
    """A renamed workspace stays one payer; a deleted one is no typed firm of the same name."""
    return mail.tenant_id or (mail.of_workspace, mail.firm_name)


def also_open(invoice: Invoice, invoices: Sequence[Invoice]) -> str:
    """The firm's other unpaid invoices: one transfer may pay two of them."""
    payer = _payer(invoice.offer.mail)
    others = [
        other
        for other in invoices
        if other.pk != invoice.pk
        and other.cancelled_on is None
        and other.paid_on is None
        and _payer(other.offer.mail) == payer
    ]
    if not others:
        return ""
    return _("This company's other open invoices: %(numbers)s; together %(sum)s") % {
        "numbers": ", ".join(other.number for other in others),
        "sum": lira(sum((other.offer.total_price for other in others), Decimal())),
    }


def every_invoice() -> list[Invoice]:
    """The cancelled ones too."""
    return list(
        Invoice.objects.select_related("offer__mail")
        .defer(*(f"offer__{field}" for field in MAIL_BODY))
        .order_by("due_on", "pk")
    )


def late_line(invoice: Invoice, invoices: Sequence[Invoice], today: date) -> WaitingLine | None:
    if (late := lateness(invoice, today)) is None:
        return None
    text = {
        WRITE: _("Invoice %(number)s is %(days)s days late: look in the bank first"),
        TELEPHONE: _("Invoice %(number)s is %(days)s days late: telephone"),
        DECIDE: _("Invoice %(number)s is %(days)s days late: decide what to do"),
    }[late.step] % {"number": invoice.number, "days": late.days}
    return WaitingLine(
        Task.LATE, late.step_began, text, invoice.offer, also_open(invoice, invoices)
    )


def _accepted_lines(
    offer: Offer, invoices: Sequence[Invoice], today: date
) -> Iterator[WaitingLine | None]:
    if offer.confirmed_on is None:
        assert offer.accepted_on is not None  # noqa: S101 -- a constraint of the table.
        yield WaitingLine(
            Task.CONFIRM, offer.accepted_on, _("Accepted: send the confirmation"), offer
        )
    written = [invoice for invoice in invoices if invoice.offer_id == offer.pk]
    valid = next((invoice for invoice in written if invoice.cancelled_on is None), None)
    if valid is not None:
        yield late_line(valid, invoices, today)
    elif offer.confirmed_on is not None:
        returned = [invoice.cancelled_on for invoice in written if invoice.cancelled_on]
        since = max([offer.confirmed_on, *returned]) + timedelta(days=1)
        if since <= today:
            yield WaitingLine(Task.INVOICE, since, _("Confirmed: write the invoice"), offer)


def _unsettled_line(offer: Offer, now: datetime, refusing: set[str]) -> WaitingLine | None:
    """The telephone takes the place of a reminder that would come too late."""
    if offer.last_day < istanbul_day(now) or offer.mail.address in refusing:
        return None
    telephone = departure.workday_before(offer.last_day, TELEPHONE_WORKDAYS)
    if telephone <= istanbul_day(now):
        text = _("The offer ends on %(day)s: telephone") % {"day": _day(offer.last_day)}
        return WaitingLine(Task.TELEPHONE, telephone, text, offer)
    if not reminder_due(offer, now):
        return None
    assert offer.mail.finished_at is not None  # noqa: S101 -- the offer was sent.
    since = istanbul_day(offer.mail.finished_at + REMIND_AFTER)
    return WaitingLine(
        Task.REMIND, since, _("No answer for seven days: prepare the reminder"), offer
    )


def _plant_was_removed(offer: Offer) -> bool:
    if offer.plant is None:
        return offer.typed_firm_key == ""
    return offer.plant.region.deleted_at is not None


def _renewal_line(offer: Offer, offers: Sequence[Offer], today: date) -> WaitingLine | None:
    begins = offer.ends_on - RENEW_BEFORE
    if not begins <= today <= offer.ends_on or _plant_was_removed(offer):
        return None
    following = [
        later
        for later in offers
        if later.ends_on > offer.ends_on and concern_one_plant(offer, later)
    ]
    # A refused offer answers the question too; one that never arrived or ran out does not.
    if any(later.state == OfferState.DECLINED or later.binds(today) for later in following):
        return None
    ran_out = [
        later.last_day + timedelta(days=1) for later in following if later.state in UNSETTLED
    ]
    text = _("The paid year ends on %(day)s: write the next offer") % {"day": _day(offer.ends_on)}
    return WaitingLine(Task.RENEW, max([begins, *ran_out]), text, offer)


def _restore_line(now: datetime) -> WaitingLine | None:
    told_after = now - AFTER_RESTORE
    hold = RestoreHold.objects.filter(restored_at__gt=told_after).order_by("-restored_at").first()
    if hold is None:
        return None
    named = _DUMPED_AT.search(hold.archive)
    dumped_at = (
        datetime.strptime(named[0], "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
        if named
        else hold.restored_at
    )
    text = _(
        "The database went back to %(time)s. Look in the inbox, the sent folder and the bank for "
        "what came since."
    ) % {"time": date_format(departure.local(dumped_at), "j F Y H:i")}
    since = istanbul_day(hold.restored_at)
    turned_on = turned_on_by_a_restore(told_after)
    return WaitingLine(Task.AFTER_RESTORE, since, text, turned_on=turned_on)


def _holiday_line(today: date) -> WaitingLine | None:
    if (year := departure.year_without_holidays(today)) is None:
        return None
    text = _("The religious holidays of %(year)s are not entered; mails may leave on them") % {
        "year": year
    }
    return WaitingLine(Task.HOLIDAYS, date(year - 1, 12, 1), text)


def _offers() -> list[Offer]:
    return list(
        Offer.objects.filter(mail__status__in=TRANSMITTED)
        .select_related("mail", "plant__region")
        .defer(*MAIL_BODY)
        .order_by("pk")
    )


def _offer_lines(offers: Sequence[Offer], now: datetime) -> list[WaitingLine]:
    today = istanbul_day(now)
    unsettled = [offer for offer in offers if offer.state in UNSETTLED]
    accepted = [offer for offer in offers if offer.state == OfferState.ACCEPTED]
    invoices = every_invoice() if accepted else []
    refusing = refused_among({offer.mail.address for offer in unsettled}) if unsettled else set()
    found = [
        *(line for offer in accepted for line in _accepted_lines(offer, invoices, today)),
        *(_unsettled_line(offer, now, refusing) for offer in unsettled),
        *(_renewal_line(offer, offers, today) for offer in accepted),
    ]
    return sorted((line for line in found if line is not None), key=lambda line: line.since)


def _all_lines(offers: Sequence[Offer], now: datetime) -> list[WaitingLine]:
    restore, holidays = _restore_line(now), _holiday_line(istanbul_day(now))
    lines = [restore, *_offer_lines(offers, now), holidays]
    return [line for line in lines if line is not None]


def waiting_lines(now: datetime) -> list[WaitingLine]:
    return _all_lines(_offers(), now)


def _signed(plant: Plant) -> Callable[[Offer], bool]:
    """A plant that was offered by its typed name counts by its own and its firm's name."""
    name, firm = name_key(plant.name), name_key(plant.region.tenant.name)

    def signed(offer: Offer) -> bool:
        if offer.plant_id is not None:
            return offer.plant_id == plant.pk
        return offer.plant_key == name and firm in (
            name_key(offer.mail.firm_name),
            name_key(offer.legal_name),
        )

    return signed


def _without_an_offer(offers: Sequence[Offer], today: date) -> list[Plant]:
    accepted = [
        offer for offer in offers if offer.state == OfferState.ACCEPTED and offer.ends_on >= today
    ]
    plants = (
        Plant.objects.filter(
            approved_at_current_revision("region__"),
            region__in=regions_mailing_their_firm(),
            region__tenant__is_internal=False,
            region__delivery_ends_at=None,
        )
        .select_related("region__tenant")
        .order_by("region__tenant__name", "name", "pk")
    )
    return [plant for plant in plants if not any(map(_signed(plant), accepted))]


@dataclass(frozen=True)
class Waiting:
    lines: list[WaitingLine]
    # They go on getting our forecast and have accepted no offer that still runs.
    without_an_offer: list[Plant]


def waiting(now: datetime) -> Waiting:
    offers = _offers()
    return Waiting(_all_lines(offers, now), _without_an_offer(offers, istanbul_day(now)))
