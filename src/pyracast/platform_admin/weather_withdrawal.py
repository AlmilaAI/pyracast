from typing import TYPE_CHECKING, cast

from django import forms
from django.contrib import messages
from django.contrib.auth.models import User
from django.core.exceptions import ObjectDoesNotExist
from django.core.paginator import Paginator
from django.db import transaction
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import redirect
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy
from django.views.decorators.http import require_http_methods, require_safe

from pyracast.accounts.authorization import Platform
from pyracast.errors import DomainError
from pyracast.method_forecasts.retrospective import start_withdrawal_replacement
from pyracast.method_forecasts.weather_authority import lock_weather_operator
from pyracast.method_forecasts.weather_withdrawal import affected_estimates
from pyracast.method_forecasts.weather_withdrawal import observations as find_observations
from pyracast.orchestration.weather_withdrawal import preview_run_withdrawal, withdraw_hosted_run

if TYPE_CHECKING:
    from .site import PlatformAdminSite


class RunFilters(forms.Form):
    run_id = forms.IntegerField(required=False, min_value=1, label=gettext_lazy("Observation ID"))
    latitude = forms.FloatField(
        required=False, min_value=-90, max_value=90, label=gettext_lazy("Latitude")
    )
    longitude = forms.FloatField(
        required=False, min_value=-180, max_value=180, label=gettext_lazy("Longitude")
    )
    model = forms.CharField(max_length=30, required=False, label=gettext_lazy("Weather model"))
    kind = forms.ChoiceField(
        required=False,
        choices=(
            ("", "—"),
            ("single_run", "single_run"),
            ("fixed_24h", "fixed_24h"),
            ("fixed_48h", "fixed_48h"),
        ),
        label=gettext_lazy("Kind"),
    )
    status = forms.ChoiceField(
        required=False,
        choices=(
            ("", "—"),
            ("active", gettext_lazy("Active")),
            ("withdrawn", gettext_lazy("Withdrawn")),
            ("gap", gettext_lazy("Explicit gap")),
        ),
        label=gettext_lazy("Status"),
    )
    first = forms.DateField(
        required=False,
        label=gettext_lazy("First day"),
        widget=forms.DateInput(attrs={"type": "date"}),
    )
    last = forms.DateField(
        required=False,
        label=gettext_lazy("Last day"),
        widget=forms.DateInput(attrs={"type": "date"}),
    )


class Confirmation(forms.Form):
    preview_token = forms.CharField(widget=forms.HiddenInput)
    reason = forms.CharField(
        max_length=500,
        widget=forms.Textarea(attrs={"rows": 3}),
        label=gettext_lazy("Operational reason (no customer or plant names)"),
    )
    confirm = forms.BooleanField(
        label=gettext_lazy(
            "I have reviewed the affected forecasts and want to withdraw "
            "this observation from future use."
        )
    )


class Replacement(forms.Form):
    region_id = forms.IntegerField(min_value=1)
    expected_facts = forms.IntegerField(min_value=1)
    expected_capacity = forms.IntegerField(min_value=1)


STATES = {
    "repair_queued": gettext_lazy("Repair queued (one bounded attempt)"),
    "covered_by_other_version": gettext_lazy("Covered by another version"),
    "explicit_gap_fixed_lead": gettext_lazy("Explicit gap — fixed lead cannot be replaced"),
    "explicit_gap_archive_boundary": gettext_lazy("Explicit gap — outside archive range"),
    "repeat": gettext_lazy("Explicit gap — repeated withdrawn data"),
    "unavailable": gettext_lazy("Explicit gap — unavailable"),
    "explicit_gap_no_feed": gettext_lazy("Explicit gap — no active feed"),
}


@require_safe
@transaction.atomic
def observations(request: HttpRequest, *, site: PlatformAdminSite) -> HttpResponse:
    lock_weather_operator(Platform(cast(User, request.user)), timezone.now())
    form = RunFilters(request.GET)
    page = (
        Paginator(find_observations(**form.cleaned_data), 30).get_page(request.GET.get("page"))
        if form.is_valid()
        else None
    )
    recent = find_observations(
        run_id=None,
        latitude=None,
        longitude=None,
        model="",
        kind="",
        first=None,
        last=None,
        status="withdrawn",
    ).order_by("-withdrawal__withdrawn_at")[:5]
    return site.workspace_response(
        request,
        "settings",
        _("Weather observations"),
        {"filters": form, "page": page, "recent": recent},
        template="weather_runs",
    )


@require_http_methods(["GET", "POST"])
@transaction.atomic
def withdraw(request: HttpRequest, run_id: int, *, site: PlatformAdminSite) -> HttpResponse:
    now = timezone.now()
    actor = cast(User, request.user)
    access = Platform(actor)
    lock_weather_operator(access, now)
    status = 200
    try:
        if request.method == "POST":
            if request.POST.get("action") == "replace":
                replacement = Replacement(request.POST)
                if replacement.is_valid():
                    started = start_withdrawal_replacement(
                        actor, run_id, **replacement.cleaned_data, now=now
                    )
                    messages.success(
                        request, _("Past-day estimate replacement started for the listed days.")
                    )
                    path = reverse("admin:workspace_retrospective", args=(started.plant.region_id,))
                    return redirect(f"{path}?request={started.pk}")
            else:
                form = Confirmation(request.POST)
                if form.is_valid():
                    withdraw_hosted_run(
                        access,
                        run_id,
                        reason=form.cleaned_data["reason"],
                        preview_token=form.cleaned_data["preview_token"],
                        now=now,
                    )
                    messages.success(request, _("Weather observation withdrawn from future use."))
                    return redirect("admin:workspace_weather_withdraw", run_id=run_id)
            messages.error(request, _("Check the highlighted values and try again."))
            status = 400
    except DomainError as error:
        messages.error(
            request,
            " ".join(error.messages)
            if request.POST.get("action") == "replace"
            else _(
                "Affected forecasts or plant details changed after this preview opened. "
                "Review the updated list before confirming."
            ),
        )
        status = error.status
    except ObjectDoesNotExist as error:
        raise Http404 from error
    try:
        preview = preview_run_withdrawal(access, run_id, now=now)
    except ObjectDoesNotExist as error:
        raise Http404 from error
    title = (
        _("Withdraw weather observation") if preview.token else _("Withdrawn weather observation")
    )
    return site.workspace_response(
        request,
        "settings",
        title,
        {
            "preview": preview,
            "run": preview.run,
            "state": STATES[preview.state],
            "live": [r for r in preview.impacts if r.issue_origin == "live"],
            "past": affected_estimates(preview, now),
            "form": form
            if status == 400 and request.POST.get("action") != "replace"
            else Confirmation(initial={"preview_token": preview.token}),
        },
        template="weather_withdraw",
        status=status,
    )
