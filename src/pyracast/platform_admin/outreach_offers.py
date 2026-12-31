"""The console pages of an offer: write it, send its reminder, record its answer."""

import uuid
from collections.abc import Callable, Sequence
from datetime import date, timedelta
from functools import partial
from typing import TYPE_CHECKING, Any

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.http import Http404, HttpRequest, HttpResponse, QueryDict
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.utils import timezone
from django.utils.http import content_disposition_header
from django.utils.translation import gettext as _
from django.views.decorators.csp import csp_override
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from pyracast.accounts.authorization import Platform
from pyracast.outreach import offer_letters, offer_operations, operations
from pyracast.outreach.forecast_delivery import ending_plants_to_choose_from
from pyracast.outreach.last_mail import on_trial
from pyracast.outreach.models import (
    TRANSMITTED,
    Offer,
    OfferState,
    OutreachFile,
    OutreachKind,
    OutreachStatus,
)
from pyracast.outreach.offer_document import VAT_RATE, lira
from pyracast.outreach.offer_operations import OfferAnswer, answer_of, plants_of
from pyracast.outreach.offers import istanbul_day
from pyracast.outreach.people import Addressee, Firm, addressees_of, firm_of, has_company_to
from pyracast.outreach.refusals import company_recipients
from pyracast.platform_admin import outreach as emails
from pyracast.platform_admin.forms import form_data, form_page, submitted
from pyracast.platform_admin.offer_rows import OfferRow, invoice_panel
from pyracast.platform_admin.outreach_invoice_forms import InvoiceForm, PaymentForm
from pyracast.platform_admin.outreach_offer_forms import (
    OfferAnswerForm,
    OfferConfirmationForm,
    OfferForm,
    OfferNoteForm,
)
from pyracast.platform_admin.outreach_shown import people_shown, seal_people

if TYPE_CHECKING:
    from pyracast.platform_admin.site import PlatformAdminSite

VALID_FOR = timedelta(days=30)
# The browser's own reader shows the file.
FILE_POLICY = {
    "default-src": ["'self'"],
    "style-src": ["'unsafe-inline'"],
    "object-src": ["'self'"],
    "frame-ancestors": ["'none'"],
}


def _year_end(starts_on: date) -> date:
    """The last day of twelve months from the given day; from 29 February it is 28 February."""
    return date(starts_on.year + 1, starts_on.month, 1) + timedelta(days=starts_on.day - 2)


def _period_after(valid_until: date, next_year: int) -> tuple[date, date]:
    """The next calendar year once it is near, else twelve months from the day after the offer."""
    starts_on = valid_until + timedelta(days=1)
    if starts_on >= date(next_year, 1, 1):
        return date(next_year, 1, 1), date(next_year, 12, 31)
    return starts_on, _year_end(starts_on)


def _initial(firm: Firm, today: date) -> dict[str, Any]:
    """Price and dates of the last offer to anyone, the names of the last one to this firm."""
    written = Offer.objects.select_related("mail").order_by("-pk")
    valid_until = today + VALID_FOR
    starts_on, ends_on = _period_after(valid_until, today.year + 1)
    initial: dict[str, Any] = {
        "submission": uuid.uuid4(),
        "starts_on": starts_on,
        "ends_on": ends_on,
        "valid_until": valid_until,
    }
    if last := written.first():
        initial["price"] = lira(last.net_price).removesuffix(" TL")
        if last.valid_until > today:
            initial |= {
                "starts_on": last.starts_on,
                "ends_on": last.ends_on,
                "valid_until": last.valid_until,
            }
    if before := written.filter(mail__in=firm.mails()).first():
        initial["legal_name"], initial["plant_name"] = before.legal_name, before.plant_name
        initial["plant"] = before.plant_id
    elif firm.tenant_id is not None:
        initial["plant"] = plants_of(firm.tenant_id).values_list("pk", flat=True).first()
    if (plant_id := initial.get("plant")) is not None and on_trial(plant_id):
        starts_on = initial["valid_until"] + timedelta(days=1)
        initial |= {"starts_on": starts_on, "ends_on": _year_end(starts_on)}
    return initial


def _page(
    request: HttpRequest,
    site: PlatformAdminSite,
    form: OfferForm,
    addressees: Sequence[Addressee],
    back: str,
    kinds: list[emails.KindChoice],
    *,
    people: str = "",
) -> HttpResponse:
    return form_page(
        site,
        request,
        "email_offer",
        _("What do we send?"),
        {
            "form": form,
            "written_to": emails._written_to(addressees),
            "people": people,
            "back": back,
            "kinds": kinds,
            "vat_rate": f"{VAT_RATE:f}",
        },
        section=emails.SECTION,
    )


