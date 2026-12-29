"""Taking the forecasts of a past day away with everything that names them."""

from collections.abc import Callable, Collection
from datetime import date
from zoneinfo import ZoneInfo

from django.db.models import Q, QuerySet
from django.db.models.functions import Coalesce
from django.utils import timezone

from pyracast.plants.models import (
    FiledPlanConfirmation,
    ForecastUpdateState,
    MethodIssue,
    MethodIssueOrigin,
    MethodIssueRefusal,
    MethodIssueVersion,
    Plant,
)
from pyracast.plants.present_version import of_another_version, reserve

from .retrospective_freshness import Slot

type ForgetMails = Callable[[Collection[int]], None]


def no_mails(issue_ids: Collection[int]) -> None:
    """No email names a forecast; a delivery that does refuses the deletion."""


def _past_rows(plant: Plant, day: date) -> QuerySet[MethodIssue]:
    today = timezone.now().astimezone(ZoneInfo(plant.region.timezone)).date()
    return MethodIssue.objects.filter(plant=plant, target_date=day, target_date__lt=today)


def other_rows(plant: Plant, day: date) -> QuerySet[MethodIssue]:
    return _past_rows(plant, day).filter(of_another_version())


def rows_in_the_way(plant: Plant, slot: Slot) -> QuerySet[MethodIssue]:
    """What a new forecast of the day takes the place of, whether customers see it or not."""
    same_slot = Q(slot_at=slot.slot_at) & ~Q(origin=MethodIssueOrigin.SHADOW)
    return _past_rows(plant, slot.target_date).filter(of_another_version() | reserve() | same_slot)


def discard(plant: Plant, issues: QuerySet[MethodIssue], forget_mails: ForgetMails) -> None:
    ids = list(issues.select_for_update().order_by("pk").values_list("pk", flat=True))
    if not ids:
        return
    forget_mails(ids)
    _forget_updates(plant, set(ids))
    MethodIssueRefusal.objects.filter(issue__in=ids).delete()
    FiledPlanConfirmation.objects.filter(plant=plant, method_issue_id__in=ids).update(
        method_issue=None, method_issue_version=None
    )
    MethodIssueVersion.objects.filter(issue__in=ids).delete()
    MethodIssue.objects.filter(pk__in=ids).delete()


def _forget_updates(plant: Plant, gone: set[int]) -> None:
    named = {
        state: {issue_id for issue_id, _ in targets}
        for state, targets in ForecastUpdateState.objects.filter(plant=plant).values_list(
            "pk", "target_issues"
        )
    }
    outdated = {state: ids for state, ids in named.items() if ids & gone}
    if not outdated:
        return
    ForecastUpdateState.objects.filter(pk__in=outdated).delete()
    if any(ids - gone for ids in outdated.values()):
        # The updates that still cover a coming day are planned again, from the first call on.
        Plant.objects.filter(pk=plant.pk).update(
            forecast_updates_dirty_since=Coalesce("forecast_updates_dirty_since", timezone.now()),
            forecast_update_progress=None,
        )
