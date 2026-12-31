"""How far the past days are that WeatherNext's archived runs change."""

from collections import Counter
from dataclasses import dataclass

from django.conf import settings
from django.db.models import Min, Q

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


def archived_past_days() -> PastDays | None:
    """Of the days that show an estimate; None before the switch, as then no day waits. One failed
    keeps the estimate that it had."""
    if not settings.PYRACAST_WEATHERNEXT_PAST:
        return None
    last = WEATHERNEXT_LIVE_FROM.date()
    first_read = CentreRun.objects.filter(
        source=Source.WEATHERNEXT, day__lte=last, gap=""
    ).aggregate(at=Min("read_at"))["at"]
    failures: set[int | None] = set()
    if first_read is not None:
        failures = set(
            RetrospectiveUnit.objects.filter(
                target_date__lte=last, outcome=UnitOutcome.NOT_COMPUTED, finished_at__gt=first_read
            )
            .exclude(reason=RetrospectiveRefusalReason.SUPERSEDED_INPUTS)
            .values_list("replaces_issue_id", flat=True)
        )
    # The inputs are named once, as each mention unpacks them again: a second for all days.
    rows = (
        MethodIssue.objects.filter(
            origin=MethodIssueOrigin.RETROSPECTIVE,
            status=MethodIssueStatus.ISSUED,
            target_date__lte=last,
        )
        .exclude(of_another_version())
        .annotate(reads=Q(inputs__centre_runs__target__has_key="weathernext"))
        .values_list("pk", "reads")
    )
    counts = Counter(
        "renewed" if reads else "failed" if pk in failures else "waiting"
        for pk, reads in rows
        # A plant outside the country's box records no runs.
        if reads is not None
    )
    return PastDays(counts["renewed"], counts["waiting"], counts["failed"])
