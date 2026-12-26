from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any, cast

from django import forms
from django.contrib import messages
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy

from pyracast.accounts.authorization import Platform
from pyracast.method_forecasts.weather_accounts import (
    AccountStep,
    record_weather_opening_balance,
    resolve_weather_incident,
    set_paid_weather_in_use,
    set_weather_unverified_exposure,
    update_weather_terms,
    weather_account,
)

from .weather_history import HISTORY_ANCHOR, PAID_WEATHER_ANCHOR

if TYPE_CHECKING:
    from django_stubs_ext import StrOrPromise

REFERENCE = gettext_lazy("Reference (invoice, ticket or release ID)")
EVIDENCE_DATE = gettext_lazy("Evidence date (UTC)")
KINDS = {
    "quota_exceeded": gettext_lazy("Weather account quota reached"),
    "authentication_failed": gettext_lazy("Weather credential rejected"),
    "unknown_denial": gettext_lazy("Weather access refused (cause unconfirmed)"),
    "pricing_underestimated": gettext_lazy("Reported request weight exceeded configured estimate"),
    "point_model_refused": gettext_lazy("Weather request refused at this point"),
    "endpoint_refused": gettext_lazy("Weather endpoint refused requests"),
    "contract_refused": gettext_lazy("Weather endpoint refused requests"),
}
PROOFS = {
    "quota_renewal": gettext_lazy("Verified billing period renewal"),
    "capacity_available": gettext_lazy("Verified additional capacity"),
    "credential_rotated": gettext_lazy("Verified rotated credential deployed"),
    "provider_reactivated": gettext_lazy("Provider confirmed credential reinstated"),
    "provider_clarification": gettext_lazy("Provider clarification and remedy confirmed"),
    "pricing_updated": gettext_lazy("Updated verified weight rules"),
    "endpoint_fixed": gettext_lazy("Request contract or endpoint fixed"),
}
STEPS = {
    AccountStep.MISSING_PAID_KEY: gettext_lazy(
        "Add the paid weather service key or switch the paid service off."
    ),
    AccountStep.FINISH_KEY_CHANGE: gettext_lazy("Finish the change of the weather key."),
    AccountStep.RESTORE_ACCESS: gettext_lazy(
        "Check the payment or the key. The paid access returns by itself once the service "
        "accepts the same key."
    ),
    AccountStep.RESOLVE_INCIDENT: gettext_lazy("Resolve the open incident below."),
}
FREE_RESTORE = gettext_lazy(
    "Check the free host access. It returns by itself once the service accepts a request again."
)
WINDOWS = {
    "minute": gettext_lazy("Last minute"),
    "hour": gettext_lazy("Last hour"),
    "day": gettext_lazy("Last 24 hours"),
}
CHOICES = {
    "quota_exceeded": ("quota_renewal", "capacity_available"),
    "authentication_failed": ("credential_rotated", "provider_reactivated"),
    "unknown_denial": ("provider_clarification",),
    "pricing_underestimated": ("pricing_updated",),
}


class Statement(forms.Form):
    expected_revision = forms.IntegerField(widget=forms.HiddenInput)
    reference = forms.CharField(max_length=200, label=REFERENCE)


class Exposure(Statement):
    unverified_opening_weight = forms.DecimalField(
        label=gettext_lazy("Unverified prior exposure buffer (weight)"),
        min_value=Decimal(0),
        max_digits=16,
        decimal_places=4,
        required=False,
        help_text=gettext_lazy(
            "Leave blank to pause history and diagnostics while usage is unverified."
        ),
    )


class UtcDateTimeField(forms.DateTimeField):
    def prepare_value(self, value: Any) -> Any:
        with timezone.override(UTC):
            return super().prepare_value(value)

    def to_python(self, value: Any) -> datetime | None:
        with timezone.override(UTC):
            return super().to_python(value)


def instant(label: StrOrPromise) -> forms.DateTimeField:
    return UtcDateTimeField(
        label=label,
        widget=forms.DateTimeInput(
            attrs={"type": "datetime-local", "step": "1"}, format="%Y-%m-%dT%H:%M:%S"
        ),
    )


class Opening(Statement):
    starts_at = instant(gettext_lazy("Period start (UTC)"))
    ends_at = instant(gettext_lazy("Period end (UTC)"))
    opening_calls = forms.IntegerField(
        min_value=0, max_value=2147483647, label=gettext_lazy("Opening calls")
    )
    opening_weight = forms.DecimalField(
        min_value=Decimal(0),
        decimal_places=4,
        max_digits=16,
        label=gettext_lazy("Opening weight excluding recorded usage"),
    )
    opening_lag_buffer = forms.DecimalField(
        min_value=Decimal(0),
        max_digits=16,
        decimal_places=4,
        label=gettext_lazy("Reporting delay buffer"),
    )
    opening_evidence_at = instant(EVIDENCE_DATE)


class Terms(forms.Form):
    expected_version = forms.IntegerField(widget=forms.HiddenInput)
    monthly_allowance = forms.DecimalField(
        label=gettext_lazy("Monthly allowance"),
        min_value=Decimal(0),
        decimal_places=4,
        max_digits=16,
    )
    reset_day = forms.IntegerField(
        min_value=1, max_value=31, label=gettext_lazy("Reset day of month")
    )
    reset_hour_utc = forms.IntegerField(
        min_value=0, max_value=23, label=gettext_lazy("Reset hour (UTC)")
    )
    max_processing_slots = forms.IntegerField(
        min_value=1, max_value=32767, label=gettext_lazy("Processing slots")
    )
    max_pending_queue = forms.IntegerField(
        min_value=1, max_value=32767, label=gettext_lazy("Pending request limit")
    )
    weight_rules = forms.JSONField(
        label=gettext_lazy("Request weights"),
        widget=forms.Textarea(attrs={"rows": 4}),
        help_text=gettext_lazy(
            "Use base_variables and base_hours for the formula and forecast, "
            "previous_runs, single_runs, metadata or satellite for minimum weights."
        ),
    )
    reference = forms.CharField(max_length=200, label=REFERENCE)


