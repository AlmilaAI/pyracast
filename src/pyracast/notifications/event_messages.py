from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.template.loader import render_to_string
from django.utils import timezone, translation
from django.utils.translation import gettext_lazy as _

from pyracast.accounts.account_mail import mail_time
from pyracast.accounts.event_mail import reachable_members
from pyracast.accounts.models import (
    PLANT_NOTICE_MAIL,
    Membership,
    OutboundMail,
    OutboundMailError,
    OutboundMailKind,
    WorkspaceAdminChange,
    WorkspaceRole,
)
from pyracast.change_requests.zero_price_hours import zero_price_hours
from pyracast.notifications.links import (
    outages_url,
    plant_url,
    reminders_url,
    stop_hours_url,
    workspace_url,
)
from pyracast.notifications.models import ReminderSchedule
from pyracast.notifications.operations import recipient_limit
from pyracast.notifications.recipients import recipient_key, recipient_keys
from pyracast.notifications.zero_price_question import (
    asked_plants,
    question_action,
    question_advice,
    question_details,
    question_headline,
    question_recipients,
)
from pyracast.plants.display_units import plant_display_units
from pyracast.plants.models import Plant
from pyracast.regions.models import (
    AuditAction,
    AuditEvent,
    Region,
    RegionStatus,
    approved_at_current_revision,
    purge_due_of,
)
from pyracast.regions.review import REVIEW_DECISIONS

if TYPE_CHECKING:
    from django_stubs_ext import StrPromise


@dataclass(frozen=True)
class ReviewText:
    subject: StrPromise
    sentence: StrPromise | None = None
    next_step: StrPromise | None = None


REVIEW_TEXTS = {
    AuditAction.REGION_APPROVED: ReviewText(_("%(plant)s is approved")),
    AuditAction.REGION_REJECTED: ReviewText(
        _("%(plant)s was not approved"),
        next_step=_("Correct the details and send the plant for approval again."),
    ),
    AuditAction.REGION_SUSPENDED: ReviewText(
        _("%(plant)s is suspended"),
        _("Forecasts and forecast emails for the plant are stopped."),
    ),
}


@dataclass(frozen=True)
class EventMessage:
    tenant_id: int
    subject: str
    sentence: str
    action_label: str
    action_url: str
    details: tuple[tuple[str, str], ...] = ()
    next_step: str = ""


def plant_name(region: Region) -> str:
    name = Plant.objects.filter(region=region).order_by("pk").values_list("name", flat=True)
    return next(iter(name), region.name)


def plant_time(moment: datetime, region: Region) -> str:
    return mail_time(moment, ZoneInfo(region.timezone))


def _plant_details(region: Region) -> tuple[tuple[str, str], ...]:
    return ((str(_("Workspace")), region.tenant.name),)


REVIEW_SUBJECTS: dict[str, tuple[AuditAction, RegionStatus]] = {
    OutboundMailKind.PLANT_APPROVED: (AuditAction.REGION_APPROVED, RegionStatus.APPROVED),
    OutboundMailKind.PLANT_REJECTED: (AuditAction.REGION_REJECTED, RegionStatus.REJECTED),
    OutboundMailKind.PLANT_SUSPENDED: (AuditAction.REGION_SUSPENDED, RegionStatus.SUSPENDED),
}
BIN_TRANSITIONS = (AuditAction.REGION_TRASHED, AuditAction.REGION_RESTORED)
REVIEW_TRANSITIONS = (
    *REVIEW_DECISIONS,
    *BIN_TRANSITIONS,
    AuditAction.REGION_RESUBMITTED,
    AuditAction.LOCATION_CHANGE_APPROVED,
)


def _plant_subject(
    mail: OutboundMail, action: AuditAction, transitions: tuple[AuditAction, ...]
) -> tuple[AuditEvent, Region, str] | None:
    if mail.audit_event_id is None or mail.tenant_id is None:
        return None
    event = (
        AuditEvent.objects.select_related("region__tenant")
        .filter(pk=mail.audit_event_id, action=action, region__tenant_id=mail.tenant_id)
        .first()
    )
    if event is None or event.region is None:
        return None
    region = event.region
    # Region writers hold the same lock. Event ids order even simultaneous decisions.
    if AuditEvent.objects.filter(region=region, pk__gt=event.pk, action__in=transitions).exists():
        return None
    plant = Plant.objects.filter(region=region).first()
    if mail.plant_id != (plant.pk if plant else None):
        return None
    return event, region, plant.name if plant else region.name


def _review(mail: OutboundMail) -> EventMessage | None:
    action, status = REVIEW_SUBJECTS[mail.kind]
    subject = _plant_subject(mail, action, REVIEW_TRANSITIONS)
    if subject is None:
        return None
    event, region, plant = subject
    if (
        region.deleted_at is not None
        or region.status != status
        or region.revision != event.revision
        or (status == RegionStatus.APPROVED and region.approved_revision != event.revision)
    ):
        return None
    text = REVIEW_TEXTS[action]
    reason = str(event.details.get("reason", ""))
    setup_email = (
        action == AuditAction.REGION_APPROVED
        and not ReminderSchedule.objects.filter(region=region, enabled=True).exists()
    )
    action_label = str(_("Set up the forecast email")) if setup_email else str(_("Open plant"))
    action_url = reminders_url(region) if setup_email else plant_url(region)
    next_step = (
        str(_("Choose who receives the forecast email and when."))
        if setup_email
        else str(text.next_step or "")
    )
    return EventMessage(
        region.tenant_id,
        text.subject % {"plant": plant},
        str(text.sentence or ""),
        action_label,
        action_url,
        (
            *_plant_details(region),
            *(((str(_("Reason")), reason),) if reason else ()),
        ),
        next_step,
    )


