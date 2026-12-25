from collections import defaultdict
from collections.abc import Collection
from datetime import date
from zoneinfo import ZoneInfo

from django.db.models import F, Q
from django.utils import timezone

from pyracast.local_time import local_day_bounds
from pyracast.plants.models import (
    ForecastSeries,
    MethodIssue,
    MethodIssueOrigin,
    MethodIssueStatus,
    Plant,
)

from .gate import DAY

PRESENT_VERSION = ForecastSeries.OPEN_BLEND_V7
_RESERVE = Q(diagnostics__has_key="reserve_for")


def _held_days(zones: dict[int, str]) -> set[tuple[int, date]]:
    """The days with a full forecast of the present version: a calculated one, or a live one from
    the morning before."""
    rows = (
        MethodIssue.objects.customer_visible()
        .filter(plant__in=zones, version=PRESENT_VERSION, status=MethodIssueStatus.ISSUED)
        .exclude(_RESERVE)
        .filter(Q(origin=MethodIssueOrigin.RETROSPECTIVE) | Q(issued_at__lt=F("cutoff_at")))
        .values_list("plant_id", "target_date", "slot_at", "origin")
    )
    return {
        (plant, day)
        for plant, day, slot, origin in rows
        if origin == MethodIssueOrigin.RETROSPECTIVE
        or slot >= local_day_bounds(day - DAY, zones[plant])[0]
    }


def other_version_days(plant_ids: Collection[int]) -> dict[int, frozenset[date]]:
    """The past days of each plant with a live or calculated row of another version, or with only
    a reserve of the present one."""
    zones = dict(Plant.objects.filter(pk__in=plant_ids).values_list("pk", "region__timezone"))
    now = timezone.now()
    today = {plant: now.astimezone(ZoneInfo(zone)).date() for plant, zone in zones.items()}
    rows = (
        MethodIssue.objects.customer_visible()
        .filter(~Q(version=PRESENT_VERSION) | _RESERVE, plant__in=zones)
        .values_list("plant_id", "target_date", "version")
        .distinct()
    )
    held = _held_days(zones)
    days: defaultdict[int, set[date]] = defaultdict(set)
    for plant, day, version in rows:
        if day < today[plant] and (version != PRESENT_VERSION or (plant, day) not in held):
            days[plant].add(day)
    return {plant: frozenset(days[plant]) for plant in zones}
