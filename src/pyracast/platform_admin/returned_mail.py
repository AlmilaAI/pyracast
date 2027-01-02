"""Forecast emails that came back, recorded by hand from the returns in the mailbox."""

from collections.abc import Sequence
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING, Any, cast

from django import forms
from django.contrib import messages
from django.contrib.auth.models import User
from django.db.models import Prefetch, Q
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy
from django.views.decorators.http import require_http_methods, require_POST

from pyracast.accounts.authorization import Platform
from pyracast.accounts.models import Tenant, active_workspace
from pyracast.notifications.mail_returns import SentTo, close_as_mistake, record_return, sent_to
from pyracast.notifications.models import (
    UNREACHABLE_REASON_MAX_LENGTH,
    ReturnKind,
    UnreachableAddress,
    UnreachableState,
)
from pyracast.notifications.unreachable import ADMINISTRATOR_GONE
from pyracast.outreach.models import Contact
from pyracast.platform_admin.forms import submitted
from pyracast.platform_admin.outreach import SECTION, Pages

if TYPE_CHECKING:
    from django_stubs_ext import StrPromise

    from pyracast.platform_admin.site import PlatformAdminSite


class AddressForm(forms.Form):
    address = forms.EmailField(
        max_length=254, label=gettext_lazy("Which address does the return name?")
    )


