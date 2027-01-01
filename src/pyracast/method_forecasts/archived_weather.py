"""How far the past days are that WeatherNext's archive renews for the market's closing."""

from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from django.conf import settings
from django.db.models import Exists, Min, OuterRef, Q

from pyracast.hosted_weather.points import rounded_point
from pyracast.plants.models import (
    MethodIssue,
    MethodIssueOrigin,
    MethodIssueStatus,
    active_plant,
)
from pyracast.plants.present_version import of_another_version
from pyracast.regions.models import Region
from pyracast.weather_centres.archive import rest_of_the_archive
from pyracast.weather_centres.models import CentreRun
from pyracast.weather_centres.point_history import WeatherPoint, points_with_the_archive
from pyracast.weather_centres.runs import Source

from .models import RetrospectiveRefusalReason, RetrospectiveUnit, UnitOutcome


def weather_point(latitude: float, longitude: float) -> WeatherPoint:
    place = rounded_point(latitude, longitude)
    return place.latitude, place.longitude


def archive_is_cut(region: Region, as_of: datetime) -> bool:
    """From then on a past day is calculated for a closing of the market, before only as of the
    morning: with half of the archive it would have to be renewed."""
    point = weather_point(region.latitude, region.longitude)
    return point in points_with_the_archive(as_of, {point})


type ArchiveAsked = Callable[[Region, datetime], bool]


class ArchiveAnswer:
    """One answer for all days of a plant that one job takes, as each asks twice."""

    def __init__(self) -> None:
        self._is_cut: bool | None = None

    def __call__(self, region: Region, as_of: datetime) -> bool:
        if self._is_cut is None:
            self._is_cut = archive_is_cut(region, as_of)
        return self._is_cut


@dataclass(frozen=True, slots=True)
class PastDays:
    """Calculated for a closing of the market, or still as of the morning."""

    renewed: int
    waiting: int
    failed: int


def archived_past_days(now: datetime) -> PastDays | None:
    """Of the estimates that readers see; None before the switch asks for all, as then no day
    waits. One failed keeps the estimate that it had."""
    if settings.PYRACAST_WEATHERNEXT_PAST != "all":
        return None
    first_cut = CentreRun.objects.filter(
        source=Source.WEATHERNEXT,
        starts_at__in=[run.starts_at for run in rest_of_the_archive(now)],
        gap="",
    ).aggregate(at=Min("read_at"))["at"]
    failures: set[int | None] = set()
    if first_cut is not None:
        failures = set(
            RetrospectiveUnit.objects.filter(
                outcome=UnitOutcome.NOT_COMPUTED, finished_at__gt=first_cut
            )
            .exclude(reason=RetrospectiveRefusalReason.SUPERSEDED_INPUTS)
            .values_list("replaces_issue_id", flat=True)
        )
    issued = MethodIssue.objects.filter(status=MethodIssueStatus.ISSUED)
    live = issued.filter(
        origin=MethodIssueOrigin.LIVE,
        plant_id=OuterRef("plant_id"),
        target_date=OuterRef("target_date"),
    )
    rows = (
        issued.filter(
            active_plant("plant__"), ~Exists(live), origin=MethodIssueOrigin.RETROSPECTIVE
        )
        .exclude(of_another_version())
        .annotate(for_closing=Q(inputs__has_key="weather_until"))
        .values_list("pk", "for_closing")
    )
    counts = Counter(
        "renewed" if for_closing else "failed" if pk in failures else "waiting"
        for pk, for_closing in rows
    )
    return PastDays(counts["renewed"], counts["waiting"], counts["failed"])
