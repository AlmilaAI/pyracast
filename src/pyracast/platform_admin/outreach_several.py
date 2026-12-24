"""The console pages of mails that leave together, each with a text of its own."""

import uuid
from functools import partial
from typing import TYPE_CHECKING

from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import redirect
from django.utils import translation
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy
from django.views.decorators.http import require_GET

from pyracast.errors import ConflictError, ErrorCode
from pyracast.outreach import operations
from pyracast.outreach.models import OutreachKind, OutreachMail
from pyracast.outreach.operations import Letter
from pyracast.outreach.people import Firm, greeting
from pyracast.outreach.several_firms import FirmFigures, Span, figures_of_each, seen_of
from pyracast.outreach.statement import span_name, verdict_text
from pyracast.platform_admin.forms import form_data, submitted
from pyracast.platform_admin.outreach import (
    SECTION,
    Pages,
    _asked,
    _chosen_people,
    _drafts_or_result,
    _first_step,
    _platform,
    _preview,
    _rows,
    _written_to,
    delete_drafts,
    edit_text,
    hints_of,
    kind_choices,
    leave_out,
)
from pyracast.platform_admin.outreach_comparison_forms import (
    CLOSING_SENTENCES,
    Closing,
    ComparisonsForm,
    comparison_text,
)

if TYPE_CHECKING:
    from pyracast.platform_admin.site import PlatformAdminSite

_SPANS = {
    Span.MONTH: gettext_lazy("Last month"),
    Span.QUARTER: gettext_lazy("Last 3 months"),
    Span.LONGEST: gettext_lazy("Longest period"),
}


def _plant_field(firm: Firm) -> str:
    return f"plant-{firm.tenant_id}"


def _letters(figures: FirmFigures, closing: str) -> list[Letter]:
    compared, period = figures.compared, figures.period
    assert compared is not None  # noqa: S101 -- a sendable firm has figures.
    assert period is not None  # noqa: S101 -- a sendable firm has figures.
    comparison = compared.freeze(period)
    with translation.override("tr"):
        span = span_name(period.first, period.last)
    letters = []
    for person in figures.people:
        subject, message = comparison_text(
            greeting(person.name, person.contact),
            compared.plant.name,
            span,
            to_a_user=figures.to_a_user,
        )
        letters.append(Letter(person, subject, message, closing, comparison))
    return letters


def _reason(figures: FirmFigures) -> str:
    return f"{figures.plant.name}: {figures.obstacle}" if figures.plant else figures.obstacle


def _shown(figures: FirmFigures) -> dict[str, object]:
    period = figures.period
    return {
        "firm": figures.firm,
        "people": figures.people,
        "plant": figures.plant,
        "plants": figures.plants,
        "field": _plant_field(figures.firm),
        "span": span_name(period.first, period.last) if period else "",
        "verdict": verdict_text(period) if period and not figures.obstacle else "",
        "reason": _reason(figures),
    }


def new_comparisons(request: HttpRequest, *, site: PlatformAdminSite) -> HttpResponse:
    chosen = _chosen_people(request)
    given = request.POST if request.method == "POST" else request.GET
    span = next((span for span in Span if span == given.get("span")), Span.MONTH)
    plants = {firm: given.get(_plant_field(firm), "") for firm in chosen}
    each = figures_of_each(chosen, span, plants)
    sendable = [figures for figures in each if not figures.obstacle]
    left = [figures for figures in each if figures.obstacle]
    mails = sum(len(figures.people) for figures in sendable)
    seen = seen_of(each)
    form = ComparisonsForm(
        form_data(request),
        to_users={figures.to_a_user for figures in sendable},
        initial={"submission": uuid.uuid4()},
    )

    def write() -> HttpResponse:
        data = form.cleaned_data
        if data["seen"] != seen or not sendable:
            raise ConflictError(
                ErrorCode.CONFLICT,
                _("The figures changed after you opened this page. Look at them again."),
            )
        closing = CLOSING_SENTENCES[Closing(data["closing"])]
        written = operations.write_letters(
            _platform(request),
            data["submission"],
            [letter for figures in sendable for letter in _letters(figures, closing)],
            kind=OutreachKind.COMPARISON,
        )
        leave_out(request, written, [(figures.firm.name, _reason(figures)) for figures in left])
        return redirect("admin:workspace_email_look", submission=written)

    if response := submitted(request, form, write):
        return response
    everyone = [person for people in chosen.values() for person in people]
    return site.workspace_response(
        request,
        SECTION,
        _("What do we send?"),
        {
            "form": form,
            "seen": seen,
            "written_to": _written_to(everyone),
            "asked": _asked(request),
            "span": span,
            "spans": _SPANS.items(),
            "each": [_shown(figures) for figures in each],
            "sendable": [_shown(figures) for figures in sendable],
            "left": [_shown(figures) for figures in left],
            "mails": mails,
            "back": _first_step(request),
            "kinds": kind_choices(request, everyone, OutreachKind.COMPARISON),
        },
        status=400 if request.method == "POST" else 200,
        template="email_comparisons",
    )


def _one_of(submission: uuid.UUID, mail_id: int) -> OutreachMail | HttpResponse:
    waiting = _drafts_or_result(submission)
    if isinstance(waiting, HttpResponse):
        return waiting
    mail = next((mail for mail in waiting if mail.pk == mail_id), None)
    if mail is None or not operations.texts_differ(waiting):
        return redirect("admin:workspace_email_look", submission=submission)
    return mail


@require_GET
def draft(
    request: HttpRequest, submission: uuid.UUID, mail_id: int, *, site: PlatformAdminSite
) -> HttpResponse:
    mail = _one_of(submission, mail_id)
    if isinstance(mail, HttpResponse):
        return mail
    return site.workspace_response(
        request,
        SECTION,
        mail.subject,
        {"row": _rows([mail])[0], "submission": submission, "hints": hints_of(mail)},
        template="email_draft",
    )


@require_GET
def draft_preview(request: HttpRequest, submission: uuid.UUID, mail_id: int) -> HttpResponse:
    """Records that the operator opened this mail: here he gets exactly its text."""
    composed = operations.open_draft(_platform(request), submission, mail_id)
    if composed is None:
        raise Http404
    return _preview(request, composed.html)


def pages(site: PlatformAdminSite) -> Pages:
    one = "emails/drafts/<uuid:submission>/<int:mail_id>/"
    return (
        (one, partial(draft, site=site), "workspace_email_draft"),
        (f"{one}preview/", draft_preview, "workspace_email_one_preview"),
        (f"{one}text/", partial(edit_text, site=site), "workspace_email_one_edit"),
        (f"{one}deletion/", delete_drafts, "workspace_email_one_deletion"),
    )
