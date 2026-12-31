"""The first forecast of a plant that became ready after the morning, made by a round of the day."""

from collections.abc import Collection
from datetime import date, datetime, timedelta

from django.db.models import Exists, Max, OuterRef, Q, QuerySet, Subquery

from pyracast.metering.models import EpiasSnapshot
from pyracast.plants.issued_forecasts import issue_at_current_basis, issue_at_current_location
from pyracast.plants.models import (
    MethodIssue,
    MethodIssueOrigin,
    MethodIssueStatus,
    Plant,
    ProductionObservation,
)
from pyracast.plants.morning_work import SlotStatus, morning_phase

from .models import MethodSlotJob
from .reading_days import reading_days
from .renewal_inputs import region_point
from .weather_feed_planning import past_days_may_begin
from .weather_history_state import active_feeds

# The past of a new location arrives within minutes. A source that is out holds nothing longer.
WEATHER_WAIT = timedelta(hours=1)


def shown_forecasts() -> QuerySet[MethodIssue]:
    """The live forecasts that hold for the plants as they are now."""
    return MethodIssue.objects.customer_visible().filter(
        issue_at_current_location(),
        issue_at_current_basis(),
        origin=MethodIssueOrigin.LIVE,
        status=MethodIssueStatus.ISSUED,
        mode="paid",
    )


def without_a_morning(morning: datetime, today: date) -> Q:
    """Of plants that carry `began`: those that no morning since then, up to this one, left a
    forecast for today or later, unless this one is still to look for the first time or at work."""
    told = shown_forecasts().filter(
        plant_id=OuterRef("pk"),
        reference_at__range=(OuterRef("began"), morning),
        target_date__gte=today,
    )
    coming = MethodSlotJob.objects.filter(
        morning_phase(),
        Q(status=SlotStatus.RUNNING)
        | Q(status__in=(SlotStatus.PENDING, SlotStatus.RETRY), started_check_at=None),
        plant_id=OuterRef("pk"),
        slot_at=morning,
        slot_at__gte=OuterRef("began"),
    )
    return Q(~Exists(told)) & Q(~Exists(coming))


def _weather_still_to_come(plants: Collection[Plant], now: datetime) -> dict[int, int]:
    """How much of its location's past weather each plant lacks, without those for which it is
    being fetched."""
    points = {plant.pk: region_point(plant.region) for plant in plants}
    feeds = {
        (feed.latitude, feed.longitude): feed
        for feed in active_feeds().filter(latitude__in={point[0] for point in points.values()})
    }
    lacking = {}
    for pk, point in points.items():
        feed = feeds.get(point)
        if (
            feed is None
            or feed.entry_complete_at is not None
            or now >= feed.opened_at + WEATHER_WAIT
            or past_days_may_begin(feed, now)
        ):
            lacking[pk] = (feed.entry_remaining_items or 0) if feed else 0
    return lacking


def first_inputs(
    plants: Collection[Plant], today: date, now: datetime
) -> dict[int, tuple[int, ...]]:
    """What the first forecast of a plant would be calculated from, for those that have enough
    readings and the weather of their past. A refused one is tried again only once this has
    changed."""
    if not plants:
        return {}
    snapshots = EpiasSnapshot.objects.filter(
        connection__plant_id=OuterRef("pk"),
        target_date__lt=today,
        complete=True,
        available_at__lte=now,
    )
    entries = ProductionObservation.objects.filter(plant_id=OuterRef("pk"), created_at__lte=now)
    newest = [
        Subquery(rows.order_by().values(owner).annotate(newest=Max("pk")).values("newest"))
        for rows, owner in ((snapshots, "connection__plant_id"), (entries, "plant_id"))
    ]
    enough = [
        pk
        for pk, counted in reading_days([plant.pk for plant in plants], today, now).items()
        if counted.enough
    ]
    if not enough:
        return {}
    readings = {
        pk: (snapshot or 0, entry or 0)
        for pk, snapshot, entry in Plant.objects.filter(pk__in=enough).values_list("pk", *newest)
    }
    weather = _weather_still_to_come([plant for plant in plants if plant.pk in readings], now)
    return {pk: (*readings[pk], lacking) for pk, lacking in weather.items()}
