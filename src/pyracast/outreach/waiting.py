"""What waits for us today. Every line follows from an offer, its invoice, a plant's last mail day,
a refusal, a restore or the calendar, and is gone once the missing fact is typed; nothing here
stores that somebody saw it."""

import re
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from enum import StrEnum

from django.db.models import Exists, OuterRef, Q
from django.utils.formats import date_format
from django.utils.translation import gettext as _
from django.utils.translation import ngettext

from pyracast.accounts.models import Tenant, WorkspaceRole, active_workspace
from pyracast.notifications.models import UnreachableAddress
from pyracast.notifications.unreachable import OF_ADMINISTRATOR
from pyracast.orchestration.models import RestoreHold
from pyracast.outreach import departure
from pyracast.outreach.forecast_delivery import turned_on_by_a_restore
from pyracast.outreach.invoices import DECIDE, TELEPHONE, WRITE, lateness
from pyracast.outreach.models import (
    TRANSMITTED,
    UNSETTLED,
    Contact,
    Invoice,
    LastMailDay,
    LastMailDayEnd,
    MailRefusal,
    Offer,
    OfferState,
    ProofRequestStatus,
)
from pyracast.outreach.offer_document import lira
from pyracast.outreach.offer_operations import REMIND_AFTER, reminder_due
from pyracast.outreach.offers import (
    MAIL_BODY,
    concern_one_plant,
    istanbul_day,
    names_the_firm,
    open_offers,
)
from pyracast.outreach.people import (
    own_addresses,
    recipients_of,
    regions_mailing_their_firm,
)
from pyracast.outreach.proof_lifecycle import requests_needing_reply
from pyracast.outreach.refusals import TO_ENTER, last_day_to_enter, refused_among
from pyracast.outreach.wording import name_key
from pyracast.plants.capacity import local_day
from pyracast.plants.models import Plant
from pyracast.regions.delivery import forecasts_off_since
from pyracast.regions.models import active_region, approved_at_current_revision

TELEPHONE_WORKDAYS = 3
RENEW_BEFORE = timedelta(days=75)
TELL_BEFORE = timedelta(days=14)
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
    TRIAL_ENDS = "trial"
    TELL = "tell"
    LAST_MAIL = "last"
    DAY_PASSED = "passed"
    STOPPED = "stopped"
    AFTER_RESTORE = "restore"
    REGISTER = "register"
    PROOF = "proof"
    ADMINISTRATOR = "administrator"
    HOLIDAYS = "holidays"


@dataclass(frozen=True)
class WaitingLine:
    task: Task
    since: date
    text: str
    offer: Offer | None = None
    plant: Plant | None = None
    tenant: Tenant | None = None
    also_open: str = ""
    request_keys: tuple[str, ...] = ()
    turned_on: Sequence[Plant] = ()
    last_days_gone: Sequence[Plant] = ()

    @property
    def plant_lists(self) -> list[tuple[str, Sequence[Plant]]]:
        """What a restore undid, each with the plants it concerns."""
        lists = [
            (self._turned_on_note(), self.turned_on),
            (self._last_days_gone_note(), self.last_days_gone),
        ]
        return [(note, plants) for note, plants in lists if plants]

    def _last_days_gone_note(self) -> str:
        return ngettext(
            "The last mail day of %(count)s plant fell away. Look for its answer, then name a new "
            "day if it still holds:",
            "The last mail days of %(count)s plants fell away. Look for their answers, then name "
            "new days where they still hold:",
            len(self.last_days_gone),
        ) % {"count": len(self.last_days_gone)}

    def _turned_on_note(self) -> str:
        return ngettext(
            "The forecasts of %(count)s plant had been turned off and are on again. Turn them off "
            "if the company still wants none:",
            "The forecasts of %(count)s plants had been turned off and are on again. Turn them off "
            "where the company still wants none:",
            len(self.turned_on),
        ) % {"count": len(self.turned_on)}

    @property
    def keys(self) -> tuple[str, ...]:
        """The same on every day the line stands; another one once a new step or period begins."""
        subject: object = self.offer.pk if self.offer else ""
        if self.plant:
            subject = f"plant-{self.plant.pk}"
        elif self.tenant:
            subject = f"workspace-{self.tenant.pk}"
        return self.request_keys or (f"{self.task}:{subject}:{self.since.isoformat()}",)


