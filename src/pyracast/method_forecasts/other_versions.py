from collections import defaultdict
from collections.abc import Collection
from datetime import date
from zoneinfo import ZoneInfo

from django.utils import timezone

from pyracast.plants.models import MethodIssue, MethodIssueOrigin, MethodIssueStatus, Plant
from pyracast.plants.present_version import holding, of_another_version, reserve


def _days_with_only_a_reserve(plants: Collection[int]) -> set[tuple[int, date]]:
    visible = MethodIssue.objects.customer_visible().filter(plant__in=plants)
    reserves = set(visible.filter(reserve()).values_list("plant_id", "target_date"))
    if not reserves:
        return set()
    estimates = visible.filter(
        ~of_another_version(),
        ~reserve(),
        origin=MethodIssueOrigin.RETROSPECTIVE,
        status=MethodIssueStatus.ISSUED,
    )
    return reserves.difference(
        holding(visible).values_list("plant_id", "target_date"),
        estimates.values_list("plant_id", "target_date"),
    )


def other_version_days(plant_ids: Collection[int]) -> dict[int, frozenset[date]]:
    """The past days of each plant with a row of another version, shown or not, or with only a
    reserve of the present one."""
    zones = dict(Plant.objects.filter(pk__in=plant_ids).values_list("pk", "region__timezone"))
    now = timezone.now()
    today = {plant: now.astimezone(ZoneInfo(zone)).date() for plant, zone in zones.items()}
    others = (
        MethodIssue.objects.filter(of_another_version(), plant__in=zones)
        .values_list("plant_id", "target_date")
        .distinct()
    )
    days: defaultdict[int, set[date]] = defaultdict(set)
    for plant, day in {*others, *_days_with_only_a_reserve(zones)}:
        if day < today[plant]:
            days[plant].add(day)
    return {plant: frozenset(days[plant]) for plant in zones}
