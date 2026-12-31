"""The stored weather and forecasts that decide which past days can be renewed."""

from collections.abc import Collection, Mapping
from datetime import date, datetime, timedelta
from decimal import Decimal

from django.db.models import Exists, OuterRef, Q

from pyracast.hosted_weather.models import WeatherExtensionSpan, WeatherPointSpend
from pyracast.hosted_weather.points import coordinate_decimal
from pyracast.plants.models import MethodIssue, MethodIssueOrigin, MethodIssueStatus
from pyracast.plants.present_version import of_the_morning
from pyracast.regions.models import Region
from pyracast.weather_centres.point_history import missing_history_points

from .weather_feed_planning import past_days_may_begin
from .weather_history_state import active_feeds

type Point = tuple[Decimal, Decimal]
DAY = timedelta(days=1)


def _earlier_days_arrive(now: datetime) -> Exists:
    """For a feed: whether earlier weather asked for less than a day ago is being fetched. What is
    due later than that day, as after a stop or for another try, is not waited for."""
    point = {field: OuterRef(field) for field in ("latitude", "longitude", "mode")}
    fetched = WeatherPointSpend.objects.filter(
        **point,
        extension_complete_at=None,
        extension_next_work_at__lt=OuterRef("admitted_at") + DAY,
    )
    return Exists(
        WeatherExtensionSpan.objects.filter(Exists(fetched), **point, admitted_at__gt=now - DAY)
    )


def earlier_days_arrive(region: Region, now: datetime) -> bool:
    latitude, longitude = region_point(region)
    feeds = active_feeds().filter(latitude=latitude, longitude=longitude)
    return feeds.filter(_earlier_days_arrive(now)).exists()


def weather_points(now: datetime, *, point: Point | None = None) -> dict[Point, bool]:
    feeds = active_feeds()
    if point is not None:
        feeds = feeds.filter(latitude=point[0], longitude=point[1])
    rows = list(
        feeds.annotate(extended=_earlier_days_arrive(now)).values_list(
            "latitude", "longitude", "entry_complete_at", "extended"
        )
    )
    entered = {(latitude, longitude): complete for latitude, longitude, complete, _ in rows}
    extended = {(latitude, longitude) for latitude, longitude, _, arrives in rows if arrives}
    # Judged at each call: tomorrow a past day may read the run that is missing now.
    early = {
        (feed.latitude, feed.longitude)
        for feed in (feeds.filter(entry_complete_at=None) if None in entered.values() else ())
        if past_days_may_begin(feed, now)
    }
    waiting = {
        (float(latitude), float(longitude))
        for (latitude, longitude), complete in entered.items()
        if (latitude, longitude) in early
        or (complete is not None and now < complete + timedelta(days=2))
    }
    missing = missing_history_points(now, waiting)
    return {
        (latitude, longitude): (complete is not None or (latitude, longitude) in early)
        and (latitude, longitude) not in extended
        and (float(latitude), float(longitude)) not in missing
        for (latitude, longitude), complete in entered.items()
    }


def region_point(region: Region) -> Point:
    return coordinate_decimal(region.latitude), coordinate_decimal(region.longitude)


def earlier_weather_is_in(region: Region, points: Mapping[Point, bool]) -> bool | None:
    """None where the location has no weather."""
    return points.get(region_point(region))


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
