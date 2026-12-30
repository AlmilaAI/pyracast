from collections import defaultdict
from collections.abc import Collection
from datetime import date
from zoneinfo import ZoneInfo

from django.utils import timezone

from pyracast.plants.models import MethodIssue, Plant
from pyracast.plants.present_version import of_another_version

from .deleted_days import deleted_days


def other_version_days(plant_ids: Collection[int]) -> dict[int, frozenset[date]]:
    """The past days of each plant with a calculation of another version, shown or not. A day
    whose forecasts were deleted waits for nobody."""
    zones = dict(Plant.objects.filter(pk__in=plant_ids).values_list("pk", "region__timezone"))
    now = timezone.now()
    today = {plant: now.astimezone(ZoneInfo(zone)).date() for plant, zone in zones.items()}
    others = (
        MethodIssue.objects.replaceable()
        .filter(of_another_version(), plant__in=zones)
        .values_list("plant_id", "target_date")
        .distinct()
    )
    days: defaultdict[int, set[date]] = defaultdict(set)
    for plant, day in others:
        if day < today[plant]:
            days[plant].add(day)
    deleted = deleted_days([*days])
    return {plant: frozenset(days[plant] - deleted.get(plant, frozenset())) for plant in zones}
