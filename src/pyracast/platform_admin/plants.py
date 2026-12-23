import hashlib
import json
import re
from dataclasses import replace
from datetime import date
from decimal import Decimal
from typing import TYPE_CHECKING, Any, ClassVar, cast

from django import forms
from django.contrib import messages
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.db import transaction
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect
from django.utils import timezone
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy
from django.views.decorators.http import require_http_methods
from rest_framework import serializers

from pyracast.accounts.authorization import Platform, require_platform_admin
from pyracast.accounts.models import Tenant
from pyracast.eic import EicRefusal, RefusedEic, check_eic, normalize_eic
from pyracast.errors import ConflictError, DomainError, ErrorCode
from pyracast.method_forecasts.capacity_save import revise_pending_declaration
from pyracast.method_forecasts.operator import ALTITUDE_REQUIRED, FORECAST_DETAILS_CHANGED
from pyracast.plants.capacity import (
    POSITIVE_CAPACITY,
    Row,
    assumed_array_for_mounting,
    in_force,
    local_day,
    plant_capacity,
    reconcile_station_ac,
    row_state,
    with_latest_capacity,
)
from pyracast.plants.layout import simple_assumed_mounting
from pyracast.plants.models import (
    CONFIGURATION_PARAMETERS,
    MeasurementBasis,
    MountingType,
    Plant,
    SellerKind,
)
from pyracast.plants.parameters import MOUNTING_REQUIRED, PRODUCTION_START_REQUIRED, declaration
from pyracast.plants.regime import LICENSED_SELLERS
from pyracast.plants.registration import register_plant
from pyracast.plants.registration_rules import (
    CHOOSE_ONE,
    MountCard,
    PanelDirection,
    RegistrationLicenceChoice,
    SiteEquipmentChoice,
    SurplusToGrid,
)
from pyracast.plants.site_api import (
    SiteInput,
    SiteRegistrationInput,
    propose_registration_eic,
)
from pyracast.platform_admin.forms import add_refusal, form_data, form_page, submitted
from pyracast.regions.models import LocationChangeStatus, Region, RegionLocationChangeRequest
from pyracast.regions.operations import canonical_coordinate, correct_location, validate_location
from pyracast.regions.zones import ISTANBUL_ZONE

if TYPE_CHECKING:
    from django_stubs_ext import StrOrPromise

    from pyracast.platform_admin.site import PlatformAdminSite


# The web's coordinateValue in site-location.ts mirrors the Python number rule for coordinates.
PLANT_NUMBER = re.compile(r"-?(?:0|[1-9]\d*)(?:[.,]\d+)?", re.ASCII)
THOUSANDS_OR_DECIMAL = re.compile(r"[1-9]\d{0,2}[.,]\d{3}", re.ASCII)
TWO_READINGS = gettext_lazy("%(typed)s can mean two numbers. Write %(whole)s or %(decimal)s.")


class PlantNumberField(forms.Field):
    default_error_messages: ClassVar[dict[str, StrOrPromise]] = {
        "invalid": serializers.FloatField.default_error_messages["invalid"]
    }

    def to_python(self, value: Any) -> float | None:
        if value in self.empty_values:
            return None
        text = str(value).strip()
        if not PLANT_NUMBER.fullmatch(text):
            raise ValidationError(self.error_messages["invalid"], code="invalid")
        return float(text.replace(",", "."))

    def prepare_value(self, value: Any) -> Any:
        return format_plain_decimal_value(value) if isinstance(value, float) else value


def _other_reading_ruled_out(text: str) -> str:
    """Writes the decimal reading of "1.200" or "1.234" so that it has no other: "1.2", "1.2340"."""
    shorter = text.rstrip("0").rstrip(".,")
    return shorter if shorter != text else f"{text}0"


def refuse_two_readings(text: str) -> None:
    if THOUSANDS_OR_DECIMAL.fullmatch(text):
        raise ValidationError(
            TWO_READINGS,
            code="two_readings",
            params={
                "typed": text,
                "whole": re.sub("[.,]", "", text),
                "decimal": _other_reading_ruled_out(text),
            },
        )