class ReturnForm(forms.Form):
    address = forms.EmailField(max_length=254, widget=forms.HiddenInput)
    delivery = forms.TypedChoiceField(
        coerce=int, widget=forms.RadioSelect, label=gettext_lazy("Which email came back?")
    )
    kind = forms.ChoiceField(
        choices=ReturnKind.choices,
        widget=forms.RadioSelect,
        label=gettext_lazy("What does the receiving server say?"),
    )
    returned_on = forms.DateField(
        widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
        label=gettext_lazy("When did it come back?"),
    )
    # By hand nothing else stands between a forged return and a paused recipient.
    signature_checked = forms.BooleanField(
        label=gettext_lazy('"Show original" in the mailbox says that Google signed the return'),
        label_suffix="",
    )

    def __init__(self, *args: Any, sent: Sequence[SentTo], **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        field = cast(forms.TypedChoiceField, self.fields["delivery"])
        field.choices = [(row.delivery.pk, _sent_label(row)) for row in sent]


class MistakeForm(forms.Form):
    reason = forms.CharField(
        max_length=UNREACHABLE_REASON_MAX_LENGTH, label=gettext_lazy("Why was it a mistake?")
    )


STATES: dict[str, StrPromise] = {
    UnreachableState.TOLD: gettext_lazy("came back once, still receives"),
    UnreachableState.PAUSED: gettext_lazy("came back on two days, paused"),
    UnreachableState.DOMAIN: gettext_lazy("its whole domain came back, still receives"),
    UnreachableState.REFUSED: gettext_lazy("refused by the server, still receives"),
}


@dataclass(frozen=True)
class EntryRow:
    """`contact` whom to telephone where nobody of the workspace can be told."""

    entry: UnreachableAddress
    mistake: MistakeForm
    contact: str

    @property
    def state(self) -> StrPromise:
        return STATES[self.entry.state]


def _sent_label(row: SentTo) -> str:
    region = row.delivery.schedule.region
    moment = date_format(timezone.localtime(row.sent_at), "j F H:i")
    parts = [moment, region.name, region.tenant.name]
    if row.recorded:
        parts.append(_("recorded: %(kind)s") % {"kind": ReturnKind(row.recorded).label})
    return " · ".join(parts)


def _contact(tenant: Tenant) -> str:
    known = [
        ", ".join(filter(None, (contact.name, contact.address)))
        for contact in tenant.contact_set.all()
    ]
    if not known:
        return _("No email reaches the workspace administrator. We hold no other contact.")
    return _("No email reaches the workspace administrator. Contact: %(people)s") % {
        "people": "; ".join(known)
    }


def _page(
    request: HttpRequest,
    site: PlatformAdminSite,
    *,
    find: AddressForm | None = None,
    record: ReturnForm | None = None,
    failed_id: int | None = None,
    failed: MistakeForm | None = None,
) -> HttpResponse:
    entries = (
        UnreachableAddress.objects.filter(active_workspace("tenant__"), closed_at=None)
        .annotate(administrator_gone=Q(ADMINISTRATOR_GONE))
        .select_related("tenant")
        .prefetch_related(Prefetch("tenant__contact_set", Contact.objects.order_by("pk")))
    )
    return site.workspace_response(
        request,
        SECTION,
        _("Returned forecast emails"),
        {
            "find": find or AddressForm(),
            "record": record,
            "rows": [
                EntryRow(
                    entry,
                    failed if failed and entry.pk == failed_id else _mistake_form(entry.pk),
                    _contact(entry.tenant) if entry.administrator_gone else "",
                )
                for entry in entries.order_by("-returned_on", "-pk")
            ],
        },
        status=400 if any(form and form.errors for form in (find, record, failed)) else 200,
        template="returned_mail",
    )


def _mistake_form(entry_id: int) -> MistakeForm:
    return MistakeForm(auto_id=f"id_mistake_{entry_id}_%s")


@require_http_methods(["GET", "POST"])
def returned(request: HttpRequest, *, site: PlatformAdminSite) -> HttpResponse:
    """A POST looks the address up; no address ever stands in the page's own address."""
    if request.method == "GET":
        return _page(request, site)
    find = AddressForm(request.POST)
    if not find.is_valid():
        return _page(request, site, find=find)
    address = find.cleaned_data["address"]
    now = timezone.now()
    sent = sent_to(address, now)
    if not sent:
        find.add_error(
            "address", _("No forecast email of the last seven days went to this address.")
        )
        return _page(request, site, find=find)
    initial = {"address": address, "returned_on": timezone.localdate(now)}
    return _page(request, site, record=ReturnForm(initial=initial, sent=sent))


@require_POST
def record(request: HttpRequest, *, site: PlatformAdminSite) -> HttpResponse:
    now = timezone.now()
    form = ReturnForm(request.POST, sent=sent_to(request.POST.get("address", ""), now))

    def save() -> HttpResponse:
        data = form.cleaned_data
        record_return(
            Platform(cast(User, request.user)),
            data["delivery"],
            data["address"],
            kind=ReturnKind(data["kind"]),
            returned_on=data["returned_on"],
            now=now,
        )
        messages.success(request, _("Saved."))
        return redirect("admin:workspace_returned_mail")

    return submitted(request, form, save) or _page(request, site, record=form)


@require_POST
def mistake(request: HttpRequest, entry_id: int, *, site: PlatformAdminSite) -> HttpResponse:
    get_object_or_404(UnreachableAddress, pk=entry_id)
    form = MistakeForm(request.POST, auto_id=f"id_mistake_{entry_id}_%s")

    def take_back() -> HttpResponse:
        close_as_mistake(
            Platform(cast(User, request.user)),
            entry_id,
            form.cleaned_data["reason"],
            timezone.now(),
        )
        messages.success(request, _("The record was taken back."))
        return redirect("admin:workspace_returned_mail")

    if response := submitted(request, form, take_back):
        return response
    if refusals := form.non_field_errors():
        # Decided on meanwhile, so the list has no row left to show it at.
        messages.error(request, " ".join(map(str, refusals)))
        return redirect("admin:workspace_returned_mail")
    return _page(request, site, failed_id=entry_id, failed=form)


def pages(site: PlatformAdminSite) -> Pages:
    return (
        ("emails/returned/", partial(returned, site=site), "workspace_returned_mail"),
        ("emails/returned/new/", partial(record, site=site), "workspace_returned_mail_record"),
        (
            "emails/returned/<int:entry_id>/mistake/",
            partial(mistake, site=site),
            "workspace_returned_mail_mistake",
        ),
    )
