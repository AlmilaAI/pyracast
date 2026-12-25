"""The stored weather and forecasts that decide which past days can be renewed."""

from collections.abc import Collection, Mapping
from datetime import date
from decimal import Decimal

from pyracast.hosted_weather.plan import SINGLE_RUNS_FROM
from pyracast.hosted_weather.points import coordinate_decimal
from pyracast.plants.models import MethodIssue, MethodIssueStatus, PlantCapacity, PlantMethodFacts
from pyracast.regions.models import Region

from .gate import DAY
from .retrospective import first_day_with_history
from .weather_history_state import active_feeds

type Point = tuple[Decimal, Decimal]


def first_calculable_day(facts: PlantMethodFacts, capacity: PlantCapacity) -> date:
    return max(SINGLE_RUNS_FROM.date() + 2 * DAY, first_day_with_history(facts, capacity))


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
        .filter(plant__in=plant_ids, target_date__in=days, status=MethodIssueStatus.ISSUED)
        .values_list("plant_id", "target_date")
    )