def _role(mail: OutboundMail, *, assigned: bool) -> EventMessage | None:
    change = (
        WorkspaceAdminChange.objects.select_related("tenant")
        .filter(pk=int(mail.context["subject_id"]))
        .first()
    )
    if change is None:
        return None
    values = {"workspace": change.tenant.name}
    if assigned:
        return EventMessage(
            change.tenant_id,
            _("You are now the workspace administrator of %(workspace)s") % values,
            str(
                _(
                    "Pyracast made you the workspace administrator and withdrew the pending "
                    "invitations. Check the members and invite again where needed."
                )
            ),
            str(_("Open members")),
            workspace_url(change.tenant_id, "members/"),
        )
    return EventMessage(
        change.tenant_id,
        _("You are no longer the workspace administrator of %(workspace)s") % values,
        str(
            _(
                "Pyracast handed the workspace administrator role over to another member. You "
                "are now a member of the workspace."
            )
        ),
        str(_("Open workspace")),
        workspace_url(change.tenant_id),
    )


def _purge_warning(mail: OutboundMail) -> EventMessage | None:
    """A warning outlived by a restore, or by a newer warning after the plant was trashed
    again, is not sent."""
    subject = _plant_subject(mail, AuditAction.REGION_TRASHED, BIN_TRANSITIONS)
    if subject is None:
        return None
    _event, region, plant = subject
    if (
        region.deleted_at is None
        or region.purge_started_at is not None
        or region.purge_warning_sent_at != mail.created_at
        or purge_due_of(region) != mail.expires_at
    ):
        return None
    return EventMessage(
        region.tenant_id,
        _("%(plant)s will be deleted permanently") % {"plant": plant},
        str(_("The plant is in the recycle bin.")),
        str(_("Open recycle bin")),
        workspace_url(region.tenant_id, "trash/"),
        (
            *_plant_details(region),
            (str(_("Deleted at")), plant_time(region.deleted_at, region)),
            # The warning expires when the purge is due.
            (str(_("Deleted permanently at")), plant_time(mail.expires_at, region)),
        ),
        str(_("Restore the plant before then to keep it with its forecasts and history.")),
    )


def _zero_price_hours(mail: OutboundMail) -> EventMessage | None:
    now = timezone.now()
    plant = asked_plants().filter(pk=int(mail.context["subject_id"])).first()
    question = zero_price_hours(plant, now, by_mail=True) if plant else None
    if plant is None or question is None:
        return None
    region = plant.region
    units = plant_display_units(plant, today=now.astimezone(ZoneInfo(region.timezone)).date())
    return EventMessage(
        region.tenant_id,
        f"{plant.name}: {question_headline(question)}",
        question_advice(),
        question_action(),
        stop_hours_url(outages_url(region), question.day),
        (*_plant_details(region), *question_details(question, units, region.timezone)),
    )


COMPOSERS: dict[str, Callable[[OutboundMail], EventMessage | None]] = {
    OutboundMailKind.PLANT_APPROVED: _review,
    OutboundMailKind.PLANT_REJECTED: _review,
    OutboundMailKind.PLANT_SUSPENDED: _review,
    OutboundMailKind.WORKSPACE_ADMIN_ASSIGNED: partial(_role, assigned=True),
    OutboundMailKind.WORKSPACE_ADMIN_RELEASED: partial(_role, assigned=False),
    OutboundMailKind.PURGE_WARNING: _purge_warning,
    OutboundMailKind.ZERO_PRICE_HOURS: _zero_price_hours,
}


def _receives_forecast(mail: OutboundMail) -> bool:
    schedule = (
        ReminderSchedule.objects.filter(
            approved_at_current_revision("region__"),
            region__plant=int(mail.context["subject_id"]),
            enabled=True,
        )
        .select_related("region__tenant")
        .first()
    )
    return schedule is not None and recipient_key(mail.recipient) in recipient_keys(
        question_recipients(schedule, recipient_limit())
    )


def _eligible_recipient(tenant_id: int, mail: OutboundMail) -> bool:
    if mail.kind == OutboundMailKind.ZERO_PRICE_HOURS:
        return _receives_forecast(mail)
    if mail.kind in PLANT_NOTICE_MAIL:
        if mail.recipient_user_id is None:
            return False
        return (
            reachable_members(tenant_id)
            .filter(
                tenant__is_internal=False,
                user_id=mail.recipient_user_id,
                role=WorkspaceRole.ADMIN,
                user__email__iexact=mail.recipient,
            )
            .exists()
        )
    return Membership.objects.filter(
        tenant_id=tenant_id,
        tenant__is_internal=False,
        user__is_active=True,
        user__email__iexact=mail.recipient,
    ).exists()


def compose_event_mail(mail: OutboundMail) -> EmailMultiAlternatives | OutboundMailError:
    """Renders the intent from the row it names, so a reported item that is gone or a
    recipient who left the workspace receives nothing."""
    with translation.override(mail.language):
        message = COMPOSERS[mail.kind](mail)
        if message is None:
            return OutboundMailError.SUBJECT_UNAVAILABLE
        if not _eligible_recipient(message.tenant_id, mail):
            return OutboundMailError.RECIPIENT_UNAVAILABLE
        context = {
            "title": message.subject,
            "sentence": message.sentence,
            "details": message.details,
            "next_step": message.next_step,
            "action_label": message.action_label,
            "action_url": message.action_url,
        }
        email = EmailMultiAlternatives(
            " ".join(message.subject.split()),
            render_to_string("notifications/workspace_event.txt", context).strip(),
            settings.DEFAULT_FROM_EMAIL,
            [mail.recipient],
            headers={"X-Pyracast-Mail": mail.kind},
        )
        email.attach_alternative(
            render_to_string("notifications/workspace_event.html", context), "text/html"
        )
    return email
