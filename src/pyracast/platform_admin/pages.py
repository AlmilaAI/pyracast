from typing import TYPE_CHECKING, Any, cast

from django.contrib import messages
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.http import HttpRequest, HttpResponse, HttpResponseBadRequest
from django.shortcuts import redirect
from django.urls import reverse
from django.utils import timezone
from django.utils.formats import number_format
from django.utils.translation import gettext as _
from django.views.decorators.http import require_http_methods, require_safe

from pyracast.accounts.authorization import Platform
from pyracast.accounts.support import has_live_support_visit
from pyracast.method_forecasts.archived_weather import archived_past_days
from pyracast.method_forecasts.weather_history_operations import (
    retry_weather_extension,
    retry_weather_feed,
    set_weather_history_limits,
)
from pyracast.method_forecasts.weather_history_progress import (
    attention_conditions,
    attention_context,
    history_budget,
    weather_count_split,
)
from pyracast.method_forecasts.weather_resumption import PASSING_STOPS, is_probing
from pyracast.notifications.operations import recipient_limit, set_recipient_limit
from pyracast.orchestration.delivery_health import check
from pyracast.plants.past_start import recorded_first_day
from pyracast.platform_admin.forms import (
    WeatherFeedRetryForm,
    WeatherHistorySettingsForm,
    WorkspaceSettingsForm,
    add_refusal,
    form_data,
)
from pyracast.platform_admin.health import presented_with_silent
from pyracast.platform_admin.operations_page import operations_context
from pyracast.platform_admin.plant_list import plant_list_context
from pyracast.platform_admin.recipient_limit import crowded_plants, newly_paused
from pyracast.platform_admin.weather_history import (
    HISTORY_ANCHOR,
    collected_sources,
    set_aside_rows,
    stopped_reason,
    weather_history_notices,
)
from pyracast.weather_centres.country_runs import archive_kept, older_runs

from .weather_account import ACTIONS, panel, save_account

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
        seen_by=request.GET.get("seen_by", ""),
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
        {
            **operations_context(request.GET.get("issue", "")[:80], request.GET),
            "can_change_market": not has_live_support_visit(cast(User, request.user).pk),
        },
    )


def _save_recipient_limit(request: HttpRequest, context: dict[str, Any]) -> HttpResponse | None:
    form = context["settings_form"]
    if not form.is_valid():
        return None
    paused = newly_paused(context["recipient_limit"], form.cleaned_data["max_recipients"])
    context["newly_paused"] = paused
    listed = set(request.POST.getlist("listed_plant"))
    unseen = any(str(plant.region_id) not in listed for plant in paused)
    if paused and (unseen or not form.cleaned_data["confirm_pause"]):
        # A tick belongs to the plants it was given for, never to a list the operator sees next.
        form.data = {**form.data.dict(), "confirm_pause": ""}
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
            data["calls_per_point_entry"],
            data["calls_per_point_repair_month"],
            data["calls_per_month"],
            expected=(
                data["expected_calls_per_point_entry"],
                data["expected_calls_per_point_repair_month"],
                data["expected_calls_per_month"],
            ),
        )
    except ValidationError as refusal:
        add_refusal(form, refusal)
        return None
    if change.changed:
        messages.success(
            request, _("Weather collection call limits saved."), extra_tags=HISTORY_ANCHOR
        )
    else:
        messages.info(
            request,
            _("The weather history call limits are already set to these values."),
            extra_tags=HISTORY_ANCHOR,
        )
    return redirect(reverse("admin:workspace_settings", fragment=HISTORY_ANCHOR))


def _retry_weather(request: HttpRequest) -> HttpResponse:
    form = WeatherFeedRetryForm(request.POST)
    if not form.is_valid():
        return HttpResponseBadRequest()
    access = Platform(cast(User, request.user))
    if request.POST.get("action") == "retry_weather_extension":
        changed = retry_weather_extension(access, now=timezone.now(), **form.cleaned_data)
        notice = _("Earlier weather history for this point will try again.")
    else:
        changed = retry_weather_feed(access, now=timezone.now(), **form.cleaned_data)
        notice = _("Weather collection for this point will try again.")
    if changed:
        messages.success(request, notice, extra_tags=HISTORY_ANCHOR)
    else:
        messages.info(request, _("Nothing to retry."), extra_tags=HISTORY_ANCHOR)
    return redirect(reverse("admin:workspace_settings", fragment=HISTORY_ANCHOR))


def settings_context(data: Any = None) -> dict[str, Any]:
    limit = recipient_limit()
    return {
        "recipient_limit": limit,
        "settings_form": WorkspaceSettingsForm(
            data, initial={"max_recipients": limit, "expected_max_recipients": limit}
        ),
    }


@require_http_methods(["GET", "POST"])
def settings(request: HttpRequest, *, site: PlatformAdminSite) -> HttpResponse:
    data = form_data(request)
    if data is not None and (action := data.get("action", "")) in ACTIONS:
        return save_account(request, action)
    if data is not None and data.get("action") in {
        "retry_weather_feed",
        "retry_weather_extension",
    }:
        return _retry_weather(request)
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
    now = timezone.now()
    budget = history_budget(now)
    issue = request.GET.get("issue", "")
    attention = attention_context(now, issue)
    context.update(attention)
    context["account"] = panel(now)
    points = list(context["weather_points"])
    for feed in points:
        if feed.stop_reason:
            feed.reason_label = stopped_reason(feed.stop_reason)
            feed.resumes = feed.stop_reason in PASSING_STOPS
        else:
            feed.trying_again = is_probing(feed, now)
    for item in context["extension_attention"]:
        if item["spend"].extension_stop_reason:
            item["reason"] = stopped_reason(item["spend"].extension_stop_reason)
            item["resumes"] = item["spend"].extension_stop_reason in PASSING_STOPS
    context["set_aside_rows"] = set_aside_rows(context.get("set_aside_spans", []))
    if issue in attention_conditions(now):
        split = weather_count_split({}, now)
        service_count = split.counts.get(issue, 0)
        if issue == "weather_history_stopped":
            service_count = max(0, service_count - split.closed_refusal_alert)
        count = len(points) + service_count
        silent = sum(point.silent for point in points) if check(issue).customers_only else 0
        context["health_filter"] = presented_with_silent(issue, count - silent, silent)
    if form is None:
        form = WeatherHistorySettingsForm(
            initial={
                "calls_per_point_entry": budget.calls_per_point_entry,
                "calls_per_point_repair_month": budget.calls_per_point_repair_month,
                "expected_calls_per_point_repair_month": budget.calls_per_point_repair_month,
                "calls_per_month": budget.calls_per_month,
                "expected_calls_per_point_entry": budget.calls_per_point_entry,
                "expected_calls_per_month": budget.calls_per_month,
            },
        )
    context.update(
        **weather_history_notices(request),
        weather_history_form=form,
        collected_sources=collected_sources(now),
        older_runs=older_runs(now),
        archived_runs=archive_kept(now),
        archived_past_days=archived_past_days(now),
        first_past_day=recorded_first_day(),
        weather_budget=budget,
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
