"""The first past day that is calculated, what another one would bring, and its changes."""

from datetime import date, datetime
from typing import TYPE_CHECKING, Any, cast

from django import forms
from django.contrib import messages
from django.contrib.auth.models import User
from django.db import transaction
from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy
from django.views.decorators.http import require_http_methods

from pyracast.accounts.support import has_live_support_visit
from pyracast.method_forecasts.past_start_preview import first_days_with_data, start_effect
from pyracast.method_forecasts.retrospective_progress import rounded_minutes
from pyracast.method_forecasts.weather_authority import lock_weather_operator
from pyracast.plants.models import PastDaysStart
from pyracast.plants.past_start import (
    INITIAL_FIRST_DAY,
    first_past_day,
    oldest_first_day,
    record_first_day,
)

from .health import WEATHER_SOURCE_LABELS
from .retrospective_labels import DAY_TAKES, duration_label

if TYPE_CHECKING:
    from .site import PlatformAdminSite


class FirstDayForm(forms.Form):
    first_day = forms.DateField(
        label=gettext_lazy("New first day"),
        widget=forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
    )
    # The newest change that the person saw, 0 for none.
    revision = forms.IntegerField(min_value=0, widget=forms.HiddenInput)

    def __init__(self, *args: Any, present: date, today: date, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.present, self.oldest, self.today = present, oldest_first_day(), today
        self.fields["first_day"].widget.attrs |= {
            "min": self.oldest.isoformat(),
            "max": today.isoformat(),
        }

    def clean_first_day(self) -> date:
        day: date = self.cleaned_data["first_day"]
        if not self.oldest <= day <= self.today:
            raise forms.ValidationError(
                _("Choose a day from %(first)s to today."),
                params={"first": date_format(self.oldest, "j F Y")},
            )
        if day == self.present:
            raise forms.ValidationError(_("This is already the first day."))
        return day


def _effect(first: date, present: date, now: datetime) -> dict[str, Any]:
    effect = start_effect(first, now)
    return {
        "first": first,
        "plants": effect.plants,
        "days": effect.days,
        "renewed": effect.renewed,
        "earlier": first < present,
        "duration": duration_label(rounded_minutes(DAY_TAKES * (effect.days + effect.renewed))),
    }


@transaction.atomic
def _saved(form: FirstDayForm, operator: User, now: datetime) -> bool:
    return record_first_day(
        lock_weather_operator(operator, now),
        form.cleaned_data["first_day"],
        expected=form.cleaned_data["revision"],
    )


@require_http_methods(["GET", "POST"])
def index(request: HttpRequest, *, site: PlatformAdminSite) -> HttpResponse:
    operator, now = cast(User, request.user), timezone.now()
    can_change = not has_live_support_visit(operator.pk)
    changes = list(PastDaysStart.objects.select_related("recorded_by").order_by("-pk"))
    present = changes[0].first_day if changes else INITIAL_FIRST_DAY
    revision = changes[0].pk if changes else 0
    asked = request.POST if request.method == "POST" else request.GET
    form = FirstDayForm(
        asked if "first_day" in asked or request.method == "POST" else None,
        initial={"first_day": present, "revision": revision},
        present=present,
        today=timezone.localdate(now),
    )
    if request.method == "POST" and form.is_valid():
        if _saved(form, operator, now):
            messages.success(request, _("First day saved."))
        else:
            messages.error(
                request, _("The first day was changed meanwhile. Review it and try again.")
            )
        return redirect("admin:workspace_past_days")
    review = None
    if can_change and request.method == "GET" and form.is_bound and form.is_valid():
        review = _effect(form.cleaned_data["first_day"], present, now)
    return site.workspace_response(
        request,
        "settings",
        _("Past days"),
        {
            "present": present,
            "calculated_from": first_past_day(present),
            "sources": [
                (WEATHER_SOURCE_LABELS[source], first)
                for source, first in first_days_with_data().items()
            ],
            "changes": changes,
            "revision": revision,
            "form": form if can_change else None,
            "review": review,
        },
        status=400 if request.method == "POST" else 200,
        template="past_days_start",
    )