class QuantityField(PlantNumberField):
    """A power, an energy or an altitude, where 1200 is as possible as 1.2."""

    widget = forms.TextInput(attrs={"inputmode": "decimal", "autocomplete": "off"})

    def to_python(self, value: Any) -> float | None:
        refuse_two_readings(str(value).strip())
        return super().to_python(value)

    def prepare_value(self, value: Any) -> Any:
        shown = super().prepare_value(value)
        if isinstance(value, float) and THOUSANDS_OR_DECIMAL.fullmatch(shown):
            return _other_reading_ruled_out(shown)
        return shown


def _number(
    label: StrOrPromise,
    *,
    required: bool = True,
    error: StrOrPromise | None = None,
) -> QuantityField:
    return QuantityField(
        label=label,
        required=required,
        error_messages=dict.fromkeys(("required", "invalid"), error) if error else None,
    )


def format_plain_decimal_value(value: str | Decimal | float | int | None) -> str:
    if value is None:
        return ""
    text = str(value)
    if not isinstance(value, float):
        return text
    # The form's number rule refuses an exponent, which str() writes below 1e-4 and from 1e16.
    if "e" in text:
        text = format(Decimal(text), "f")
    return text.removesuffix(".0")


def _date_input() -> forms.DateInput:
    return forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"})


def _coordinate_input() -> forms.TextInput:
    # Türkiye plants use positive coordinates. Type negatives or paste if the keypad lacks minus.
    return forms.TextInput(
        attrs={
            "inputmode": "decimal",
            "autocomplete": "off",
            "autocapitalize": "none",
            "spellcheck": "false",
        }
    )


