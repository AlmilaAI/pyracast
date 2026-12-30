"""What holds for every offer: its number, the plant and period it takes, and when its mails may
leave. The worker uses these rules too, so nothing here draws a PDF."""

from collections.abc import Iterator, Sequence
from datetime import date, datetime, timedelta

from django.db.models import Exists, OuterRef, Q, QuerySet
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy

from pyracast.accounts.addresses import plain_address
from pyracast.accounts.models import Tenant
from pyracast.errors import ConflictError, DomainError, ErrorCode
from pyracast.local_time import local_day_bounds
from pyracast.outreach import departure, mailbox
from pyracast.outreach.models import (
    COVERED_UNTIL,
    HOLDING,
    LAST_DAY,
    TRANSMITTED,
    UNSETTLED,
    HeldBack,
    Offer,
    OfferCounter,
    OfferState,
    OutreachKind,
    OutreachMail,
    OutreachRecipient,
    OutreachStatus,
    RecipientRole,
)
from pyracast.outreach.offer_document import Seller
from pyracast.outreach.offer_terms import TERMS_VERSION
from pyracast.outreach.people import Addressee, own_addresses, recipients_of
from pyracast.outreach.refusals import mail_outcome
from pyracast.outreach.wording import name_key, one_line
from pyracast.plants.models import Plant
from pyracast.regions.models import AuditAction, AuditEvent, Region, active_region
from pyracast.regions.zones import ISTANBUL_ZONE

# What a mail says fills most of its row; a list of offers needs none of it.
MAIL_BODY = ("mail__message", "mail__text", "mail__html")
# The last number given by hand before the console gave them.
_GIVEN_BY_HAND = {2026: 12}
REMINDER_RECIPIENTS_ERROR = gettext_lazy(
    "A reminder goes only to recipients of its offer, in the same role."
)


def istanbul_day(moment: datetime) -> date:
    return departure.local(moment).date()


def _counter(year: int) -> OfferCounter:
    counter, _created = OfferCounter.objects.select_for_update().get_or_create(
        year=year, defaults={"last": _GIVEN_BY_HAND.get(year, 0)}
    )
    return counter


def take_number() -> tuple[int, int]:
    counter = _counter(istanbul_day(timezone.now()).year)
    counter.last += 1
    counter.save(update_fields=["last"])
    return counter.year, counter.last


def pass_forgotten_numbers(now: datetime) -> None:
    """The archive does not know the numbers given after its dump, nor after an earlier restore of
    it. Nobody writes an offer each minute of a year, so its minute lies above all of them."""
    clock = departure.local(now)
    minute = (clock - clock.replace(month=1, day=1, hour=0, minute=0)) // timedelta(minutes=1)
    counter = _counter(clock.year)
    counter.last = max(counter.last, minute)
    counter.save(update_fields=["last"])


def offer_of(mail: OutreachMail) -> Offer | None:
    """The locked offer the mail carries or reminds of; a copy to the operator has none. A mail
    is always locked before its offer."""
    if mail.copy_of_id is not None or mail.kind not in (OutreachKind.OFFER, OutreachKind.REMINDER):
        return None
    return Offer.objects.select_for_update().filter(Q(mail=mail) | Q(reminder=mail)).first()


def offer_recipient_roles(reminder: OutreachMail) -> dict[str, RecipientRole]:
    """Who got the offer this reminder follows, and in which role."""
    offer = Offer.objects.select_related("mail").get(reminder=reminder)
    return {row.address.lower(): RecipientRole(row.role) for row in recipients_of(offer.mail)}


def refuse_foreign_reminder_recipients(
    reminder: OutreachMail, recipients: Sequence[Addressee | OutreachRecipient]
) -> None:
    allowed = offer_recipient_roles(reminder)
    for item in recipients:
        address = (
            item.address.lower()
            if isinstance(item, OutreachRecipient)
            else plain_address(item.person.address.strip().lower())
        )
        if allowed.get(address) != RecipientRole(item.role):
            raise DomainError(ErrorCode.INVALID_REQUEST, str(REMINDER_RECIPIENTS_ERROR))


