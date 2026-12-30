"""Past days whose forecasts were deleted on purpose. They stay empty until somebody calculates
exactly these days again, which gives each of them a newer unit than its deletion."""

from collections import defaultdict
from collections.abc import Collection
from datetime import date

from django.db.models import Exists, OuterRef

from .models import DELETIONS, RetrospectiveRefusalReason, RetrospectiveUnit


def is_a_deletion() -> Exists:
    """Of a request: it calculated nothing and only holds its days."""
    return Exists(RetrospectiveUnit.objects.filter(request_id=OuterRef("pk"), reason__in=DELETIONS))


def deleted_days(plant_ids: Collection[int]) -> dict[int, frozenset[date]]:
    """The days that no work may fill unless a person asks for the days themselves."""
    units = RetrospectiveUnit.objects.filter(request__plant__in=plant_ids)
    newest = (
        units.filter(target_date__in=units.filter(reason__in=DELETIONS).values("target_date"))
        .order_by("request__plant_id", "target_date", "-request_id")
        .distinct("request__plant_id", "target_date")
        .values_list("request__plant_id", "target_date", "reason")
    )
    days: defaultdict[int, set[date]] = defaultdict(set)
    for plant, day, reason in newest:
        if reason in DELETIONS:
            days[plant].add(day)
    return {plant: frozenset(days[plant]) for plant in plant_ids}


def first_deleted_live_day(plant_id: int, last: date) -> date | None:
    """The first day that had a live forecast before it was deleted, whatever came after."""
    return (
        RetrospectiveUnit.objects.filter(
            request__plant=plant_id,
            reason=RetrospectiveRefusalReason.LIVE_DELETED,
            target_date__lte=last,
        )
        .order_by("target_date")
        .values_list("target_date", flat=True)
        .first()
    )
