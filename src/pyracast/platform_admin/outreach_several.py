"""The console pages of mails that leave together, each with a text of its own."""

import uuid
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from functools import partial
from itertools import chain
from typing import TYPE_CHECKING, Self

from django.contrib import messages
from django.core import signing
from django.core.exceptions import ValidationError
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import redirect
from django.utils import translation
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy
from django.views.decorators.http import require_GET

from pyracast.outreach import operations
from pyracast.outreach.models import OutreachKind, OutreachMail, RecipientRole
from pyracast.outreach.operations import Letter
from pyracast.outreach.people import (
    Addressee,
    Firm,
    NotWritten,
    greeting_of_addressees,
)
from pyracast.outreach.several_firms import (
    PRESS_READING_TIME,
    FirmFigures,
    Span,
    figures_of_each,
    seen_of,
)
from pyracast.outreach.statement import span_name, verdict_text
from pyracast.platform_admin.outreach import (
    SECTION,
    Pages,
    _asked,
    _asked_firms,
    _drafts_or_result,
    _first_step,
    _picked_addressees,
    _platform,
    _preview,
    _rows,
    _same_people,
    _written_to,
    delete_drafts,
    edit_text,
    hints_of,
    kind_choices,
    leave_out,
    plant_field,
)
from pyracast.platform_admin.outreach_comparison_forms import (
    CLOSING_SENTENCES,
    Closing,
    ComparisonsForm,
    comparison_text,
)
from pyracast.platform_admin.outreach_shown import changed, no_longer_going, still_reachable

if TYPE_CHECKING:
    from pyracast.platform_admin.site import PlatformAdminSite

_SEAL = "emails: comparisons of several companies"
# In the session: for each choice the batch that a new one replaces.
_NEWEST = "emails_newest_comparisons"
_SPANS = {
    Span.MONTH: gettext_lazy("Last month"),
    Span.QUARTER: gettext_lazy("Last 3 months"),
    Span.LONGEST: gettext_lazy("Longest period"),
}


def _shown(figures: FirmFigures) -> dict[str, object]:
    period = figures.period
    return {
        "firm": figures.firm,
        "addressees": figures.addressees,
        "plant": figures.plant,
        "plants": figures.plants,
        "field": plant_field(figures.firm),
        "span": span_name(period.first, period.last) if period else "",
        "verdict": verdict_text(period) if period else "",
    }


def _letter(figures: FirmFigures, closing: str) -> Letter:
    compared, period = figures.compared, figures.period
    assert compared is not None  # noqa: S101 -- a sendable firm has figures.
    assert period is not None  # noqa: S101 -- follows from the figures.
    comparison = compared.freeze(period)
    with translation.override("tr"):
        span = span_name(period.first, period.last)
    subject, message = comparison_text(
        greeting_of_addressees(figures.addressees),
        compared.plant.name,
        span,
        to_a_user=figures.to_a_user,
    )
    return Letter(figures.firm, figures.addressees, subject, message, closing, comparison)


@dataclass(frozen=True)
class _GoingFirm:
    tenant_id: int
    plant_id: int
    # `[role, label]` for each person by key.
    people: dict[str, list[str]]


@dataclass(frozen=True)
class _Shown:
    """What the page said; its form brings it back signed, so the press answers for exactly this."""

    span: Span
    going: tuple[_GoingFirm, ...]
    seen: str
    left: tuple[NotWritten, ...]

    @classmethod
    def on_the_page(
        cls, span: Span, going: Sequence[FirmFigures], left: Sequence[NotWritten]
    ) -> Self:
        firms = tuple(
            _GoingFirm(
                figures.firm.tenant_id,
                figures.plant.pk,
                {
                    item.person.key: [item.role.value, item.person.label]
                    for item in figures.addressees
                },
            )
            for figures in going
            if figures.firm.tenant_id is not None and figures.plant is not None
        )
        return cls(span, firms, seen_of(going), tuple(left))

    def sealed(self) -> str:
        return signing.dumps(asdict(self), salt=_SEAL, compress=True)

    @classmethod
    def opened(cls, sealed: str) -> Self:
        page = signing.loads(sealed, salt=_SEAL)
        return cls(
            Span(page["span"]),
            tuple(_GoingFirm(**firm) for firm in page["going"]),
            page["seen"],
            tuple(NotWritten(**row) for row in page["left"]),
        )


