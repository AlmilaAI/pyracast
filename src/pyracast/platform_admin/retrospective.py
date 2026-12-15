from collections.abc import Mapping
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import urlencode

from django import forms
from django.contrib import messages
from django.contrib.auth.models import User
from django.http import Http404, HttpRequest, HttpResponse, QueryDict
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import formats, timezone
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy, ngettext, pgettext_lazy
from django.views.decorators.http import require_http_methods, require_safe

from pyracast.background.retry_policy import RETROSPECTIVE_UNIT
from pyracast.db import read_snapshot
from pyracast.errors import DomainError, ErrorCode
from pyracast.method_forecasts import retrospective as selections
from pyracast.method_forecasts.models import RequestStatus, UnitOutcome
from pyracast.method_forecasts.retrospective import (
    Period,
    RetrospectivePage,
    Selection,
    start_retrospective,
)
from pyracast.method_forecasts.retrospective_progress import (
    RunSnapshot,
    RunState,
    rounded_minutes,
    run_snapshot,
)
from pyracast.platform_admin.forms import add_refusal, form_data
from pyracast.platform_admin.plant_names import first_plant_name
from pyracast.regions.models import Region

if TYPE_CHECKING:
    from pyracast.platform_admin.site import PlatformAdminSite

DATE_FORMAT = "j M Y"

REASONS = {
    "too_few_members": gettext_lazy("Too little weather data"),
    "missing_hours": gettext_lazy("Some hours could not be calculated"),
    "short_meter_history": gettext_lazy("Production history too short"),
    "short_analog_history": gettext_lazy("Too few similar past days"),
    "facts_incomplete": gettext_lazy("Plant details missing"),
    "no_configuration": gettext_lazy("No technical details"),
    "unsupported_mounting": gettext_lazy("Mounting type not supported"),
    "undeclared_array_direction": gettext_lazy("Array direction not declared"),
    "unsupported_export_limit": gettext_lazy("Export limit not supported"),
    "missing_inverter_capacity": gettext_lazy("Inverter capacity not known"),
    "unsupported_site_equipment": gettext_lazy("Storage or other generation on site not supported"),
    "delivery_protected": gettext_lazy("Used by a forecast email"),
    "superseded_inputs": gettext_lazy("Plant records changed"),
    "invalid_evidence": gettext_lazy("Stored outage records invalid"),
    "method_error": gettext_lazy("Calculation error"),
}
ROW_STATES = {
    "replaced": pgettext_lazy("calculation row", "Replaced"),
    "computed": gettext_lazy("Calculated"),
    "already_there": gettext_lazy("Already saved"),
    "not_computed": gettext_lazy("Not calculated"),
    "queued": gettext_lazy("Queued"),
    "calculating": gettext_lazy("Calculating"),
}
RUN_HEADINGS = {
    RunState.FINISHED: gettext_lazy("Finished"),
    RunState.CALCULATING: gettext_lazy("Calculating"),
    RunState.WAITING_APPROVAL: gettext_lazy("Waiting"),
    RunState.PAUSED: gettext_lazy("Paused"),
    RunState.QUEUED: gettext_lazy("Queued"),
    RunState.WAITING_RETRY: gettext_lazy("Waiting"),
    RunState.WAITING: gettext_lazy("Waiting"),
}
WAITING_LINES = {
    RunState.WAITING_APPROVAL: gettext_lazy("Waiting for plant approval."),
    RunState.PAUSED: gettext_lazy("Live work goes first. It then continues by itself."),
    RunState.QUEUED: gettext_lazy("Another plant's calculation is running."),
    RunState.WAITING_RETRY: gettext_lazy("Waiting to retry."),
}


