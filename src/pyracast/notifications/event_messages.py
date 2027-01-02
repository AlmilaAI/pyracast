from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime
from functools import partial
from typing import TYPE_CHECKING, cast
from zoneinfo import ZoneInfo

from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.template.loader import render_to_string
from django.utils import timezone, translation
from django.utils.text import format_lazy
from django.utils.translation import gettext_lazy as _

from pyracast.accounts.account_mail import mail_time
from pyracast.accounts.event_mail import (
    reachable_administrators,
    reachable_members,
    recipient_language,
    role_change_to_tell,
)
from pyracast.accounts.models import (
    ADMINISTRATOR_MAIL,
    PLANT_NOTICE_MAIL,
    Membership,
    OutboundMail,
    OutboundMailError,
    OutboundMailKind,
    WorkspaceRole,
    active_workspace,
)
from pyracast.method_forecasts.readiness import (
    ForecastReason,
    ForecastReasonActor,
    ForecastWaitCode,
    ProductionDataRemedy,
    plant_forecast_reasons,
)
from pyracast.notifications.first_email import (
    administrators_to_ask,
    first_email_wait,
    mailing_their_firm,
    told_schedules,
)
from pyracast.notifications.first_schedule import is_first_approval
from pyracast.notifications.formats import on_day
from pyracast.notifications.links import (
    approval_plant_url,
    outages_url,
    plant_code_url,
    plant_url,
    production_url,
    reminders_url,
    technical_details_url,
    workspace_url,
)
from pyracast.notifications.models import ReminderSchedule
from pyracast.notifications.overview import region_files_plan
from pyracast.notifications.recipients import effective_recipients
from pyracast.notifications.regular_plan import sending_since
from pyracast.notifications.unreachable import administrator_is_gone, untold
from pyracast.notifications.unreachable_decisions import (
    CardKind,
    UnreachableCard,
    unreachable_cards,
)
from pyracast.plants.method_outlook import SETTLED_RECORD_DAYS
from pyracast.plants.models import Plant
from pyracast.regions.models import (
    AuditAction,
    AuditEvent,
    Region,
    RegionStatus,
    active_region,
    purge_due_of,
)
from pyracast.regions.review import REVIEW_DECISIONS

if TYPE_CHECKING:
    from django_stubs_ext import StrPromise


@dataclass(frozen=True)
class Step:
    """What the reader may do next, if anything, and the page for it."""

    text: StrPromise | str
    link_label: StrPromise | str
    link: str


@dataclass(frozen=True)
class EventMessage:
    tenant_id: int
    subject: str
    sentence: StrPromise | str
    steps: tuple[Step, ...]
    details: tuple[tuple[str, str], ...] = ()
    title_link: str = ""


def plant_name(region: Region) -> str:
    name = Plant.objects.filter(region=region).order_by("pk").values_list("name", flat=True)
    return next(iter(name), region.name)


def plant_time(moment: datetime, region: Region) -> str:
    return mail_time(moment, ZoneInfo(region.timezone))


def _plant_details(region: Region) -> tuple[tuple[str, str], ...]:
    return ((str(_("Workspace")), region.tenant.name),)


