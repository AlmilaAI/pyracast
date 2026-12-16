from collections.abc import Sequence
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from django.db.models import Q

from pyracast.local_time import local_slot
from pyracast.plants.issued_forecasts import issued_days
from pyracast.plants.models import ImpactMailStatus, MethodIssue

from .eligibility import revision_can_notify
from .models import NotificationDelivery, ReminderSchedule
from .models import NotificationDeliveryStatus as Status
from .reminder_slot import published_days, slot_days

OPEN = (Status.PENDING, Status.RETRY, Status.SENDING, Status.UNCERTAIN)
DAY = timedelta(days=1)


def _pending(row: MethodIssue, now: datetime) -> bool:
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
            if selected and selected.issue == row:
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
                selected = issued_days(
                    row.plant_id, day, day + DAY, known_by=now, slot_until=slot
                ).get(row.target_date)
                if selected and selected.issue == row:
                    return True
    return False


def live_issue_mail_statuses(
    issues: Sequence[MethodIssue], now: datetime
) -> dict[int, ImpactMailStatus]:
    result: dict[int, ImpactMailStatus] = {}
    ids = {issue.pk for issue in issues}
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
    for issue in issues:
        if issue.pk not in result:
            result[issue.pk] = (
                ImpactMailStatus.PENDING if _pending(issue, now) else ImpactMailStatus.NONE
            )
    return result
