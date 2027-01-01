import re
from functools import partial
from typing import TYPE_CHECKING, cast
from urllib.parse import quote, urlencode

from django import forms
from django.conf import settings
from django.contrib.auth.models import User
from django.core.paginator import Paginator
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect
from django.template.context_processors import csp
from django.utils import timezone
from django.utils.translation import gettext as _
from django.views.decorators.debug import sensitive_variables
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from pyracast.accounts.authorization import Platform
from pyracast.epias import TIMEZONE
from pyracast.errors import DomainError, ErrorCode
from pyracast.outreach.customer_proof_render import render_customer_proof_html
from pyracast.outreach.models import OPEN_PROOF_STATUSES, ProofDeclineReason, ProofRequest
from pyracast.outreach.models import ProofRequestStatus as Status
from pyracast.outreach.offers import istanbul_day
from pyracast.outreach.pack_copy import format_tr_datetime
from pyracast.outreach.proof_lifecycle import proof_queue
from pyracast.outreach.proof_preview import (
    Selection,
    eligible_mappings,
    preview_customer_proof,
    public_names,
    suggested_selection,
)
from pyracast.outreach.proof_release import Action, close_request, review_request
from pyracast.platform_admin.outreach import SECTION, Pages
from pyracast.platform_admin.proof_request_forms import PeriodForm, VerificationForm

if TYPE_CHECKING:
    from pyracast.platform_admin.site import PlatformAdminSite


def _private(response: HttpResponse) -> HttpResponse:
    response["Cache-Control"] = "private, no-store"
    response["X-Robots-Tag"] = "noindex, nofollow"
    return response


def _choice_name(code: str, name: str | None) -> str:
    if not name:
        return ""
    escaped = re.escape(code)
    sep = r"[-\u2013\u2014\u00b7/]"
    cleaned = re.sub(
        rf"(?:\(\s*{escaped}\s*\)|(?:\s*{sep}\s*|\s+){escaped}(?![A-Za-z0-9])"
        rf"|(?<![A-Za-z0-9]){escaped}(?:\s*{sep}\s*|\s+)"
        rf"|(?<![A-Za-z0-9]){escaped}(?![A-Za-z0-9]))",
        " ",
        name,
        flags=re.IGNORECASE,
    )
    return " ".join(cleaned.split()).strip("-\u2013\u2014\u00b7/ ")


@require_GET
def queue(request: HttpRequest, *, site: PlatformAdminSite) -> HttpResponse:
    selected = request.GET.get("status", "")
    rows = (
        proof_queue(istanbul_day(timezone.now()))
        .defer("released_payload")
        .order_by("-needs_reply", "-submitted_at", "-pk")
    )
    if selected in Status.values:
        rows = rows.filter(status=selected)
    return _private(
        site.workspace_response(
            request,
            SECTION,
            _("Comparison requests"),
            {
                "page": Paginator(rows, 50).get_page(request.GET.get("page")),
                "states": Status.choices,
                "selected": selected,
            },
            template="proof_requests",
        )
    )


def _period(request: HttpRequest) -> Selection:
    form = PeriodForm(request.POST if request.method == "POST" else request.GET)
    if not form.is_valid():
        raise DomainError(ErrorCode.INVALID_REQUEST)
    return form.selection()


def _detail(
    request: HttpRequest,
    site: PlatformAdminSite,
    row: ProofRequest,
    *,
    error: DomainError | None = None,
    form: VerificationForm | None = None,
) -> HttpResponse:
    context: dict[str, object] = {
        "row": row,
        "open": row.status in OPEN_PROOF_STATUSES,
        "reasons": ProofDeclineReason.choices,
        "now": timezone.now(),
    }
    if not row.erased_at and row.status != Status.DECLINED:
        choices = eligible_mappings(row)
        names = public_names(choices)
        context.update(
            choices=[
                (choice, _choice_name(choice.eic, names.get(choice.eic))) for choice in choices
            ],
            form=form
            or VerificationForm(
                initial={
                    "verification_method": row.verification_method,
                    "verification_note": row.verification_note,
                }
            ),
        )
        try:
            selected = suggested_selection(row, choices)
            context["period"] = selected
            if (not error or error.code != ErrorCode.PROOF_REQUEST_CHANGED) and (
                "first_day" in request.POST or "first_day" in request.GET
            ):
                selected = _period(request)
            context["period"] = selected
            preview = preview_customer_proof(
                Platform(cast(User, request.user)), row, selected, names=names
            )
            nonce = csp(request)["csp_nonce"]
            html = render_customer_proof_html(preview.payload).replace(
                "<style>", f'<style nonce="{nonce}">', 1
            )
            context.update(preview=preview, html=html, reply=preview.reply(row.language))
        except DomainError as exc:
            error = error or exc
    if error:
        context.update(error=error.messages[0], code=error.code)
    return _private(
        site.workspace_response(
            request,
            SECTION,
            _("Comparison request"),
            context,
            status=error.status if error else 200,
            template="proof_request_detail",
        )
    )