class Resolution(forms.Form):
    incident_id = forms.IntegerField(widget=forms.HiddenInput, max_value=2**63 - 1)
    expected_generation = forms.IntegerField(widget=forms.HiddenInput)
    evidence_kind = forms.ChoiceField(
        choices=list(PROOFS.items()),
        label=gettext_lazy("Verification evidence"),
        widget=forms.RadioSelect,
    )
    evidence_at = instant(EVIDENCE_DATE)
    evidence_reference = forms.CharField(max_length=200, label=REFERENCE)
    remedy_note = forms.CharField(
        label=gettext_lazy("Confirmed cause and remedy"), required=False, max_length=300
    )


class PaidRoadSwitch(forms.Form):
    expected_revision = forms.IntegerField(widget=forms.HiddenInput)
    in_use = forms.BooleanField(required=False, widget=forms.HiddenInput)


ACTIONS: dict[str, tuple[type[forms.Form], Callable[..., bool | None]]] = {
    "set_paid_weather_road": (PaidRoadSwitch, set_paid_weather_in_use),
    "save_weather_terms": (Terms, update_weather_terms),
    "save_weather_opening": (Opening, record_weather_opening_balance),
    "save_weather_unverified_exposure": (Exposure, set_weather_unverified_exposure),
    "resolve_weather_incident": (Resolution, resolve_weather_incident),
}


def save_account(request: HttpRequest, action: str) -> HttpResponse:
    anchor = PAID_WEATHER_ANCHOR if action == "set_paid_weather_road" else HISTORY_ANCHOR
    form_type, operation = ACTIONS[action]
    form = form_type(request.POST)
    if form.is_valid():
        try:
            changed = operation(Platform(cast(User, request.user)), **form.cleaned_data)
        except ValidationError as error:
            notice = error.messages[0]
        else:
            if changed is False:
                notice = _(
                    "This incident has already changed. Reload Settings to "
                    "review current incidents."
                )
            else:
                if action == "resolve_weather_incident":
                    text = _("Weather incident #%(generation)s resolved.") % {
                        "generation": form.cleaned_data["expected_generation"]
                    }
                elif action == "set_paid_weather_road":
                    text = (
                        _("Paid weather service switched on.")
                        if form.cleaned_data["in_use"]
                        else _("Paid weather service switched off.")
                    )
                else:
                    text = _("Weather account updated.")
                messages.success(request, text, extra_tags=anchor)
                return redirect(reverse("admin:workspace_settings", fragment=anchor))
    else:
        notice = _("Check the weather account fields and try again.")
    messages.error(request, notice, extra_tags=anchor)
    return redirect(reverse("admin:workspace_settings", fragment=anchor))


def panel(now: datetime) -> dict[str, Any]:
    data: dict[str, Any] = weather_account(now)
    terms = data["terms"]
    revision = {"expected_revision": data["revision"]}
    data["switch_form"] = PaidRoadSwitch(
        auto_id="paid_road_%s",
        initial=revision | {"in_use": not data["paid_in_use"]},
    )
    data["free_windows"] = [row | {"label": WINDOWS[row["window"]]} for row in data["free_windows"]]
    data["forms"] = (
        [
            (
                "save_weather_terms",
                _("Update verified provider terms"),
                _("Save verified terms"),
                Terms(
                    auto_id="terms_%s",
                    initial={
                        "expected_version": terms.version,
                        "monthly_allowance": terms.monthly_allowance,
                        "reset_day": terms.reset_day,
                        "reset_hour_utc": terms.reset_hour_utc,
                        "max_processing_slots": terms.max_processing_slots,
                        "max_pending_queue": terms.max_pending_queue,
                        "weight_rules": {
                            "base_variables": 10,
                            "base_hours": 336,
                            **terms.weight_rules,
                        },
                    },
                ),
            ),
            (
                "save_weather_opening",
                _("Record opening balance statement"),
                _("Save opening balance"),
                Opening(auto_id="opening_%s", initial=revision),
            ),
            (
                "save_weather_unverified_exposure",
                _("Unverified prior exposure buffer (weight)"),
                _("Save unverified buffer"),
                Exposure(
                    auto_id="exposure_%s",
                    initial=revision | {"unverified_opening_weight": data["buffer"]},
                ),
            ),
        ]
        if data["paid_in_use"]
        else []
    )
    resolutions = []
    for incident in data["incidents"]:
        form = Resolution(
            auto_id=f"incident_{incident.pk}_%s",
            initial={"incident_id": incident.pk, "expected_generation": incident.generation},
        )
        field = cast(forms.ChoiceField, form.fields["evidence_kind"])
        field.choices = [
            (key, PROOFS[key]) for key in CHOICES.get(incident.kind, ("endpoint_fixed",))
        ]
        if incident.kind != "unknown_denial":
            del form.fields["remedy_note"]
        resolutions.append((incident, KINDS[incident.kind], form))
    data["resolutions"] = resolutions
    step = data["next_step"]
    data["to_do"] = (
        FREE_RESTORE
        if step == AccountStep.RESTORE_ACCESS and not data["paid_in_use"]
        else STEPS.get(step, "")
    )
    return data