def _day(value: date) -> str:
    return date_format(value, "j F Y")


def _payer(offer: Offer) -> object:
    """A renamed workspace stays one payer; a deleted one is no typed firm of the same name.
    Two owners in one adviser's workspace stay apart by their legal name."""
    mail = offer.mail
    firm: object = mail.tenant_id or (mail.of_workspace, mail.firm_name)
    return firm, name_key(offer.legal_name)


def also_open(invoice: Invoice, invoices: Sequence[Invoice]) -> str:
    """The firm's other unpaid invoices: one transfer may pay two of them."""
    payer = _payer(invoice.offer)
    others = [
        other
        for other in invoices
        if other.pk != invoice.pk
        and other.cancelled_on is None
        and other.paid_on is None
        and _payer(other.offer) == payer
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
        Task.LATE,
        late.step_began,
        text,
        invoice.offer,
        also_open=also_open(invoice, invoices),
    )


def _accepted_lines(
    offer: Offer, invoices: Sequence[Invoice], today: date
) -> Iterator[WaitingLine | None]:
    if offer.confirmed_on is None and offer.ended_on is None:
        assert offer.accepted_on is not None  # noqa: S101 -- a constraint of the table.
        yield WaitingLine(
            Task.CONFIRM, offer.accepted_on, _("Accepted: send the confirmation"), offer
        )
    written = [invoice for invoice in invoices if invoice.offer_id == offer.pk]
    valid = next((invoice for invoice in written if invoice.cancelled_on is None), None)
    if valid is not None:
        yield late_line(valid, invoices, today)
    elif offer.confirmed_on is not None and offer.covered_until >= offer.starts_on:
        returned = [invoice.cancelled_on for invoice in written if invoice.cancelled_on]
        since = max([offer.confirmed_on, *returned]) + timedelta(days=1)
        if since <= today:
            yield WaitingLine(Task.INVOICE, since, _("Confirmed: write the invoice"), offer)


def _unsettled_line(
    offer: Offer, now: datetime, refusing: set[str], ours: set[str]
) -> WaitingLine | None:
    """The telephone takes the place of a reminder that would come too late."""
    if offer.last_day < istanbul_day(now):
        return None
    rows = recipients_of(offer.mail)
    company = [row.address for row in rows if row.address not in ours]
    if company and all(address in refusing for address in company):
        return None
    telephone = departure.workday_before(offer.last_day, TELEPHONE_WORKDAYS)
    if telephone <= istanbul_day(now):
        text = _("The offer ends on %(day)s: telephone") % {"day": _day(offer.last_day)}
        return WaitingLine(Task.TELEPHONE, telephone, text, offer)
    if not reminder_due(offer, now, refusing=refusing):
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
    if offer.ended_on is not None:
        return None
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


def _last_mail_line(row: LastMailDay, now: datetime) -> WaitingLine | None:
    region = row.plant.region
    today = local_day(now, region.timezone)
    day = {"day": _day(row.day)}
    if row.day < today:
        text = _("The last mail day %(day)s has passed; the emails go on. Name a new day.") % day
        return WaitingLine(Task.DAY_PASSED, row.day + timedelta(days=1), text, plant=row.plant)
    if row.told_on is not None:
        if row.day > today:
            return None
        text = _("Today is the last forecast email: stop, or give more time")
        return WaitingLine(Task.LAST_MAIL, row.day, text, plant=row.plant)
    if (since := row.day - TELL_BEFORE) > today:
        return None
    since = max(since, istanbul_day(row.set_at))
    if row.trial and not open_offers(region, today):
        text = _("The trial ends on %(day)s: send an offer, or tell the company") % day
        return WaitingLine(Task.TRIAL_ENDS, since, text, plant=row.plant)
    text = _("The last forecast email comes on %(day)s: tell the company") % day
    return WaitingLine(Task.TELL, since, text, plant=row.plant)


def _last_days() -> list[LastMailDay]:
    """The last mail days that stand."""
    return list(
        LastMailDay.objects.filter(active_region("plant__region__"), closed_as="")
        .select_related("plant__region__tenant")
        .order_by("day", "pk")
    )


