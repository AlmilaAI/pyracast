from functools import partial
from typing import Any

from django.db.models import Case, Exists, OuterRef, Q, QuerySet

from pyracast.hosted_weather.models import WeatherFeed
from pyracast.hosted_weather.points import coordinate_decimal_sql
from pyracast.regions.customer_order import rank_by, silent_by
from pyracast.regions.models import Region


def _points_of(regions: QuerySet[Region], points: QuerySet[Any]) -> QuerySet[Any, Any]:
    here = regions.annotate(
        cell_latitude=coordinate_decimal_sql("latitude"),
        cell_longitude=coordinate_decimal_sql("longitude"),
    ).filter(cell_latitude=OuterRef("latitude"), cell_longitude=OuterRef("longitude"))
    return points.filter(Exists(here)).values("pk")


def point_rank(points: QuerySet[Any]) -> Case:
    """The best rank among the plants at each of these weather points."""
    return rank_by("pk", partial(_points_of, points=points))


def silent_points(customers: QuerySet[Region] | None = None) -> Q:
    return silent_by("pk", partial(_points_of, points=WeatherFeed.objects.all()), customers)
