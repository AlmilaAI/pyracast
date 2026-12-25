"""Which live forecast holds its day: a full one of the present version from the morning before."""

from datetime import timedelta

from django.db.models import DateTimeField, F, Func, Q, QuerySet

from .models import (
    RESERVE_FOR,
    ForecastSeries,
    MethodIssue,
    MethodIssueOrigin,
    MethodIssueStatus,
)

PRESENT_VERSION: str = ForecastSeries.OPEN_BLEND_V7


def of_another_version() -> Q:
    return ~Q(version=PRESENT_VERSION)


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