def _last_mail_lines(rows: Sequence[LastMailDay], now: datetime) -> list[WaitingLine]:
    lines = [_last_mail_line(row, now) for row in rows]
    return [line for line in lines if line is not None]


def _stopped_line(plant: Plant, now: datetime) -> WaitingLine | None:
    """Until the first working day without an email is over."""
    if (off_since := forecasts_off_since(plant.region, now)) is None:
        return None
    look_on = departure.workday_after(off_since - timedelta(days=1))
    if local_day(now, plant.region.timezone) > look_on:
        return None
    text = _("Stopped last night: look in the inbox")
    return WaitingLine(Task.STOPPED, off_since, text, plant=plant)


def _stopped_plants() -> list[Plant]:
    return list(
        Plant.objects.filter(
            active_region("region__"),
            region__tenant__is_internal=False,
            region__delivery_ends_at__isnull=False,
        )
        .select_related("region__tenant")
        .order_by("region__tenant__name", "name", "pk")
    )


def _last_days_gone(after: datetime) -> list[Plant]:
    """Those a restore after this moment closed and nobody has named anew since."""
    named_anew = LastMailDay.objects.filter(
        plant=OuterRef("plant"), set_at__gt=OuterRef("closed_at")
    )
    closed = LastMailDay.objects.filter(
        ~Exists(named_anew), closed_as=LastMailDayEnd.RESTORED, closed_at__gt=after
    )
    return list(
        Plant.objects.active()
        .filter(pk__in=closed.values("plant"))
        .select_related("region__tenant")
        .order_by("region__tenant__name", "name")
    )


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
    return WaitingLine(
        Task.AFTER_RESTORE,
        since,
        text,
        turned_on=turned_on_by_a_restore(told_after),
        last_days_gone=_last_days_gone(told_after),
    )


def _holiday_line(today: date) -> WaitingLine | None:
    if (year := departure.year_without_holidays(today)) is None:
        return None
    text = _(
        "The religious holidays of %(year)s are not entered; mails may leave and last days may "
        "fall on them"
    ) % {"year": year}
    return WaitingLine(Task.HOLIDAYS, date(year - 1, 1, 1), text)


def _offers() -> list[Offer]:
    return list(
        Offer.objects.filter(mail__status__in=TRANSMITTED)
        .select_related("mail", "plant__region")
        .prefetch_related("mail__recipients")
        .defer(*MAIL_BODY)
        .order_by("pk")
    )


def _offer_lines(offers: Sequence[Offer], now: datetime) -> list[WaitingLine]:
    today = istanbul_day(now)
    unsettled = [offer for offer in offers if offer.state in UNSETTLED]
    accepted = [offer for offer in offers if offer.state == OfferState.ACCEPTED]
    invoices = every_invoice() if accepted else []
    addresses = {row.address for offer in unsettled for row in recipients_of(offer.mail)}
    refusing = refused_among(addresses) if addresses else set()
    ours = own_addresses(addresses) if addresses else set()
    found = [
        *(line for offer in accepted for line in _accepted_lines(offer, invoices, today)),
        *(_unsettled_line(offer, now, refusing, ours) for offer in unsettled),
        *(_renewal_line(offer, offers, today) for offer in accepted),
    ]
    return sorted((line for line in found if line is not None), key=lambda line: line.since)


def _proof_line(today: date) -> WaitingLine | None:
    pending = list(
        requests_needing_reply(today)
        .order_by("submitted_at", "pk")
        .values_list("pk", "submitted_at", "status", "settled_month")
    )
    if not pending:
        return None
    text = ngettext(
        "%(count)d plant comparison request awaits a reply",
        "%(count)d plant comparison requests await a reply",
        len(pending),
    ) % {"count": len(pending)}
    keys = tuple(
        f"proof:{pk}@{month}"
        if status == ProofRequestStatus.INSUFFICIENT_HISTORY
        else f"proof:{pk}"
        for pk, _, status, month in pending
    )
    return WaitingLine(Task.PROOF, istanbul_day(pending[0][1]), text, request_keys=keys)