REVIEW_SUBJECTS: dict[str, tuple[AuditAction, RegionStatus, StrPromise]] = {
    OutboundMailKind.PLANT_APPROVED: (
        AuditAction.REGION_APPROVED,
        RegionStatus.APPROVED,
        _("%(plant)s is approved"),
    ),
    OutboundMailKind.PLANT_REJECTED: (
        AuditAction.REGION_REJECTED,
        RegionStatus.REJECTED,
        _("%(plant)s was not approved"),
    ),
    OutboundMailKind.PLANT_SUSPENDED: (
        AuditAction.REGION_SUSPENDED,
        RegionStatus.SUSPENDED,
        _("%(plant)s is suspended"),
    ),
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


type StepText = tuple[StrPromise, StrPromise, Callable[[Region], str]]

UPLOAD_PRODUCTION: StepText = (
    format_lazy(
        _(
            "Upload your past production file. Include at least the last {days} days of hourly "
            "production (ideally 3 weeks). A file of three months or longer also shows your "
            "past days in Comparison."
        ),
        days=SETTLED_RECORD_DAYS,
    ),
    _("Upload production file"),
    production_url,
)
PRODUCTION_STEPS: dict[ProductionDataRemedy | None, StepText] = {
    ProductionDataRemedy.MARKET_CODE: (
        _("Add your EIC code; we fetch your production from the market meter."),
        _("Add EIC code"),
        plant_code_url,
    ),
    ProductionDataRemedy.MARKET_CODE_CONNECT: (
        _("Your EIC code was found. Confirm it; we fetch your production from the market meter."),
        _("Confirm EIC code"),
        plant_code_url,
    ),
    ProductionDataRemedy.MARKET_CODE_CORRECT: (
        _("No registered plant was found for the entered EIC code. Check it."),
        _("Check EIC code"),
        plant_code_url,
    ),
}
CHECK_DETAILS: StepText = (
    _("Check the technical details; the forecast is waiting for them."),
    _("Open technical details"),
    technical_details_url,
)
DETAILS_STEPS: dict[ForecastWaitCode, StepText] = {
    ForecastWaitCode.EXPORT_LIMIT_NOT_KNOWN: (
        _("Enter the grid export limit; the forecast is waiting for it."),
        _("Enter the grid export limit"),
        technical_details_url,
    ),
    ForecastWaitCode.MISSING_INVERTER_CAPACITY: (
        _("Enter the inverter capacity; the forecast is waiting for it."),
        _("Enter the inverter capacity"),
        technical_details_url,
    ),
    ForecastWaitCode.PRODUCTION_ABOVE_POWER: (
        _(
            "Production is higher than the plant's details allow. Check the panel power (DC), "
            "panel direction, meter point and the unit of the production values."
        ),
        _("Check the plant's details"),
        technical_details_url,
    ),
    ForecastWaitCode.PRODUCTION_ABOVE_OUTAGE: (
        _("Production is higher than the recorded outage allows."),
        _("Update outages"),
        outages_url,
    ),
}
CHOOSE_RECIPIENTS: StepText = (
    _("Choose who receives the forecast email."),
    _("Set up the forecast email"),
    reminders_url,
)
ADD_PLAN_FILER: StepText = (
    _("If someone else prepares the bids or the plan, add their address too."),
    _("Set up the forecast email"),
    reminders_url,
)
CORRECT_DETAILS: StepText = (
    _("Correct the details and send the plant for approval again."),
    _("Correct the details"),
    technical_details_url,
)


def _step(region: Region, step: StepText) -> Step:
    text, link_label, link = step
    return Step(text, link_label, link(region))


def _open_plant(region: Region, text: StrPromise | str = "") -> Step:
    return Step(text, _("Open plant"), plant_url(region))


def _asked(reason: ForecastReason) -> StepText | None:
    if reason.actor != ForecastReasonActor.WORKSPACE_ADMIN:
        return None
    if reason.code in (ForecastWaitCode.NO_PRODUCTION_DATA, ForecastWaitCode.GATHERING_HISTORY):
        return PRODUCTION_STEPS.get(reason.remedy, UPLOAD_PRODUCTION)
    return DETAILS_STEPS.get(reason.code, CHECK_DETAILS)


def _beyond_the_reader(reason: ForecastReason) -> bool:
    """A layout Pyracast cannot forecast yet, or a code connection it stopped."""
    return _asked(reason) is None and (
        reason.first_day is not None or reason.remedy == ProductionDataRemedy.MARKET_CODE_HELD
    )


def firm_step(region: Region, reasons: tuple[ForecastReason, ...]) -> Step | None:
    """What the workspace administrator can do for the forecast; nothing while a reason that is
    not theirs would hold it all the same."""
    if any(map(_beyond_the_reader, reasons)):
        return None
    asked = next(filter(None, map(_asked, reasons)), None)
    return _step(region, asked) if asked else None


def _forecast_steps(region: Region, reasons: tuple[ForecastReason, ...]) -> tuple[Step, ...]:
    if any(map(_beyond_the_reader, reasons)):
        return (
            _open_plant(region, _("No forecast is made for this plant now; its page says why.")),
        )
    step = firm_step(region, reasons)
    return (step,) if step else ()


def _collecting(reason: ForecastReason) -> str:
    if (progress := reason.progress) is None:
        if reason.code == ForecastWaitCode.WAITING_FOR_WEATHER_DATA:
            return str(
                _("The forecast follows once the weather data at the plant's location is complete.")
            )
        return ""
    if progress.meter_days < progress.required_meter_days:
        returning = _(
            "Forecasts return after %(required)s days of production (%(days)s so far)."
        ) % {"required": progress.required_meter_days, "days": progress.meter_days}
    elif progress.meter_hours < progress.required_meter_hours:
        returning = _(
            "Forecasts return after %(required)s daylight hours of production (%(hours)s so far)."
        ) % {"required": progress.required_meter_hours, "hours": progress.meter_hours}
    else:
        return ""
    settled = _("This email carries them again after %(days)s days.") % {
        "days": SETTLED_RECORD_DAYS
    }
    return f"{returning} {settled}"


def missing_forecast_step(plant: Plant, day: date, now: datetime) -> Step | None:
    """Why the plant has no forecast of `day`, in the reader's language, where more than the
    morning's work is missing."""
    reasons = plant_forecast_reasons(plant, now=now, target_date=day)
    text = next(filter(None, map(_collecting, reasons)), "")
    if not (steps := _forecast_steps(plant.region, reasons)):
        return Step(text, "", "") if text else None
    only_short = all(reason.code == ForecastWaitCode.GATHERING_HISTORY for reason in reasons)
    return replace(steps[0], text=text) if only_short else steps[0]


SWITCHED_ON = _("The forecast email is switched on.")


def _after_approval(region: Region, plant: Plant) -> tuple[StrPromise | str, tuple[Step, ...]]:
    """What the approval of a plant tells, and what its reader has to do, if anything."""
    schedule = ReminderSchedule.objects.filter(region=region, enabled=True).first()
    steps = _forecast_steps(region, plant_forecast_reasons(plant))
    if schedule is None or not effective_recipients(schedule):
        return "", (*steps, _step(region, CHOOSE_RECIPIENTS))
    switched_on = schedule.configured_by_id is None and is_first_approval(region)
    return (SWITCHED_ON if switched_on else ""), steps


def _review(mail: OutboundMail) -> EventMessage | None:
    action, status, title = REVIEW_SUBJECTS[mail.kind]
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
    title_link = ""
    match status:
        case RegionStatus.APPROVED:
            sentence, steps = _after_approval(region, cast(Plant, mail.plant))
            if not steps and sentence and region_files_plan(region, timezone.now()):
                steps = (_step(region, ADD_PLAN_FILER),)
            if not steps:
                steps = (
                    Step(
                        _("There is nothing for you to do."),
                        _("Open plant"),
                        approval_plant_url(region),
                    ),
                )
            elif not any(step.link == plant_url(region) for step in steps):
                title_link = approval_plant_url(region)
        case RegionStatus.REJECTED:
            sentence, steps = "", (_step(region, CORRECT_DETAILS),)
        case _:
            sentence = _("Forecasts and forecast emails for the plant are stopped.")
            steps = (_open_plant(region),)
    reason = str(event.details.get("reason", ""))
    return EventMessage(
        region.tenant_id,
        title % {"plant": plant},
        sentence,
        steps,
        (
            *_plant_details(region),
            *(((str(_("Reason")), reason),) if reason else ()),
        ),
        title_link=title_link,
    )


def _approvals(mails: Sequence[OutboundMail]) -> EventMessage:
    """Plants approved one after another; each mail was found to stand by itself."""
    workspaces: dict[int, str] = {}
    plants: dict[int, list[str]] = {}
    sentences: list[StrPromise | str] = []
    steps: list[Step] = []
    for mail in mails:
        plant = cast(Plant, mail.plant)
        region = plant.region
        sentence, asked = _after_approval(region, plant)
        workspaces[region.tenant_id] = region.tenant.name
        plants.setdefault(region.tenant_id, []).append(plant.name)
        sentences.append(sentence)
        steps.extend(replace(step, text=f"{plant.name}: {step.text}") for step in asked)
    if all(sentences):
        sentence = _("The forecast email is switched on for each plant.")
    else:
        sentence = "" if steps else _("There is nothing for you to do.")
    tenant_id = cast(int, mails[0].tenant_id)
    if not steps:
        steps.append(Step("", _("Open workspace"), workspace_url(tenant_id)))
    return EventMessage(
        tenant_id,
        _("%(count)s plants are approved") % {"count": len(mails)},
        sentence,
        tuple(steps),
        tuple((workspaces[pk], ", ".join(names)) for pk, names in plants.items()),
    )


def _role(mail: OutboundMail, *, assigned: bool) -> EventMessage | None:
    change = role_change_to_tell(mail)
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
            (Step("", _("Open members"), workspace_url(change.tenant_id, "members/")),),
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
        (Step("", _("Open workspace"), workspace_url(change.tenant_id)),),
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
        "",
        (
            Step(
                _("Restore the plant before then to keep it with its forecasts and history."),
                _("Open deleted plants"),
                workspace_url(region.tenant_id, "trash/"),
            ),
        ),
        (
            *_plant_details(region),
            (str(_("Deleted at")), plant_time(region.deleted_at, region)),
            # The warning expires when the purge is due.
            (str(_("Deleted permanently at")), plant_time(mail.expires_at, region)),
        ),
    )


