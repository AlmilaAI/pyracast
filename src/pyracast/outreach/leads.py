"""Which companies are worth a telephone call: at their plant we were closer than its own plan."""

from django.db.models import OuterRef, Q, QuerySet, Subquery
from django.db.models.functions import Lower

from pyracast.accounts.models import Tenant
from pyracast.outreach.comparisons import every_comparable_plant
from pyracast.outreach.figures import Figures, Period
from pyracast.outreach.models import (
    TRANSMITTED,
    Offer,
    OfferState,
    OutreachMail,
    OutreachOutcome,
    OutreachRecipient,
)
from pyracast.outreach.refusals import refused_in_register, told_to_us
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
    active = told_to_us()
    refusals = active.filter(recipient__mail__tenant__isnull=False).values(
        "recipient__mail__tenant"
    )
    shared = (
        OutreachRecipient.objects.alias(address_key=Lower("address"))
        .filter(
            Q(
                address_key__in=active.annotate(address_key=Lower("recipient__address")).values(
                    "address_key"
                )
            )
            | Q(address_key__in=refused_in_register().values("address")),
            mail__tenant__isnull=False,
            mail__copy_of__isnull=True,
            mail__status__in=TRANSMITTED,
        )
        .values("mail__tenant")
    )
    refusing = OutreachMail.objects.filter(
        tenant__isnull=False, outcome=OutreachOutcome.NO_MORE_MAIL
    ).values("tenant")
    return Tenant.objects.alias(
        last_offer=Subquery(answered.order_by("-issued_on", "-pk").values("state")[:1])
    ).filter(
        Q(pk__in=refusals)
        | Q(pk__in=shared)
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
