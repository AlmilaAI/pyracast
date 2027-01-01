from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from django import forms
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator
from django.http import HttpRequest, HttpResponse, QueryDict
from django.template.response import TemplateResponse
from django.utils.translation import gettext_lazy, pgettext_lazy

from pyracast.accounts.inputs import SecondFactorReauthenticateInput
from pyracast.eic import EicRefusal, RefusedEic, check_eic, normalize_eic
from pyracast.epias import MAX_MARKET_ID
from pyracast.errors import DomainError, ErrorCode
from pyracast.method_forecasts.weather_history_operations import HISTORY_MAX_MONTHLY_CALLS
from pyracast.notifications.models import MAX_RECIPIENT_LIMIT
from pyracast.plants.approval import ReviewSnapshot
from pyracast.plants.models import GridLevel, RegimeEvidenceKind, SupportPriceUnit
from pyracast.regions.models import NAME_MAX_LENGTH, RegionStatus

if TYPE_CHECKING:
    from pyracast.platform_admin.site import PlatformAdminSite

STALE_CODES = frozenset(
    {ErrorCode.CONFLICT, ErrorCode.WORKSPACE_ADMIN_CHANGED, ErrorCode.REGION_REVISION_CHANGED}
)
CONSOLE_MESSAGES = {
    ErrorCode.LOCATION_ALREADY_EXISTS: gettext_lazy(
        "This workspace already has a plant at this location."
    ),
    ErrorCode.LOCATION_CHANGE_ALREADY_PENDING: gettext_lazy(
        "A location change request is waiting for review. "
        "Approve or reject it before correcting the location."
    ),
    ErrorCode.PLANT_EDIT_BLOCKED: gettext_lazy(
        "Approve the suspended plant again before changing its technical details."
    ),
}


def form_data(request: HttpRequest) -> QueryDict | None:
    return request.POST if request.method == "POST" else None


def add_refusal(form: forms.BaseForm, error: ValidationError) -> None:
    if isinstance(error, DomainError):
        field = error.field if error.field in form.fields else None
        message = CONSOLE_MESSAGES.get(error.code, error.message)
        form.add_error(field, ValidationError(message, code=error.code))
        return
    form.add_error(None, error)


def submitted(
    request: HttpRequest, form: forms.BaseForm, action: Callable[[], HttpResponse]
) -> HttpResponse | None:
    if request.method != "POST" or not form.is_valid():
        return None
    try:
        return action()
    except ValidationError as error:
        add_refusal(form, error)
        return None


def form_page(
    site: PlatformAdminSite,
    request: HttpRequest,
    template: str,
    title: str,
    context: dict[str, Any],
    *,
    section: str = "tenant",
) -> TemplateResponse:
    form: forms.BaseForm = context["form"]
    stale = any(error.code in STALE_CODES for error in form.non_field_errors().as_data())
    return site.workspace_response(
        request,
        section,
        title,
        {**context, "stale": stale},
        status=400 if request.method == "POST" else 200,
        template=template,
    )


class EpiasVersionForm(forms.Form):
    expected_version = forms.CharField(max_length=64, widget=forms.HiddenInput)
    proposal_id = forms.IntegerField(min_value=1, required=False, widget=forms.HiddenInput)
    settlement_plant_id = forms.IntegerField(
        min_value=1, max_value=MAX_MARKET_ID, required=False, widget=forms.HiddenInput
    )
    code = forms.CharField(max_length=16, required=False, widget=forms.HiddenInput)


class EpiasConnectionForm(EpiasVersionForm):
    provider_plant_id = forms.IntegerField(
        min_value=1, max_value=MAX_MARKET_ID, label=gettext_lazy("EPİAŞ plant ID")
    )


class EpiasContradictionResolutionForm(EpiasConnectionForm):
    contradiction_id = forms.IntegerField(min_value=1, widget=forms.HiddenInput)


class EpiasProposeForm(forms.Form):
    expected_version = forms.CharField(max_length=64, widget=forms.HiddenInput)
    eic = forms.CharField(
        label=gettext_lazy("EIC code"),
        required=True,
        widget=forms.TextInput(
            attrs={
                "autocapitalize": "characters",
                "autocorrect": "off",
                "spellcheck": "false",
                "autocomplete": "off",
            }
        ),
    )
    eic_confirmed_as_registered = forms.BooleanField(
        label=gettext_lazy("This code is exactly as registered with EPİAŞ"),
        required=False,
        initial=False,
    )

    @property
    def offers_eic_confirmation(self) -> bool:
        if not self.is_bound:
            return False
        entered = normalize_eic(self.data.get(self.add_prefix("eic"), ""))
        return check_eic(entered) == RefusedEic(EicRefusal.MISTYPED)


