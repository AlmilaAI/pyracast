"""Which new plants' past days are still to come, and by when. They need the whole past weather and
production; a first forecast does not."""

from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from django.db.models import Count, Min, Q, QuerySet

from pyracast.hosted_weather.models import HostedRun, WeatherFeedStatus
from pyracast.hosted_weather.points import coordinate_decimal
from pyracast.metering.collection_models import CollectionState, MeterRequirement
from pyracast.metering.market_priority import covered_by_settlement
from pyracast.metering.models import EpiasCollectionJob, EpiasJobStatus
from pyracast.method_forecasts.models import RequestStatus, RetrospectiveUnit, UnitOutcome
from pyracast.method_forecasts.weather_feeds import current_point_feeds
from pyracast.method_forecasts.weather_history_progress import history_budget
from pyracast.plants.models import (
    MethodIssue,
    MethodIssueOrigin,
    MethodIssueStatus,
    Plant,
    PlantMethodFacts,
    active_plant,
)
from pyracast.plants.past_start import PRODUCTION_DAYS_NEEDED, first_past_day
from pyracast.regions.models import RegionStatus

# Loading comes in bursts: the slower of the day's and the last hours' pace gives the day.
PACE_WINDOW = timedelta(days=1)
PACE_RECENT = timedelta(hours=6)
# Under two hours of work tell no pace.
PACE_AT_LEAST = timedelta(hours=2)
# Runs younger than this are the forecasts' own, not history being loaded.
HISTORY_AGE = timedelta(days=3)
HISTORY_NEEDED = timedelta(days=PRODUCTION_DAYS_NEEDED)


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
class HistoryLoading:
    """The past days of `plants` approved customers' plants are not all there yet. `day` is unknown
    without a measured pace, and there is none `over_limit`."""

    plants: int
    day: datetime | None = None
    over_limit: bool = False


@dataclass(frozen=True)
class _Step:
    plants: frozenset[int] = frozenset()
    ends: datetime | None = None
    over_limit: bool = False


def history_loading(now: datetime) -> HistoryLoading | None:
    """None while no past day is on its way."""
    points = {
        pk: (coordinate_decimal(latitude), coordinate_decimal(longitude))
        for pk, latitude, longitude in Plant.objects.active()
        .filter(region__status=RegionStatus.APPROVED, region__tenant__is_internal=False)
        .values_list("pk", "region__latitude", "region__longitude")
    }
    weather, production = _weather(now, points), _production(now, points)
    units = RetrospectiveUnit.objects.filter(request__plant__in=points)
    left = _days_missing(now, weather.plants | production.plants) | dict(
        units.filter(finished_at__isnull=True, request__status=RequestStatus.OPEN)
        .order_by()
        .values_list("request__plant_id")
        .annotate(left=Count("pk"))
        .values_list("request__plant_id", "left")
    )
    if not left:
        return None
    waited = [step for step in (weather, production) if step.plants & left.keys()]
    if any(step.over_limit for step in waited):
        return HistoryLoading(len(left), over_limit=True)
    computed = units.filter(outcome__in=(UnitOutcome.COMPUTED, UnitOutcome.REPLACED))
    began = computed.filter(finished_at__gte=now - PACE_WINDOW).aggregate(at=Min("finished_at"))
    calculated = end_day(now, began["at"] or now, sum(left.values()), computed, "finished_at")
    loaded = [step.ends for step in waited if step.ends is not None]
    if calculated is None or len(loaded) < len(waited):
        return HistoryLoading(len(left))
    # The last plant's days are calculated after its weather and production are in.
    return HistoryLoading(len(left), calculated + (max([now, *loaded]) - now))


type _Points = dict[int, tuple[Any, Any]]


def _weather(now: datetime, points: _Points) -> _Step:
    """The pace is that of every current point, since a point stops being waited for once whole."""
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
    waited = {
        (row["latitude"], row["longitude"]): row
        for row in current
        if not row["entry_limit_reached"] and not row["entry_complete_at"]
    }
    plants = frozenset(pk for pk, point in points.items() if point in waited)
    if not plants:
        return _Step()
    left = [waited[point]["entry_remaining_items"] for point in {points[pk] for pk in plants}]
    if None in left:
        return _Step(plants)
    items = sum(filter(None, left))
    if items > history_budget(now).remaining:
        return _Step(plants, over_limit=True)
    done = HostedRun.objects.filter(
        latitude__in={row["latitude"] for row in current},
        longitude__in={row["longitude"] for row in current},
    ).exclude(run_time__gte=now - HISTORY_AGE)
    began = min(row["opened_at"] for row in current)
    return _Step(plants, end_day(now, began, items, done, "fetched_at"))


def _production(now: datetime, points: _Points) -> _Step:
    jobs = EpiasCollectionJob.objects.filter(
        active_plant("plant__"), plant__in=points, background=True
    ).exclude(subscription__collection__status=CollectionState.BLOCKED_DIRECTORY)
    waiting = jobs.filter(status__in=(EpiasJobStatus.PENDING, EpiasJobStatus.RUNNING)).exclude(
        requirement__in=MeterRequirement.objects.filter(covered_by_settlement(now))
    )
    found = waiting.aggregate(left=Count("pk"), began=Min("created_at"))
    # A night's ordinary reads are done within the hour.
    if not found["left"] or now - found["began"] < timedelta(hours=1):
        return _Step()
    done = jobs.filter(status=EpiasJobStatus.SUCCEEDED)
    return _Step(
        frozenset(waiting.order_by().values_list("plant_id", flat=True).distinct()),
        end_day(now, found["began"], found["left"], done, "attempt_ended_at"),
    )


def _days_missing(now: datetime, plants: Collection[int]) -> dict[int, int]:
    """About how many days before its first live forecast each plant still lacks."""
    if not plants:
        return {}
    starts = dict(
        PlantMethodFacts.objects.filter(plant__in=plants)
        .order_by("plant_id", "-revision")
        .distinct("plant_id")
        .values_list("plant_id", "history_from")
    )
    earliest = first_past_day()
    shown = {
        plant: (live, past)
        for plant, live, past in MethodIssue.objects.filter(
            plant__in=starts, status=MethodIssueStatus.ISSUED
        )
        .order_by()
        .values_list("plant_id")
        .annotate(
            live=Min("target_date", filter=Q(origin=MethodIssueOrigin.LIVE)),
            past=Count(
                "target_date",
                filter=Q(origin=MethodIssueOrigin.RETROSPECTIVE, target_date__gte=earliest),
                distinct=True,
            ),
        )
        .values_list("plant_id", "live", "past")
    }
    missing = {}
    for plant, start in starts.items():
        live, past = shown.get(plant, (None, 0))
        first = max(earliest, start + HISTORY_NEEDED)
        days = ((live or now.date()) - first).days - past
        if days > 0:
            missing[plant] = days
    return missing
