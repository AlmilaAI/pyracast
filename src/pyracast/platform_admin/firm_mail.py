import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, cast

from django.contrib import messages
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.db import DatabaseError
from django.db.models import Q
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.html import format_html
from django.utils.translation import gettext as _
from django.utils.translation import ngettext
from django.views.decorators.http import require_http_methods

from pyracast.accounts.authorization import Platform
from pyracast.accounts.event_mail import recipient_language
from pyracast.accounts.models import Tenant
from pyracast.errors import CONTACT_EMAIL, retryable_database_code
from pyracast.notifications.eligibility import region_can_notify
from pyracast.notifications.models import DEFAULT_SEND_TIME, ReminderSchedule, ReminderState
from pyracast.notifications.operations import configure_reminders, recipient_limit
from pyracast.notifications.overview import assess
from pyracast.notifications.recipients import (
    Member,
    Workspace,
    member_set_digest,
    recipient_key,
    recipient_keys,
    workspace,
)
from pyracast.notifications.regular_plan import next_slot
from pyracast.plants.method_outlook import has_settled_forecast
from pyracast.plants.models import Plant
from pyracast.platform_admin.failures import RETRY_MESSAGES
from pyracast.regions.customer_order import mailed_regions
from pyracast.regions.models import (
    AuditAction,
    AuditEvent,
    Region,
    approved_at_current_revision,
)

if TYPE_CHECKING:
    from pyracast.platform_admin.site import PlatformAdminSite

SHOWN_PLANT = re.compile(r"([0-9]{1,18}):([0-9]{1,9})")
HELD_BACK = frozenset({ReminderState.INVALID_RECIPIENT, ReminderState.OVER_RECIPIENT_LIMIT})


def _is_ours(address: str) -> bool:
    return address.casefold() == CONTACT_EMAIL


@dataclass(frozen=True)
class PlantMail:
    name: str
    plant_id: int | None
    schedule: ReminderSchedule
    typed: tuple[str, ...]
    recipients: tuple[str, ...]
    state: ReminderState
    saved_by_firm: bool

    @property
    def region_id(self) -> int:
        return self.schedule.region_id

    @property
    def shown_at(self) -> str:
        return f"{self.region_id}:{self.schedule.revision}"

    @property
    def approved(self) -> bool:
        region = self.schedule.region
        return region_can_notify(region, region.revision)

    @property
    def reaches_firm(self) -> bool:
        return not all(_is_ours(address) for address in self.recipients)

    @property
    def silent(self) -> bool:
        return self.approved and not (self.state == ReminderState.SENDING and self.reaches_firm)

    @property
    def undecided(self) -> bool:
        return not self.saved_by_firm and not self.reaches_firm

    @property
    def obstacle(self) -> str:
        if not self.approved:
            return _("Not approved yet.")
        if not self.schedule.hide_recipients:
            return _("Its recipients see each other. Change it in the plant's settings.")
        return ""

    @property
    def proposed(self) -> bool:
        return self.undecided and not self.obstacle

    @property
    def situation(self) -> str:
        if self.schedule.revision == 0:
            return _("Never saved")
        return self._on() if self.schedule.enabled else self._off()

    def _on(self) -> str:
        if self.state in HELD_BACK:
            return _("On, but held back: check its recipients")
        if not self.recipients:
            return _("On, but nobody gets it")
        if not self.reaches_firm:
            return _("On, but only we get it")
        count = len(self.recipients)
        return ngettext(
            "On at %(time)s, to %(count)s person", "On at %(time)s, to %(count)s people", count
        ) % {"time": f"{self.schedule.send_time:%H:%M}", "count": count}

    def _off(self) -> str:
        if self.saved_by_firm:
            return _("Off, saved by the company")
        if not self.reaches_firm:
            return _("Off, saved by us")
        count = len(self.recipients)
        return ngettext(
            "Off, %(count)s recipient saved", "Off, %(count)s recipients saved", count
        ) % {"count": count}

    def reaches(self, people: Sequence[Member]) -> bool:
        chosen = recipient_keys(person.address for person in people)
        return self.schedule.enabled and chosen <= recipient_keys(self.recipients)

    def typed_with(self, people: Sequence[Member]) -> list[str]:
        if self.schedule.include_workspace_members:
            return list(self.typed)
        known = recipient_keys(self.typed)
        return [
            *self.typed,
            *(person.address for person in people if recipient_key(person.address) not in known),
        ]


