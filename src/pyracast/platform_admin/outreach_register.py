"""The console pages about who may be written to: a contact's card, İYS and the refusals."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from functools import partial
from typing import TYPE_CHECKING
from uuid import UUID

from django.contrib import messages
from django.core.paginator import Paginator
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.utils.translation import gettext as _
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from pyracast.outreach import operations
from pyracast.outreach.models import Contact, MailRefusal, RegisterEvent, RegisterEventKind
from pyracast.outreach.people import Firm
from pyracast.outreach.refusals import newest_in_register, refused_in_register
from pyracast.outreach.register import last_day_to_tell, may_follow
from pyracast.platform_admin import outreach as emails
from pyracast.platform_admin.forms import form_data, form_page, submitted
from pyracast.platform_admin.outreach_forms import (
    ContactCardForm,
    RefusalWithdrawalForm,
    RegisterEventForm,
    RegistrationForm,
)

if TYPE_CHECKING:
    from pyracast.platform_admin.site import PlatformAdminSite


def _firm_page(contact: Contact) -> str:
    tenant = contact.tenant
    firm = Firm(tenant.name, tenant.pk) if tenant else Firm(contact.firm_name)
    return f"{reverse('admin:workspace_email_firm')}?{emails.firm_query(firm)}"


def _look_page(draft: UUID) -> str:
    return reverse("admin:workspace_email_look", args=(draft,))


def _asked_draft(request: HttpRequest) -> UUID | None:
    """The draft whose page led here."""
    try:
        return UUID(request.GET.get("draft", ""))
    except ValueError:
        return None


@require_http_methods(["GET", "POST"])
def contact_page(request: HttpRequest, contact_id: int, *, site: PlatformAdminSite) -> HttpResponse:
    contact = get_object_or_404(Contact.objects.select_related("tenant"), pk=contact_id)
    draft = _asked_draft(request)
    back = _look_page(draft) if draft else _firm_page(contact)
    fields = ("name", "request", "requested_on", "source")
    form = ContactCardForm(
        form_data(request), initial={field: getattr(contact, field) for field in fields}
    )

    def save() -> HttpResponse:
        operations.save_contact(emails._platform(request), contact.pk, form.card())
        messages.success(request, _("Saved."))
        return redirect(back)

    return submitted(request, form, save) or form_page(
        site,
        request,
        "email_contact",
        contact.address,
        {"form": form, "back": back},
        section=emails.SECTION,
    )


@require_POST
def contact_deletion(request: HttpRequest, contact_id: int) -> HttpResponse:
    contact = get_object_or_404(Contact.objects.select_related("tenant"), pk=contact_id)
    emails._done(
        request,
        partial(operations.delete_contact, emails._platform(request), contact.pk),
        _("The person was deleted."),
    )
    return redirect(_firm_page(contact))


def _show_errors(request: HttpRequest, form: RegistrationForm | RegisterEventForm) -> None:
    messages.error(
        request, " ".join(str(error) for errors in form.errors.values() for error in errors)
    )


@require_POST
def registration(request: HttpRequest) -> HttpResponse:
    form = RegistrationForm(request.POST)
    page = redirect("admin:workspace_email_sender")

    def record() -> HttpResponse:
        operations.record_iys_registration(
            emails._platform(request), form.cleaned_data["registered_on"]
        )
        messages.success(request, _("Saved."))
        return page

    if response := submitted(request, form, record):
        return response
    _show_errors(request, form)
    return page


@require_POST
def register_event(request: HttpRequest) -> HttpResponse:
    form = RegisterEventForm(request.POST)

    def page() -> HttpResponse:
        draft = form.cleaned_data.get("draft")
        return redirect(_look_page(draft) if draft else "admin:workspace_email_refusals")

    def record() -> HttpResponse:
        data = form.cleaned_data
        operations.record_in_register(
            emails._platform(request),
            data["address"],
            RegisterEventKind(data["event"]),
            seen=data["seen"],
            note=data["note"],
        )
        messages.success(request, _("Saved."))
        return page()

    if response := submitted(request, form, record):
        return response
    _show_errors(request, form)
    return page()


@dataclass(frozen=True)
class RefusalRow:
    """One address that refused our mails, here, in İYS or in both."""

    address: str
    happened_at: datetime
    refusal: MailRefusal | None = None
    newest: RegisterEvent | None = None
    form: RefusalWithdrawalForm | None = None

    @property
    def standing(self) -> bool:
        return self.refusal is not None and self.refusal.withdrawn_at is None

    @property
    def refused_there(self) -> bool:
        return self.newest is not None and self.newest.refused

    @property
    def seen(self) -> int:
        return self.newest.pk if self.newest else 0

    @property
    def tell_by(self) -> date | None:
        waits = may_follow(RegisterEventKind.REFUSAL_TOLD, self.newest, refuses=self.standing)
        return last_day_to_tell(self.happened_at) if waits else None

    @property
    def withdrawal(self) -> RefusalWithdrawalForm:
        return self.form or RefusalWithdrawalForm(
            initial={"refused_at": self.happened_at.isoformat()}
        )


def _refusal_rows() -> list[RefusalRow]:
    told = [
        RefusalRow(refusal.recipient.address.lower(), refusal.refused_at, refusal)
        for refusal in MailRefusal.objects.select_related("recipient__mail").defer(
            "recipient__mail__text", "recipient__mail__html"
        )
    ]
    known = {row.address for row in told}
    there = [
        RefusalRow(event.address, event.happened_at)
        for event in refused_in_register()
        if event.address not in known
    ]
    return sorted([*told, *there], key=lambda row: row.happened_at, reverse=True)


def _with_register(
    rows: Sequence[RefusalRow], failed_id: int | None, failed: RefusalWithdrawalForm | None
) -> list[RefusalRow]:
    newest = {
        event.address: event
        for event in newest_in_register().filter(address__in=[row.address for row in rows])
    }
    return [
        RefusalRow(
            row.address,
            row.happened_at,
            row.refusal,
            newest.get(row.address),
            failed if row.refusal is not None and row.refusal.pk == failed_id else None,
        )
        for row in rows
    ]


def _refusals_response(
    request: HttpRequest,
    *,
    site: PlatformAdminSite,
    failed_id: int | None = None,
    failed: RefusalWithdrawalForm | None = None,
) -> HttpResponse:
    page = Paginator(_refusal_rows(), emails.PAGE_SIZE).get_page(request.GET.get("page"))
    return site.workspace_response(
        request,
        emails.SECTION,
        _("People who want no emails"),
        {"page_obj": page, "refusals": _with_register(list(page), failed_id, failed)},
        status=400 if failed else 200,
        template="email_refusals",
    )


@require_GET
def refusals(request: HttpRequest, *, site: PlatformAdminSite) -> HttpResponse:
    return _refusals_response(request, site=site)


@require_POST
def withdraw_refusal(
    request: HttpRequest, refusal_id: int, *, site: PlatformAdminSite
) -> HttpResponse:
    get_object_or_404(MailRefusal, pk=refusal_id)
    form = RefusalWithdrawalForm(request.POST)

    def withdraw() -> HttpResponse:
        operations.withdraw_refusal(
            emails._platform(request),
            refusal_id,
            form.cleaned_data["note"],
            refused_at=form.cleaned_data["refused_at"],
        )
        messages.success(request, _("The refusal was withdrawn."))
        return redirect("admin:workspace_email_refusals")

    if response := submitted(request, form, withdraw):
        return response
    return _refusals_response(request, site=site, failed_id=refusal_id, failed=form)


def pages(site: PlatformAdminSite) -> emails.Pages:
    contact = "emails/contacts/<int:contact_id>/"
    return (
        (contact, partial(contact_page, site=site), "workspace_email_contact"),
        (f"{contact}deletion/", contact_deletion, "workspace_email_contact_deletion"),
        ("emails/sender/register/", registration, "workspace_email_register"),
        ("emails/register/", register_event, "workspace_email_register_event"),
        ("emails/refusals/", partial(refusals, site=site), "workspace_email_refusals"),
        (
            "emails/refusals/<int:refusal_id>/withdraw/",
            partial(withdraw_refusal, site=site),
            "workspace_email_refusal_withdraw",
        ),
    )
