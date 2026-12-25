"""The buttons for the invoice of an accepted offer; they stand on the offer's own page."""

from functools import partial
from typing import TYPE_CHECKING

from django.contrib import messages
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST

from pyracast.outreach import invoice_operations
from pyracast.outreach.models import Offer, OfferState
from pyracast.platform_admin import outreach as emails
from pyracast.platform_admin.forms import submitted
from pyracast.platform_admin.outreach_invoice_forms import InvoiceForm, PaymentForm
from pyracast.platform_admin.outreach_offers import offer_response, record_revision

if TYPE_CHECKING:
    from pyracast.platform_admin.site import PlatformAdminSite


def _accepted(mail_id: int) -> Offer:
    offers = Offer.objects.select_related("mail", "reminder")
    return get_object_or_404(offers, mail_id=mail_id, state=OfferState.ACCEPTED)


def _saved(request: HttpRequest, mail_id: int) -> HttpResponse:
    messages.success(request, _("Saved."))
    return redirect("admin:workspace_email_offer_answer", mail_id=mail_id)


@require_POST
def invoice(request: HttpRequest, mail_id: int, *, site: PlatformAdminSite) -> HttpResponse:
    offer = _accepted(mail_id)
    form = InvoiceForm(request.POST, revision=offer.mail.revision)

    def write() -> HttpResponse:
        revision = form.cleaned_data["revision"]
        invoice_operations.write_invoice(emails._platform(request), mail_id, revision, form.facts())
        return _saved(request, mail_id)

    return submitted(request, form, write) or offer_response(request, site, offer, invoice=form)


@require_POST
def payment(request: HttpRequest, mail_id: int, *, site: PlatformAdminSite) -> HttpResponse:
    offer = _accepted(mail_id)
    form = PaymentForm(request.POST, revision=offer.mail.revision)

    def record() -> HttpResponse:
        revision = form.cleaned_data["revision"]
        invoice_operations.record_payment(
            emails._platform(request), mail_id, revision, form.payment()
        )
        return _saved(request, mail_id)

    return submitted(request, form, record) or offer_response(request, site, offer, invoice=form)


@require_POST
def cancellation(request: HttpRequest, mail_id: int) -> HttpResponse:
    _accepted(mail_id)
    return record_revision(request, mail_id, invoice_operations.cancel_invoice)


def pages(site: PlatformAdminSite) -> emails.Pages:
    invoice_of = "emails/<int:mail_id>/invoice/"
    return (
        (invoice_of, partial(invoice, site=site), "workspace_email_invoice"),
        (f"{invoice_of}payment/", partial(payment, site=site), "workspace_email_invoice_payment"),
        (f"{invoice_of}cancellation/", cancellation, "workspace_email_invoice_cancellation"),
    )
