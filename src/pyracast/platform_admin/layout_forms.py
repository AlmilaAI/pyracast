from collections.abc import Sequence
from decimal import Decimal, InvalidOperation
from math import isfinite, lcm
from typing import TYPE_CHECKING, Any, cast

from django import forms
from django.core.exceptions import ValidationError
from django.forms import BaseFormSet, formset_factory
from django.utils.translation import gettext_lazy as _

from pyracast.forecast_method.method import OPEN_BLEND_V2_TRACKER
from pyracast.plants.capacity import (
    AC_MATCH_TOLERANCE,
    ARRAY_SHARES_SUM,
    POSITIVE_CAPACITY,
    SHARE_ONE,
    SHARE_QUANTUM,
    STATION_COUNT_RANGE,
    CapacityArray,
    CapacityStation,
    DeclareLayout,
    OtherGenerationSpec,
    Row,
    StorageSpec,
)
from pyracast.plants.models import (
    ARRAY_PROVENANCE_FIELDS,
    MOST_INVERTER_STATIONS,
    ROW_PROVENANCE_FIELDS,
    STATION_PROVENANCE_FIELDS,
    ArrayPlacement,
    MountKind,
    ThermalClass,
)
from pyracast.plants.parameters import without_negative_zero
from pyracast.platform_admin.plants import format_plain_decimal_value

CHOOSE_YES_OR_NO = _("Choose yes or no.")
SHARE_OR_POWER_ONLY = _("Enter either DC share for every array or DC power for every array.")
ARRAY_POWERS_SUM = _("Array DC powers must sum to the row panel capacity.")
ARRAY_SHARE_TOO_SMALL = _("Each array must have a share above 0.")
OTHER_MOUNT_DESCRIPTION_REQUIRED = _("Enter a short description of the mount.")
STORAGE_DETAIL_NOT_ALLOWED = _("Leave storage details blank when storage on site is no.")
OTHER_GENERATION_DETAIL_NOT_ALLOWED = _(
    "Leave other generation details blank when other generation on site is no."
)
STATION_NUMBERS_CONTIGUOUS = _("Station numbers must run 1 to %(count)s without gaps.")
STATION_AC_MISMATCH = _(
    "Station AC total (%(sum)s MW) must match declared inverter capacity (%(total)s MW)."
)
POWER_SUM_TOLERANCE = Decimal("0.001")

EXPORT_LIMIT_MODES = (
    ("value", _("Positive value (MW)")),
    ("zero", _("Zero (no grid export)")),
    ("unknown", _("Not known")),
)
PRESENCE_CHOICES = (
    ("", "---------"),
    ("yes", _("Yes")),
    ("no", _("No")),
)
OPTIONAL_BOOL_CHOICES = (
    ("", _("Not known")),
    ("yes", _("Yes")),
    ("no", _("No")),
)


def _number(label: Any, *, required: bool = False) -> forms.FloatField:
    return forms.FloatField(
        label=label,
        required=required,
        localize=True,
        widget=forms.TextInput(attrs={"inputmode": "decimal", "autocomplete": "off"}),
    )


def _tristate_bool(label: Any) -> forms.ChoiceField:
    return forms.ChoiceField(label=label, choices=OPTIONAL_BOOL_CHOICES, required=False)


def _parse_tristate(value: str) -> bool | None:
    if value == "yes":
        return True
    if value == "no":
        return False
    return None


def _format_tristate(value: bool | None) -> str:
    if value is True:
        return "yes"
    if value is False:
        return "no"
    return ""


def _parse_field_list(raw: str, allowed: tuple[str, ...]) -> set[str]:
    allowed_set = set(allowed)
    return {item.strip() for item in raw.split(",") if item.strip() in allowed_set}


