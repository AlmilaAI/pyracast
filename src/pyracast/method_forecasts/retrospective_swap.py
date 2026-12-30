"""Taking earlier calculations of a past day away. What was issued live stays with all that names
it."""

from collections.abc import Callable, Collection
from datetime import date
from zoneinfo import ZoneInfo

from django.db.models import Q, QuerySet
from django.utils import timezone

from pyracast.plants.models import MethodIssue, MethodIssueOrigin, Plant
from pyracast.plants.present_version import of_another_version

from .retrospective_freshness import Slot

type ForgetMails = Callable[[Collection[int]], None]


def no_mails(issue_ids: Collection[int]) -> None:
    """No email names a calculation; a delivery that does refuses the deletion."""


def _past_rows(plant: Plant, day: date) -> QuerySet[MethodIssue]:
    today = timezone.now().astimezone(ZoneInfo(plant.region.timezone)).date()
    return MethodIssue.objects.replaceable().filter(
        plant=plant, target_date=day, target_date__lt=today
    )


def other_rows(plant: Plant, day: date) -> QuerySet[MethodIssue]:
    return _past_rows(plant, day).filter(of_another_version())


def rows_in_the_way(plant: Plant, slot: Slot) -> QuerySet[MethodIssue]:
    """What a new forecast of the day takes the place of, whether customers see it or not."""
    same_slot = Q(slot_at=slot.slot_at, origin=MethodIssueOrigin.RETROSPECTIVE)
    return _past_rows(plant, slot.target_date).filter(of_another_version() | same_slot)


def discard(issues: QuerySet[MethodIssue], forget_mails: ForgetMails) -> None:
    ids = list(issues.select_for_update().order_by("pk").values_list("pk", flat=True))
    if not ids:
        return
    forget_mails(ids)
    MethodIssue.objects.filter(pk__in=ids).delete()