def awaited_step(schedule: ReminderSchedule, now: datetime) -> Step | None:
    """The step of the workspace administrator that the plant's first email waits for."""
    if sending_since(schedule, now) is None:
        return None
    plant = Plant.objects.select_related("region").filter(region_id=schedule.region_id).first()
    wait = first_email_wait(plant, now) if plant else None
    return firm_step(schedule.region, wait.reasons) if wait else None


def _first_email_step(mail: OutboundMail) -> EventMessage | None:
    """Of the plants the mail was written for, those that still wait."""
    tenant_id, now = int(mail.context["subject_id"]), timezone.now()
    waiting = [
        (plant_name(schedule.region), step)
        for schedule in mailing_their_firm(told_schedules(mail))
        if (step := awaited_step(schedule, now))
    ]
    if not waiting:
        return None
    steps = tuple(
        replace(step, text=f"{name}: {step.text}") if len(waiting) > 1 else step
        for name, step in waiting
    )
    title = (
        _("%(plant)s: the forecast email needs one step from you") % {"plant": waiting[0][0]}
        if len(waiting) == 1
        else _("%(count)s plants: the forecast email needs one step each from you")
        % {"count": len(waiting)}
    )
    return EventMessage(
        tenant_id,
        title,
        _("Complete this step to start receiving forecast emails."),
        steps,
    )