def obstacle(mail: OutreachMail, now: datetime) -> tuple[HeldBack, str] | None:
    offer = offer_of(mail)
    if offer is None:
        return None
    if offer.last_day < istanbul_day(now):
        return HeldBack.OFFER_EXPIRED, ""
    if not _plant_is_the_firms(offer, mail):
        return HeldBack.PLANT_GONE, ""
    if (
        mail.kind == OutreachKind.OFFER
        and offer.plant is not None
        and (current := one_line(offer.plant.name)) != offer.plant_name
    ):
        return HeldBack.PLANT_GONE, current
    # An acceptance must reach the mailbox that the PDF names, also as an answer to the reminder.
    if offer.issued_on is not None and offer.seller_mailbox != mailbox.address():
        return HeldBack.NOT_CONNECTED, ""
    if mail.kind == OutreachKind.REMINDER and (
        offer.state != OfferState.OPEN or mail_outcome(offer.mail)
    ):
        return HeldBack.OFFER_ANSWERED, ""
    return None


def _plant_is_the_firms(offer: Offer, mail: OutreachMail) -> bool:
    if offer.plant is None:
        return offer.typed_firm_key != ""
    region = offer.plant.region
    return region.tenant_id == mail.tenant_id and region.deleted_at is None


def _plant_keys(offer: Offer) -> set[str]:
    keys = {offer.plant_key}
    if offer.plant is not None:
        keys.add(name_key(offer.plant.name))
    return keys


def concern_one_plant(one: Offer, other: Offer) -> bool:
    """The same record or, where a plant was only typed or was removed, the same names."""
    if one.plant_id is not None and other.plant_id is not None:
        return one.plant_id == other.plant_id
    return bool(_plant_keys(one) & _plant_keys(other)) and (
        name_key(one.legal_name) == name_key(other.legal_name)
        or name_key(one.mail.firm_name) == name_key(other.mail.firm_name)
    )


def names_the_firm(offer: Offer, tenant: Tenant) -> bool:
    """An offer to a workspace whose plant was removed concerns no other workspace of that name."""
    if offer.mail.of_workspace:
        return offer.mail.tenant_id == tenant.pk
    return name_key(tenant.name) in (name_key(offer.legal_name), name_key(offer.mail.firm_name))


def _concerns_registered(offer: Offer, plant: Plant) -> bool:
    """`concern_one_plant` for an offer without a registered plant and a plant that has its name."""
    if names_the_firm(offer, plant.region.tenant):
        return True
    of_the_plant = Offer.objects.filter(plant=plant).select_related("mail")
    return not offer.mail.of_workspace and any(
        concern_one_plant(offer, other) for other in of_the_plant
    )


def _ever_approved() -> Q:
    """Approved now, suspended after approval, or reopened for a location change."""
    approved = AuditEvent.objects.filter(
        region_id=OuterRef("region_id"), action=AuditAction.REGION_APPROVED
    )
    return Q(region__approved_revision__isnull=False) | Q(Exists(approved))


def matching_plants(offer: Offer) -> list[Plant]:
    if offer.plant is not None:
        return [offer.plant]
    plants = Plant.objects.filter(active_region("region__"), _ever_approved()).select_related(
        "region__tenant"
    )
    return [
        plant
        for plant in plants
        if name_key(plant.name) == offer.plant_key and _concerns_registered(offer, plant)
    ]


def regions_of(offer: Offer) -> list[int]:
    return [plant.region_id for plant in matching_plants(offer)]


def _offers_for(region: Region, offers: QuerySet[Offer]) -> list[Offer]:
    return [
        offer
        for offer in offers.select_related("mail", "plant").order_by("pk")
        if region.pk in regions_of(offer)
    ]


def accepted_offers_from(region: Region, day: date) -> list[Offer]:
    """The accepted offers that cover `day` or start later: their days must be delivered."""
    covering = Offer.objects.alias(covered_to=COVERED_UNTIL).filter(
        state=OfferState.ACCEPTED, covered_to__gte=day
    )
    return _offers_for(region, covering)


def accepted_offers_of_company(tenant_id: int, day: date) -> list[Offer]:
    """As `accepted_offers_from`, also those that name none of the company's plants."""
    covering = Offer.objects.alias(covered_to=COVERED_UNTIL).filter(
        state=OfferState.ACCEPTED, covered_to__gte=day, mail__tenant_id=tenant_id
    )
    return list(covering.select_related("mail", "plant").order_by("pk"))


def ends_at(offer: Offer) -> datetime:
    """The midnight after the last day an accepted offer covers."""
    return local_day_bounds(offer.covered_until, ISTANBUL_ZONE)[1]


def running_offer_text(offer: Offer) -> str:
    return _(
        "This plant has an accepted offer until %(day)s (%(number)s). If the company "
        "leaves earlier, record its end on the offer's page first."
    ) % {"number": offer.number, "day": date_format(offer.covered_until, "j F Y")}


