import time
from typing import TYPE_CHECKING, cast

from django.contrib import messages
from django.contrib.auth.models import User
from django.contrib.sessions.models import Session
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import redirect
from django.utils import timezone
from django.utils.translation import gettext as _
from django.views.decorators.http import require_http_methods, require_safe

from pyracast.accounts.authorization import Platform, lock_platform_operator
from pyracast.accounts.security import CONFIRMATION, has_mfa_evidence
from pyracast.accounts.sessions import expiry_reason
from pyracast.accounts.support import has_live_support_visit
from pyracast.method_forecasts.grid_cells import (
    GRID_FILTERS,
    DispositionOutcome,
    ReviewFilter,
    disposition_reason_choices,
    get_grid_change_detail,
    grid_review_summary,
    list_grid_changes,
    record_grid_change_disposition,
)

if TYPE_CHECKING:
    from .site import PlatformAdminSite


def _outside_visit(request: HttpRequest) -> bool:
    operator = lock_platform_operator(cast(User, request.user).pk)
    if not operator:
        raise PermissionDenied
    return not has_live_support_visit(operator.pk)


def _refused(request: HttpRequest, site: PlatformAdminSite) -> HttpResponse:
    return site.workspace_response(
        request,
        "operations",
        _("Weather grid changes"),
        {"refusal": _("End the active support visit before reviewing weather grid changes.")},
        template="weather_grid",
        status=403,
    )


def _number(raw: str) -> int:
    return int(raw) if raw.isascii() and raw.isdecimal() and len(raw) <= 19 else 0


@require_safe
@transaction.atomic
def index(request: HttpRequest, *, site: PlatformAdminSite) -> HttpResponse:
    if not _outside_visit(request):
        return _refused(request, site)
    status = request.GET.get("status", "open")
    if status not in ("open", "reviewed", "all"):
        status = "open"
    model = request.GET.get("model", "")[:30]
    mode = request.GET.get("mode", "")[:10]
    kind = request.GET.get("kind", "")[:20]
    page = list_grid_changes(
        status=cast(ReviewFilter, status),
        model=model,
        mode=mode,
        kind=kind,
        page=_number(request.GET.get("page", "")) or 1,
    )
    return site.workspace_response(
        request,
        "operations",
        _("Weather grid changes"),
        {
            "summary": grid_review_summary(),
            "page": page,
            "status": status,
            "filters": GRID_FILTERS,
            "model": model,
            "mode": mode,
            "kind": kind,
        },
        template="weather_grid",
    )


def _session_active(request: HttpRequest) -> bool:
    key = request.session.session_key
    return bool(
        key
        and Session.objects.select_for_update()
        .filter(session_key=key, expire_date__gt=timezone.now())
        .exists()
        and expiry_reason(request.session, time.time()) is None
        and has_mfa_evidence(request, within=CONFIRMATION)
    )


@require_http_methods(["GET", "HEAD", "POST"])
@transaction.atomic
def detail(request: HttpRequest, change_id: int, *, site: PlatformAdminSite) -> HttpResponse:
    status = 200
    error = ""
    if request.method == "POST":
        outcome = record_grid_change_disposition(
            Platform(cast(User, request.user)),
            change_id=change_id,
            expected_before_run_id=_number(request.POST.get("expected_before_run_id", "")),
            expected_after_run_id=_number(request.POST.get("expected_after_run_id", "")),
            reason=request.POST.get("reason", ""),
            session_active=lambda: _session_active(request),
            now=timezone.now(),
        )
        if outcome == DispositionOutcome.RECORDED:
            messages.success(request, _("Grid change review recorded."))
            return redirect("admin:workspace_weather_grid_change", change_id)
        if outcome == DispositionOutcome.SUPPORT_VISIT_ACTIVE:
            return _refused(request, site)
        if outcome == DispositionOutcome.NOT_FOUND:
            raise Http404
        if outcome == DispositionOutcome.INVALID_INPUT:
            status, error = 400, _("Select a review reason.")
        elif outcome == DispositionOutcome.CONFLICT:
            status, error = (
                409,
                _(
                    "This occurrence was already reviewed or its evidence "
                    "no longer matches the page."
                ),
            )
        else:
            raise PermissionDenied
    elif not _outside_visit(request):
        return _refused(request, site)
    record = get_grid_change_detail(
        change_id, plants_page=_number(request.GET.get("plants_page", "")) or 1
    )
    if not record:
        raise Http404
    return site.workspace_response(
        request,
        "operations",
        _("Weather grid review"),
        {
            "detail": record,
            "change": record.change,
            "reasons": disposition_reason_choices(),
            "error": error,
            "observations": (
                (_("Before"), record.change.before),
                (_("After"), record.change.after),
            ),
        },
        template="weather_grid_change",
        status=status,
    )
