from datetime import UTC, datetime, timedelta

from django.db.models import Exists, F, OuterRef, QuerySet, Subquery
from django.db.models.functions import ExtractHour

from pyracast.hosted_weather.models import HostedRun
from pyracast.hosted_weather.points import coordinate_decimal_sql
from pyracast.hosted_weather.selection import admissible_runs
from pyracast.openmeteo.access import Mode

GRID_CHANGE_AGE = timedelta(days=14)


def grid_cell_changes(
    now: datetime, latitude: OuterRef, longitude: OuterRef
) -> QuerySet[HostedRun]:
    cycle_hour = ExtractHour("first_hour", tzinfo=UTC)
    seen = (
        admissible_runs(Mode.PAID, now)
        .alias(cycle_hour=cycle_hour)
        .filter(
            latitude=coordinate_decimal_sql(latitude),
            longitude=coordinate_decimal_sql(longitude),
        )
    )
    same_series = admissible_runs(Mode.PAID, now).filter(
        latitude=OuterRef("latitude"),
        longitude=OuterRef("longitude"),
        mode=OuterRef("mode"),
        availability__available_at__lte=now,
        evidence__contract_sha256=OuterRef("evidence__contract_sha256"),
        model=OuterRef("model"),
        kind=OuterRef("kind"),
    )
    previous = (
        same_series.alias(cycle_hour=cycle_hour)
        .filter(cycle_hour=OuterRef("cycle_hour"), first_hour__lt=OuterRef("first_hour"))
        .order_by("-first_hour", "-version")
    )
    newer_version = same_series.filter(
        first_hour=OuterRef("first_hour"), version__gt=OuterRef("version")
    )
    return (
        seen.filter(~Exists(newer_version), first_hour__range=(now - GRID_CHANGE_AGE, now))
        .alias(
            previous_latitude=Subquery(previous.values("cell_latitude")[:1]),
            previous_longitude=Subquery(previous.values("cell_longitude")[:1]),
            previous_height=Subquery(previous.values("elevation_m")[:1]),
        )
        .filter(previous_latitude__isnull=False)
        .exclude(
            cell_latitude=F("previous_latitude"),
            cell_longitude=F("previous_longitude"),
            elevation_m=F("previous_height"),
        )
    )
