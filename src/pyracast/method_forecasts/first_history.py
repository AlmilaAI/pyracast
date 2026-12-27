"""The weather history that new plants' first forecasts still wait for, and when it is loaded."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from django.db.models import BooleanField, Count, ExpressionWrapper, Q, QuerySet

from pyracast.hosted_weather.models import HostedRun, WeatherFeedStatus
from pyracast.hosted_weather.points import coordinate_decimal
from pyracast.method_forecasts.readiness import not_forecast_yet_plants
from pyracast.method_forecasts.weather_feeds import current_point_feeds
from pyracast.method_forecasts.weather_history_progress import history_budget
from pyracast.plants.layout import layout_filters, with_latest_capacity_id
from pyracast.plants.models import Plant
from pyracast.regions.models import RegionStatus

# Loading comes in bursts: the slower of the day's and the last hours' pace gives the day.
PACE_WINDOW = timedelta(days=1)
PACE_RECENT = timedelta(hours=6)
# Under two hours of work tell no pace.
PACE_AT_LEAST = timedelta(hours=2)
# Runs younger than this are the forecasts' own, not history being loaded.
HISTORY_AGE = timedelta(days=3)


def end_day(
    now: datetime, began: datetime, left: int, done: QuerySet[Any], at: str
) -> datetime | None:
    """When `left` pieces are through at the pace of the `done` ones, dated by `at`."""
    start = max(began, now - PACE_WINDOW)
    if now - start < PACE_AT_LEAST:
        return None
    recent = max(start, now - PACE_RECENT)
    found = done.filter(**{f"{at}__gte": start}).aggregate(
        day=Count("pk"), last=Count("pk", filter=Q(**{f"{at}__gte": recent}))
    )
    pace = min(
        found["day"] / (now - start).total_seconds(),
        found["last"] / (now - recent).total_seconds(),
    )
    return now + timedelta(seconds=left / pace) if pace else None


@dataclass(frozen=True)
class FirstHistory:
    """`regions` wait only for history; `ready` counts the customers' approved plants that wait
    for nothing. `day` is unknown without a measured pace, and there is none `over_limit`."""

    regions: frozenset[int] = frozenset()
    ready: int = 0
    day: datetime | None = None
    over_limit: bool = False


def first_history(now: datetime) -> FirstHistory:
    current = list(
        current_point_feeds()
        .filter(status__in=(WeatherFeedStatus.ACTIVE, WeatherFeedStatus.COLLECTING))
        .values(
            "latitude",
            "longitude",
            "entry_remaining_items",
            "entry_complete_at",
            "entry_limit_reached",
            "opened_at",
        )
    )
    feeds = {
        (row["latitude"], row["longitude"]): row
        for row in current
        if row["entry_complete_at"] is None and not row["entry_limit_reached"]
    }
    if not feeds:
        return FirstHistory()
    plants = list(
        with_latest_capacity_id(Plant.objects.active(), now)
        .filter(region__status=RegionStatus.APPROVED, region__tenant__is_internal=False)
        .annotate(
            waiting=_truth(Q(pk__in=not_forecast_yet_plants(now).values("pk"))),
            refused=_truth(layout_filters().refusal),
        )
        .values_list("region_id", "region__latitude", "region__longitude", "waiting", "refused")
    )
    regions, points = set(), {}
    for region_id, latitude, longitude, is_waiting, is_refused in plants:
        point = coordinate_decimal(latitude), coordinate_decimal(longitude)
        if is_waiting and not is_refused and point in feeds:
            regions.add(region_id)
            points[point] = feeds[point]
    if not regions:
        return FirstHistory()
    ready = sum(not row[3] for row in plants)
    day, over_limit = _loaded_by(now, list(points.values()), current)
    return FirstHistory(frozenset(regions), ready, day, over_limit)


def _truth(condition: Q) -> ExpressionWrapper[Any]:
    return ExpressionWrapper(condition, output_field=BooleanField())


def _loaded_by(
    now: datetime, waited: Sequence[Mapping[str, Any]], current: Sequence[Mapping[str, Any]]
) -> tuple[datetime | None, bool]:
    """When the history of the `waited` points is loaded, or that the month cannot hold it. The
    pace is that of every current point, since a point stops being waited for once complete."""
    left = [row["entry_remaining_items"] for row in waited]
    if any(items is None for items in left):
        return None, False
    if sum(left) > history_budget(now).remaining:
        return None, True
    done = HostedRun.objects.filter(
        latitude__in={row["latitude"] for row in current},
        longitude__in={row["longitude"] for row in current},
    ).exclude(run_time__gte=now - HISTORY_AGE)
    began = min(row["opened_at"] for row in current)
    return end_day(now, began, sum(left), done, "fetched_at"), False