def open_offers(region: Region, today: date) -> list[Offer]:
    """Those the plant's firm may still accept."""
    waiting = Offer.objects.alias(held_until=LAST_DAY).filter(
        state__in=UNSETTLED, held_until__gte=today
    )
    return _offers_for(region, waiting)


def _of_the_plant(offer: Offer, others: QuerySet[Offer]) -> Iterator[Offer]:
    """Those of the others for the same plant and an overlapping period."""
    overlapping = (
        others.alias(covered_to=COVERED_UNTIL)
        .filter(starts_on__lte=offer.covered_until, covered_to__gte=offer.starts_on)
        .exclude(pk=offer.pk)
        .select_related("mail", "plant")
        .prefetch_related("mail__recipients")
        .defer(*MAIL_BODY)
    )
    return (other for other in overlapping if concern_one_plant(offer, other))


def _visible_company_addresses(mail: OutreachMail) -> set[str]:
    """Non-own To and Cc addresses; Bcc is never used to link two offers."""
    if mail._state.adding:
        return set()
    visible = [row.address.lower() for row in recipients_of(mail) if row.role != RecipientRole.BCC]
    return set(visible) - own_addresses(visible)


def _went_to_the_same_company(offer: Offer, earlier: Offer) -> bool:
    """Adviser and owner may share a workspace; the legal name tells them apart."""
    mail, before = offer.mail, earlier.mail
    if _visible_company_addresses(mail) & _visible_company_addresses(before):
        return True
    one_firm = (
        mail.tenant_id == before.tenant_id
        if mail.tenant_id is not None
        else offer.typed_firm_key != "" and offer.typed_firm_key == earlier.typed_firm_key
    )
    return one_firm and name_key(offer.legal_name) == name_key(earlier.legal_name)


def offer_to_replace(offer: Offer) -> Offer | None:
    """The newest offer the same company surely received and did not accept."""
    received = (
        Offer.objects.filter(mail__status__in=TRANSMITTED)
        .exclude(state__in=(OfferState.ACCEPTED, OfferState.UNDELIVERED))
        .exclude(mail__status=OutreachStatus.UNCERTAIN, state=OfferState.OPEN)
        .order_by("-issued_on", "-pk")
    )
    earlier = _of_the_plant(offer, received)
    return next((other for other in earlier if _went_to_the_same_company(offer, other)), None)


def refuse_second_offer(offer: Offer) -> None:
    """The database holds the same rule for one registered or one typed plant; the day's lock holds
    it here for a plant that was offered before its firm registered it, or after it was removed."""
    others = (
        Offer.objects.alias(held_until=LAST_DAY)
        .filter(state__in=HOLDING)
        .filter(Q(state=OfferState.ACCEPTED) | Q(held_until__gte=offer.issued_on))
        .order_by("pk")
    )
    if offer.state != OfferState.ACCEPTED:
        others = others.filter(issued_on__lte=offer.last_day)
    if found := next(_of_the_plant(offer, others), None):
        raise ConflictError(
            ErrorCode.CONFLICT,
            _("Offer %(number)s holds this plant for an overlapping period. Record its end first.")
            % {"number": found.number},
        )


def issue(offer: Offer, issued_on: date, seller: Seller) -> None:
    """From here on the offer binds as soon as its mail leaves."""
    offer.issued_on, offer.state = issued_on, OfferState.OPEN
    offer.replaces = offer_to_replace(offer)
    offer.terms_version = TERMS_VERSION
    offer.seller_name, offer.seller_phone = seller.name, seller.phone
    offer.seller_registration, offer.seller_mailbox = seller.registration, seller.mailbox
    refuse_second_offer(offer)
    offer.save()


def close_open_offers(offers: QuerySet[Offer]) -> None:
    """Call it under the locks that begin a final deletion: nobody accepts what cannot be delivered
    any more. A late yes to an expired offer would bind too."""
    offers.filter(state__in=UNSETTLED).update(state=OfferState.CLOSED)


def withdraw_unsent(mail: OutreachMail) -> None:
    """Its mail did not leave: a draft again, under a number nobody has seen."""
    offer = offer_of(mail)
    if offer is None or mail.kind != OutreachKind.OFFER:
        return
    offer.year, offer.counter = take_number()
    offer.issued_on, offer.extended_until, offer.replaces = None, None, None
    offer.state = OfferState.DRAFT
    offer.seller_name = offer.seller_phone = ""
    offer.seller_registration = offer.seller_mailbox = ""
    offer.save()
