"""The console page of a plant's last mail day, and the trial for several plants of a company."""

from collections.abc import Callable
from datetime import date, datetime, timedelta
from functools import partial
from typing import TYPE_CHECKING, Any, cast

from django import forms
from django.contrib import messages
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy
from django.views.decorators.http import require_http_methods, require_POST

from pyracast.accounts.authorization import Platform
from pyracast.accounts.models import Tenant
from pyracast.outreach import last_mail_operations as operations
from pyracast.outreach.departure import last_day_from, may_be_last
from pyracast.outreach.last_mail import open_day
from pyracast.outreach.last_mail_letters import end_letter, trial_letter
from pyracast.outreach.last_mail_operations import LONGEST, TRIAL_LENGTH
from pyracast.outreach.models import NOTICE, LastMailDay
from pyracast.plants.capacity import local_day
from pyracast.plants.models import Plant
from pyracast.platform_admin.forms import submitted
from pyracast.platform_admin.outreach_offer_forms import day_field
from pyracast.regions.models import Region

if TYPE_CHECKING:
    from pyracast.platform_admin.site import PlatformAdminSite

MORE_TIME = timedelta(days=14)


class SeenDayForm(forms.Form):
    """`seen` is the last mail day the page showed."""

    seen = forms.DateField(required=False)


class LastMailDayForm(SeenDayForm):
    day = day_field(gettext_lazy("Last forecast email"))

    def __init__(self, data: Any = None, *, today: date, preset: date) -> None:
        super().__init__(data, initial={"day": last_day_from(min(preset, today + LONGEST))})
        first, last = today + NOTICE, today + LONGEST
        self.fields["day"].widget.attrs.update(min=first.isoformat(), max=last.isoformat())


class InboxForm(SeenDayForm):
    told = forms.DateField(required=False)
    inbox_checked = forms.BooleanField(label=gettext_lazy("I looked in the inbox today"))


def _day(day: date) -> str:
    return date_format(day, "j F l")


def trial_form(today: date, data: Any = None) -> LastMailDayForm:
    return LastMailDayForm(data, today=today, preset=today + TRIAL_LENGTH)


def _platform(request: HttpRequest) -> Platform:
    return Platform(cast(User, request.user))


def _say_the_day_taken(request: HttpRequest, asked: date, row: LastMailDay) -> None:
    if row.day == asked:
        return
    text = (
        _("Until %(day)s an offer may still be accepted. We took %(next)s.")
        if may_be_last(asked)
        else _(
            "%(day)s cannot be the last day: somebody must be here on the two days after it. We "
            "took %(next)s."
        )
    )
    messages.warning(request, text % {"day": _day(asked), "next": _day(row.day)})


def _give_trial(request: HttpRequest, region_id: int, data: dict[str, Any]) -> str:
    row = operations.give_trial(_platform(request), region_id, data["day"])
    _say_the_day_taken(request, data["day"], row)
    return _("The trial has started. Last forecast email: %(day)s.") % {"day": _day(row.day)}


def _give_more_time(request: HttpRequest, region_id: int, data: dict[str, Any]) -> str:
    row = operations.give_more_time(_platform(request), region_id, data["seen"], data["day"])
    _say_the_day_taken(request, data["day"], row)
    return _("Last forecast email: %(day)s.") % {"day": _day(row.day)}


def _tell(request: HttpRequest, region_id: int, data: dict[str, Any]) -> str:
    row = operations.tell(_platform(request), region_id, data["seen"], data["told"])
    return _("The forecast emails now say that the last one comes on %(day)s.") % {
        "day": _day(row.day)
    }


def _stop(request: HttpRequest, region_id: int, _data: dict[str, Any]) -> str:
    operations.stop_as_told(_platform(request), region_id)
    return _("The forecasts turn off at midnight.")


def _withdraw(request: HttpRequest, region_id: int, data: dict[str, Any]) -> str:
    operations.withdraw(_platform(request), region_id, data["seen"])
    return _("The last day fell away; the forecast emails go on.")


type _Step = Callable[[HttpRequest, int, dict[str, Any]], str]

_STEPS: dict[str, _Step] = {
    "give_trial": _give_trial,
    "give_more_time": _give_more_time,
    "tell": _tell,
    "stop": _stop,
    "withdraw": _withdraw,
}


def _forms(row: LastMailDay | None, today: date) -> dict[str, Callable[[Any], SeenDayForm]]:
    later = max(row.day if row else today, today + NOTICE) + MORE_TIME
    return {
        "give_trial": partial(trial_form, today),
        "give_more_time": partial(LastMailDayForm, today=today, preset=later),
        "tell": InboxForm,
        "stop": InboxForm,
        "withdraw": SeenDayForm,
    }


def _state(plant: Plant, row: LastMailDay | None, now: datetime) -> dict[str, Any]:
    region = plant.region
    refusal = operations.tell_refusal(region, now)
    told_day = operations.first_told_day(region, row, now)
    untold = row is None or row.told_on is None
    today = local_day(now, region.timezone)
    return {
        "trial_refusal": "" if row else operations.trial_refusal(region, plant, now),
        "tell_refusal": refusal,
        "told_day": told_day,
        "end_letter": end_letter(region, plant.name, told_day, now)
        if untold and not refusal
        else "",
        "trial_letter": trial_letter(region, plant, row.day, now)
        if row and row.trial and untold
        else "",
        "is_last_day": row is not None and not untold and row.day == today,
        "stop_refusal": operations.stop_refusal(region, row, now) if row else "",
    }


@require_http_methods(["GET", "POST"])
def last_mail_day(request: HttpRequest, region_id: int, *, site: PlatformAdminSite) -> HttpResponse:
    regions = Region.objects.active().select_related("tenant")
    region = get_object_or_404(regions, pk=region_id)
    plant = get_object_or_404(Plant, region=region)
    plant.region = region
    now = timezone.now()
    today = local_day(now, region.timezone)
    row = open_day(region)
    makers = _forms(row, today)
    action = request.POST.get("action", "")
    refused = makers[action](request.POST) if action in makers else None
    if refused is not None:

        def run() -> HttpResponse:
            messages.success(request, _STEPS[action](request, region.pk, refused.cleaned_data))
            return redirect("admin:workspace_plant_last_mail", region_id=region.pk)

        if done := submitted(request, refused, run):
            return done
    made = {name: make(None) for name, make in makers.items()}
    if refused is not None:
        made[action] = refused
    return site.workspace_response(
        request,
        "plants",
        _("Last forecast email"),
        {
            "plant": plant,
            "region": region,
            "last": row,
            "refused": refused,
            "forms": made,
            **_state(plant, row, now),
        },
        status=400 if request.method == "POST" else 200,
        template="last_mail_day",
    )


@require_POST
def trial_for_several(request: HttpRequest, tenant_id: int) -> HttpResponse:
    tenant = get_object_or_404(Tenant, pk=tenant_id, is_internal=False)
    form = trial_form(timezone.localdate(), request.POST)
    ticked = [int(value) for value in request.POST.getlist("trial") if value.isdecimal()]
    plants = Plant.objects.active().filter(region__tenant=tenant, region__in=ticked)
    if not form.is_valid() or not plants:
        messages.error(request, _("Choose at least one plant and a day."))
    else:
        for plant in plants.order_by("name", "pk"):
            try:
                said = _give_trial(request, plant.region_id, form.cleaned_data)
            except ValidationError as refusal:
                messages.error(request, f"{plant.name}: {' '.join(refusal.messages)}")
            else:
                messages.success(request, f"{plant.name}: {said}")
    return redirect("admin:workspace_tenant_mail", tenant_id=tenant.pk)
