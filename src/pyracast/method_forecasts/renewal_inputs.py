"""The stored weather and forecasts that decide which past days can be renewed."""

from collections.abc import Collection, Mapping
from datetime import date, datetime, timedelta
from decimal import Decimal

from django.db.models import Exists, F, OuterRef, Q

from pyracast.forecast_method.contract import Member
from pyracast.hosted_weather.models import WeatherExtensionSpan, WeatherPointSpend
from pyracast.hosted_weather.plan import EVENING_MODELS, FIXED_THROUGH, SINGLE_RUNS_FROM
from pyracast.hosted_weather.points import coordinate_decimal, coordinate_decimal_sql
from pyracast.hosted_weather.selection import admissible_runs, at_point
from pyracast.openmeteo.access import Mode
from pyracast.openmeteo.series import Point as Place
from pyracast.plants.models import (
    MethodIssue,
    MethodIssueOrigin,
    MethodIssueStatus,
    PlantMethodFacts,
)
from pyracast.plants.present_version import of_the_morning
from pyracast.regions.models import Region
from pyracast.weather_centres.point_history import missing_history_points

from .gate import Closing, runs_for_target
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
    return WeatherPointSpend.objects.filter(
        Exists(spans),
        latitude=coordinate_decimal(facts.latitude),
        longitude=coordinate_decimal(facts.longitude),
        mode=Mode.PAID,
        # An earlier release calls a point complete without the weather of those days.
        extension_complete_at=F("extension_whole_at"),
    ).exists()


def runs_that_came_late(
    facts: PlantMethodFacts, learnt_from: date, estimates: Mapping[int, datetime], now: datetime
) -> dict[int, tuple[int, ...]]:
    """By estimate of a day before named runs, with the time of the weather that it knew: the runs
    of our copy that counted as missing then and that it would have read before its own. None
    while the point still waits for others, so that the day is calculated again once."""
    if not estimates:
        return {}
    late = tuple(
        at_point(admissible_runs(Mode.PAID, now), Place(facts.latitude, facts.longitude))
        .filter(
            kind="single_run",
            model__in=EVENING_MODELS,
            first_hour__lt=SINGLE_RUNS_FROM,
            availability__available_at__gt=min(estimates.values()),
        )
        .order_by("pk")
        .values_list("pk", "model", "first_hour", "availability__available_at")
    )
    if not late or not earliest_weather_is_in(facts, learnt_from):
        return {}
    rows = MethodIssue.objects.filter(pk__in=estimates).values_list(
        "pk",
        "slot_at",
        "target_date",
        "inputs__target_runs",
        "inputs__weather_until",
        "inputs__weather_published",
    )
    found = {}
    for pk, slot_at, day, read, until, published in rows:
        closing = Closing.recorded({"weather_until": until, "weather_published": published})
        found[pk] = tuple(
            run_id
            for run_id, model, starts_at, came_at in late
            if came_at > estimates[pk]
            and starts_at in runs_for_target(Member(model), slot_at, day, closing)
            and starts_at.isoformat() > read.get(model, {}).get("initialised_at", "")
        )
    return found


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