class ApprovalForm(forms.Form):
    weather_preview_token = forms.CharField(required=False, widget=forms.HiddenInput)
    expected_revision = forms.IntegerField(min_value=1, widget=forms.HiddenInput)
    expected_status = forms.ChoiceField(
        choices=RegionStatus.choices, required=False, widget=forms.HiddenInput
    )
    declaration = forms.CharField(max_length=64, required=False, widget=forms.HiddenInput)
    public_record = forms.CharField(max_length=64, required=False, widget=forms.HiddenInput)

    def show_declaration(self, fingerprint: str, *, public_record: str = "") -> None:
        """Carries the hash of the declarations the page shows, also on a page shown again after
        a refused action, so an approval from the page approves the values on the screen."""
        if self.is_bound:
            # A QueryDict holds a list per key; unpacking it into a dict renders each list.
            data = QueryDict(mutable=True)
            data.update(self.data)
            data["declaration"] = fingerprint
            data["public_record"] = public_record
            self.data = data
        else:
            self.initial = {
                **self.initial,
                "declaration": fingerprint,
                "public_record": public_record,
            }


class ConfirmationForm(SecondFactorReauthenticateInput):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.fields["code"].label = gettext_lazy("Authenticator or recovery code")


class SupportEntryForm(forms.Form):
    reason = forms.CharField(max_length=200, label=pgettext_lazy("support entry", "Reason"))


class WorkspaceSettingsForm(forms.Form):
    max_recipients = forms.IntegerField(
        min_value=1, max_value=MAX_RECIPIENT_LIMIT, label=gettext_lazy("Recipients per plant")
    )
    expected_max_recipients = forms.IntegerField(min_value=1, widget=forms.HiddenInput)
    confirm_pause = forms.BooleanField(
        required=False, label=gettext_lazy("Pause the forecast email of the plants listed above")
    )


class WeatherHistorySettingsForm(forms.Form):
    calls_per_point_entry = forms.IntegerField(
        min_value=1,
        label=gettext_lazy("Initial call limit per point"),
        help_text=gettext_lazy("The per-point initial limit cannot exceed the monthly limit."),
    )
    calls_per_point_repair_month = forms.IntegerField(
        min_value=1,
        label=gettext_lazy("Monthly repair call limit per point"),
        help_text=gettext_lazy(
            "The per-point monthly repair limit cannot exceed the monthly limit."
        ),
    )
    expected_calls_per_point_repair_month = forms.IntegerField(
        min_value=1, widget=forms.HiddenInput
    )
    calls_per_month = forms.IntegerField(
        min_value=1, max_value=HISTORY_MAX_MONTHLY_CALLS, label=gettext_lazy("Monthly call limit")
    )
    expected_calls_per_point_entry = forms.IntegerField(min_value=1, widget=forms.HiddenInput)
    expected_calls_per_month = forms.IntegerField(min_value=1, widget=forms.HiddenInput)

    def clean(self) -> dict[str, Any]:
        cleaned = super().clean() or {}
        month = cleaned.get("calls_per_month")
        for field in ("calls_per_point_entry", "calls_per_point_repair_month"):
            value = cleaned.get(field)
            if value is not None and month is not None:
                try:
                    MaxValueValidator(month)(value)
                except ValidationError as error:
                    self.add_error(field, error)
        return cleaned


class WeatherAccessRetryForm(forms.Form):
    expected_generation = forms.IntegerField(min_value=1, max_value=2**63 - 1)


class WeatherFeedRetryForm(WeatherAccessRetryForm):
    feed_id = forms.IntegerField(min_value=1, max_value=2**63 - 1)


class LocationCorrectionForm(forms.Form):
    expected_revision = forms.IntegerField(min_value=1)
    latitude = forms.FloatField(min_value=-90, max_value=90)
    longitude = forms.FloatField(min_value=-180, max_value=180)
    reason = forms.CharField(max_length=500)