def _register_line() -> WaitingLine | None:
    refusals = list(
        MailRefusal.objects.filter(TO_ENTER)
        .order_by("refused_at", "pk")
        .values_list("refused_at", "pk", "revision")
    )
    if not refusals:
        return None
    oldest = refusals[0][0]
    text = ngettext(
        "Enter %(count)d refusal in İYS by %(day)s",
        "Enter %(count)d refusals in İYS by %(day)s",
        len(refusals),
    ) % {"count": len(refusals), "day": _day(last_day_to_enter(oldest))}
    keys = tuple(f"register:{pk}:{revision}" for _, pk, revision in refusals)
    return WaitingLine(Task.REGISTER, istanbul_day(oldest), text, request_keys=keys)


def _administrator_lines() -> list[WaitingLine]:
    """Nobody of the workspace is told that its administrator's address is gone, so we telephone.
    It stands until the address answers or the next administrator has decided on the former."""
    lines = {
        entry.tenant_id: WaitingLine(
            Task.ADMINISTRATOR,
            istanbul_day(entry.opened_at),
            _administrator_text(entry),
            tenant=entry.tenant,
        )
        for entry in UnreachableAddress.objects.filter(
            Q(of_administrator=True) | OF_ADMINISTRATOR,
            active_workspace("tenant__"),
            closed_at=None,
        )
        .select_related("tenant", "membership")
        .order_by("-opened_at", "-pk")
    }
    return sorted(lines.values(), key=lambda line: line.since)


def _administrator_text(entry: UnreachableAddress) -> str:
    if entry.membership is not None and entry.membership.role != WorkspaceRole.ADMIN:
        return _("The new administrator has yet to decide on the former one.")
    return f"{_('No email reaches the workspace administrator.')} {_contacts(entry.tenant)}"


def _contacts(tenant: Tenant) -> str:
    contacts = Contact.objects.filter(tenant=tenant).order_by("pk")
    known = [", ".join(filter(None, (contact.name, contact.address))) for contact in contacts]
    if not known:
        return _("We hold no other contact.")
    return _("Contact: %(people)s") % {"people": "; ".join(known)}


def _all_lines(
    offers: Sequence[Offer],
    stopped: Sequence[Plant],
    last_days: Sequence[LastMailDay],
    now: datetime,
) -> list[WaitingLine]:
    today = istanbul_day(now)
    restore, holidays = _restore_line(now), _holiday_line(today)
    ending = [*_last_mail_lines(last_days, now), *(_stopped_line(plant, now) for plant in stopped)]
    lines = [
        restore,
        _register_line(),
        _proof_line(today),
        *_administrator_lines(),
        *ending,
        *_offer_lines(offers, now),
        holidays,
    ]
    return [line for line in lines if line is not None]


def waiting_lines(now: datetime) -> list[WaitingLine]:
    return _all_lines(_offers(), _stopped_plants(), _last_days(), now)


def _signed(plant: Plant) -> Callable[[Offer], bool]:
    """A plant that was offered by its typed name counts by its own and its firm's name."""
    name = name_key(plant.name)

    def signed(offer: Offer) -> bool:
        if offer.plant_id is not None:
            return offer.plant_id == plant.pk
        return offer.plant_key == name and names_the_firm(offer, plant.region.tenant)

    return signed


def _without_an_offer(offers: Sequence[Offer], today: date) -> list[Plant]:
    accepted = [
        offer
        for offer in offers
        if offer.state == OfferState.ACCEPTED and offer.covered_until >= today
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
    # Their forecasts are off or end tonight.
    stopped: list[Plant]
    # Of those without an offer, where only we can take the next step: no offer is open and no
    # last mail day is set.
    unanswered: list[Plant]


def _unanswered(
    plants: Sequence[Plant],
    offers: Sequence[Offer],
    last_days: Sequence[LastMailDay],
    today: date,
) -> list[Plant]:
    named = {row.plant_id for row in last_days}
    open_ones = [offer for offer in offers if offer.state in UNSETTLED and offer.binds(today)]
    return [
        plant
        for plant in plants
        if plant.pk not in named and not any(map(_signed(plant), open_ones))
    ]


def waiting(now: datetime) -> Waiting:
    offers, stopped, last_days = _offers(), _stopped_plants(), _last_days()
    today = istanbul_day(now)
    without = _without_an_offer(offers, today)
    return Waiting(
        _all_lines(offers, stopped, last_days, now),
        without,
        stopped,
        _unanswered(without, offers, last_days, today),
    )
