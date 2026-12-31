"""İYS, the state's register of commercial messages. The operator works its website by hand and
records here what happened; this module says which addresses may be written to and what İYS must
still be told. Members, forecast recipients and whoever asked us in writing need no entry."""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime, time
from enum import StrEnum

from django.db.models import Exists, OuterRef, Q, QuerySet
from django.db.models.functions import Lower

from pyracast.orchestration.models import RestoreHold
from pyracast.outreach import departure
from pyracast.outreach.models import (
    REFUSED_IN_REGISTER,
    MailRefusal,
    OutreachMail,
    RegisterEvent,
    RegisterEventKind,
    SenderDetails,
)
from pyracast.outreach.refusals import company_recipients, newest_in_register, told_to_us

# İYS tells a sender of a refusal within three working days, and hears of ours within three.
LOOK_HOLDS_WORKDAYS = 3
TELL_WITHIN_WORKDAYS = 3


class Standing(StrEnum):
    ABSENT = "absent"
    OPEN = "open"
    # Open when somebody last looked, which is too long ago.
    STALE = "stale"
    REFUSED = "refused"


@dataclass(frozen=True)
class RegisterRow:
    address: str
    contact_id: int
    standing: Standing
    newest: RegisterEvent | None

    @property
    def seen(self) -> int:
        return self.newest.pk if self.newest else 0


def _standing(
    newest: RegisterEvent | None, moment: datetime, restored: datetime | None
) -> Standing:
    if newest is None:
        return Standing.ABSENT
    if newest.refused:
        return Standing.REFUSED
    looked_on = departure.local(newest.happened_at).date()
    last_day = departure.workday_after(looked_on, LOOK_HOLDS_WORKDAYS)
    # What came after the dump of a restored database is missing here.
    forgotten = restored is not None and newest.happened_at <= restored
    if forgotten or departure.local(moment).date() > last_day:
        return Standing.STALE
    return Standing.OPEN


def rows_of(
    mails: Iterable[OutreachMail], sender: SenderDetails, moment: datetime
) -> list[RegisterRow]:
    """The addresses of these mails that İYS decides about, as they stand at `moment`."""
    if sender.iys_registered_on is None:
        return []
    contacts = {
        row.address.lower(): row.contact
        for mail in mails
        if mail.copy_of_id is None
        for row in company_recipients(mail)
        if row.contact is not None and not row.contact.asked_us
    }
    if not contacts:
        return []
    newest = {event.address: event for event in newest_in_register().filter(address__in=contacts)}
    hold = RestoreHold.objects.order_by("-restored_at").first()
    restored = hold.restored_at if hold else None
    return [
        RegisterRow(
            address,
            contact.pk,
            _standing(newest.get(address), moment, restored),
            newest.get(address),
        )
        for address, contact in contacts.items()
    ]


def unchecked(mail: OutreachMail, sender: SenderDetails, moment: datetime) -> list[str]:
    """Those that need a look in İYS before the mail may leave at `moment`."""
    return [row.address for row in rows_of([mail], sender, moment) if row.standing != Standing.OPEN]


def may_follow(event: RegisterEventKind, newest: RegisterEvent | None, *, refuses: bool) -> bool:
    """İYS takes no refusal of an address it does not know; `refuses` is one told to us."""
    stands_open = newest is not None and not newest.refused
    if event == RegisterEventKind.ENTERED:
        return not stands_open
    if event == RegisterEventKind.REFUSAL_TOLD:
        return stands_open and refuses
    return stands_open


def refusals_to_tell() -> QuerySet[MailRefusal]:
    """Refusals told to us of addresses that still stand open in İYS."""
    stands_open = (
        newest_in_register()
        .filter(address=OuterRef("address_key"))
        .exclude(event__in=REFUSED_IN_REGISTER)
    )
    return (
        told_to_us()
        .alias(address_key=Lower("recipient__address"))
        .filter(Exists(stands_open))
        .order_by("refused_at", "pk")
    )


def last_day_to_tell(refused_at: datetime) -> date:
    return departure.workday_after(departure.local(refused_at).date(), TELL_WITHIN_WORKDAYS)


def told_too_late(now: datetime) -> Q:
    """The last day of each of these refusals is over."""
    in_time = departure.workday_before(departure.local(now).date(), TELL_WITHIN_WORKDAYS)
    began = datetime.combine(in_time, time(), departure.ZONE)
    return Q(pk__in=refusals_to_tell().filter(refused_at__lt=began).order_by().values("pk"))
