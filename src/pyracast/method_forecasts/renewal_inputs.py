"""The stored weather and forecasts that decide which past days can be renewed."""

from collections.abc import Collection, Mapping
from datetime import date
from decimal import Decimal

from django.db.models import Q

from pyracast.hosted_weather.points import coordinate_decimal
from pyracast.plants.models import MethodIssue, MethodIssueOrigin, MethodIssueStatus
from pyracast.plants.present_version import of_the_morning
from pyracast.regions.models import Region

from .weather_history_state import active_feeds

type Point = tuple[Decimal, Decimal]


def weather_points() -> dict[Point, bool]:
    """The points with weather, and whether their earlier days are in."""
    return {
        (latitude, longitude): complete is not None
        for latitude, longitude, complete in active_feeds().values_list(
            "latitude", "longitude", "entry_complete_at"
        )
    }


def earlier_weather_is_in(region: Region, points: Mapping[Point, bool]) -> bool | None:
    """None where the location has no weather."""
    return points.get((coordinate_decimal(region.latitude), coordinate_decimal(region.longitude)))


def days_with_a_forecast(
    plant_ids: Collection[int], days: Collection[date]
) -> set[tuple[int, date]]:
    return set(
        MethodIssue.objects.customer_visible()
        .filter(
            Q(origin=MethodIssueOrigin.RETROSPECTIVE) | of_the_morning(),
            plant__in=plant_ids,
            target_date__in=days,
            status=MethodIssueStatus.ISSUED,
        )
        .values_list("plant_id", "target_date")
    )
