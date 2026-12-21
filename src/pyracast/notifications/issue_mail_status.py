from collections.abc import Sequence
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from django.db.models import Q

from pyracast.local_time import local_slot
from pyracast.plants.models import ImpactMailStatus, WithdrawalIssueImpact

from .eligibility import revision_can_notify
from .models import NotificationDelivery, ReminderSchedule
from .models import NotificationDeliveryStatus as Status
from .reminder_slot import published_days, slot_days, upcoming_slot_issues

OPEN = (Status.PENDING, Status.RETRY, Status.SENDING, Status.UNCERTAIN)
DAY = timedelta(days=1)


def _pending(row: WithdrawalIssueImpact, now: datetime) -> bool:
    region = row.plant.region
    if (
        not region.approved_revision
        or not region.approved_at
        or not revision_can_notify(region.pk, region.approved_revision)
    ):
        return False
    schedule = ReminderSchedule.objects.filter(region=region).first()
    if not schedule:
        return False
    deliveries = NotificationDelivery.objects.filter(schedule=schedule)
    for delivery in deliveries.filter(
        status__in=OPEN, prepared_at=None, region_revision=region.approved_revision
    ):
        if row.target_date in slot_days(delivery):
            selected = published_days(delivery, row.plant_id, now).get(row.target_date)
            if (
                selected
                and selected.issue is not None
                and selected.issue.pk == row.recorded_issue_id
            ):
                return True
    if schedule.enabled:
        for day in (row.target_date - DAY, row.target_date):
            for clock in schedule.times:
                slot = local_slot(day, clock, ZoneInfo(region.timezone))
                if (
                    not slot
                    or slot <= now
                    or slot < max(region.approved_at, schedule.effective_from)
                    or deliveries.filter(scheduled_for=slot).exists()
                ):
                    continue
                upcoming = upcoming_slot_issues(row.plant_id, day, slot, now).get(row.target_date)
                if upcoming and upcoming.issue.pk == row.recorded_issue_id:
                    return True
    return False


def live_issue_mail_statuses(
    impacts: Sequence[WithdrawalIssueImpact], now: datetime
) -> dict[int, ImpactMailStatus]:
    result: dict[int, ImpactMailStatus] = {}
    ids = {row.recorded_issue_id for row in impacts}
    links = NotificationDelivery.objects.filter(
        Q(method_issue_id__in=ids) | Q(today_issue_id__in=ids), status__in=(*OPEN, Status.SENT)
    )
    for tomorrow, today, status in links.values_list("method_issue_id", "today_issue_id", "status"):
        for pk in (tomorrow, today):
            if pk in ids:
                if status == Status.SENT:
                    result[pk] = ImpactMailStatus.SENT
                else:
                    result.setdefault(pk, ImpactMailStatus.PENDING)
    for row in impacts:
        if row.recorded_issue_id not in result:
            result[row.recorded_issue_id] = (
                ImpactMailStatus.PENDING if _pending(row, now) else ImpactMailStatus.NONE
            )
    return result