def hamilton_shares(powers: Sequence[Decimal]) -> list[Decimal]:
    ratios = [power.as_integer_ratio() for power in powers]
    scale = lcm(*(denominator for _, denominator in ratios))
    scaled = [numerator * (scale // denominator) for numerator, denominator in ratios]
    total = sum(scaled)
    units = 1_000_000
    floors: list[int] = []
    remainders: list[int] = []
    for value in scaled:
        floor, remainder = divmod(value * units, total)
        floors.append(floor)
        remainders.append(remainder)
    shortfall = units - sum(floors)
    order = sorted(range(len(powers)), key=lambda index: (-remainders[index], index))
    for index in order[:shortfall]:
        floors[index] += 1
    return [Decimal(count) / Decimal(units) for count in floors]


def _check_positive(form: forms.Form, data: dict[str, Any], field: str) -> float | None:
    value = data.get(field)
    if value is None:
        return None
    if isinstance(value, bool) or not isfinite(value) or value <= 0:
        form.add_error(field, POSITIVE_CAPACITY)
        return None
    return float(without_negative_zero(value))


class LayoutRowForm(forms.Form):
    expected_revision = forms.IntegerField(min_value=1, widget=forms.HiddenInput)
    export_limit_mode = forms.ChoiceField(
        label=_("Grid export limit"),
        choices=EXPORT_LIMIT_MODES,
        widget=forms.RadioSelect,
    )
    export_limit_mw = _number(_("Grid export limit (MW)"), required=False)
    inverter_capacity_mw = _number(_("Inverter capacity (MW AC, optional)"), required=False)

    storage_present = forms.ChoiceField(
        label=_("Storage on site"),
        choices=PRESENCE_CHOICES,
        required=True,
        error_messages={"required": CHOOSE_YES_OR_NO, "invalid_choice": CHOOSE_YES_OR_NO},
    )
    storage_power_mw = _number(_("Power (MW)"), required=False)
    storage_energy_mwh = _number(_("Energy (MWh)"), required=False)
    storage_coupling = forms.ChoiceField(
        label=_("Coupling"),
        choices=[("", _("Not known")), ("ac", _("AC")), ("dc", _("DC"))],
        required=False,
    )
    storage_charges_from_grid = _tristate_bool(_("Charges from grid"))
    storage_in_licence = _tristate_bool(_("Inside licence"))
    storage_in_market_unit = _tristate_bool(_("Inside market unit"))

    other_generation_present = forms.ChoiceField(
        label=_("Other generation on site"),
        choices=PRESENCE_CHOICES,
        required=True,
        error_messages={"required": CHOOSE_YES_OR_NO, "invalid_choice": CHOOSE_YES_OR_NO},
    )
    other_generation_kind = forms.CharField(
        label=_("Generation type"), max_length=120, required=False
    )
    other_generation_power_mw = _number(_("Power (MW AC)"), required=False)
    other_generation_in_licence = _tristate_bool(_("Inside licence"))
    other_generation_in_market_unit = _tristate_bool(_("Inside market unit"))

    assumed_fields = forms.CharField(required=False, widget=forms.HiddenInput)
    derived_fields = forms.CharField(required=False, widget=forms.HiddenInput)

    def clean(self) -> dict[str, Any]:
        data = super().clean() or {}
        mode = data.get("export_limit_mode")
        if mode == "value":
            limit = data.get("export_limit_mw")
            if limit is None or isinstance(limit, bool) or not isfinite(limit) or limit <= 0:
                self.add_error("export_limit_mw", POSITIVE_CAPACITY)
            else:
                data["resolved_export_limit_mw"] = float(without_negative_zero(limit))
        elif mode == "zero":
            data["resolved_export_limit_mw"] = 0.0
        elif mode == "unknown":
            data["resolved_export_limit_mw"] = None

        data["inverter_capacity_mw"] = _check_positive(self, data, "inverter_capacity_mw")

        storage_present = data.get("storage_present")
        data["storage_bool"] = (
            storage_present == "yes" if storage_present in ("yes", "no") else None
        )
        if storage_present == "yes":
            data["storage_power_mw"] = _check_positive(self, data, "storage_power_mw")
            data["storage_energy_mwh"] = _check_positive(self, data, "storage_energy_mwh")
        elif storage_present == "no":
            for field in (
                "storage_power_mw",
                "storage_energy_mwh",
                "storage_coupling",
                "storage_charges_from_grid",
                "storage_in_licence",
                "storage_in_market_unit",
            ):
                if data.get(field) not in (None, ""):
                    self.add_error(field, STORAGE_DETAIL_NOT_ALLOWED)

        other_present = data.get("other_generation_present")
        data["other_bool"] = other_present == "yes" if other_present in ("yes", "no") else None
        if other_present == "yes":
            data["other_generation_kind"] = (data.get("other_generation_kind") or "").strip()
            data["other_generation_power_mw"] = _check_positive(
                self, data, "other_generation_power_mw"
            )
        elif other_present == "no":
            data["other_generation_kind"] = (data.get("other_generation_kind") or "").strip()
            for field in (
                "other_generation_kind",
                "other_generation_power_mw",
                "other_generation_in_licence",
                "other_generation_in_market_unit",
            ):
                if data.get(field) not in (None, ""):
                    self.add_error(field, OTHER_GENERATION_DETAIL_NOT_ALLOWED)

        return data

    def provenance_map(self, original: Row) -> dict[str, str]:
        data = self.cleaned_data
        assumed = _parse_field_list(data.get("assumed_fields") or "", ROW_PROVENANCE_FIELDS)
        derived = _parse_field_list(data.get("derived_fields") or "", ROW_PROVENANCE_FIELDS)
        current_values: dict[str, object] = {
            "export_limit_mw": data.get("resolved_export_limit_mw"),
            "inverter_capacity_mw": data.get("inverter_capacity_mw"),
            "storage_present": data.get("storage_bool"),
            "storage_power_mw": data.get("storage_power_mw"),
            "storage_energy_mwh": data.get("storage_energy_mwh"),
            "storage_coupling": data.get("storage_coupling") or None,
            "storage_charges_from_grid": _parse_tristate(
                data.get("storage_charges_from_grid") or ""
            ),
            "storage_in_licence": _parse_tristate(data.get("storage_in_licence") or ""),
            "storage_in_market_unit": _parse_tristate(data.get("storage_in_market_unit") or ""),
            "other_generation_present": data.get("other_bool"),
            "other_generation_kind": data.get("other_generation_kind") or "",
            "other_generation_power_mw": data.get("other_generation_power_mw"),
            "other_generation_in_licence": _parse_tristate(
                data.get("other_generation_in_licence") or ""
            ),
            "other_generation_in_market_unit": _parse_tristate(
                data.get("other_generation_in_market_unit") or ""
            ),
        }
        original_values: dict[str, object] = {
            "export_limit_mw": original.export_limit_mw,
            "inverter_capacity_mw": original.inverter_capacity_mw,
            "storage_present": original.storage.present,
            "storage_power_mw": original.storage.power_mw,
            "storage_energy_mwh": original.storage.energy_mwh,
            "storage_coupling": original.storage.coupling,
            "storage_charges_from_grid": original.storage.charges_from_grid,
            "storage_in_licence": original.storage.in_licence,
            "storage_in_market_unit": original.storage.in_market_unit,
            "other_generation_present": original.other_generation.present,
            "other_generation_kind": original.other_generation.kind,
            "other_generation_power_mw": original.other_generation.power_mw,
            "other_generation_in_licence": original.other_generation.in_licence,
            "other_generation_in_market_unit": original.other_generation.in_market_unit,
        }
        result: dict[str, str] = {}
        for key in ("dc_capacity_mw", "inverter_station_count"):
            if key in original.provenance:
                result[key] = original.provenance[key]
        for key, value in current_values.items():
            if value == original_values[key]:
                if key in assumed:
                    result[key] = "assumed"
                elif key in derived:
                    result[key] = "derived"
        return result


class ArrayForm(forms.Form):
    dc_share = forms.DecimalField(
        label=_("DC share"),
        required=False,
        max_digits=9,
        decimal_places=6,
        localize=True,
        widget=forms.TextInput(attrs={"inputmode": "decimal", "autocomplete": "off"}),
    )
    array_dc_mw = forms.DecimalField(
        label=_("Array DC power (MWp)"),
        required=False,
        max_digits=12,
        decimal_places=6,
        localize=True,
        widget=forms.TextInput(attrs={"inputmode": "decimal", "autocomplete": "off"}),
    )
    placement = forms.ChoiceField(label=_("Placement"), choices=ArrayPlacement.choices)
    mount = forms.ChoiceField(label=_("Mount"), choices=MountKind.choices)
    tilt = _number(_("Tilt (°)"), required=False)
    azimuth = _number(_("Direction (° from north)"), required=False)
    axis_azimuth = _number(_("Axis direction (° from north)"), required=False)
    gcr = _number(_("Ground coverage ratio"), required=False)
    max_angle = _number(_("Rotation limit (°)"), required=False)
    backtrack = _tristate_bool(_("Backtracking"))
    other_description = forms.CharField(
        label=_("Describe the mount (one sentence)"), max_length=300, required=False
    )
    bifacial = _tristate_bool(_("Bifacial"))
    bifaciality = _number(_("Bifaciality"), required=False)
    gamma_pdc = _number(_("Module temperature coefficient (1/K)"), required=False)
    thermal_class = forms.ChoiceField(
        label=_("Thermal class"),
        choices=[("", _("Not known")), *ThermalClass.choices],
        required=False,
    )
    assumed_fields = forms.CharField(required=False, widget=forms.HiddenInput)
    derived_fields = forms.CharField(required=False, widget=forms.HiddenInput)

    def clean(self) -> dict[str, Any]:
        data = super().clean() or {}
        if data.get("DELETE"):
            return data
        mount = data.get("mount")
        if mount == MountKind.FIXED:
            tilt = data.get("tilt")
            azimuth = data.get("azimuth")
            if tilt is None or not isfinite(tilt) or not 0 <= tilt <= 90:
                self.add_error("tilt", _("Enter a tilt from 0 to 90 degrees."))
            if azimuth is None or not isfinite(azimuth) or not 0 <= azimuth < 360:
                self.add_error("azimuth", _("Enter a direction from 0 to under 360 degrees."))
            data["axis_azimuth"] = None
            data["gcr"] = None
            data["max_angle"] = None
            data["backtrack"] = ""
            data["other_description"] = ""
        elif mount == MountKind.SINGLE_AXIS:
            axis_azimuth = data.get("axis_azimuth")
            gcr = data.get("gcr")
            max_angle = data.get("max_angle")
            backtrack = _parse_tristate(data.get("backtrack") or "")
            if axis_azimuth is None or not isfinite(axis_azimuth) or not 0 <= axis_azimuth < 360:
                self.add_error(
                    "axis_azimuth", _("Enter an axis direction from 0 to under 360 degrees.")
                )
            if gcr is None or not isfinite(gcr) or not 0 < gcr <= 1:
                self.add_error("gcr", _("Enter a ground coverage ratio above 0 up to 1."))
            if max_angle is None or not isfinite(max_angle) or not 0 < max_angle <= 90:
                self.add_error("max_angle", _("Enter a rotation limit above 0 up to 90 degrees."))
            if backtrack is None:
                self.add_error("backtrack", CHOOSE_YES_OR_NO)
            data["tilt"] = None
            data["azimuth"] = None
            data["other_description"] = ""
        elif mount == MountKind.DUAL_AXIS:
            data["tilt"] = None
            data["azimuth"] = None
            data["axis_azimuth"] = None
            data["gcr"] = None
            data["max_angle"] = None
            data["backtrack"] = ""
            data["other_description"] = ""
        elif mount == MountKind.OTHER:
            description = (data.get("other_description") or "").strip()
            if not description:
                self.add_error("other_description", OTHER_MOUNT_DESCRIPTION_REQUIRED)
            data["other_description"] = description
            data["tilt"] = None
            data["azimuth"] = None
            data["axis_azimuth"] = None
            data["gcr"] = None
            data["max_angle"] = None
            data["backtrack"] = ""

        bifacial = _parse_tristate(data.get("bifacial") or "")
        bifaciality = data.get("bifaciality")
        if bifaciality is not None and (
            bifacial is not True or not isfinite(bifaciality) or not 0 < bifaciality <= 1
        ):
            self.add_error(
                "bifaciality", _("Bifaciality must be above 0 up to 1 when bifacial is yes.")
            )
        gamma = data.get("gamma_pdc")
        if gamma is not None and (not isfinite(gamma) or not -0.01 <= gamma < 0):
            self.add_error(
                "gamma_pdc",
                _("Enter a negative temperature coefficient between -0.01 and 0 per K."),
            )
        return data


if TYPE_CHECKING:
    _ArrayFormSetBase = BaseFormSet[ArrayForm]
else:
    _ArrayFormSetBase = BaseFormSet


class BaseArrayFormSet(_ArrayFormSetBase):
    row_dc_capacity_mw: float = 0.0
    original_arrays: tuple[CapacityArray, ...] = ()
    resolved_arrays: tuple[CapacityArray, ...] = ()

    def clean(self) -> None:
        if any(self.errors):
            return
        active: list[tuple[int, ArrayForm]] = []
        for index, form in enumerate(self.forms):
            data = getattr(form, "cleaned_data", None)
            if not data or data.get("DELETE"):
                continue
            active.append((index, form))
        if not active:
            raise ValidationError(ARRAY_SHARES_SUM)

        has_share = [form.cleaned_data.get("dc_share") is not None for _, form in active]
        has_power = [form.cleaned_data.get("array_dc_mw") is not None for _, form in active]
        if all(has_share) and not any(has_power):
            shares: list[Decimal] = []
            for _, form in active:
                share = form.cleaned_data["dc_share"]
                try:
                    quantized = Decimal(share).quantize(SHARE_QUANTUM)
                except InvalidOperation as exc:
                    raise ValidationError(ARRAY_SHARES_SUM) from exc
                if quantized <= Decimal(0) or quantized > SHARE_ONE:
                    form.add_error("dc_share", ARRAY_SHARES_SUM)
                shares.append(quantized)
            if any(self.errors):
                return
            if sum(shares, Decimal(0)) != SHARE_ONE:
                raise ValidationError(ARRAY_SHARES_SUM)
            derived_shares = False
        elif all(has_power) and not any(has_share):
            powers: list[Decimal] = []
            for _, form in active:
                power = form.cleaned_data["array_dc_mw"]
                if power <= Decimal(0):
                    form.add_error("array_dc_mw", POSITIVE_CAPACITY)
                powers.append(Decimal(power))
            if any(self.errors):
                return
            row_dc = Decimal(str(self.row_dc_capacity_mw))
            if abs(sum(powers, Decimal(0)) - row_dc) > POWER_SUM_TOLERANCE:
                raise ValidationError(ARRAY_POWERS_SUM)
            shares = hamilton_shares(powers)
            if any(share <= Decimal(0) for share in shares):
                raise ValidationError(ARRAY_SHARE_TOO_SMALL)
            derived_shares = True
        else:
            raise ValidationError(SHARE_OR_POWER_ONLY)

        built: list[CapacityArray] = []
        for (index, form), share in zip(active, shares, strict=True):
            data = form.cleaned_data
            original = self.original_arrays[index] if index < len(self.original_arrays) else None
            assumed = _parse_field_list(data.get("assumed_fields") or "", ARRAY_PROVENANCE_FIELDS)
            derived = _parse_field_list(data.get("derived_fields") or "", ARRAY_PROVENANCE_FIELDS)
            mount = data["mount"]
            thermal_class = data.get("thermal_class") or None
            thermal_assumed = False
            gamma_pdc = data.get("gamma_pdc")
            gamma_assumed = False
            if mount in (MountKind.FIXED, MountKind.SINGLE_AXIS):
                if thermal_class is None:
                    thermal_class = (
                        ThermalClass.SEMI_INTEGRATED
                        if data["placement"] == ArrayPlacement.ROOF
                        else ThermalClass.FREESTANDING
                    )
                    thermal_assumed = True
                if gamma_pdc is None:
                    gamma_pdc = OPEN_BLEND_V2_TRACKER.gamma_pdc
                    gamma_assumed = True
            candidate = CapacityArray(
                dc_share=share,
                placement=data["placement"],
                mount=mount,
                tilt=data.get("tilt"),
                azimuth=data.get("azimuth"),
                axis_azimuth=data.get("axis_azimuth"),
                gcr=data.get("gcr"),
                max_angle=data.get("max_angle"),
                backtrack=_parse_tristate(data.get("backtrack") or ""),
                other_description=data.get("other_description") or "",
                bifacial=_parse_tristate(data.get("bifacial") or ""),
                bifaciality=data.get("bifaciality"),
                gamma_pdc=gamma_pdc,
                thermal_class=thermal_class,
            )
            provenance: dict[str, str] = {}
            for key in ARRAY_PROVENANCE_FIELDS:
                if original is not None and getattr(candidate, key) == getattr(original, key):
                    if key in assumed:
                        provenance[key] = "assumed"
                    elif key in derived:
                        provenance[key] = "derived"
            if derived_shares:
                provenance["dc_share"] = "derived"
            if thermal_assumed:
                provenance["thermal_class"] = "assumed"
            if gamma_assumed:
                provenance["gamma_pdc"] = "assumed"
            built.append(
                CapacityArray(
                    dc_share=candidate.dc_share,
                    placement=candidate.placement,
                    mount=candidate.mount,
                    tilt=candidate.tilt,
                    azimuth=candidate.azimuth,
                    axis_azimuth=candidate.axis_azimuth,
                    gcr=candidate.gcr,
                    max_angle=candidate.max_angle,
                    backtrack=candidate.backtrack,
                    other_description=candidate.other_description,
                    bifacial=candidate.bifacial,
                    bifaciality=candidate.bifaciality,
                    gamma_pdc=candidate.gamma_pdc,
                    thermal_class=candidate.thermal_class,
                    provenance=provenance,
                )
            )
        self.resolved_arrays = tuple(built)


ArrayFormSet: type[BaseArrayFormSet] = cast(
    type[BaseArrayFormSet],
    formset_factory(
        ArrayForm, formset=BaseArrayFormSet, extra=0, can_delete=True, min_num=1, validate_min=True
    ),
)


class StationForm(forms.Form):
    number = forms.IntegerField(
        label=_("Station number"),
        min_value=1,
        max_value=MOST_INVERTER_STATIONS,
    )
    name = forms.CharField(label=_("Name (optional)"), max_length=120, required=False)
    ac_capacity_mw = _number(_("AC power (MW, optional)"), required=False)
    inverter_make = forms.CharField(
        label=_("Inverter make (optional)"), max_length=120, required=False
    )
    assumed_fields = forms.CharField(required=False, widget=forms.HiddenInput)
    derived_fields = forms.CharField(required=False, widget=forms.HiddenInput)

    def clean(self) -> dict[str, Any]:
        data = super().clean() or {}
        if data.get("DELETE"):
            return data
        data["name"] = (data.get("name") or "").strip()
        data["inverter_make"] = (data.get("inverter_make") or "").strip()
        data["ac_capacity_mw"] = _check_positive(self, data, "ac_capacity_mw")
        return data


if TYPE_CHECKING:
    _StationFormSetBase = BaseFormSet[StationForm]
else:
    _StationFormSetBase = BaseFormSet


class BaseStationFormSet(_StationFormSetBase):
    original_stations: tuple[CapacityStation, ...] = ()
    resolved_stations: tuple[CapacityStation, ...] = ()

    def clean(self) -> None:
        if any(self.errors):
            return
        active: list[StationForm] = []
        for form in self.forms:
            data = getattr(form, "cleaned_data", None)
            if not data or data.get("DELETE"):
                continue
            active.append(form)
        if len(active) > MOST_INVERTER_STATIONS:
            raise ValidationError(STATION_COUNT_RANGE)
        numbers = sorted(form.cleaned_data["number"] for form in active)
        if numbers != list(range(1, len(active) + 1)):
            raise ValidationError(STATION_NUMBERS_CONTIGUOUS % {"count": len(active)})
        originals_by_num = {station.number: station for station in self.original_stations}
        built: list[CapacityStation] = []
        for form in sorted(active, key=lambda item: item.cleaned_data["number"]):
            data = form.cleaned_data
            original = originals_by_num.get(data["number"])
            assumed = _parse_field_list(data.get("assumed_fields") or "", STATION_PROVENANCE_FIELDS)
            derived = _parse_field_list(data.get("derived_fields") or "", STATION_PROVENANCE_FIELDS)
            candidate = CapacityStation(
                number=data["number"],
                name=data["name"],
                ac_capacity_mw=data["ac_capacity_mw"],
                inverter_make=data["inverter_make"],
            )
            provenance: dict[str, str] = {}
            for key in STATION_PROVENANCE_FIELDS:
                if original is not None and getattr(candidate, key) == getattr(original, key):
                    if key in assumed:
                        provenance[key] = "assumed"
                    elif key in derived:
                        provenance[key] = "derived"
            built.append(
                CapacityStation(
                    number=candidate.number,
                    name=candidate.name,
                    ac_capacity_mw=candidate.ac_capacity_mw,
                    inverter_make=candidate.inverter_make,
                    provenance=provenance,
                )
            )
        self.resolved_stations = tuple(built)


StationFormSet: type[BaseStationFormSet] = cast(
    type[BaseStationFormSet],
    formset_factory(StationForm, formset=BaseStationFormSet, extra=0, can_delete=True),
)


def initial_row_data(revision: int, row: Row) -> dict[str, Any]:
    if row.export_limit_mw is None:
        mode = "unknown"
        limit_value = ""
    elif row.export_limit_mw == 0:
        mode = "zero"
        limit_value = ""
    else:
        mode = "value"
        limit_value = format_plain_decimal_value(row.export_limit_mw)
    assumed = ",".join(sorted(k for k, v in row.provenance.items() if v == "assumed"))
    derived = ",".join(sorted(k for k, v in row.provenance.items() if v == "derived"))
    return {
        "expected_revision": revision,
        "export_limit_mode": mode,
        "export_limit_mw": limit_value,
        "inverter_capacity_mw": format_plain_decimal_value(row.inverter_capacity_mw),
        "storage_present": _format_tristate(row.storage.present),
        "storage_power_mw": format_plain_decimal_value(row.storage.power_mw),
        "storage_energy_mwh": format_plain_decimal_value(row.storage.energy_mwh),
        "storage_coupling": row.storage.coupling or "",
        "storage_charges_from_grid": _format_tristate(row.storage.charges_from_grid),
        "storage_in_licence": _format_tristate(row.storage.in_licence),
        "storage_in_market_unit": _format_tristate(row.storage.in_market_unit),
        "other_generation_present": _format_tristate(row.other_generation.present),
        "other_generation_kind": row.other_generation.kind,
        "other_generation_power_mw": format_plain_decimal_value(row.other_generation.power_mw),
        "other_generation_in_licence": _format_tristate(row.other_generation.in_licence),
        "other_generation_in_market_unit": _format_tristate(row.other_generation.in_market_unit),
        "assumed_fields": assumed,
        "derived_fields": derived,
    }


def initial_arrays_data(row: Row) -> list[dict[str, Any]]:
    return [
        {
            "dc_share": f"{array.dc_share:.6f}",
            "array_dc_mw": "",
            "placement": array.placement,
            "mount": array.mount,
            "tilt": format_plain_decimal_value(array.tilt),
            "azimuth": format_plain_decimal_value(array.azimuth),
            "axis_azimuth": format_plain_decimal_value(array.axis_azimuth),
            "gcr": format_plain_decimal_value(array.gcr),
            "max_angle": format_plain_decimal_value(array.max_angle),
            "backtrack": _format_tristate(array.backtrack),
            "other_description": array.other_description,
            "bifacial": _format_tristate(array.bifacial),
            "bifaciality": format_plain_decimal_value(array.bifaciality),
            "gamma_pdc": format_plain_decimal_value(array.gamma_pdc),
            "thermal_class": array.thermal_class or "",
            "assumed_fields": ",".join(
                sorted(k for k, v in array.provenance.items() if v == "assumed")
            ),
            "derived_fields": ",".join(
                sorted(k for k, v in array.provenance.items() if v == "derived")
            ),
        }
        for array in row.arrays
    ]


def initial_stations_data(row: Row) -> list[dict[str, Any]]:
    return [
        {
            "number": station.number,
            "name": station.name,
            "ac_capacity_mw": format_plain_decimal_value(station.ac_capacity_mw),
            "inverter_make": station.inverter_make,
            "assumed_fields": ",".join(
                sorted(k for k, v in station.provenance.items() if v == "assumed")
            ),
            "derived_fields": ",".join(
                sorted(k for k, v in station.provenance.items() if v == "derived")
            ),
        }
        for station in row.stations
    ]


def build_declare_layout(
    row: Row,
    row_form: LayoutRowForm,
    array_formset: BaseArrayFormSet,
    station_formset: BaseStationFormSet,
) -> DeclareLayout | None:
    if not (row_form.is_valid() and array_formset.is_valid() and station_formset.is_valid()):
        return None
    data = row_form.cleaned_data
    stations = station_formset.resolved_stations
    declared_ac = data["inverter_capacity_mw"]
    if (
        stations
        and declared_ac is not None
        and all(station.ac_capacity_mw is not None for station in stations)
    ):
        station_sum = sum((Decimal(str(s.ac_capacity_mw)) for s in stations), Decimal(0))
        declared = Decimal(str(declared_ac))
        if abs(station_sum - declared) > AC_MATCH_TOLERANCE:
            row_form.add_error(
                None,
                STATION_AC_MISMATCH
                % {
                    "sum": format_plain_decimal_value(float(station_sum)),
                    "total": format_plain_decimal_value(declared_ac),
                },
            )
            return None

    return DeclareLayout(
        entry=row.entry,
        export_limit_mw=data["resolved_export_limit_mw"],
        inverter_capacity_mw=declared_ac,
        arrays=array_formset.resolved_arrays,
        stations=stations,
        storage=StorageSpec(
            present=data["storage_bool"],
            power_mw=data["storage_power_mw"],
            energy_mwh=data["storage_energy_mwh"],
            coupling=data["storage_coupling"] or None,
            charges_from_grid=_parse_tristate(data["storage_charges_from_grid"]),
            in_licence=_parse_tristate(data["storage_in_licence"]),
            in_market_unit=_parse_tristate(data["storage_in_market_unit"]),
        ),
        other_generation=OtherGenerationSpec(
            present=data["other_bool"],
            kind=data["other_generation_kind"],
            power_mw=data["other_generation_power_mw"],
            in_licence=_parse_tristate(data["other_generation_in_licence"]),
            in_market_unit=_parse_tristate(data["other_generation_in_market_unit"]),
        ),
        provenance=row_form.provenance_map(row),
    )
