"""Which companies are worth a telephone call: at their plant we were closer than its own plan."""

from django.db.models import OuterRef, Q, QuerySet, Subquery
from django.db.models.functions import Lower

from pyracast.accounts.models import Membership, Tenant
from pyracast.outreach.comparisons import every_comparable_plant
from pyracast.outreach.figures import Figures, Period
from pyracast.outreach.models import (
    TRANSMITTED,
    Contact,
    MailRefusal,
    Offer,
    OfferState,
    OutreachMail,
    OutreachOutcome,
    OutreachRecipient,
)
from pyracast.plants.models import Plant


def plants_of_companies() -> QuerySet[Plant]:
    """Also of a company that said no; its page still opens."""
    return (
        every_comparable_plant()
        .filter(region__tenant__is_internal=False)
        .order_by("region__tenant__name", "name", "pk")
    )


def companies_that_said_no() -> QuerySet[Tenant]:
    """Someone there wants no emails, or the last offer was declined."""
    answered = Offer.objects.filter(mail__tenant=OuterRef("pk")).exclude(
        state__in=(OfferState.DRAFT, OfferState.UNDELIVERED)
    )
    refused = MailRefusal.objects.filter(withdrawn_at__isnull=True).values("address")
    written = (
        OutreachRecipient.objects.alias(address_key=Lower("address"))
        .filter(
            address_key__in=refused,
            mail__tenant__isnull=False,
            mail__copy_of__isnull=True,
            mail__status__in=TRANSMITTED,
        )
        .values("mail__tenant")
    )
    contacts = Contact.objects.alias(address_key=Lower("address")).filter(
        address_key__in=refused, tenant__isnull=False
    )
    members = Membership.objects.alias(address_key=Lower("user__email")).filter(
        address_key__in=refused
    )
    refusing = OutreachMail.objects.filter(
        tenant__isnull=False, outcome=OutreachOutcome.NO_MORE_MAIL
    ).values("tenant")
    return Tenant.objects.alias(
        last_offer=Subquery(answered.order_by("-issued_on", "-pk").values("state")[:1])
    ).filter(
        Q(pk__in=written)
        | Q(pk__in=contacts.values("tenant"))
        | Q(pk__in=members.values("tenant"))
        | Q(pk__in=refusing)
        | Q(last_offer=OfferState.DECLINED)
    )


def plants_to_call_about() -> QuerySet[Plant]:
    return plants_of_companies().exclude(region__tenant__in=companies_that_said_no().values("pk"))


def silent_companies() -> list[str]:
    """Those left out of the list although they have a plant."""
    with_a_plant = plants_of_companies().order_by().values("region__tenant")
    companies = companies_that_said_no().filter(pk__in=with_a_plant)
    return list(companies.order_by("name").values_list("name", flat=True))


def leading_period(figures: Figures) -> Period | None:
    """The one that the comparison proposes to a company that does not know us."""
    return next((period for period in figures.offered if period.may_be_sent(to_a_user=False)), None)