def _forecast_recipient_stopped(mail: OutboundMail) -> EventMessage | None:
    schedules = ReminderSchedule.objects.filter(pk=mail.context["subject_id"])
    if mail.kind == OutboundMailKind.FORECAST_RECIPIENT_STOPPED:
        schedules = schedules.filter(active_region("region__"))
    schedule = schedules.select_related("region").first()
    if schedule is None:
        return None
    region = schedule.region
    name = plant_name(region)
    if mail.kind == OutboundMailKind.FORECAST_STOP_CONFIRMATION:
        return EventMessage(
            region.tenant_id,
            str(_("Forecast emails stopped")),
            _(
                "This address no longer receives forecast emails for %(plant)s. "
                "If you did not ask to stop them, ask your workspace administrator "
                "to turn them on again. We have notified the administrator."
            )
            % {"plant": name},
            (),
        )
    sentence = (
        _("Nobody receives forecast emails for %(plant)s now.")
        if schedule.enabled and not effective_recipients(schedule)
        else _("Someone stopped the forecast emails for %(plant)s.")
    )
    return EventMessage(
        region.tenant_id,
        str(_("Forecast email stopped for an address")),
        sentence % {"plant": name},
        (
            Step(
                _("Only resume sending if the recipient asks."),
                _("Open forecast email settings"),
                reminders_url(region),
            ),
        ),
    )


UNREACHABLE_ENDINGS = {
    CardKind.MEMBER: _(
        "This person can still open your workspace. If they have left the company, remove them."
    ),
    CardKind.TYPED: _("If the address is no longer used, take it off the forecast list."),
    CardKind.DOMAIN: _("No email reaches any address of this domain. Ask your IT team."),
}


def _unreachable_subject(cards: Sequence[UnreachableCard]) -> tuple[str, StrPromise | str]:
    if len(cards) > 1:
        return (
            _("The forecast email did not reach %(count)s recipients") % {"count": len(cards)},
            _("The receiving servers reported that these addresses do not exist."),
        )
    (card,) = cards
    if card.kind == CardKind.DOMAIN:
        return _("No email reaches %(domain)s") % {"domain": card.address}, ""
    return str(_("The forecast email did not reach a recipient")), _(
        "On %(day)s the receiving server reported that the address %(address)s does not exist."
    ) % {"day": on_day(card.returned_on), "address": card.address}


def _address_unreachable(mail: OutboundMail) -> EventMessage | None:
    """Names every address not told of yet and keeps which ones, for the moment it has left."""
    tenant_id = int(mail.context["subject_id"])
    if administrator_is_gone(tenant_id):
        return None
    cards = unreachable_cards(tenant_id, set(untold(tenant_id).values_list("pk", flat=True)))
    if not cards:
        return None
    mail.context["told"] = " ".join(str(pk) for card in cards for pk in card.entries)
    mail.save(update_fields=["context"])
    subject, sentence = _unreachable_subject(cards)
    endings = [(card.address, str(UNREACHABLE_ENDINGS[card.kind])) for card in cards]
    silent = dict.fromkeys(name for card in cards for name in card.only_reader_of)
    others = (
        _("Nobody receives the forecast of %(plants)s at the moment.")
        % {"plants": ", ".join(silent)}
        if silent
        else _("The other recipients keep receiving the forecast.")
    )
    alone = len(cards) == 1
    return EventMessage(
        tenant_id,
        subject,
        sentence,
        (
            Step(
                f"{endings[0][1]} {others}" if alone else others,
                _("Open members"),
                workspace_url(tenant_id, "members/"),
            ),
        ),
        () if alone else tuple(endings),
    )