class RetrospectiveForm(forms.Form):
    first_day = forms.DateField(
        label=gettext_lazy("First day"),
        widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
        input_formats=["%Y-%m-%d"],
    )
    last_day = forms.DateField(
        label=gettext_lazy("Last day"),
        widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
        input_formats=["%Y-%m-%d"],
    )
    expected_facts = forms.IntegerField(min_value=1, widget=forms.HiddenInput)
    expected_capacity = forms.IntegerField(min_value=1, widget=forms.HiddenInput)

    def __init__(
        self,
        data: QueryDict | None,
        *,
        period: Period,
        initial: Mapping[str, object] | None = None,
        preview: bool = False,
    ) -> None:
        super().__init__(data, initial=dict(initial or {}))
        self.period = period
        if preview:
            self.fields.pop("expected_facts")
            self.fields.pop("expected_capacity")
        attrs = {"min": period.first.isoformat(), "max": period.last.isoformat()}
        for name in ("first_day", "last_day"):
            self.fields[name].widget.attrs.update(attrs)

    def clean(self) -> dict[str, Any]:
        values = self.cleaned_data
        for name in ("first_day", "last_day"):
            day = values.get(name)
            if day is not None and not self.period.first <= day <= self.period.last:
                self.add_error(
                    name,
                    _("Choose a day between %(first)s and %(last)s.")
                    % {
                        "first": formats.date_format(self.period.first, DATE_FORMAT),
                        "last": formats.date_format(self.period.last, DATE_FORMAT),
                    },
                )
        first, last = values.get("first_day"), values.get("last_day")
        if first is not None and last is not None:
            if first > last:
                self.add_error("last_day", _("The last day must not be before the first day."))
            elif (last - first).days + 1 > selections.MAX_UNITS:
                self.add_error(
                    "last_day",
                    ngettext(
                        "Choose up to %(days)s day.",
                        "Choose up to %(days)s days.",
                        selections.MAX_UNITS,
                    )
                    % {"days": selections.MAX_UNITS},
                )
        return values


def _initial_day(query: QueryDict, name: str, period: Period, default: date) -> date:
    if name not in query:
        return default
    try:
        day = date.fromisoformat(query.get(name, ""))
    except ValueError:
        return period.last
    return day if period.first <= day <= period.last else period.last


def initial_choices(
    query: QueryDict, period: Period, default_days: tuple[date, date]
) -> dict[str, date]:
    first = _initial_day(query, "first_day", period, default_days[0])
    last = _initial_day(query, "last_day", period, default_days[1])
    if first > last:
        first = last = period.last
    return {"first_day": first, "last_day": last}


def _duration(minutes: int) -> str:
    hours, rest = divmod(minutes, 60)
    if not hours:
        return ngettext("%(count)s minute", "%(count)s minutes", rest) % {"count": rest}
    hours_label = ngettext("%(count)s hour", "%(count)s hours", hours) % {"count": hours}
    if not rest:
        return hours_label
    rest_label = ngettext("%(count)s minute", "%(count)s minutes", rest) % {"count": rest}
    return _("%(hours)s %(minutes)s") % {"hours": hours_label, "minutes": rest_label}


def _reason(code: str) -> str:
    if code == "attempts_exhausted":
        count = RETROSPECTIVE_UNIT.max_attempts
        return ngettext("Failed after %(count)s try", "Failed after %(count)s tries", count) % {
            "count": count
        }
    return str(REASONS[code])


def _run_line(snapshot: RunSnapshot) -> str:
    if (item := snapshot.activity) is None:
        return str(WAITING_LINES.get(snapshot.state, ""))
    line = (
        _("Now: %(day)s · %(clock)s")
        if snapshot.state == RunState.CALCULATING
        else _("Next: %(day)s · %(clock)s")
    )
    return line % {"day": formats.date_format(item.target_date, DATE_FORMAT), "clock": item.time}


def _number(query: QueryDict, name: str, default: int) -> int:
    try:
        return int(query.get(name, str(default)))
    except ValueError:
        return default


def _result(
    region_id: int, query: QueryDict, now: datetime, *, allow_results: bool
) -> RunSnapshot | None:
    request_id = _number(query, "request", 0) if "request" in query else None
    if request_id is not None and not 0 < request_id < 2**63:
        raise Http404
    result = run_snapshot(
        region_id,
        request_id,
        now=now,
        all_results=allow_results and query.get("all") == "1",
        reason=query.get("reason"),
        page=max(1, _number(query, "page", 1)),
    )
    if request_id is not None and result is None:
        raise Http404
    return result


def _page_url(region_id: int) -> str:
    return reverse("admin:workspace_retrospective", args=(region_id,))


def _run_url(path: str, request_id: int, *, reason: str | None, page: int | None = None) -> str:
    values: dict[str, int | str] = {"request": request_id}
    if reason:
        values["reason"] = reason
    if page is not None:
        values.update(all=1, page=page)
    return f"{path}?{urlencode(values)}"