@require_http_methods(["GET", "POST"])
def new_offer(request: HttpRequest, *, site: PlatformAdminSite) -> HttpResponse:
    try:
        everyone, left = emails._picked_addressees(request)
    except ValidationError as refusal:
        messages.error(request, " ".join(refusal.messages))
        return redirect("admin:workspace_email_people")
    whom = emails._first_step(request)
    firms = emails._firms_of(everyone)
    if len(firms) != 1 or not has_company_to(everyone):
        messages.error(request, _("An offer goes to one company. Choose one."))
        return redirect(whom)
    (firm,) = firms
    form = OfferForm(
        firm,
        form_data(request),
        sender=emails._sender(),
        initial=_initial(firm, timezone.localdate()),
    )

    def write() -> HttpResponse:
        submission = form.cleaned_data["submission"]
        going, left_then = people_shown(request.POST.get("people", ""), [firm])
        offer_operations.write_offer(emails._platform(request), submission, going, form.terms())
        emails.leave_out(request, submission, left_then)
        return redirect("admin:workspace_email_look", submission=submission)

    kinds = emails.kind_choices(request, everyone, OutreachKind.OFFER)
    return submitted(request, form, write) or _page(
        request, site, form, everyone, whom, kinds, people=seal_people(everyone, left)
    )


@require_http_methods(["GET", "POST"])
def edit_offer(
    request: HttpRequest, submission: uuid.UUID, *, site: PlatformAdminSite
) -> HttpResponse:
    offer = get_object_or_404(
        Offer.objects.select_related("mail").prefetch_related("mail__recipients__contact"),
        mail__submission=submission,
        mail__copy_of=None,
    )
    mail, firm = offer.mail, firm_of(offer.mail)
    if mail.status != OutreachStatus.DRAFT:
        return redirect("admin:workspace_email", mail_id=mail.pk)
    if mail.workspace_deleted:
        messages.error(request, _("This workspace was deleted. Delete the draft instead."))
        return redirect("admin:workspace_email_look", submission=submission)
    fields = ("plant", "plant_name", "legal_name", "starts_on", "ends_on", "valid_until")
    initial = {field: getattr(offer, field) for field in fields} | {
        "submission": submission,
        "price": lira(offer.net_price).removesuffix(" TL"),
        "opening": mail.message,
    }
    form = OfferForm(firm, form_data(request), sender=emails._sender(), initial=initial)

    def rewrite() -> HttpResponse:
        offer_operations.rewrite_offer(emails._platform(request), submission, form.terms())
        return redirect("admin:workspace_email_look", submission=submission)

    look = reverse("admin:workspace_email_look", args=(submission,))
    return submitted(request, form, rewrite) or _page(
        request, site, form, addressees_of(mail), look, []
    )


@csp_override(FILE_POLICY)
def _file(_request: HttpRequest, name: str, content: bytes) -> HttpResponse:
    disposition = content_disposition_header(as_attachment=False, filename=name)
    return HttpResponse(
        content, content_type="application/pdf", headers={"Content-Disposition": disposition}
    )


@require_GET
def draft_file(request: HttpRequest, submission: uuid.UUID) -> HttpResponse:
    kinds = (OutreachKind.OFFER, OutreachKind.REMINDER)
    mail = (
        operations.drafts(submission)
        .filter(kind__in=kinds)
        .prefetch_related("recipients__contact")
        .first()
    )
    if mail is None:
        raise Http404
    (file,) = operations.offer([mail], emails._sender(), timezone.now()).composed.files
    return _file(request, file.name, file.content)


@require_GET
def mail_file(request: HttpRequest, mail_id: int) -> HttpResponse:
    file = get_object_or_404(OutreachFile, mail_id=mail_id)
    return _file(request, file.name, bytes(file.content))


def _letter(offer: Offer) -> str:
    if offer.ended_on is not None:
        return ""
    if offer.state == OfferState.ACCEPTED:
        return offer_letters.confirmation(offer)
    talking = offer.state == OfferState.TALKING and offer.extended_until is not None
    if talking and offer.binds(istanbul_day(timezone.now())):
        return offer_letters.extension(offer)
    return ""


@require_http_methods(["GET", "POST"])
def offer_page(request: HttpRequest, mail_id: int, *, site: PlatformAdminSite) -> HttpResponse:
    offer = get_object_or_404(
        Offer.objects.select_related("mail", "reminder").prefetch_related(
            "mail__recipients__contact"
        ),
        mail_id=mail_id,
    )
    mail = offer.mail
    if mail.status not in TRANSMITTED:
        return redirect("admin:workspace_email", mail_id=mail.pk)
    note_only = request.POST.get("action") == "note"
    form = _answer_form(offer, None if note_only else form_data(request))
    note = OfferNoteForm(request.POST) if note_only else form

    def record_note() -> HttpResponse:
        operations.record_note(emails._platform(request), mail.pk, note.cleaned_data["note"])
        messages.success(request, _("Saved."))
        return redirect("admin:workspace_email_offer_answer", mail_id=mail.pk)

    def record() -> HttpResponse:
        offer_operations.record_answer(
            emails._platform(request),
            mail.pk,
            form.cleaned_data["revision"],
            form.recorded(),
            form.accepted(),
            form.cleaned_data["note"],
            form.cleaned_data["open_until"],
            form.ended(),
            refused_ids=form.refused_ids(),
            refused_by=form.refusal_source(),
            refused_at=form.cleaned_data["refused_at"],
        )
        messages.success(request, _("Saved."))
        return redirect("admin:workspace_email_offer_answer", mail_id=mail.pk)

    return submitted(request, note, record_note if note_only else record) or offer_response(
        request, site, offer, form=form, note=note
    )