class _PlantFormBase(forms.Form):
    name = forms.CharField(label=gettext_lazy("Plant name"))
    latitude = PlantNumberField(
        label=gettext_lazy("Latitude (°)"),
        widget=_coordinate_input(),
    )
    longitude = PlantNumberField(
        label=gettext_lazy("Longitude (°)"),
        widget=_coordinate_input(),
    )
    eic = forms.CharField(
        label=gettext_lazy("EIC code (optional)"),
        required=False,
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
    site_serializer: ClassVar[type[serializers.Serializer[Any]]]
    site: Any

    @property
    def offers_eic_confirmation(self) -> bool:
        if not self.is_bound:
            return False
        entered = normalize_eic(self.data.get(self.add_prefix("eic"), ""))
        stored = normalize_eic(str(self.initial.get("eic") or ""))
        return entered != stored and check_eic(entered) == RefusedEic(EicRefusal.MISTYPED)

    def _site_payload(self, data: dict[str, Any]) -> dict[str, Any]:
        allowed = self.site_serializer().fields
        return {
            name: value
            for name, value in data.items()
            if name in allowed and value not in (None, "")
        }

    def clean(self) -> dict[str, Any]:
        data = super().clean() or {}
        site = self.site_serializer(data=self._site_payload(data))
        if site.is_valid():
            self.site = site
        else:
            for name, errors in site.errors.items():
                field = name if name in self.fields else None
                if field not in self.errors:
                    self.add_error(field, errors)
        return data


class SiteForm(_PlantFormBase):
    export_limit_mw = _number(gettext_lazy("Grid export limit (MW)"), error=POSITIVE_CAPACITY)
    dc_capacity_mw = _number(gettext_lazy("Panel capacity (MWp)"), error=POSITIVE_CAPACITY)
    production_start = forms.DateField(
        label=gettext_lazy("Production start date"),
        widget=_date_input(),
        error_messages={"required": PRODUCTION_START_REQUIRED},
    )
    capacities_from = forms.DateField(
        label=gettext_lazy("These values apply from (optional)"),
        required=False,
        widget=_date_input(),
    )
    mounting_type = forms.ChoiceField(
        label=gettext_lazy("Mounting"),
        choices=[("", gettext_lazy("Choose the panel mounting.")), *MountingType.choices],
        error_messages=dict.fromkeys(("required", "invalid_choice"), MOUNTING_REQUIRED),
    )
    site_serializer: ClassVar[type[SiteInput]] = SiteInput
    site: SiteInput

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        today = local_day(timezone.now(), ISTANBUL_ZONE).isoformat()
        for name in ("production_start", "capacities_from"):
            self.fields[name].widget.attrs["max"] = today


class NewSiteForm(_PlantFormBase):
    site_serializer: ClassVar[type[SiteRegistrationInput]] = SiteRegistrationInput
    site: SiteRegistrationInput

    mount_card = forms.ChoiceField(
        label=gettext_lazy("How is the plant built?"),
        choices=[("", gettext_lazy("Choose one.")), *MountCard.choices],
        error_messages=dict.fromkeys(("required", "invalid_choice"), CHOOSE_ONE),
    )
    direction = forms.ChoiceField(
        label=gettext_lazy("Which way do the panels face?"),
        required=False,
        choices=[("", gettext_lazy("Choose")), *PanelDirection.choices],
        error_messages={"invalid_choice": CHOOSE_ONE},
    )
    mount_other = forms.CharField(
        label=gettext_lazy("Describe in one sentence how the panels are mounted."),
        required=False,
        max_length=300,
    )
    licence_choice = forms.ChoiceField(
        label=gettext_lazy("Does the plant hold a generation licence?"),
        choices=[("", gettext_lazy("Choose one.")), *RegistrationLicenceChoice.choices],
        error_messages=dict.fromkeys(("required", "invalid_choice"), CHOOSE_ONE),
    )
    seller = forms.ChoiceField(
        label=gettext_lazy("Who sells the energy it gives to the grid?"),
        required=False,
        choices=[
            ("", gettext_lazy("Not applicable")),
            *(
                (kind, SellerKind(kind).label)
                for kind in ("self", "aggregator", "other")
                if kind in LICENSED_SELLERS
            ),
        ],
    )
    seller_other = forms.CharField(
        label=gettext_lazy("Describe in one sentence who sells the energy."),
        required=False,
        max_length=200,
    )
    dc_capacity_mw = _number(gettext_lazy("Total panel power (DC, MWp)"), error=POSITIVE_CAPACITY)
    permitted_power_mw = _number(
        gettext_lazy("Power in licence or connection agreement (MW, optional)"),
        required=False,
        error=POSITIVE_CAPACITY,
    )
    surplus_to_grid = forms.ChoiceField(
        label=gettext_lazy("Does the surplus go to the grid? (own site first)"),
        required=False,
        choices=[("", gettext_lazy("Not applicable")), *SurplusToGrid.choices],
        error_messages={"invalid_choice": CHOOSE_ONE},
    )
    production_start = forms.DateField(
        label=gettext_lazy("When did the plant start producing?"),
        widget=_date_input(),
        error_messages={"required": PRODUCTION_START_REQUIRED},
    )
    site_equipment = forms.ChoiceField(
        label=gettext_lazy(
            "Is there energy storage (a battery) or other generation (wind, cogeneration) on site?"
        ),
        choices=SiteEquipmentChoice.choices,
        initial=SiteEquipmentChoice.NONE,
        error_messages=dict.fromkeys(("required", "invalid_choice"), CHOOSE_ONE),
    )

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        today = local_day(timezone.now(), ISTANBUL_ZONE).isoformat()
        self.fields["production_start"].widget.attrs["max"] = today


class PlantDetailsForm(SiteForm):
    field_order = ("name", "latitude", "longitude", "reason")

    inverter_capacity_mw = _number(
        gettext_lazy("Inverter capacity (MW AC, optional)"), required=False
    )
    measurement_basis = forms.ChoiceField(
        label=gettext_lazy("Meter point"), choices=MeasurementBasis.choices
    )
    reason = forms.CharField(
        required=False,
        label=gettext_lazy("Reason for a location correction (optional)"),
        widget=forms.Textarea(attrs={"rows": 3}),
    )
    expected_version = forms.CharField(widget=forms.HiddenInput)

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self._custom_layout = bool(kwargs.pop("custom_layout", False))
        self._preserved_export_limit = bool(kwargs.pop("preserved_export_limit", False))
        super().__init__(*args, **kwargs)
        self.fields.pop("eic", None)
        self.fields.pop("eic_confirmed_as_registered", None)
        day = self.fields["capacities_from"]
        day.required = True
        day.label = gettext_lazy("These values apply from")
        if self._custom_layout:
            self.fields.pop("mounting_type", None)
        if self._preserved_export_limit:
            self.fields.pop("export_limit_mw", None)

    def _site_payload(self, data: dict[str, Any]) -> dict[str, Any]:
        payload = super()._site_payload(data)
        if self._custom_layout:
            payload["mounting_type"] = MountingType.FIXED
        if self._preserved_export_limit:
            payload["export_limit_mw"] = 1.0
        return payload


class ForecastDetailsForm(forms.Form):
    expected_revision = forms.IntegerField(min_value=1, widget=forms.HiddenInput)
    region_revision = forms.IntegerField(min_value=1, widget=forms.HiddenInput)
    altitude_m = _number(gettext_lazy("Altitude (m)"), error=ALTITUDE_REQUIRED)
    history_from = forms.DateField(label=gettext_lazy("Use data from"), widget=_date_input())
    reason = forms.CharField(label=gettext_lazy("Reason"), widget=forms.Textarea(attrs={"rows": 2}))


def plant_details(
    region: Region,
    plant: Plant,
    capacity: tuple[int, tuple[Row, ...]] | None,
) -> dict[str, Any]:
    record = declaration(plant)
    rows = capacity[1] if capacity is not None else ()
    first_row = rows[0] if rows else None
    return {
        "name": plant.name,
        "latitude": region.latitude,
        "longitude": region.longitude,
        "capacity_revision": capacity[0] if capacity is not None else None,
        **(
            {
                "dc_capacity_mw": first_row.dc_capacity_mw,
                "export_limit_mw": first_row.export_limit_mw,
                "capacities_from": first_row.first_day,
                "inverter_capacity_mw": first_row.inverter_capacity_mw,
                "mounting_type": simple_assumed_mounting(rows),
            }
            if first_row is not None
            else {}
        ),
        **{name: getattr(record, name) if record else None for name in CONFIGURATION_PARAMETERS},
    }


def details_version(region: Region, details: dict[str, Any]) -> str:
    state = json.dumps([region.revision, region.status, details], sort_keys=True, default=str)
    return hashlib.sha256(state.encode()).hexdigest()


def save_plant_details(
    actor: User,
    region_id: int,
    form: PlantDetailsForm,
) -> tuple[bool, bool] | None:
    require_platform_admin(actor)
    with transaction.atomic():
        require_platform_admin(User.objects.select_for_update(no_key=True).get(pk=actor.pk))
        tenant_id = Region.objects.active().values_list("tenant_id", flat=True).get(pk=region_id)
        Tenant.objects.select_for_update().get(pk=tenant_id)
        region = Region.objects.active().select_for_update().get(pk=region_id)
        plant = with_latest_capacity(
            Plant.objects.select_for_update(of=("self",)).select_related(
                "current_configuration", "submission"
            )
        ).get(region=region)
        if plant.current_configuration_id is not None:
            raise Http404
        plant.region = region
        capacity = plant_capacity(plant)
        expected = form["expected_version"].data
        if expected and expected != details_version(region, plant_details(region, plant, capacity)):
            raise ConflictError(ErrorCode.CONFLICT, FORECAST_DETAILS_CHANGED)
        if not form.is_valid():
            return None
        site = form.site
        values = site.capacity_values()
        earliest = capacity[1][0]
        new_ac = site.validated_data.get("inverter_capacity_mw")
        current_simple = simple_assumed_mounting(capacity[1])
        if current_simple is not None and not form._custom_layout:
            new_mount = site.validated_data["mounting_type"]
            arrays = (
                (assumed_array_for_mounting(new_mount),)
                if new_mount != current_simple
                else earliest.arrays
            )
        else:
            arrays = earliest.arrays
        export_limit = (
            earliest.export_limit_mw if form._preserved_export_limit else values.export_limit_mw
        )
        corrected_powers = {
            name
            for name, power in (("inverter_capacity_mw", new_ac), ("export_limit_mw", export_limit))
            if power != getattr(earliest, name)
        }
        row = replace(
            earliest,
            first_day=cast(date, values.first_day),
            export_limit_mw=export_limit,
            dc_capacity_mw=values.dc_capacity_mw,
            inverter_capacity_mw=new_ac,
            arrays=arrays,
            stations=reconcile_station_ac(earliest.stations, new_ac),
            provenance={
                name: source
                for name, source in earliest.provenance.items()
                if name not in corrected_powers
            },
        )
        location = site.location()
        validate_location(**location)
        location_changed = (
            canonical_coordinate(location["latitude"]),
            canonical_coordinate(location["longitude"]),
        ) != (region.latitude, region.longitude)
        declaration_changed = revise_pending_declaration(
            actor,
            plant,
            region,
            site.parameters(),
            capacity,
            row,
        )
        if location_changed:
            correct_location(
                Platform(actor),
                region.pk,
                expected_revision=region.revision,
                reason=form.cleaned_data["reason"],
                **location,
            )
    return declaration_changed, location_changed


@require_http_methods(["GET", "POST"])
def new_plant(request: HttpRequest, tenant_id: int, *, site: PlatformAdminSite) -> HttpResponse:
    tenant = get_object_or_404(Tenant, pk=tenant_id)
    form = NewSiteForm(form_data(request))

    def create() -> HttpResponse:
        try:
            with transaction.atomic():
                actor = User.objects.select_for_update(no_key=True).get(
                    pk=cast(User, request.user).pk
                )
                access = Platform(actor)
                plant = register_plant(
                    access,
                    tenant.pk,
                    form.site.registration_answers(),
                    location=form.site.location(),
                    on_plant_created=propose_registration_eic(
                        access,
                        tenant.pk,
                        confirmed_as_registered=form.cleaned_data["eic_confirmed_as_registered"],
                    ),
                )
                region = plant.region
        except Tenant.DoesNotExist as missing:
            raise Http404 from missing
        messages.success(
            request,
            _("Plant %(name)s created.") % {"name": region.name},
        )
        return redirect("admin:workspace_plant", region_id=region.pk)

    return submitted(request, form, create) or form_page(
        site,
        request,
        "plant_new",
        _("Add plant"),
        {"tenant": tenant, "form": form},
    )


@require_http_methods(["GET", "POST"])
def plant_details_page(
    request: HttpRequest, region_id: int, *, site: PlatformAdminSite
) -> HttpResponse:
    region = get_object_or_404(Region.objects.active().select_related("tenant"), pk=region_id)
    plant = get_object_or_404(
        with_latest_capacity(Plant.objects.select_related("current_configuration", "submission")),
        region=region,
        current_configuration__isnull=True,
    )
    capacity = plant_capacity(plant)
    details = plant_details(region, plant, capacity)
    earliest_limit = details.get("export_limit_mw")
    form = PlantDetailsForm(
        form_data(request),
        custom_layout=details.get("mounting_type") is None,
        preserved_export_limit=earliest_limit is None or earliest_limit == 0,
        initial={
            **details,
            "expected_version": details_version(region, details),
        },
    )

    if request.method == "POST":
        try:
            saved = save_plant_details(cast(User, request.user), region.pk, form)
        except (Tenant.DoesNotExist, Region.DoesNotExist, Plant.DoesNotExist) as missing:
            raise Http404 from missing
        except ValidationError as error:
            if isinstance(error, DomainError) and error.field == "first_day":
                form.add_error("capacities_from", ValidationError(error.message, code=error.code))
            else:
                add_refusal(form, error)
        else:
            if saved is not None:
                parameters_changed, location_changed = saved
                if location_changed:
                    messages.success(request, _("Location saved. Plant in review."))
                elif parameters_changed:
                    messages.success(request, _("Plant saved."))
                else:
                    messages.info(request, _("Nothing changed."))
                return redirect("admin:workspace_plant", region_id=region.pk)

    rows = capacity[1] if capacity is not None else ()
    today = local_day(timezone.now(), region.timezone)
    current = in_force(rows, today)
    return form_page(
        site,
        request,
        "plant_details",
        _("Edit plant"),
        {
            "region": region,
            "plant": plant,
            "form": form,
            "capacity_rows": [(row, row_state(row, current, today)) for row in reversed(rows[1:])],
            "location_request_pending": RegionLocationChangeRequest.objects.filter(
                region=region, status=LocationChangeStatus.PENDING
            ).exists(),
        },
        section="plants",
    )
