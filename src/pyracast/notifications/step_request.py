"""Asks a workspace administrator once more, and a last time a week later, for the step that a
plant's first forecast email waits for."""

import logging
from collections.abc import Sequence
from datetime import date, datetime, time, timedelta
from functools import partial
from itertools import groupby

from django.db import transaction
from django.db.models import Exists, OuterRef, Q, QuerySet

from pyracast.accounts.event_mail import recipient_language
from pyracast.accounts.mail_intents import enqueue_mail
from pyracast.accounts.models import (
    OPEN_MAIL,
    OutboundMail,
    OutboundMailKind,
    OutboundMailStatus,
    Tenant,
)
from pyracast.background.failures import BACK_OFF, Deferrals, isolate
from pyracast.notifications.event_messages import awaited_step
from pyracast.notifications.first_email import (
    administrators_to_ask,
    count_step_mail,
    mailing_their_firm,
    step_mail_context,
    without_an_email_yet,
)
from pyracast.notifications.models import ReminderSchedule
from pyracast.notifications.regular_plan import sending_since
from pyracast.notifications.scheduler import restored_cutoff
from pyracast.outreach import departure
from pyracast.regions.models import active_region, approved_at_current_revision

LAST_ASKED = time(12)
BEFORE_THE_LAST = timedelta(days=7)

logger = logging.getLogger(__name__)
_deferrals = Deferrals(BACK_OFF)


def ask_for_first_steps(now: datetime) -> None:
    clock = departure.local(now)
    if (
        not departure.is_workday(clock.date())
        or not departure.MORNING_END <= clock.time() < LAST_ASKED
    ):
        return
    due = [schedule.pk for schedule in _never_mailed(now) if _is_due(schedule, clock.date(), now)]
    if not due:
        return
    workspaces = [
        (tenant_id, [schedule.pk for schedule in schedules])
        for tenant_id, schedules in groupby(
            mailing_their_firm(ReminderSchedule.objects.filter(pk__in=due)),
            key=lambda schedule: schedule.region.tenant_id,
        )
    ]
    deferred = _deferrals.active(now)
    isolate(
        [workspace for workspace in workspaces if workspace[0] not in deferred],
        partial(_ask, now=now, today=clock.date()),
        logger=logger,
        event="first_step_request_failed",
        name=lambda workspace: f"workspace:{workspace[0]}",
        back_off=lambda workspace: _deferrals.defer(workspace[0], now),
    )


def _never_mailed(now: datetime) -> QuerySet[ReminderSchedule]:
    """Not before the working day after the approval mail, however late that one left."""
    approval_mail = OutboundMail.objects.filter(
        Q(status__in=OPEN_MAIL) | Q(finished_at__gte=departure.day_start(now)),
        kind=OutboundMailKind.PLANT_APPROVED,
        audit_event__region=OuterRef("region_id"),
    )
    return (
        without_an_email_yet()
        .filter(
            ~Exists(approval_mail),
            active_region("region__"),
            approved_at_current_revision("region__"),
            enabled=True,
            step_asked_again_on__isnull=True,
        )
        .select_related("region")
        .order_by("pk")
    )


def _due_on(schedule: ReminderSchedule, now: datetime) -> date | None:
    """The working day after the approval or after the email was switched on, then a week later."""
    if schedule.step_asked_on is not None:
        return departure.workday_after(schedule.step_asked_on + BEFORE_THE_LAST - timedelta(days=1))
    since = sending_since(schedule, now)
    return departure.workday_after(departure.local(since).date()) if since else None


def _is_due(schedule: ReminderSchedule, day: date, now: datetime) -> bool:
    due_on = _due_on(schedule, now)
    return due_on is not None and due_on <= day


def _last_morning_before_a_restore() -> date | None:
    """Until then an older database served, whose mails this one may not know."""
    cutoff = restored_cutoff()
    if cutoff is None:
        return None
    opened = departure.MORNING_END
    return departure.local(cutoff - timedelta(hours=opened.hour, minutes=opened.minute)).date()


def _mail_stands(tenant_id: int, now: datetime) -> bool:
    """On its way, or failed this morning: a failed one is written anew the next working day."""
    return OutboundMail.objects.filter(
        Q(status__in=OPEN_MAIL)
        | Q(status=OutboundMailStatus.FAILED, created_at__gte=departure.day_start(now)),
        kind=OutboundMailKind.FIRST_EMAIL_STEP,
        context__subject_id=str(tenant_id),
    ).exists()


def _ask(workspace: tuple[int, Sequence[int]], *, now: datetime, today: date) -> None:
    tenant_id, schedule_ids = workspace
    waiting = [
        schedule.pk
        for schedule in _never_mailed(now).filter(pk__in=schedule_ids)
        if awaited_step(schedule, now)
    ]
    if not waiting:
        return
    with transaction.atomic():
        Tenant.objects.select_for_update().get(pk=tenant_id)
        administrators = administrators_to_ask(tenant_id)
        if not administrators or _mail_stands(tenant_id, now):
            return
        due = [
            schedule
            for schedule in _never_mailed(now)
            .filter(pk__in=waiting)
            .select_for_update(of=("self",))
            if _is_due(schedule, today, now)
        ]
        restored = _last_morning_before_a_restore()
        asked = []
        for schedule in due:
            if restored and _is_due(schedule, restored, now):
                count_step_mail(schedule, restored)
            else:
                asked.append(schedule)
        if not asked:
            return
        for user in administrators:
            enqueue_mail(
                OutboundMailKind.FIRST_EMAIL_STEP,
                user.email,
                language=recipient_language(user),
                context=step_mail_context(tenant_id, asked),
                now=now,
                expires_at=datetime.combine(today, LAST_ASKED, departure.ZONE),
            )
