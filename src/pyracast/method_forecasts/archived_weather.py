"""How far the past days are that WeatherNext's archived runs change."""

from dataclasses import dataclass

from django.db.models import Count, Exists, Min, OuterRef, Q

from pyracast.plants.models import MethodIssue, MethodIssueOrigin, MethodIssueStatus
from pyracast.plants.present_version import of_another_version
from pyracast.weather_centres.models import CentreRun
from pyracast.weather_centres.runs import WEATHERNEXT_LIVE_FROM, Source

from .models import RetrospectiveRefusalReason, RetrospectiveUnit, UnitOutcome


@dataclass(frozen=True, slots=True)
class PastDays:
    renewed: int
    waiting: int
    failed: int


def archived_past_days() -> PastDays:
    """Of the days that show an estimate. One failed keeps the estimate that it had."""
    last = WEATHERNEXT_LIVE_FROM.date()
    first_read = CentreRun.objects.filter(
        source=Source.WEATHERNEXT, day__lte=last, gap=""
    ).aggregate(at=Min("read_at"))["at"]
    failures = RetrospectiveUnit.objects.none()
    if first_read is not None:
        failures = RetrospectiveUnit.objects.filter(
            replaces_issue_id=OuterRef("pk"),
            outcome=UnitOutcome.NOT_COMPUTED,
            finished_at__gt=first_read,
        ).exclude(reason=RetrospectiveRefusalReason.SUPERSEDED_INPUTS)
    reads = Q(inputs__centre_runs__target__has_key="weathernext")
    counts = (
        MethodIssue.objects.filter(
            origin=MethodIssueOrigin.RETROSPECTIVE,
            status=MethodIssueStatus.ISSUED,
            target_date__lte=last,
            # A plant outside the country's box records no runs.
            inputs__has_key="centre_runs",
        )
        .exclude(of_another_version())
        .alias(reads=reads, has_failed=Exists(failures))
        .aggregate(
            renewed=Count("pk", filter=Q(reads=True)),
            waiting=Count("pk", filter=Q(reads=False, has_failed=False)),
            failed=Count("pk", filter=Q(reads=False, has_failed=True)),
        )
    )
    return PastDays(**counts)
