"""Which live forecast holds its day: a full one of the present version from the morning before."""

from datetime import timedelta

from django.db.models import DateTimeField, F, Func, Q, QuerySet

from .models import (
    METHOD_SERIES,
    RESERVE_FOR,
    ForecastSeries,
    MethodIssue,
    MethodIssueOrigin,
    MethodIssueStatus,
)

PRESENT_VERSION: str = ForecastSeries.OPEN_BLEND_V7


def of_another_version() -> Q:
    return ~Q(version=PRESENT_VERSION)


def of_a_later_version() -> Q:
    """Of the one that was turned back from, or of one that only a later release knows."""
    return ~Q(version__in=METHOD_SERIES[: METHOD_SERIES.index(ForecastSeries(PRESENT_VERSION)) + 1])


def reserve() -> Q:
    """A forecast that stood in for a morning on which the usual one could not be made."""
    return Q(diagnostics__has_key=RESERVE_FOR)


def holding(issues: QuerySet[MethodIssue]) -> QuerySet[MethodIssue]:
    local_slot = Func(
        F("plant__region__timezone"),
        F("slot_at"),
        function="timezone",
        output_field=DateTimeField(),
    )
    return issues.alias(local_slot=local_slot).filter(
        ~of_another_version(),
        ~reserve(),
        origin=MethodIssueOrigin.LIVE,
        status=MethodIssueStatus.ISSUED,
        issued_at__lt=F("cutoff_at"),
        local_slot__gte=F("target_date") - timedelta(days=1),
    )