def _saved_by_firm(region_ids: Iterable[int]) -> set[int]:
    ours = Q(actor__is_staff=True) | Q(actor__is_superuser=True)
    return set(
        AuditEvent.objects.filter(
            region_id__in=region_ids, action=AuditAction.REMINDER_SCHEDULE_UPDATED
        )
        .exclude(ours | Q(actor__email__iexact=CONTACT_EMAIL))
        .values_list("region_id", flat=True)
    )


def plant_mails(tenant: Tenant, members: Workspace, now: datetime) -> list[PlantMail]:
    regions = list(Region.objects.active().filter(tenant=tenant))
    saved = {row.region_id: row for row in ReminderSchedule.objects.filter(region__in=regions)}
    plants = {
        region_id: (pk, name)
        for region_id, pk, name in Plant.objects.filter(region__in=regions).values_list(
            "region_id", "pk", "name"
        )
    }
    by_firm = _saved_by_firm(region.pk for region in regions)
    schedules = []
    for region in regions:
        schedule = saved.get(region.pk) or ReminderSchedule(effective_from=now)
        schedule.region = region
        schedules.append(schedule)
    rows = []
    for assessment in assess(schedules, members, recipient_limit()):
        region = assessment.schedule.region
        plant_id, name = plants.get(region.pk, (None, region.name))
        rows.append(
            PlantMail(
                name,
                plant_id,
                assessment.schedule,
                tuple(row.address for row in assessment.explicit),
                tuple(assessment.recipients),
                assessment.state,
                region.pk in by_firm,
            )
        )
    return sorted(rows, key=lambda row: (row.name.casefold(), row.region_id))


@dataclass(frozen=True)
class MailSummary:
    silent: int
    approved: int


def mail_summary(tenant: Tenant) -> MailSummary | None:
    if tenant.is_internal:
        return None
    rows = plant_mails(tenant, workspace(tenant.pk), timezone.now())
    approved = sum(row.approved for row in rows)
    return MailSummary(sum(row.silent for row in rows), approved) if approved else None


def remind_of_silent_plants(request: HttpRequest, tenant: Tenant) -> None:
    summary = mail_summary(tenant)
    if summary is None or not summary.silent:
        return
    text = ngettext(
        "%(count)s plant of the company sends no forecast email.",
        "%(count)s plants of the company send no forecast email.",
        summary.silent,
    ) % {"count": summary.silent}
    messages.warning(
        request,
        format_html(
            '{} <a href="{}">{}</a>',
            text,
            reverse("admin:workspace_tenant_mail", args=(tenant.pk,)),
            _("Turn on forecast emails"),
        ),
    )


@dataclass(frozen=True)
class Press:
    """`shown` holds each ticked plant with the revision its settings were shown at."""

    shown: Mapping[int, int]
    people: Sequence[Member]
    member_set: str


def turn_on(
    actor: User, tenant: Tenant, rows: Iterable[PlantMail], press: Press, now: datetime
) -> dict[int, str]:
    """Saves each ticked plant by itself; answers why a plant was refused, by location."""
    first = min(press.people, key=lambda person: not person.administrator)
    language = recipient_language(User.objects.get(membership=first.memberships[0]))
    refused = {}
    for row in rows:
        if row.region_id not in press.shown or row.reaches(press.people):
            continue
        try:
            configure_reminders(
                Platform(actor),
                tenant.pk,
                row.region_id,
                enabled=True,
                recipients=row.typed_with(press.people),
                language=language if row.undecided else row.schedule.language,
                include_workspace_members=row.schedule.include_workspace_members,
                hide_recipients=row.schedule.hide_recipients,
                expected_revision=press.shown[row.region_id],
                expected_member_set=press.member_set,
                now=now,
            )
        except ValidationError as refusal:
            refused[row.region_id] = " ".join(refusal.messages)
        except Region.DoesNotExist:
            refused[row.region_id] = _("The plant is in the trash.")
        except DatabaseError as error:
            code = retryable_database_code(error)
            if code is None:
                raise
            refused[row.region_id] = str(RETRY_MESSAGES[code])
    return refused


def _next_email(row: PlantMail, now: datetime) -> str:
    if row.plant_id is None or not has_settled_forecast(row.plant_id, now):
        return _("with the plant's first forecast")
    return date_format(timezone.localtime(next_slot(row.schedule, now)), "j F H:i")


def _recipients(row: PlantMail, members: Workspace) -> str:
    """Addresses from outside the workspace stay out of the console: they are counted."""
    known = [address for address in row.recipients if members.member(address)]
    outside = len(row.recipients) - len(known)
    if outside:
        known.append(
            ngettext("%(count)s other address", "%(count)s other addresses", outside)
            % {"count": outside}
        )
    return ", ".join(known)


