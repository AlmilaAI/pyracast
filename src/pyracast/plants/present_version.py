"""Which live forecast holds its day: a full one of the present version from the morning before."""

from datetime import UTC, timedelta

from django.db.models import DateTimeField, F, Func, Q, QuerySet
from django.db.models.functions import TruncTime
from django.db.models.lookups import Exact

from pyracast.shared_correction import centre_version
from pyracast.update_clock import MORNING_UTC, ONE_REFERENCE_FROM

from .models import (
    RESERVE_FOR,
    MethodIssue,
    MethodIssueOrigin,
    MethodIssueStatus,
)

PRESENT_VERSION: str = centre_version.OPEN_BLEND_V7
# Whether a round of the day itself learns from the readings of yesterday. A stored one is replayed
# by its own record, whatever this says.
TODAY_KNOWS_YESTERDAY: bool = True
# Whether readings with a proven large fault are learnt in the terms of the settled ones, and days
# settled in the dark not at all. A stored forecast is replayed by its own record.
SETTLED_TERMS: bool = False


def at_the_morning(moment: str) -> Q:
    # A `__time` lookup would read the clock of the active zone, which is Istanbul in the console.
    return Q(Exact(TruncTime(moment, tzinfo=UTC), MORNING_UTC.replace(tzinfo=None)))


def of_the_morning() -> Q:
    """The morning's forecast, which scores its day and holds its alarms, whatever later rounds of
    that day made."""
    return at_the_morning("reference_at") | Q(reference_at__lt=ONE_REFERENCE_FROM)


def of_another_version() -> Q:
    return ~Q(version=PRESENT_VERSION)


def of_a_later_version() -> Q:
    """Of the one that was turned back from, or of one that only a later release knows."""
    versions = tuple(centre_version.CENTRE_VERSIONS)
    return ~Q(version__in=versions[: versions.index(PRESENT_VERSION) + 1])


def reserve() -> Q:
    """A forecast that stood in for a morning on which the usual one could not be made."""
    return Q(diagnostics__has_key=RESERVE_FOR)


def issued_the_morning_before(issues: QuerySet[MethodIssue]) -> QuerySet[MethodIssue]:
    """Live forecasts made in time for their day, by whichever version and reserves too."""
    local_slot = Func(
        F("plant__region__timezone"),
        F("slot_at"),
        function="timezone",
        output_field=DateTimeField(),
    )
    return issues.alias(local_slot=local_slot).filter(
        of_the_morning(),
        origin=MethodIssueOrigin.LIVE,
        status=MethodIssueStatus.ISSUED,
        issued_at__lt=F("cutoff_at"),
        local_slot__gte=F("target_date") - timedelta(days=1),
    )


def holding(issues: QuerySet[MethodIssue]) -> QuerySet[MethodIssue]:
    return issued_the_morning_before(issues).filter(~of_another_version(), ~reserve())