def _read_again(request: HttpRequest, shown: _Shown) -> list[FirmFigures]:
    """Only what the page showed as going; refused when any of it would go otherwise now."""
    firms = {firm.tenant_id: firm for firm in _asked_firms(request)}
    chosen: dict[Firm, list[Addressee]] = {}
    plants: dict[Firm, str] = {}
    lost: list[NotWritten] = []
    for going in shown.going:
        if firm := firms.get(going.tenant_id):
            roles_and_labels = {
                key: (RecipientRole(role), label) for key, (role, label) in going.people.items()
            }
            chosen[firm], missing = still_reachable(firm, roles_and_labels)
            plants[firm] = str(going.plant_id)
            lost += missing
    each: list[FirmFigures] = []
    if not lost:
        each = figures_of_each(chosen, shown.span, plants, PRESS_READING_TIME)
        lost = [row for figures in each for row in figures.without_a_mail]
    if lost:
        raise no_longer_going(lost)
    if not each or seen_of(each) != shown.seen:
        raise changed()
    return each


def _write_comparisons(request: HttpRequest) -> uuid.UUID:
    try:
        shown = _Shown.opened(request.POST.get("seen", ""))
    except signing.BadSignature as refusal:
        raise changed() from refusal
    each = _read_again(request, shown)
    form = ComparisonsForm(request.POST, to_users={figures.to_a_user for figures in each})
    if not form.is_valid():
        raise ValidationError([*chain.from_iterable(form.errors.values())])
    data = form.cleaned_data
    closing = CLOSING_SENTENCES[Closing(data["closing"])]
    choice = _same_people(request)
    newest: dict[str, str] = request.session.get(_NEWEST, {})
    written = operations.write_letters(
        _platform(request),
        data["submission"],
        [_letter(figures, closing) for figures in each],
        kind=OutreachKind.COMPARISON,
        replaces=uuid.UUID(newest[choice]) if choice in newest else None,
    )
    newest = newest | {choice: str(written)}
    waiting = operations.still_waiting(newest.values())
    request.session[_NEWEST] = {key: batch for key, batch in newest.items() if batch in waiting}
    leave_out(request, written, shown.left)
    return written


def _press(request: HttpRequest) -> HttpResponse:
    """A refused press leads back to the page, which then reads every company anew."""
    try:
        written = _write_comparisons(request)
    except ValidationError as refusal:
        for message in refusal.messages:
            messages.error(request, message)
        return redirect(request.get_full_path())
    return redirect("admin:workspace_email_look", submission=written)


def new_comparisons(request: HttpRequest, *, site: PlatformAdminSite) -> HttpResponse:
    if request.method == "POST":
        return _press(request)
    everyone, refused = _picked_addressees(request)
    if not everyone:
        messages.error(request, _("Choose at least one person."))
        return redirect(_first_step(request))
    span = next((span for span in Span if span == request.GET.get("span")), Span.MONTH)
    chosen: dict[Firm, list[Addressee]] = {}
    for item in everyone:
        chosen.setdefault(item.person.firm, []).append(item)
    plants = {firm: request.GET.get(plant_field(firm), "") for firm in chosen}
    each = figures_of_each(chosen, span, plants)
    going = [figures for figures in each if figures.sendable]
    left = [*refused, *(row for figures in each for row in figures.without_a_mail)]
    readers = [item for figures in going for item in figures.addressees]
    form = ComparisonsForm(
        to_users={figures.to_a_user for figures in going},
        initial={
            "submission": uuid.uuid4(),
            "seen": _Shown.on_the_page(span, going, left).sealed(),
        },
    )
    return site.workspace_response(
        request,
        SECTION,
        _("What do we send?"),
        {
            "form": form,
            "written_to": _written_to(readers) if readers else "",
            "asked": _asked(request),
            "span": span,
            "spans": _SPANS.items(),
            "each": [_shown(figures) for figures in each],
            "sendable": [_shown(figures) for figures in going],
            "left": left,
            "mails": len(going),
            "back": _first_step(request),
            "kinds": kind_choices(request, everyone, OutreachKind.COMPARISON),
        },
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
