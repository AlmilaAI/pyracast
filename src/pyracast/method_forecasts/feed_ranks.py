from typing import Any

from django.db.models import Case, Exists, OuterRef, QuerySet

from pyracast.hosted_weather.points import coordinate_decimal_sql
from pyracast.metering.models import MeterSubscription
from pyracast.regions.customer_order import rank_by
from pyracast.regions.models import Region


def meter_feed_rank(feed: str) -> Case:
    return rank_by(
        feed,
        lambda regions: MeterSubscription.objects.filter(
            active=True, plant__region__in=regions.values("pk")
        ).values("collection_id"),
    )


def point_rank(points: QuerySet[Any]) -> Case:
    """The best rank among the plants at each of these weather points."""

    def at_point(regions: QuerySet[Region]) -> QuerySet[Any, Any]:
        here = regions.annotate(
            cell_latitude=coordinate_decimal_sql("latitude"),
            cell_longitude=coordinate_decimal_sql("longitude"),
        ).filter(cell_latitude=OuterRef("latitude"), cell_longitude=OuterRef("longitude"))
        return points.filter(Exists(here)).values("pk")

    return rank_by("pk", at_point)
