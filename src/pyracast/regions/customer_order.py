from collections.abc import Callable
from datetime import datetime
from enum import IntEnum
from typing import Any

from django.db.models import (
    BooleanField,
    Case,
    F,
    Func,
    IntegerField,
    Q,
    QuerySet,
    SmallIntegerField,
    Value,
    When,
)
from django.db.models.functions import Collate, Lower
from django.db.models.lookups import Exact, IsNull
from django.utils import timezone

from pyracast.accounts.models import Membership
from pyracast.errors import CONTACT_EMAIL

from .delivery import delivery_on_at
from .models import Region


class CustomerRank(IntEnum):
    MAILED = 0
    VISIBLE = 1
    SILENT = 2


def mailed_regions() -> QuerySet[Region]:
    """Locations whose daily mail is on and reaches somebody today."""
    recipient = "reminderschedule__recipient_rows__"
    member = "tenant__membership__"
    active_member = Q(**{f"{member}user__is_active": True})
    stopped = F("reminderschedule__stopped_recipients")

    def receives(address: F | Lower) -> Q:
        return Q(
            IsNull(
                Func(stopped, address, function="array_position", output_field=IntegerField()), True
            )
        )

    typed = receives(F(f"{recipient}key")) & (
        Q(**{f"{recipient}isnull": False, f"{recipient}ties__isnull": True})
        | active_member & Q(**{f"{recipient}ties__membership_id": F(f"{member}pk")})
    )
    automatic = (
        active_member
        & receives(Lower(Collate(F(f"{member}user__email"), "C")))
        & Q(
            **{
                "reminderschedule__include_workspace_members": True,
                f"{member}user__emailaddress__verified": True,
                f"{member}user__emailaddress__email__iexact": F(f"{member}user__email"),
            }
        )
    )
    return Region.objects.active().filter(
        typed | automatic,
        delivery_on_at(timezone.now()),
        reminderschedule__enabled=True,
    )


def visible_regions() -> QuerySet[Region]:
    """Locations that somebody outside Pyracast can open."""
    customers = Membership.objects.filter(user__is_active=True).exclude(
        user__email__iexact=CONTACT_EMAIL
    )
    return Region.objects.active().filter(tenant__in=customers.values("tenant"))


def customer_regions() -> QuerySet[Region]:
    """Locations that somebody outside Pyracast sees or gets mail about."""
    return Region.objects.active().filter(
        Q(pk__in=mailed_regions().values("pk")) | Q(pk__in=visible_regions().values("pk"))
    )


def told_a_forecast(known_by: datetime) -> QuerySet[Region]:
    """Locations that a forecast was emailed to; the email outlives the forecast it carried. One
    that left without a confirmation counts too: it may have arrived."""
    sent = "reminderschedule__notificationdelivery__"
    return Region.objects.filter(
        **{
            f"{sent}status__in": ("sent", "uncertain"),
            f"{sent}transmit_started_at__lte": known_by,
            f"{sent}forecast_kind__in": ("current", "saved_complete"),
        }
    )


def region_ids(regions: QuerySet[Region]) -> QuerySet[Any, Any]:
    return regions.values("pk")


def workspace_ids(regions: QuerySet[Region]) -> QuerySet[Any, Any]:
    return regions.values("tenant")


def rank_by(field: str, held_by: Callable[[QuerySet[Region]], QuerySet[Any, Any]]) -> Case:
    return Case(
        When(**{f"{field}__in": held_by(mailed_regions())}, then=Value(CustomerRank.MAILED)),
        When(**{f"{field}__in": held_by(visible_regions())}, then=Value(CustomerRank.VISIBLE)),
        default=Value(CustomerRank.SILENT),
        output_field=SmallIntegerField(),
    )


def unseen_by_customers(
    field: str,
    held_by: Callable[[QuerySet[Region]], QuerySet[Any, Any]],
    customers: QuerySet[Region] | None = None,
) -> Q:
    """The same as the rank `SILENT`. `customers` are the `customer_regions`, where the caller has
    already read them."""
    seen = held_by(customer_regions() if customers is None else customers)
    # A CASE, since NOT IN gives no answer where the holder is unknown.
    is_seen = Case(
        When(**{f"{field}__in": seen}, then=Value(True)),
        default=Value(False),
        output_field=BooleanField(),
    )
    return Q(Exact(is_seen, False))


def silent_by(
    field: str,
    held_by: Callable[[QuerySet[Region]], QuerySet[Any, Any]],
    customers: QuerySet[Region] | None = None,
) -> Q:
    """Held only by plants that nobody outside Pyracast sees. Work without a plant, such as the
    market's catalogue, is everybody's."""
    return Q(**{f"{field}__in": held_by(Region.objects.active())}) & unseen_by_customers(
        field, held_by, customers
    )


def region_rank() -> Case:
    return rank_by("pk", region_ids)


def plant_rank(plant: str) -> Case:
    """`plant` is the lookup path to the plant."""
    return rank_by(f"{plant}__region", region_ids)
