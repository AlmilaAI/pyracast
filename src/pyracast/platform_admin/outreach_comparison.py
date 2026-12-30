import uuid
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.utils import timezone, translation
from django.utils.formats import number_format
from django.utils.translation import gettext as _
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from pyracast.errors import ConflictError, ErrorCode
from pyracast.outreach import departure, operations
from pyracast.outreach.comparisons import (
    Compared,
    comparable_plants,
    compare_plant,
    reason_text,
    uses_us,
)
from pyracast.outreach.evidence import next_to_close
from pyracast.outreach.figures import Origin, Period, Verdict
from pyracast.outreach.models import (
    TRANSMITTED,
    Comparison,
    OutreachKind,
    OutreachMail,
    RecipientRole,
)
from pyracast.outreach.people import (
    Addressee,
    firm_of,
    has_company_to,
    offered,
    recipients_of,
)
from pyracast.outreach.statement import month_name, shown_errors, span_name
from pyracast.platform_admin.forms import form_data, submitted
from pyracast.platform_admin.outreach import (
    SECTION,
    Pages,
    _asked,
    _asked_firms,
    _first_step,
    _picked_addressees,
    _platform,
    _same_choice,
    _written_to,
    kind_choices,
    leave_out,
    plant_field,
)
from pyracast.platform_admin.outreach_comparison_forms import (
    CLOSING_SENTENCES,
    Closing,
    ComparisonForm,
    comparison_text,
    table_text,
)
from pyracast.platform_admin.outreach_several import new_comparisons
from pyracast.platform_admin.outreach_shown import people_shown, seal_people
from pyracast.xlsx import XLSX_MIME

if TYPE_CHECKING:
    from pyracast.platform_admin.site import PlatformAdminSite


@dataclass(frozen=True)
class PeriodRow:
    label: str
    period: Period
    sendable: bool

    @property
    def span(self) -> str:
        return span_name(self.period.first, self.period.last)

    @property
    def result(self) -> str:
        if self.period.verdict == Verdict.CLOSER:
            return _("%(percent)s percent less") % {"percent": self.period.percent}
        return "" if self.sendable else _("Not suitable")

    @property
    def mean_errors(self) -> str:
        if not self.sendable:
            return ""
        plan, ours = map(number_format, shown_errors(self.period))
        line = (
            _("KGÜP (production plan) %(plan)s, KGÜP forecast %(ours)s MWh")
            if self.period.origin == Origin.ISSUED
            else _("KGÜP (production plan) %(plan)s, recalculated forecast %(ours)s MWh")
        )
        return line % {"plan": plan, "ours": ours}

    @property
    def reason(self) -> str:
        return reason_text(self.period)


def period_rows(compared: Compared | None, *, to_a_user: bool) -> list[PeriodRow]:
    if compared is None:
        return []
    labels = (_("Last month"), _("Last 3 months"), _("Longest period"))
    return [
        PeriodRow(label, period, period.may_be_sent(to_a_user=to_a_user))
        for label, period in zip(labels, compared.figures.offered, strict=True)
    ]