@require_http_methods(["GET", "POST"])
def detail(request: HttpRequest, request_id: int, *, site: PlatformAdminSite) -> HttpResponse:
    return _detail(request, site, get_object_or_404(ProofRequest, pk=request_id))


@sensitive_variables()
def _delivery(
    request: HttpRequest, site: PlatformAdminSite, row: ProofRequest, raw_token: str
) -> HttpResponse:
    link = f"{settings.PYRACAST_PUBLIC_ORIGIN}/app/proof/#token={raw_token}"
    assert row.expires_at is not None  # noqa: S101 -- a released proof always expires.
    expiry = row.expires_at.astimezone(TIMEZONE)
    if row.language == "tr":
        subject = "Santral karşılaştırmanız"  # noqa: RUF001 -- Turkish copy.
        message = (
            "Santraliniz için hazırladığımız karşılaştırmayı aşağıdaki "  # noqa: RUF001 -- Turkish copy.
            "bağlantıdan inceleyebilirsiniz. "  # noqa: RUF001 -- Turkish copy.
            f"Bağlantı {format_tr_datetime(expiry)} tarihine kadar geçerlidir."  # noqa: RUF001 -- Turkish copy.
        )
    else:
        subject = "Your plant comparison"
        message = (
            "You can view the comparison for your plant at the link below. "
            "The comparison is in Turkish. "
            f"The link is valid until {expiry:%Y-%m-%d %H:%M} (Istanbul time)."
        )
    message = f"{message}\n\n{link}"
    query = urlencode({"subject": subject, "body": message}, quote_via=quote)
    return _private(
        site.workspace_response(
            request,
            SECTION,
            _("Comparison ready"),
            {
                "row": row,
                "link": link,
                "message": message,
                "mailto": f"mailto:{quote(row.requester_email, safe='@')}?{query}",
            },
            template="proof_delivery",
        )
    )


@require_POST
@sensitive_variables("delivery")
def change(
    request: HttpRequest, request_id: int, *, site: PlatformAdminSite, action: Action
) -> HttpResponse:
    row = get_object_or_404(ProofRequest, pk=request_id)
    access = Platform(cast(User, request.user))
    form = None
    try:
        try:
            revision = forms.IntegerField(min_value=1).clean(request.POST.get("expected_revision"))
        except forms.ValidationError as exc:
            raise DomainError(ErrorCode.INVALID_REQUEST) from exc
        if action in (Action.DECLINE, Action.REVOKE, Action.ERASE):
            close_request(access, row.pk, revision, action, request.POST.get("decline_reason", ""))
        else:
            form = VerificationForm(request.POST)
            if not form.is_valid():
                raise DomainError(ErrorCode.INVALID_REQUEST)
            delivery = review_request(
                access,
                row,
                revision,
                _period(request),
                action,
                authority=form.authority(),
                preview_digest=request.POST.get("preview_digest", ""),
                ttl_days=form.cleaned_data["ttl_days"] or 14,
            )
            if delivery:
                return _delivery(request, site, *delivery)
    except DomainError as exc:
        row.refresh_from_db()
        if exc.code == ErrorCode.PROOF_REQUEST_CHANGED:
            form = None
        return _detail(request, site, row, error=exc, form=form)
    return redirect("admin:workspace_proof_request", request_id)


def pages(site: PlatformAdminSite) -> Pages:
    base = "emails/proof-requests/"
    item = base + "<int:request_id>/"
    return (
        (base, partial(queue, site=site), "workspace_proof_requests"),
        (item, partial(detail, site=site), "workspace_proof_request"),
        *(
            (
                f"{item}{action}/",
                partial(change, site=site, action=action),
                f"workspace_proof_request_{action}",
            )
            for action in Action
        ),
    )
