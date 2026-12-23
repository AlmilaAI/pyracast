from collections.abc import Callable
from enum import IntEnum
from typing import Any

from django.db.models import Case, F, Q, QuerySet, SmallIntegerField, Value, When

from pyracast.accounts.models import Membership
from pyracast.errors import CONTACT_EMAIL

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
    return Region.objects.active().filter(
        Q(**{f"{recipient}isnull": False, f"{recipient}ties__isnull": True})
        | active_member & Q(**{f"{recipient}ties__membership_id": F(f"{member}pk")})
        | active_member
        & Q(
            **{
                "reminderschedule__include_workspace_members": True,
                f"{member}user__emailaddress__verified": True,
                f"{member}user__emailaddress__email__iexact": F(f"{member}user__email"),
            }
        ),
        reminderschedule__enabled=True,
    )


def visible_regions() -> QuerySet[Region]:
    """Locations that somebody outside Pyracast can open."""
    customers = Membership.objects.filter(user__is_active=True).exclude(
        user__email__iexact=CONTACT_EMAIL
    )
    return Region.objects.active().filter(tenant__in=customers.values("tenant"))


def rank_by(field: str, held_by: Callable[[QuerySet[Region]], QuerySet[Any, Any]]) -> Case:
    return Case(
        When(**{f"{field}__in": held_by(mailed_regions())}, then=Value(CustomerRank.MAILED)),
        When(**{f"{field}__in": held_by(visible_regions())}, then=Value(CustomerRank.VISIBLE)),
        default=Value(CustomerRank.SILENT),
        output_field=SmallIntegerField(),
    )


def plant_rank(plant: str) -> Case:
    """`plant` is the lookup path to the plant."""
    return rank_by(f"{plant}__region", lambda regions: regions.values("pk"))