@require_http_methods(["GET", "POST"])
def new_comparison(request: HttpRequest, *, site: PlatformAdminSite) -> HttpResponse:
    try:
        asked = _asked_firms(request)
    except ValidationError as refusal:
        messages.error(request, " ".join(refusal.messages))
        return redirect("admin:workspace_email_people")
    # Also a company whose people all refused since the page opened counts as chosen.
    if sum(bool(roles) for roles in asked.values()) > 1:
        return new_comparisons(request, site=site)
    everyone, left = _picked_addressees(request)
    if not has_company_to(everyone):
        messages.error(request, _("Choose at least one recipient in To."))
        return redirect(_first_step(request))
    firm = everyone[0].person.firm
    plants = list(comparable_plants(firm))
    asked_plant = request.GET.get("plant", "")
    wanted = asked_plant or request.GET.get(plant_field(firm), "")
    plant = next((plant for plant in plants if str(plant.pk) == wanted), None)
    if asked_plant and plant is None:
        raise Http404
    text_page = f"{reverse('admin:workspace_email_text')}?{_same_choice(request)}"
    if not plants:
        return redirect(text_page)
    if len(plants) == 1:
        plant = plants[0]
    now, to_a_user, compared = timezone.now(), uses_us(firm), None
    if plant is not None:
        try:
            compared = compare_plant(plant, now)
        except ValidationError as refusal:
            messages.error(request, " ".join(refusal.messages))
    addressees, outside = compared.readers(everyone) if compared else (everyone, [])
    left += outside
    rows = period_rows(compared, to_a_user=to_a_user)
    seen = compared.seen(compared.figures.offered) if compared else ""
    sendable = [index for index, row in enumerate(rows) if row.sendable and addressees]
    form = ComparisonForm(
        form_data(request),
        sendable=sendable,
        to_users=[to_a_user],
        initial={
            "submission": uuid.uuid4(),
            "seen": seen,
            "period": sendable[0] if sendable else None,
        },
    )

    def write() -> HttpResponse:
        data = form.cleaned_data
        if compared is None or data["seen"] != seen:
            raise ConflictError(
                ErrorCode.CONFLICT,
                _("The figures changed after you opened this page. Look at them again."),
            )
        going, left_then = people_shown(request.POST.get("people", ""), [firm])
        period = rows[data["period"]].period
        with translation.override("tr"):
            span = span_name(period.first, period.last)
        subject, message = comparison_text(compared.plant.name, span, to_a_user=to_a_user)
        written = operations.write_drafts(
            _platform(request),
            data["submission"],
            going,
            subject,
            message,
            kind=OutreachKind.COMPARISON,
            closing=CLOSING_SENTENCES[Closing(data["closing"])],
            comparison=compared.freeze(period),
        )
        leave_out(request, written, left_then)
        return redirect("admin:workspace_email_look", submission=written)

    if response := submitted(request, form, write):
        return response
    next_month, closes_on = next_to_close(departure.local(now).date())
    return site.workspace_response(
        request,
        SECTION,
        _("What do we send?"),
        {
            "form": form,
            "seen": seen,
            "people": seal_people(addressees, left),
            "written_to": _written_to(addressees) if addressees else "",
            "left": left,
            "plants": plants,
            "plant": plant,
            "asked": _asked(request),
            "compared": compared,
            "rows": rows,
            "sendable": bool(sendable),
            "recalculated": any(
                row.sendable and row.period.origin == Origin.RECALCULATED for row in rows
            ),
            "next_month": month_name(next_month),
            "closes_on": closes_on,
            "back": _first_step(request),
            "kinds": kind_choices(request, everyone, OutreachKind.COMPARISON),
            "introduction": f"{text_page}&introduce={plant.pk}" if plant else "",
        },
        status=400 if request.method == "POST" else 200,
        template="email_comparison",
    )


@require_POST
def write_table(request: HttpRequest, mail_id: int) -> HttpResponse:
    """The next mail to the same company and roles when they asked for the hourly table."""
    mail = get_object_or_404(
        OutreachMail.objects.exclude(kind=OutreachKind.TABLE).prefetch_related(
            "recipients__contact"
        ),
        pk=mail_id,
        copy_of=None,
        status__in=TRANSMITTED,
    )
    if mail.workspace_deleted:
        messages.error(request, _("This workspace was deleted."))
        return redirect("admin:workspace_email", mail_id=mail.pk)
    comparison = get_object_or_404(Comparison, pk=mail.comparison_id)
    # One table for each mail, however often the button is pressed.
    submission = uuid.uuid5(mail.submission, f"table of mail {mail.pk}")
    if not OutreachMail.objects.filter(submission=submission).exists():
        firm = firm_of(mail)
        by_address = {
            person.address: person for person in offered(firm).everyone if not person.refused
        }
        addressees: list[Addressee] = []
        for row in recipients_of(mail):
            person = by_address.get(row.address.lower())
            if person is None:
                continue
            if not comparison.public and not person.is_team_member:
                continue
            addressees.append(Addressee(person, RecipientRole(row.role)))
        if not has_company_to(addressees):
            messages.error(request, _("This person can get no emails from us any more."))
            return redirect("admin:workspace_email", mail_id=mail.pk)
        subject, message = table_text(comparison.plant_name)
        try:
            operations.write_drafts(
                _platform(request),
                submission,
                addressees,
                subject,
                message,
                kind=OutreachKind.TABLE,
                comparison=comparison,
            )
        except ValidationError as refusal:
            messages.error(request, " ".join(refusal.messages))
            return redirect("admin:workspace_email", mail_id=mail.pk)
    return redirect("admin:workspace_email_look", submission=submission)


@require_GET
def table(request: HttpRequest, comparison_id: int) -> HttpResponse:
    comparison = get_object_or_404(Comparison.objects.exclude(table=b""), pk=comparison_id)
    return HttpResponse(
        bytes(comparison.table),
        content_type=XLSX_MIME,
        headers={"Content-Disposition": f'attachment; filename="{comparison.table_name}"'},
    )


def pages(site: PlatformAdminSite) -> Pages:
    return (
        ("emails/comparison/", partial(new_comparison, site=site), "workspace_email_comparison"),
        ("emails/<int:mail_id>/table/", write_table, "workspace_email_table"),
        ("emails/comparisons/<int:comparison_id>/", table, "workspace_email_comparison_table"),
    )