def _report(
    request: HttpRequest, tenant: Tenant, press: Press, refused: Mapping[int, str], now: datetime
) -> None:
    members = workspace(tenant.pk)
    rows = {row.region_id: row for row in plant_mails(tenant, members, now)}
    on: dict[tuple[str, str], list[str]] = {}
    for region_id, name in _names(tenant, press.shown).items():
        row = rows.get(region_id)
        if row is not None and row.reaches(press.people):
            if row.silent:
                messages.warning(request, f"{name}: {row.situation}.")
            else:
                on.setdefault((_next_email(row, now), _recipients(row, members)), []).append(name)
            continue
        reason = refused.get(region_id) or _("The plant is in the trash.")
        messages.error(
            request, _("%(plant)s: not turned on. %(reason)s") % {"plant": name, "reason": reason}
        )
    for (next_email, people), names in on.items():
        messages.success(
            request,
            _("On: %(plants)s. Next email: %(next)s. To: %(people)s.")
            % {"plants": ", ".join(names), "next": next_email, "people": people},
        )


def _names(tenant: Tenant, region_ids: Iterable[int]) -> dict[int, str]:
    """Those of the company's plants, also of one put in the trash since the page was opened."""
    return {
        region.pk: next((plant.name for plant in region.plant_set.all()), region.name)
        for region in Region.objects.filter(tenant=tenant, pk__in=region_ids)
        .prefetch_related("plant_set")
        .order_by("name", "pk")
    }


def _mailed_at_nine(rows: Iterable[PlantMail]) -> tuple[int, int]:
    """How many plants the 09:00 email goes out for today, and with the proposed ones."""
    today = set(
        mailed_regions()
        .filter(approved_at_current_revision(), reminderschedule__send_time=DEFAULT_SEND_TIME)
        .values_list("pk", flat=True)
    )
    proposed = {
        row.region_id
        for row in rows
        if row.proposed and row.schedule.send_time == DEFAULT_SEND_TIME
    }
    return len(today), len(today | proposed)


def _shown_plants(tenant: Tenant, ticked: Iterable[str]) -> dict[int, int]:
    found = [match for value in ticked if (match := SHOWN_PLANT.fullmatch(value))]
    shown = {int(match[1]): int(match[2]) for match in found}
    return {region_id: shown[region_id] for region_id in _names(tenant, shown)}


def _faults(press: Press, chosen: int, member_set: str | None) -> list[str]:
    if member_set != press.member_set or chosen != len(press.people):
        return [_("The members changed. Check who gets the emails and press again.")]
    faults = []
    if not press.shown:
        faults.append(_("Choose at least one plant."))
    if not press.people:
        faults.append(_("Choose at least one person."))
    return faults


@require_http_methods(["GET", "POST"])
def forecast_emails(
    request: HttpRequest, tenant_id: int, *, site: PlatformAdminSite
) -> HttpResponse:
    tenant = get_object_or_404(Tenant, pk=tenant_id, is_internal=False)
    now = timezone.now()
    members = workspace(tenant.pk)
    member_set = member_set_digest(members)
    rows = plant_mails(tenant, members, now)
    people = [person for person in members.members if not _is_ours(person.address)]
    ticked = {row.shown_at for row in rows if row.proposed}
    chosen = {person.address for person in people if person.administrator}
    errors: list[str] = []
    if request.method == "POST":
        ticked, chosen = set(request.POST.getlist("plant")), set(request.POST.getlist("to"))
        press = Press(
            _shown_plants(tenant, ticked),
            [person for person in people if person.address in chosen],
            member_set,
        )
        errors = _faults(press, len(chosen), request.POST.get("member_set"))
        if not errors:
            refused = turn_on(cast(User, request.user), tenant, rows, press, now)
            _report(request, tenant, press, refused, now)
            return redirect("admin:workspace_tenant_mail", tenant_id=tenant.pk)
    today, with_proposed = _mailed_at_nine(rows)
    return site.workspace_response(
        request,
        "tenant",
        _("Forecast emails"),
        {
            "tenant": tenant,
            "plants": [(row, row.shown_at in ticked) for row in rows],
            "people": [(person, person.address in chosen) for person in people],
            "member_set": member_set,
            "mailed_today": today,
            "mailed_with_proposed": with_proposed,
            "errors": errors,
        },
        status=400 if errors else 200,
        template="firm_mail",
    )
