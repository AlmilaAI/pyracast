from typing import TYPE_CHECKING, Any, cast

from django.contrib import messages
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect
from django.urls import reverse
from django.utils import timezone
from django.utils.formats import number_format
from django.utils.translation import gettext as _
from django.views.decorators.http import require_http_methods, require_safe

from pyracast.accounts.authorization import Platform
from pyracast.method_forecasts.weather_history_operations import set_weather_history_limits
from pyracast.method_forecasts.weather_history_progress import history_budget
from pyracast.notifications.operations import set_recipient_limit
from pyracast.platform_admin.forms import WeatherHistorySettingsForm, add_refusal, form_data
from pyracast.platform_admin.read_models import (
    operations_context,
    plant_list_context,
    settings_context,
)
from pyracast.platform_admin.recipient_limit import crowded_plants, newly_paused
from pyracast.platform_admin.weather_history import HISTORY_ANCHOR, weather_history_notices

if TYPE_CHECKING:
    from pyracast.platform_admin.site import PlatformAdminSite


@require_safe
def plants(request: HttpRequest, *, site: PlatformAdminSite) -> HttpResponse:
    context = plant_list_context(
        request.GET.get("q", "").strip()[:200],
        request.GET.get("status", ""),
        request.GET.get("page", "1"),
        request.GET.get("issue", "")[:80],
        location_change=request.GET.get("location_change", ""),
    )
    query = request.GET.copy()
    query.pop("page", None)
    context["pagination_query"] = query.urlencode()
    return site.workspace_response(request, "plants", _("Plants"), context)


@require_safe
def operations(request: HttpRequest, *, site: PlatformAdminSite) -> HttpResponse:
    return site.workspace_response(
        request,
        "operations",
        _("Operations"),
        operations_context(request.GET.get("issue", "")[:80], request.GET),
    )


def _save_recipient_limit(request: HttpRequest, context: dict[str, Any]) -> HttpResponse | None:
    form = context["settings_form"]
    if not form.is_valid():
        return None
    paused = newly_paused(context["recipient_limit"], form.cleaned_data["max_recipients"])
    context["newly_paused"] = paused
    if paused and not form.cleaned_data["confirm_pause"]:
        form.add_error(
            "confirm_pause",
            _(
                "This limit pauses the forecast email of the plants listed above. "
                "Confirm to save it."
            ),
        )
        return None
    try:
        change = set_recipient_limit(
            cast(User, request.user),
            form.cleaned_data["max_recipients"],
            expected=form.cleaned_data["expected_max_recipients"],
        )
    except ValidationError as refusal:
        form.add_error(None, refusal)
        return None
    if change.changed:
        messages.success(
            request,
            _("Recipient limit changed from %(previous)s to %(current)s.")
            % {"previous": change.previous, "current": change.current},
        )
    else:
        messages.info(
            request,
            _("The recipient limit is already %(limit)s.") % {"limit": change.current},
        )
    return redirect("admin:workspace_settings")


def _save_weather_limits(
    request: HttpRequest, form: WeatherHistorySettingsForm
) -> HttpResponse | None:
    if not form.is_valid():
        return None
    data = form.cleaned_data
    try:
        change = set_weather_history_limits(
            Platform(cast(User, request.user)),
            data["calls_per_load"],
            data["calls_per_month"],
            expected=(data["expected_calls_per_load"], data["expected_calls_per_month"]),
        )
    except ValidationError as refusal:
        add_refusal(form, refusal)
        return None
    if change.changed:
        messages.success(
            request, _("Weather history call limits saved."), extra_tags=HISTORY_ANCHOR
        )
    else:
        messages.info(
            request,
            _("The weather history call limits are already set to these values."),
            extra_tags=HISTORY_ANCHOR,
        )
    return redirect(reverse("admin:workspace_settings", fragment=HISTORY_ANCHOR))


@require_http_methods(["GET", "POST"])
def settings(request: HttpRequest, *, site: PlatformAdminSite) -> HttpResponse:
    data = form_data(request)
    saves_weather = data is not None and data.get("action") == "save_weather_history"
    form = WeatherHistorySettingsForm(data) if saves_weather else None
    if form is not None and (saved := _save_weather_limits(request, form)) is not None:
        return saved
    context = settings_context(None if saves_weather else data)
    if (
        data is not None
        and not saves_weather
        and (saved := _save_recipient_limit(request, context)) is not None
    ):
        return saved
    context["crowded_plants"] = crowded_plants(context["recipient_limit"])
    budget = history_budget(timezone.now())
    if form is None:
        form = WeatherHistorySettingsForm(
            initial={
                "calls_per_load": budget.calls_per_load,
                "calls_per_month": budget.calls_per_month,
                "expected_calls_per_load": budget.calls_per_load,
                "expected_calls_per_month": budget.calls_per_month,
            },
        )
    context.update(
        **weather_history_notices(request),
        weather_history_form=form,
        weather_calls_used=number_format(budget.calls_used, force_grouping=True),
        weather_month_limit=number_format(budget.calls_per_month, force_grouping=True),
    )
    return site.workspace_response(
        request,
        "settings",
        _("Settings"),
        context,
        status=400 if request.method == "POST" else 200,
    )