def _progress_context(
    result: RunSnapshot | None, region_id: int, query: QueryDict
) -> dict[str, Any]:
    if result is None:
        return {}
    progress = result.progress
    page = result.pagination
    list_page = (
        page.number
        if page is not None
        else (max(1, _number(query, "page", 1)) if query.get("all") == "1" else None)
    )
    reason = query.get("reason")
    url = _page_url(region_id)
    fragment_url = reverse("admin:workspace_retrospective_progress", args=(region_id,))
    return {
        "progress": progress,
        "snapshot": result,
        "run_heading": RUN_HEADINGS[result.state],
        "activity": _run_line(result),
        "time_left": _duration(result.minutes_left) if result.minutes_left is not None else "",
        "elapsed": (
            _duration(
                max(1, int((progress.finished_at - progress.created_at).total_seconds() // 60))
            )
            if progress.finished_at is not None and progress.work_total
            else ""
        ),
        "progress_url": _run_url(fragment_url, progress.id, reason=reason, page=list_page),
        "all_results_url": _run_url(
            url, progress.id, reason=reason, page=1 if page is None else None
        ),
        "failures": [
            {
                "group": group,
                "label": _reason(group.reason),
                "more_url": _run_url(url, progress.id, reason=group.reason, page=list_page),
            }
            for group in result.failures
        ],
        "results": [
            {
                "day": row.target_date,
                "time": row.time,
                "status": ROW_STATES[row.state],
                "reason": _reason(row.reason) if row.reason else "",
            }
            for row in result.results
        ],
        "result_links": {
            "previous": _run_url(url, progress.id, reason=reason, page=page.number - 1)
            if page is not None and page.has_previous()
            else "",
            "next": _run_url(url, progress.id, reason=reason, page=page.number + 1)
            if page is not None and page.has_next()
            else "",
        },
    }


def _page_form(
    request: HttpRequest, overview: RetrospectivePage | None
) -> tuple[RetrospectiveForm | None, dict[str, str]]:
    if overview is None or (selection := overview.selection) is None or selection.period is None:
        return None, {}
    period = selection.period
    if overview.default_days is None:
        return None, {}
    days = initial_choices(request.GET, period, overview.default_days)
    initial = {
        **days,
        "expected_facts": overview.expected_facts,
        "expected_capacity": overview.expected_capacity,
    }
    data = form_data(request)
    form = RetrospectiveForm(data, period=period, initial=initial)
    if data is None:
        data = QueryDict(mutable=True)
        for name in ("first_day", "last_day"):
            data[name] = str(days[name])
    return form, _preview_context(RetrospectiveForm(data, period=period, preview=True), selection)


def _preview_context(form: RetrospectiveForm, selection: Selection) -> dict[str, str]:
    if not form.is_valid():
        return {"size_state": "invalid", "size_line": str(next(iter(form.errors.values()))[0])}
    values = form.cleaned_data
    size = selections.selection_preview(selection, values["first_day"], values["last_day"])
    if not size.to_calculate:
        return {"size_state": "saved", "size_line": _("All selected results are already saved.")}
    count = _("To calculate: %(count)s") % {"count": size.to_calculate}
    if size.saved:
        count += " " + _("(%(count)s already saved)") % {"count": size.saved}
    parts = [count]
    if size.refused_before:
        parts.append(_("%(count)s failed before") % {"count": size.refused_before})
    duration = _duration(rounded_minutes(timedelta(seconds=30 * size.to_calculate)))
    parts.append(_("about %(duration)s; live work can extend this.") % {"duration": duration})
    return {"size_state": "work", "size_line": " · ".join(parts)}


def _start(request: HttpRequest, region_id: int, form: RetrospectiveForm) -> HttpResponse:
    values = form.cleaned_data
    saved = start_retrospective(
        cast("User", request.user),
        region_id,
        values["first_day"],
        values["last_day"],
        form.period.times,
        expected_facts=values["expected_facts"],
        expected_capacity=values["expected_capacity"],
        now=timezone.now(),
    )
    if (
        saved.status == RequestStatus.FINISHED
        and not saved.units.exclude(outcome=UnitOutcome.ALREADY_THERE).exists()
    ):
        messages.info(request, _("The selected results are already saved."))
    return redirect(f"{_page_url(region_id)}?request={saved.pk}")


def _redirect_to_running_calculation(request: HttpRequest, region_id: int) -> HttpResponse:
    messages.info(request, _("A calculation is already running for this plant."))
    return redirect(_page_url(region_id))


def _whole_period(query: QueryDict, form: RetrospectiveForm) -> tuple[str, bool]:
    linked = query.copy()
    linked["first_day"] = str(form.period.first)
    linked["last_day"] = str(form.period.last)
    days = (form.period.last - form.period.first).days + 1
    same = all(str(form[name].value()) == linked[name] for name in ("first_day", "last_day"))
    visible = days <= selections.MAX_UNITS and not same
    return f"?{linked.urlencode()}", visible


def _conflicted_form(
    request: HttpRequest, form: RetrospectiveForm, refusal: DomainError
) -> RetrospectiveForm:
    if refusal.code == ErrorCode.CONFLICT:
        details = cast("Mapping[str, int]", refusal.details)
        data = request.POST.copy()
        data["expected_facts"] = str(details["expected_facts"])
        data["expected_capacity"] = str(details["expected_capacity"])
        form = RetrospectiveForm(data, period=form.period, initial=form.initial)
        form.add_error(None, _("Plant details changed. Check your selection."))
    else:
        add_refusal(form, refusal)
    return form


@require_http_methods(["GET", "POST"])
def retrospective(request: HttpRequest, region_id: int, *, site: PlatformAdminSite) -> HttpResponse:
    now = timezone.now()
    with read_snapshot():
        regions = Region.objects.active().select_related("tenant")
        region = get_object_or_404(
            regions.annotate(plant_name=first_plant_name("pk", "name")), pk=region_id
        )
        result = _result(region_id, request.GET, now, allow_results=True)
        shown = result.progress.id if result is not None else None
        overview = selections.retrospective_page(region_id, now, shown=shown)
        form, preview = _page_form(request, overview)

    open_id = overview.open_request_id if overview is not None else None
    status = 200
    if request.method == "POST":
        status = 400
        if open_id is not None:
            return _redirect_to_running_calculation(request, region_id)
        if form is None:
            return redirect(_page_url(region_id))
        if form.is_valid():
            try:
                return _start(request, region_id, form)
            except DomainError as refusal:
                if refusal.code == ErrorCode.PENDING_REQUEST_LIMIT:
                    return _redirect_to_running_calculation(request, region_id)
                if refusal.code == ErrorCode.NOT_FOUND:
                    raise Http404 from refusal
                form = _conflicted_form(request, form, refusal)
                status = refusal.status

    whole_url, show_whole = _whole_period(request.GET, form) if form is not None else ("", False)
    return site.workspace_response(
        request,
        "plants",
        _("Generation estimates for past days"),
        {
            **_progress_context(result, region_id, request.GET),
            **preview,
            "region": region,
            "period": overview.period if overview is not None else None,
            "form": form,
            "whole_period_url": whole_url,
            "show_whole_period": show_whole,
            "max_units": selections.MAX_UNITS,
            "open_request_id": open_id,
            "open_running_url": _page_url(region_id)
            if open_id is not None and open_id != shown
            else "",
            "other_calculations": overview.other_calculations if overview is not None else (),
        },
        status=status,
        template="retrospective",
    )


@require_safe
def retrospective_progress(request: HttpRequest, region_id: int) -> HttpResponse:
    with read_snapshot():
        get_object_or_404(Region.objects.active(), pk=region_id)
        result = _result(region_id, request.GET, timezone.now(), allow_results=False)
    return render(
        request,
        "admin/workspace/retrospective_progress.html",
        _progress_context(result, region_id, request.GET),
    )


@require_safe
def retrospective_preview(request: HttpRequest, region_id: int) -> HttpResponse:
    now = timezone.now()
    with read_snapshot():
        get_object_or_404(Region.objects.active(), pk=region_id)
        selection = selections.read_selection(selections.selection_plant(region_id), now)
        context: dict[str, Any] = {}
        if selection is not None and (period := selection.period) is not None:
            form = RetrospectiveForm(request.GET, period=period, preview=True)
            whole, show_whole = _whole_period(request.GET, form)
            context = {
                **_preview_context(form, selection),
                "period": period,
                "whole_period_url": _page_url(region_id) + whole,
                "show_whole_period": show_whole,
            }
    return render(request, "admin/workspace/retrospective_size.html", context)