def _answer_form(offer: Offer, data: QueryDict | None = None) -> OfferAnswerForm:
    initial = {field: getattr(offer, field) for field in OfferAnswerForm.EVIDENCE} | {
        "revision": offer.mail.revision,
        "answer": answer_of(offer),
        "open_until": offer.last_day,
        "ended_on": offer.ended_on,
        "end_asked_by": offer.end_asked_by,
        "note": offer.mail.note,
    }
    return OfferAnswerForm(
        data,
        promised=offer.extended_until,
        recipients=company_recipients(offer.mail),
        unrefused=emails.unrefused_company_recipients(offer.mail),
        initial=initial,
    )


def offer_response(
    request: HttpRequest,
    site: PlatformAdminSite,
    offer: Offer,
    *,
    form: OfferAnswerForm | None = None,
    note: OfferNoteForm | None = None,
    invoice: InvoiceForm | PaymentForm | None = None,
) -> HttpResponse:
    """The offer's page, with the form that was refused, if any."""
    mail, firm = offer.mail, firm_of(offer.mail)
    row = emails._rows([mail])[0]
    confirmation_to = [person for person in row.to if person.address not in row.refused]
    form = form or _answer_form(offer)
    return site.workspace_response(
        request,
        emails.SECTION,
        _("Offer %(number)s") % {"number": offer.number},
        {
            "row": row,
            "confirmation_to": confirmation_to,
            "acceptor_in_to": any(
                person.name == offer.accepted_by for person in confirmation_to if person.name
            ),
            "offer": OfferRow(offer, timezone.now()),
            "firm": firm,
            "firm_query": emails.firm_query(firm),
            "form": form,
            "note": note or form,
            "invoice": invoice_panel(offer, invoice),
            "refused": next(
                (sent for sent in (note, invoice) if sent is not None and sent.errors), None
            ),
            "answered": form.initial["answer"] != OfferAnswer.NONE
            or offer.state == OfferState.CLOSED,
            "file": mail.files.values_list("name", flat=True).first(),
            "letter": _letter(offer),
            "ending_plants": ending_plants_to_choose_from(offer),
        },
        status=400 if request.method == "POST" else 200,
        template="email_offer_answer",
    )


@require_POST
def reminder(request: HttpRequest, mail_id: int) -> HttpResponse:
    get_object_or_404(Offer, mail_id=mail_id)
    try:
        submission = offer_operations.write_reminder(emails._platform(request), mail_id)
    except ValidationError as refusal:
        messages.error(request, " ".join(refusal.messages))
        return redirect("admin:workspace_email_offer_answer", mail_id=mail_id)
    return redirect("admin:workspace_email_look", submission=submission)


def record_revision(
    request: HttpRequest, mail_id: int, operation: Callable[[Platform, int, int], None]
) -> HttpResponse:
    """A button that sends nothing but the revision of the page it stands on."""
    form = OfferConfirmationForm(request.POST)
    page = redirect("admin:workspace_email_offer_answer", mail_id=mail_id)

    def record() -> HttpResponse:
        operation(emails._platform(request), mail_id, form.cleaned_data["revision"])
        messages.success(request, _("Saved."))
        return page

    if response := submitted(request, form, record):
        return response
    messages.error(
        request, " ".join(str(error) for errors in form.errors.values() for error in errors)
    )
    return page


@require_POST
def confirmation(request: HttpRequest, mail_id: int) -> HttpResponse:
    get_object_or_404(Offer, mail_id=mail_id)
    return record_revision(request, mail_id, offer_operations.record_confirmation)


def pages(site: PlatformAdminSite) -> emails.Pages:
    draft = "emails/drafts/<uuid:submission>/"
    mail = "emails/<int:mail_id>/"
    return (
        ("emails/offer/", partial(new_offer, site=site), "workspace_email_offer"),
        (f"{draft}offer/", partial(edit_offer, site=site), "workspace_email_offer_edit"),
        (f"{draft}file/", draft_file, "workspace_email_draft_file"),
        (f"{mail}file/", mail_file, "workspace_email_file"),
        (f"{mail}offer/", partial(offer_page, site=site), "workspace_email_offer_answer"),
        (f"{mail}confirmation/", confirmation, "workspace_email_offer_confirmation"),
        (f"{mail}reminder/", reminder, "workspace_email_reminder"),
    )
