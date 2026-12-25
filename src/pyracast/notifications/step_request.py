"""Asks a workspace administrator once more, and a last time a week later, for the step that a
plant's first forecast email waits for."""

import logging
from collections.abc import Sequence
from datetime import date, datetime, time, timedelta
from functools import partial
from itertools import groupby

from django.db import transaction
from django.db.models import QuerySet

from pyracast.accounts.event_mail import (
    EVENT_MAIL_LIFETIME,
    reachable_administrators,
    recipient_language,
)
from pyracast.accounts.mail_intents import enqueue_mail
from pyracast.accounts.models import OutboundMailKind, Tenant
from pyracast.background.failures import BACK_OFF, Deferrals, isolate
from pyracast.notifications.event_messages import awaited_step
from pyracast.notifications.first_email import without_an_email_yet
from pyracast.notifications.models import ReminderSchedule
from pyracast.notifications.regular_plan import sending_since
from pyracast.notifications.scheduler import restored_cutoff
from pyracast.outreach import departure
from pyracast.outreach.people import own_address, regions_mailing_their_firm
from pyracast.regions.models import Region, active_region, approved_at_current_revision

LAST_ASKED = time(12)
ASKED_AGAIN_AFTER = timedelta(days=7)

logger = logging.getLogger(__name__)
_deferrals = Deferrals(BACK_OFF)


def ask_for_first_steps(now: datetime) -> None:
    clock = departure.local(now)
    if (
        not departure.is_workday(clock.date())
        or not departure.MORNING_END <= clock.time() < LAST_ASKED
    ):
        return
    cutoff = restored_cutoff()
    if cutoff is not None and departure.same_day(cutoff, now):
        # The database that served before the restore may already have asked.
        return
    today = clock.date()
    due = [schedule for schedule in _never_mailed() if _is_due(schedule, today)]
    reached = regions_mailing_their_firm([schedule.region_id for schedule in due]) if due else set()
    workspaces = [
        (tenant_id, [schedule.pk for schedule in schedules])
        for tenant_id, schedules in groupby(
            (schedule for schedule in due if schedule.region_id in reached),
            key=lambda schedule: schedule.region.tenant_id,
        )
    ]
    deferred = _deferrals.active(now)
    isolate(
        [workspace for workspace in workspaces if workspace[0] not in deferred],
        partial(_ask, now=now, today=today),
        logger=logger,
        event="first_step_request_failed",
        name=lambda workspace: f"workspace:{workspace[0]}",
        back_off=lambda workspace: _deferrals.defer(workspace[0], now),
    )


def _never_mailed() -> QuerySet[ReminderSchedule]:
    return (
        without_an_email_yet()
        .filter(
            active_region("region__"),
            approved_at_current_revision("region__"),
            enabled=True,
            region__tenant__is_internal=False,
            step_asked_again_on__isnull=True,
        )
        .select_related("region")
        .order_by("region__tenant_id", "pk")
    )


def _is_due(schedule: ReminderSchedule, today: date) -> bool:
    """From the morning after the approval mail, or after the email was switched on."""
    since = sending_since(schedule)
    if since is None or departure.local(since).date() >= today:
        return False
    if schedule.step_asked_on is None:
        return True
    return (
        schedule.step_asked_again_on is None and schedule.step_asked_on + ASKED_AGAIN_AFTER <= today
    )


def _ask(workspace: tuple[int, Sequence[int]], *, now: datetime, today: date) -> None:
    tenant_id, schedule_ids = workspace
    waiting = [
        schedule.pk
        for schedule in _never_mailed().filter(pk__in=schedule_ids)
        if awaited_step(schedule, now)
    ]
    if not waiting:
        return
    with transaction.atomic():
        Tenant.objects.select_for_update().get(pk=tenant_id)
        administrators = [
            member.user
            for member in reachable_administrators(tenant_id)
            if not own_address(member.user.email)
        ]
        if not administrators:
            return
        list(
            Region.objects.select_for_update()
            .filter(reminderschedule__in=waiting)
            .order_by("pk")
            .values_list("pk")
        )
        asked = [
            schedule
            for schedule in _never_mailed().filter(pk__in=waiting)
            if _is_due(schedule, today)
        ]
        if not asked:
            return
        for schedule in asked:
            field = "step_asked_on" if schedule.step_asked_on is None else "step_asked_again_on"
            setattr(schedule, field, today)
            schedule.save(update_fields=[field])
        for user in administrators:
            enqueue_mail(
                OutboundMailKind.FIRST_EMAIL_STEP,
                user.email,
                language=recipient_language(user),
                context={"subject_id": str(tenant_id)},
                now=now,
                expires_at=now + EVENT_MAIL_LIFETIME,
            )
