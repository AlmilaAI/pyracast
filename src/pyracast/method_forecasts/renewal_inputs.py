"""The stored weather and forecasts that decide which past days can be renewed."""

from collections.abc import Collection, Mapping
from datetime import date, datetime, timedelta
from decimal import Decimal

from django.db.models import Exists, OuterRef, Q

from pyracast.hosted_weather.models import HostedRun, WeatherExtensionSpan, WeatherPointSpend
from pyracast.hosted_weather.plan import FIXED_THROUGH, SINGLE_RUNS_FROM
from pyracast.hosted_weather.points import coordinate_decimal, coordinate_decimal_sql
from pyracast.openmeteo.access import Mode
from pyracast.plants.models import (
    MethodIssue,
    MethodIssueOrigin,
    MethodIssueStatus,
    PlantMethodFacts,
)
from pyracast.plants.present_version import of_the_morning
from pyracast.regions.models import Region
from pyracast.weather_centres.point_history import missing_history_points

from .weather_feed_planning import past_days_may_begin
from .weather_history_state import active_feeds

type Point = tuple[Decimal, Decimal]
DAY = timedelta(days=1)


def waiting_for_earlier_weather(plant_ids: Collection[int], now: datetime) -> set[int]:
    """The plants whose earlier weather is being fetched, for a day at most from the facts that
    first reached back to it. What is due later than that day is not waited for."""
    asked_before = PlantMethodFacts.objects.filter(
        plant=OuterRef("plant"),
        history_from__lte=OuterRef("history_from"),
        recorded_at__lte=now - DAY,
    )
    fetched = WeatherPointSpend.objects.filter(
        latitude=OuterRef("cell_latitude"),
        longitude=OuterRef("cell_longitude"),
        mode=Mode.PAID,
        extension_complete_at=None,
        extension_next_work_at__lt=OuterRef("recorded_at") + DAY,
    )
    facts = PlantMethodFacts.objects.alias(
        cell_latitude=coordinate_decimal_sql("latitude"),
        cell_longitude=coordinate_decimal_sql("longitude"),
    ).filter(
        ~Exists(asked_before),
        Exists(fetched),
        plant__in=plant_ids,
        recorded_at__gt=now - DAY,
    )
    return set(facts.values_list("plant_id", flat=True))


def weather_points(now: datetime, *, point: Point | None = None) -> dict[Point, bool]:
    feeds = active_feeds()
    if point is not None:
        feeds = feeds.filter(latitude=point[0], longitude=point[1])
    rows = feeds.values_list("latitude", "longitude", "entry_complete_at")
    entered = {(latitude, longitude): complete for latitude, longitude, complete in rows}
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
        and (float(latitude), float(longitude)) not in missing
        for (latitude, longitude), complete in entered.items()
    }


def earliest_weather_is_in(facts: PlantMethodFacts, learnt_from: date) -> bool:
    """Whether the point has all that the days before named runs read and learn from."""
    spans = WeatherExtensionSpan.objects.filter(
        latitude=OuterRef("latitude"),
        longitude=OuterRef("longitude"),
        mode=OuterRef("mode"),
        first_day__lte=learnt_from,
        until_day__gte=FIXED_THROUGH,
    )
    # A release that does not know the runs of our copy calls a point complete without them.
    copied = HostedRun.objects.filter(
        latitude=OuterRef("latitude"),
        longitude=OuterRef("longitude"),
        mode=OuterRef("mode"),
        kind="single_run",
        first_hour__lt=SINGLE_RUNS_FROM,
    )
    return WeatherPointSpend.objects.filter(
        Exists(spans),
        Exists(copied),
        latitude=coordinate_decimal(facts.latitude),
        longitude=coordinate_decimal(facts.longitude),
        mode=Mode.PAID,
        extension_complete_at__isnull=False,
    ).exists()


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