COMPOSERS: dict[str, Callable[[OutboundMail], EventMessage | None]] = {
    OutboundMailKind.PLANT_APPROVED: _review,
    OutboundMailKind.PLANT_REJECTED: _review,
    OutboundMailKind.PLANT_SUSPENDED: _review,
    OutboundMailKind.WORKSPACE_ADMIN_ASSIGNED: partial(_role, assigned=True),
    OutboundMailKind.WORKSPACE_ADMIN_RELEASED: partial(_role, assigned=False),
    OutboundMailKind.PURGE_WARNING: _purge_warning,
    # Nothing writes this one any more; what still waits ends unsent.
    OutboundMailKind.ZERO_PRICE_HOURS: lambda _mail: None,
    OutboundMailKind.FIRST_EMAIL_STEP: _first_email_step,
    OutboundMailKind.FORECAST_RECIPIENT_STOPPED: _forecast_recipient_stopped,
    OutboundMailKind.FORECAST_STOP_CONFIRMATION: _forecast_recipient_stopped,
    OutboundMailKind.ADDRESS_UNREACHABLE: _address_unreachable,
}


def _eligible_recipient(tenant_id: int, mail: OutboundMail) -> bool:
    if mail.kind == OutboundMailKind.FIRST_EMAIL_STEP:
        return mail.recipient in {user.email for user in administrators_to_ask(tenant_id)}
    if mail.kind in (*ADMINISTRATOR_MAIL, OutboundMailKind.FORECAST_STOP_CONFIRMATION):
        return True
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
        active_workspace("tenant__"),
        tenant_id=tenant_id,
        tenant__is_internal=False,
        user__is_active=True,
        user__email__iexact=mail.recipient,
    ).exists()


def _workspace_of(mail: OutboundMail) -> int | None:
    subject = int(mail.context["subject_id"])
    if mail.kind == OutboundMailKind.ADDRESS_UNREACHABLE:
        return subject
    schedules = ReminderSchedule.objects.filter(pk=subject)
    return schedules.values_list("region__tenant_id", flat=True).first()


def compose_event_mail(mail: OutboundMail) -> EmailMultiAlternatives | OutboundMailError:
    """Renders the intent from the row it names, so a reported item that is gone or a
    recipient who left the workspace receives nothing."""
    recipient, language = mail.recipient, mail.language
    if mail.kind in ADMINISTRATOR_MAIL:
        tenant_id = _workspace_of(mail)
        if tenant_id is None:
            return OutboundMailError.SUBJECT_UNAVAILABLE
        administrator = reachable_administrators(tenant_id).first()
        if administrator is None:
            return OutboundMailError.RECIPIENT_UNAVAILABLE
        recipient, language = administrator.user.email, recipient_language(administrator.user)
    with translation.override(language):
        message = COMPOSERS[mail.kind](mail)
        if message is None:
            return OutboundMailError.SUBJECT_UNAVAILABLE
        if not _eligible_recipient(message.tenant_id, mail):
            return OutboundMailError.RECIPIENT_UNAVAILABLE
        return _render(message, recipient, mail.kind)


def compose_approvals_mail(mails: Sequence[OutboundMail]) -> EmailMultiAlternatives:
    """One mail for the approvals of one person; the caller has composed each of them alone."""
    with translation.override(mails[0].language):
        return _render(_approvals(mails), mails[0].recipient, mails[0].kind)


def _render(message: EventMessage, recipient: str, kind: str) -> EmailMultiAlternatives:
    context = {
        "title": message.subject,
        "title_link": message.title_link,
        "sentence": message.sentence,
        "details": message.details,
        "steps": message.steps,
    }
    email = EmailMultiAlternatives(
        " ".join(message.subject.split()),
        render_to_string("notifications/workspace_event.txt", context).strip(),
        settings.DEFAULT_FROM_EMAIL,
        [recipient],
        headers={"X-Pyracast-Mail": kind},
    )
    email.attach_alternative(
        render_to_string("notifications/workspace_event.html", context), "text/html"
    )
    return email