class ReviewDecisionForm(forms.Form):
    weather_preview_token = forms.CharField(required=False, widget=forms.HiddenInput)
    expected_revision = forms.IntegerField(min_value=1, widget=forms.HiddenInput)
    expected_status = forms.ChoiceField(choices=RegionStatus.choices, widget=forms.HiddenInput)
    declaration = forms.CharField(max_length=64, required=False, widget=forms.HiddenInput)
    public_record = forms.CharField(max_length=64, required=False, widget=forms.HiddenInput)
    location_change_id = forms.IntegerField(min_value=1, required=False, widget=forms.HiddenInput)
    action = forms.ChoiceField(
        choices=tuple(
            (name, name)
            for name in (
                "reject",
                "suspend",
                "approve_location",
                "reject_location",
                "mark_location_error",
            )
        ),
        widget=forms.HiddenInput,
    )
    decision_reason = forms.CharField(
        required=False,
        max_length=500,
        label=gettext_lazy("Note for the customer (optional)"),
        widget=forms.Textarea(attrs={"rows": 2, "maxlength": 500}),
    )

    def seen(self) -> ReviewSnapshot:
        declaration = self.cleaned_data["declaration"] or None
        public_record = self.cleaned_data["public_record"] if "public_record" in self.data else None
        return ReviewSnapshot(
            status=self.cleaned_data["expected_status"],
            revision=self.cleaned_data["expected_revision"],
            declaration=declaration,
            public_record=public_record,
        )


class CheckedDocumentForm(forms.Form):
    kind = forms.ChoiceField(
        label=gettext_lazy("Evidence type"),
        choices=[
            (kind.value, kind.label)
            for kind in RegimeEvidenceKind
            if kind is not RegimeEvidenceKind.SUPPORT_PRICE
        ],
    )
    reference = forms.CharField(
        max_length=120,
        label=gettext_lazy("Document or registry reference"),
    )


class RegimeEvidenceForm(CheckedDocumentForm):
    note = forms.CharField(
        required=False,
        max_length=500,
        label=gettext_lazy("Note (optional)"),
        widget=forms.Textarea(attrs={"rows": 2, "maxlength": 500}),
    )


class DeliveryEndForm(forms.Form):
    asked_by = forms.CharField(
        max_length=200,
        label=gettext_lazy("Who asked for it, and when? Only you see it."),
    )
    inbox_checked = forms.BooleanField(label=gettext_lazy("I looked in the inbox today"))


class PlantResetForm(forms.Form):
    seen_reset = forms.IntegerField(min_value=0, widget=forms.HiddenInput)
    plant_name = forms.CharField(
        max_length=NAME_MAX_LENGTH,
        label=gettext_lazy("Type the plant's name to confirm"),
        widget=forms.TextInput(attrs={"autocomplete": "off"}),
    )

    def __init__(self, *args: Any, name: str, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.name = name

    def clean_plant_name(self) -> str:
        typed: str = self.cleaned_data["plant_name"]
        if typed != self.name:
            raise ValidationError(
                gettext_lazy("Type the name exactly like this: %(name)s"),
                params={"name": self.name},
            )
        return typed


class UnlicensedGridLevelForm(forms.Form):
    expected_revision = forms.IntegerField(min_value=1, widget=forms.HiddenInput)
    entry = forms.IntegerField(min_value=1, widget=forms.HiddenInput)
    grid_level = forms.ChoiceField(
        label=gettext_lazy("Grid level"),
        choices=GridLevel.choices,
    )


class SupportPriceForm(forms.Form):
    expected_revision = forms.IntegerField(min_value=1, widget=forms.HiddenInput)
    first_day = forms.DateField(
        label=gettext_lazy("Applies from"),
        widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
    )
    support_price = forms.DecimalField(
        label=gettext_lazy("Support price"),
        help_text=gettext_lazy("The support price the plant is paid, domestic parts included."),
        max_digits=12,
        decimal_places=6,
        widget=forms.NumberInput(attrs={"step": "any", "autocomplete": "off"}),
    )
    support_price_unit = forms.ChoiceField(
        label=gettext_lazy("Unit"), choices=SupportPriceUnit.choices
    )
    reference = forms.CharField(
        max_length=120,
        label=gettext_lazy("Where did you read it?"),
    )
