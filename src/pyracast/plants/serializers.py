from collections.abc import Mapping
from dataclasses import fields as dataclass_fields
from math import isfinite
from typing import Any, cast

from django.db import models
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from pyracast.api.serializers import (
    DaylightOutput,
    FiniteDecimal,
    FiniteFloat,
    ForecastEnvelope,
    InputSerializer,
    PlantName,
    SelectedForecastEnvelope,
    SingleChoice,
    SingleQueryValue,
)
from pyracast.change_requests.models import ProductionChangeAction
from pyracast.errors import ENTER_A_VALUE, UNEXPECTED, DomainError, ErrorCode
from pyracast.forecast_method.contract import DUAL_AXIS_MAX_TILT
from pyracast.local_time import CLOCK_PATTERN
from pyracast.metering.code_state import is_operator_hold
from pyracast.metering.models import EpiasConnection
from pyracast.metering.plant_codes import require_eic_format
from pyracast.method_forecasts.readiness import (
    ForecastReason,
    ForecastReasonActor,
    ForecastWaitCode,
    HistoryProgress,
    MissingPowerField,
    ProductionDataRemedy,
    ProgressBasis,
    plants_notices,
    registration_forecast_reasons,
)
from pyracast.plants.capacity import (
    POSITIVE_CAPACITY,
    STATION_COUNT_RANGE,
    Add,
    Correct,
    Delete,
    Operation,
    Row,
    Values,
    details,
    in_force,
    local_day,
    plant_capacity,
    row_state,
)
from pyracast.plants.day_reason import DayReason
from pyracast.plants.display_units import (
    AC_POWER_UNITS,
    DC_POWER_UNITS,
    DISPLAY_REGIMES,
    ENERGY_UNITS,
    POWER_UNITS,
    UNIT_SCALES,
    plant_display_units,
)
from pyracast.plants.forecast_selection import SELECTION_RULES
from pyracast.plants.forecasting import SCENARIO_STATUSES
from pyracast.plants.intervals import (
    FORECAST_INTERVAL_MINUTES,
    SUPPORTED_INTERVAL_MINUTES,
)
from pyracast.plants.layout import simple_assumed_mounting
from pyracast.plants.models import (
    MOST_INVERTER_STATIONS,
    ArrayPlacement,
    GridLevel,
    MeasurementBasis,
    MountingType,
    MountKind,
    ObservationQuality,
    PanelWashing,
    Plant,
    PlantConfiguration,
    ProductionObservation,
    SchemeKind,
    SellerKind,
    SnowClearing,
    StorageCoupling,
    ThermalClass,
    ValueSource,
)
from pyracast.plants.parameters import (
    MOUNTING_REQUIRED,
    PRODUCTION_START_REQUIRED,
    PlantParameters,
    declaration,
    without_negative_zero,
)
from pyracast.plants.plan_comparison import (
    BESIDE,
    COMPARISON_SIDES,
    FORECAST_NAMES,
    PLAN_COMPARISON_STATES,
    PLAN_MATCH_KINDS,
)
from pyracast.plants.production_changes import PRODUCTION_BATCH_LIMIT
from pyracast.plants.regime_api import (
    RegimeOutput,
    serialize_plant_regime,
)
from pyracast.plants.registration_rules import (
    CHOOSE_ONE,
    DIRECTION_AZIMUTH,
    OVERRIDES_NOT_ALLOWED,
    ArrayOverride,
    BuiltRegistration,
    MountCard,
    PanelDirection,
    RegistrationAnswers,
    RegistrationLicenceChoice,
    RegistrationNotKnown,
    RegistrationWarning,
    SiteEquipmentChoice,
    ZeroExportDevice,
)
from pyracast.plants.standing_forecast import MARKET_CHOICES

type Allowlist = Mapping[str, "Allowlist | None"]


def projected(value: Any, allowlist: Allowlist) -> Any:
    if isinstance(value, list | tuple):
        return [projected(item, allowlist) for item in value]
    if not isinstance(value, Mapping):
        return value
    return {
        key: item if (nested := allowlist[key]) is None else projected(item, nested)
        for key, item in cast(Mapping[str, Any], value).items()
        if key in allowlist
    }


class AwareDateTime(serializers.DateTimeField):
    def to_internal_value(self, value: Any) -> Any:
        if not isinstance(value, str):
            raise serializers.ValidationError(UNEXPECTED)
        try:
            parsed = parse_datetime(value)
        except ValueError:
            parsed = None
        if parsed is None or parsed.utcoffset() is None:
            raise serializers.ValidationError(UNEXPECTED)
        return super().to_internal_value(value)


@extend_schema_field(
    {
        "type": "string",
        "description": (
            "16 characters once spaces and invisible characters are removed; "
            "letters are upper-cased."
        ),
    }
)
class DeclaredEicField(serializers.CharField):
    def to_internal_value(self, data: Any) -> str:
        try:
            return require_eic_format(super().to_internal_value(data), field="eic")
        except DomainError as error:
            raise serializers.ValidationError(error.messages) from error


class PlantParametersInput(InputSerializer):
    name = PlantName()
    inverter_capacity_mw = FiniteFloat(
        min_value=0, above=0, allow_null=True, required=False, default=None
    )
    measurement_basis = serializers.ChoiceField(
        choices=MeasurementBasis.choices, default=MeasurementBasis.NET_EXPORT
    )
    mounting_type = serializers.ChoiceField(
        choices=MountingType.choices,
        error_messages=dict.fromkeys(("required", "null", "invalid_choice"), MOUNTING_REQUIRED),
    )
    production_start = serializers.DateField(
        error_messages=dict.fromkeys(("required", "null"), PRODUCTION_START_REQUIRED)
    )

    def parameters(self) -> PlantParameters:
        return PlantParameters(
            **{
                field.name: self.validated_data[field.name]
                for field in dataclass_fields(PlantParameters)
                if field.name in self.validated_data
            }
        )


class CapacityValueField(FiniteFloat):
    def __init__(self, **kwargs: Any) -> None:
        super().__init__(
            min_value=0,
            error_messages=dict.fromkeys(
                ("required", "null", "invalid", "min_value"), POSITIVE_CAPACITY
            ),
            **kwargs,
        )

    def to_internal_value(self, data: Any) -> float:
        value = super().to_internal_value(data)
        if not isfinite(value) or value <= 0:
            raise serializers.ValidationError(POSITIVE_CAPACITY)
        return value


class ExportLimitOperationField(FiniteFloat):
    def __init__(self, **kwargs: Any) -> None:
        super().__init__(
            min_value=0,
            allow_null=True,
            error_messages=dict.fromkeys(("invalid", "min_value"), POSITIVE_CAPACITY),
            **kwargs,
        )

    def to_internal_value(self, data: Any) -> float:
        value = super().to_internal_value(data)
        if not isfinite(value) or value < 0:
            raise serializers.ValidationError(POSITIVE_CAPACITY)
        return value


class PlantInput(PlantParametersInput):
    eic = DeclaredEicField(required=False, allow_blank=True)
    eic_registered_name = serializers.CharField(
        max_length=300, required=False, allow_blank=True, allow_null=True, default=""
    )
    scheme = serializers.ChoiceField(
        choices=SchemeKind.choices, required=False, allow_null=True, default=None
    )
    scheme_ends_on = serializers.DateField(required=False, allow_null=True, default=None)
    dc_capacity_mw = CapacityValueField()
    export_limit_mw = CapacityValueField()
    capacities_from = serializers.DateField(required=False)

    def capacity_values(self) -> Values:
        data = self.validated_data
        return Values(
            data["export_limit_mw"],
            data["dc_capacity_mw"],
            data.get("capacities_from"),
            mounting_type=data["mounting_type"],
            inverter_capacity_mw=data.get("inverter_capacity_mw"),
        )


class OptionalPowerField(FiniteFloat):
    def __init__(self, **kwargs: Any) -> None:
        super().__init__(
            min_value=0,
            allow_null=True,
            error_messages=dict.fromkeys(("invalid", "min_value"), POSITIVE_CAPACITY),
            **kwargs,
        )

    def to_internal_value(self, data: Any) -> float:
        value = super().to_internal_value(data)
        if not isfinite(value) or value <= 0:
            raise serializers.ValidationError(POSITIVE_CAPACITY)
        return value


class ArrayOverrideInput(InputSerializer):
    position = serializers.IntegerField(min_value=1)
    dc_share = serializers.DecimalField(max_digits=7, decimal_places=6, required=False)
    placement = serializers.ChoiceField(choices=ArrayPlacement.choices, required=False)
    tilt = FiniteFloat(min_value=0, max_value=90, required=False)
    azimuth = FiniteFloat(min_value=0, max_value=360, required=False)
    gamma_pdc = FiniteFloat(required=False)
    thermal_class = serializers.ChoiceField(choices=ThermalClass.choices, required=False)


class PlantRegistrationInput(InputSerializer):
    name = PlantName()
    mount_card = serializers.ChoiceField(
        choices=MountCard.choices,
        error_messages=dict.fromkeys(("required", "null", "invalid_choice"), CHOOSE_ONE),
    )
    direction = serializers.ChoiceField(
        choices=PanelDirection.choices,
        required=False,
        allow_null=True,
        default=None,
        error_messages={"invalid_choice": CHOOSE_ONE},
    )
    mount_other = serializers.CharField(
        max_length=300, required=False, allow_blank=True, allow_null=True, default=""
    )
    licence_choice = serializers.ChoiceField(
        choices=RegistrationLicenceChoice.choices,
        error_messages=dict.fromkeys(("required", "null", "invalid_choice"), CHOOSE_ONE),
    )
    seller = serializers.ChoiceField(
        choices=SellerKind.choices,
        required=False,
        allow_null=True,
        default=None,
    )
    seller_other = serializers.CharField(
        max_length=200, required=False, allow_blank=True, allow_null=True, default=""
    )
    eic = DeclaredEicField(required=False, allow_blank=True)
    eic_registered_name = serializers.CharField(
        max_length=300, required=False, allow_blank=True, allow_null=True, default=""
    )
    scheme = serializers.ChoiceField(
        choices=SchemeKind.choices, required=False, allow_null=True, default=None
    )
    scheme_ends_on = serializers.DateField(required=False, allow_null=True, default=None)
    dc_capacity_mw = CapacityValueField()
    permitted_power_mw = OptionalPowerField(required=False, default=None)
    inverter_capacity_mw = OptionalPowerField(required=False, default=None)
    zero_export_device = serializers.ChoiceField(
        choices=ZeroExportDevice.choices,
        required=False,
        allow_null=True,
        default=None,
        error_messages={"invalid_choice": CHOOSE_ONE},
    )
    production_start = serializers.DateField(
        error_messages=dict.fromkeys(("required", "null"), PRODUCTION_START_REQUIRED)
    )
    site_equipment = serializers.ChoiceField(
        choices=SiteEquipmentChoice.choices,
        error_messages=dict.fromkeys(("required", "null", "invalid_choice"), CHOOSE_ONE),
    )
    array_overrides = serializers.ListField(
        child=ArrayOverrideInput(), required=False, default=list
    )

    def to_internal_value(self, data: Any) -> dict[str, Any]:
        if (
            isinstance(data, dict)
            and data.get("mount_card") in (MountCard.TRACKER, MountCard.DUAL_AXIS, MountCard.OTHER)
            and data.get("array_overrides")
        ):
            raise serializers.ValidationError({"array_overrides": [OVERRIDES_NOT_ALLOWED]})
        return super().to_internal_value(data)

    def registration_answers(self) -> RegistrationAnswers:
        data = self.validated_data
        overrides = tuple(
            ArrayOverride(
                position=item["position"],
                dc_share=item.get("dc_share"),
                placement=item.get("placement"),
                tilt=item.get("tilt"),
                azimuth=item.get("azimuth"),
                gamma_pdc=item.get("gamma_pdc"),
                thermal_class=item.get("thermal_class"),
            )
            for item in data.get("array_overrides", ())
        )
        return RegistrationAnswers(
            name=data["name"],
            mount_card=data["mount_card"],
            direction=data.get("direction"),
            mount_other=data.get("mount_other") or "",
            licence_choice=data["licence_choice"],
            seller=data.get("seller"),
            seller_other=data.get("seller_other") or "",
            eic=data.get("eic") or "",
            eic_registered_name=data.get("eic_registered_name") or "",
            scheme=data.get("scheme"),
            scheme_ends_on=data.get("scheme_ends_on"),
            dc_capacity_mw=data["dc_capacity_mw"],
            permitted_power_mw=data.get("permitted_power_mw"),
            inverter_capacity_mw=data.get("inverter_capacity_mw"),
            zero_export_device=data.get("zero_export_device"),
            production_start=data["production_start"],
            site_equipment=data["site_equipment"],
            array_overrides=overrides,
        )


class CapacityOperationInput(InputSerializer):
    operation = serializers.ChoiceField(choices=("add", "correct", "delete"))
    revision = serializers.IntegerField(min_value=1)
    entry = serializers.IntegerField(min_value=1, required=False)
    first_day = serializers.DateField(required=False)
    dc_capacity_mw = CapacityValueField(required=False)
    export_limit_mw = ExportLimitOperationField(required=False)
    inverter_station_count = serializers.IntegerField(
        min_value=1,
        max_value=MOST_INVERTER_STATIONS,
        required=False,
        allow_null=True,
        error_messages=dict.fromkeys(
            ("invalid", "min_value", "max_value", "max_string_length"), STATION_COUNT_RANGE
        ),
        help_text="Null: not declared. Optional on add; required on correct, where null clears it.",
    )

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        operation = attrs["operation"]
        row = {"first_day", "dc_capacity_mw", "export_limit_mw"}
        required = {
            "add": row,
            "correct": row | {"entry", "inverter_station_count"},
            "delete": {"entry"},
        }[operation]
        optional = {"inverter_station_count"} if operation == "add" else set()
        values = attrs.keys() - {"operation", "revision"}
        if values - required - optional:
            raise serializers.ValidationError({"non_field_errors": [UNEXPECTED]})
        if missing := required - values:
            raise serializers.ValidationError(
                {
                    field: [POSITIVE_CAPACITY if field.endswith("_mw") else ENTER_A_VALUE]
                    for field in sorted(missing)
                }
            )
        return attrs

    def change(self) -> Operation:
        data = self.validated_data
        if data["operation"] == "delete":
            return Delete(data["entry"])
        row = Row(
            data.get("entry", 0),
            data["first_day"],
            data["export_limit_mw"],
            data["dc_capacity_mw"],
            data.get("inverter_station_count"),
        )
        return Add(row) if data["operation"] == "add" else Correct(row)


class PlantRevisionInput(PlantParametersInput):
    inverter_capacity_mw = FiniteFloat(min_value=0, above=0, allow_null=True, required=False)
    mounting_type = serializers.ChoiceField(
        choices=MountingType.choices,
        required=False,
        allow_null=True,
        error_messages={"invalid_choice": MOUNTING_REQUIRED},
    )
    expected_revision = serializers.IntegerField(
        min_value=1, help_text="The parameters_revision the change was made from."
    )


class HistoryProgressOutput(serializers.Serializer[HistoryProgress]):
    basis = serializers.ChoiceField(choices=ProgressBasis.choices)
    meter_days = serializers.IntegerField(min_value=0)
    required_meter_days = serializers.IntegerField(min_value=0)


class ForecastReasonOutput(serializers.Serializer[ForecastReason]):
    code = serializers.ChoiceField(choices=ForecastWaitCode.choices)
    actor = serializers.ChoiceField(choices=ForecastReasonActor.choices)
    first_day = serializers.DateField(allow_null=True)
    missing_field = serializers.ChoiceField(choices=MissingPowerField.choices, allow_null=True)
    mount_kind = serializers.ChoiceField(choices=MountKind.choices, allow_null=True)
    other_description = serializers.CharField(allow_null=True)
    storage_present = serializers.BooleanField(allow_null=True)
    other_generation_present = serializers.BooleanField(allow_null=True)
    remedy = serializers.ChoiceField(choices=ProductionDataRemedy.choices, allow_null=True)
    after_approval = serializers.BooleanField(allow_null=True)
    progress = HistoryProgressOutput(allow_null=True)


class PlantParametersOutput(serializers.Serializer[dict[str, Any]]):
    inverter_capacity_mw = serializers.FloatField(allow_null=True)
    measurement_basis = serializers.ChoiceField(choices=MeasurementBasis.choices)
    mounting_type = serializers.ChoiceField(choices=MountingType.choices, allow_null=True)
    forecast_reasons = ForecastReasonOutput(many=True)
    production_start = serializers.DateField()


class ConfigurationOutput(serializers.ModelSerializer[PlantConfiguration]):
    class Meta:
        model = PlantConfiguration
        fields = (
            "id",
            "revision",
            "measurement_basis",
            "production_start",
            "created_at",
        )
        read_only_fields = fields


class MarketCodeOutput(serializers.Serializer[dict[str, Any]]):
    code = serializers.CharField()
    registered_name = serializers.CharField(allow_blank=True)


FIELD_SOURCE_CHOICES = ("assumed", "derived")


class CapacityArrayOutput(serializers.Serializer[dict[str, Any]]):
    position = serializers.IntegerField()
    dc_share = serializers.CharField()
    placement = serializers.ChoiceField(choices=ArrayPlacement.choices)
    mount = serializers.ChoiceField(choices=MountKind.choices)
    tilt = serializers.FloatField(allow_null=True)
    azimuth = serializers.FloatField(allow_null=True)
    axis_azimuth = serializers.FloatField(allow_null=True)
    gcr = serializers.FloatField(allow_null=True)
    max_angle = serializers.FloatField(allow_null=True)
    backtrack = serializers.BooleanField(allow_null=True)
    other_description = serializers.CharField(allow_blank=True)
    bifacial = serializers.BooleanField(allow_null=True)
    bifaciality = serializers.FloatField(allow_null=True)
    gamma_pdc = serializers.FloatField(allow_null=True)
    thermal_class = serializers.ChoiceField(choices=ThermalClass.choices, allow_null=True)
    field_sources = serializers.DictField(
        child=serializers.ChoiceField(choices=FIELD_SOURCE_CHOICES)
    )


class CapacityStationOutput(serializers.Serializer[dict[str, Any]]):
    number = serializers.IntegerField()
    name = serializers.CharField(allow_blank=True)
    ac_capacity_mw = serializers.FloatField(allow_null=True)
    inverter_make = serializers.CharField(allow_blank=True)
    field_sources = serializers.DictField(
        child=serializers.ChoiceField(choices=FIELD_SOURCE_CHOICES)
    )


class CapacityStorageOutput(serializers.Serializer[dict[str, Any]]):
    present = serializers.BooleanField(allow_null=True)
    power_mw = serializers.FloatField(allow_null=True)
    energy_mwh = serializers.FloatField(allow_null=True)
    coupling = serializers.ChoiceField(choices=StorageCoupling.choices, allow_null=True)
    charges_from_grid = serializers.BooleanField(allow_null=True)
    in_licence = serializers.BooleanField(allow_null=True)
    in_market_unit = serializers.BooleanField(allow_null=True)


class CapacityOtherGenerationOutput(serializers.Serializer[dict[str, Any]]):
    present = serializers.BooleanField(allow_null=True)
    kind = serializers.CharField(allow_blank=True)
    power_mw = serializers.FloatField(allow_null=True)
    in_licence = serializers.BooleanField(allow_null=True)
    in_market_unit = serializers.BooleanField(allow_null=True)


class CapacityRowOutput(serializers.Serializer[dict[str, Any]]):
    entry = serializers.IntegerField()
    first_day = serializers.DateField()
    export_limit_mw = serializers.FloatField(allow_null=True)
    dc_capacity_mw = serializers.FloatField()
    inverter_capacity_mw = serializers.FloatField(allow_null=True)
    inverter_station_count = serializers.IntegerField(allow_null=True)
    state = serializers.ChoiceField(choices=("current", "planned", "past"))
    arrays = CapacityArrayOutput(many=True)
    stations = CapacityStationOutput(many=True)
    storage = CapacityStorageOutput()
    other_generation = CapacityOtherGenerationOutput()
    field_sources = serializers.DictField(
        child=serializers.ChoiceField(choices=FIELD_SOURCE_CHOICES)
    )


class CapacityOutput(serializers.Serializer[dict[str, Any]]):
    revision = serializers.IntegerField()
    rows = CapacityRowOutput(many=True)


class PanelDirectionOutput(serializers.Serializer[dict[str, Any]]):
    direction = serializers.ChoiceField(choices=PanelDirection.choices)
    azimuth = serializers.FloatField()


class RegistrationPreviewOutput(serializers.Serializer[dict[str, Any]]):
    timezone = serializers.CharField()
    measurement_basis = serializers.ChoiceField(choices=MeasurementBasis.choices)
    measurement_basis_source = serializers.ChoiceField(choices=ValueSource.choices)
    dual_axis_max_tilt = serializers.FloatField(read_only=True, allow_null=True)
    directions = PanelDirectionOutput(many=True)
    arrays = CapacityArrayOutput(many=True)
    inverter_capacity_mw = serializers.FloatField(allow_null=True)
    inverter_capacity_source = serializers.ChoiceField(choices=ValueSource.choices, allow_null=True)
    assumed_inverter_capacity_mw = serializers.FloatField(allow_null=True)
    export_limit_mw = serializers.FloatField(allow_null=True)
    seller = serializers.ChoiceField(choices=SellerKind.choices)
    seller_source = serializers.ChoiceField(choices=ValueSource.choices)
    grid_level = serializers.ChoiceField(choices=GridLevel.choices, allow_null=True)
    grid_level_source = serializers.ChoiceField(choices=ValueSource.choices, allow_null=True)
    forecast_reasons = ForecastReasonOutput(many=True)
    not_known = serializers.ListField(
        child=serializers.ChoiceField(choices=RegistrationNotKnown.choices)
    )
    warnings = serializers.ListField(
        child=serializers.ChoiceField(choices=RegistrationWarning.choices)
    )


def serialize_registration_preview(
    built: BuiltRegistration, *, timezone_name: str
) -> dict[str, Any]:
    dual_axis = any(array.mount == MountKind.DUAL_AXIS for array in built.arrays)
    payload = {
        "timezone": timezone_name,
        "dual_axis_max_tilt": DUAL_AXIS_MAX_TILT if dual_axis else None,
        "measurement_basis": built.measurement_basis,
        "measurement_basis_source": built.measurement_basis_source,
        "directions": [
            {"direction": direction, "azimuth": DIRECTION_AZIMUTH[direction]}
            for direction in PanelDirection
            if direction in DIRECTION_AZIMUTH
        ],
        "arrays": [
            {
                "position": position,
                "dc_share": f"{array.dc_share:.6f}",
                "placement": array.placement,
                "mount": array.mount,
                "tilt": without_negative_zero(array.tilt),
                "azimuth": without_negative_zero(array.azimuth),
                "axis_azimuth": without_negative_zero(array.axis_azimuth),
                "gcr": without_negative_zero(array.gcr),
                "max_angle": without_negative_zero(array.max_angle),
                "backtrack": array.backtrack,
                "other_description": array.other_description,
                "bifacial": array.bifacial,
                "bifaciality": without_negative_zero(array.bifaciality),
                "gamma_pdc": without_negative_zero(array.gamma_pdc),
                "thermal_class": array.thermal_class,
                "field_sources": dict(array.provenance),
            }
            for position, array in enumerate(built.arrays, start=1)
        ],
        "inverter_capacity_mw": without_negative_zero(built.inverter_capacity_mw),
        "inverter_capacity_source": built.inverter_capacity_source,
        "assumed_inverter_capacity_mw": without_negative_zero(built.assumed_inverter_capacity_mw),
        "export_limit_mw": without_negative_zero(built.export_limit_mw),
        "seller": built.seller,
        "seller_source": built.seller_source,
        "grid_level": built.grid_level,
        "grid_level_source": built.grid_level_source,
        "forecast_reasons": registration_forecast_reasons(built, timezone_name=timezone_name),
        "not_known": [item.value for item in built.not_known],
        "warnings": [item.value for item in built.warnings],
    }
    return dict(RegistrationPreviewOutput(payload).data)


def _customer_capacity_row(row: Row, current: Row | None, today: Any) -> dict[str, Any]:
    raw = details(row)
    return {
        "entry": row.entry,
        "first_day": raw["first_day"],
        "export_limit_mw": raw["export_limit_mw"],
        "dc_capacity_mw": raw["dc_capacity_mw"],
        "inverter_capacity_mw": raw["inverter_capacity_mw"],
        "inverter_station_count": raw["inverter_station_count"],
        "state": row_state(row, current, today),
        "arrays": [
            {k: v for k, v in item.items() if k != "provenance"}
            | {"field_sources": item["provenance"]}
            for item in raw["arrays"]
        ],
        "stations": [
            {k: v for k, v in item.items() if k != "provenance"}
            | {"field_sources": item["provenance"]}
            for item in raw["stations"]
        ],
        "storage": raw["storage"],
        "other_generation": raw["other_generation"],
        "field_sources": raw["provenance"],
    }


class DisplayUnitsOutput(serializers.Serializer[dict[str, Any]]):
    regime = serializers.ChoiceField(choices=DISPLAY_REGIMES)
    energy = serializers.ChoiceField(choices=ENERGY_UNITS)
    power = serializers.ChoiceField(choices=POWER_UNITS)
    dc_power = serializers.ChoiceField(choices=DC_POWER_UNITS)
    ac_power = serializers.ChoiceField(choices=AC_POWER_UNITS)
    scale = serializers.ChoiceField(choices=UNIT_SCALES)
    summary_step = serializers.FloatField()
    summary_decimals = serializers.IntegerField()
    hourly_step = serializers.FloatField()
    hourly_decimals = serializers.IntegerField()


class PlantOutput(serializers.ModelSerializer[Plant]):
    capacity = serializers.SerializerMethodField()
    regime = serializers.SerializerMethodField()
    display_units = serializers.SerializerMethodField()

    @extend_schema_field(CapacityOutput)
    def get_capacity(self, plant: Plant) -> dict[str, Any]:
        revision, rows = plant_capacity(plant)
        today = local_day(timezone.now(), plant.region.timezone)
        current = in_force(rows, today)
        return {
            "revision": revision,
            "rows": [_customer_capacity_row(row, current, today) for row in reversed(rows)],
        }

    @extend_schema_field(RegimeOutput(allow_null=True))
    def get_regime(self, plant: Plant) -> dict[str, Any] | None:
        return serialize_plant_regime(
            plant, include_warnings=bool(self.context.get("include_regime_warnings", True))
        )

    @extend_schema_field(DisplayUnitsOutput)
    def get_display_units(self, plant: Plant) -> dict[str, Any]:
        return dict(plant_display_units(plant).as_dict())

    region_id = serializers.IntegerField()
    forecast_interval_minutes = serializers.ChoiceField(
        choices=[(minutes, str(minutes)) for minutes in FORECAST_INTERVAL_MINUTES],
        read_only=True,
    )
    current_configuration = ConfigurationOutput(allow_null=True)
    parameters = serializers.SerializerMethodField(
        help_text="The declared values: those awaiting approval, else the current configuration."
    )
    market_code = serializers.SerializerMethodField(
        help_text="The plant's live or held market code and registered name; null when none."
    )
    readings_unavailable = serializers.BooleanField(
        default=False,
        help_text="True while the plant's readings cannot be read: its market code and forecast "
        "reasons are unknown, not absent.",
    )

    @extend_schema_field(PlantParametersOutput(allow_null=True))
    def get_parameters(self, plant: Plant) -> dict[str, Any] | None:
        record = declaration(plant)
        if record is None:
            return None
        _, rows = plant_capacity(plant)
        today = local_day(timezone.now(), plant.region.timezone)
        current = in_force(rows, today) or (rows[-1] if rows else None)
        reasons = self.context.get("forecast_reasons")
        payload = {
            "inverter_capacity_mw": current.inverter_capacity_mw if current is not None else None,
            "measurement_basis": record.measurement_basis,
            "mounting_type": simple_assumed_mounting(rows),
            "forecast_reasons": reasons[plant.pk]
            if reasons is not None
            else plants_notices([plant], now=timezone.now())[plant.pk],
            "production_start": record.production_start,
        }
        return dict(PlantParametersOutput(payload).data)

    @extend_schema_field(MarketCodeOutput(allow_null=True))
    def get_market_code(self, plant: Plant) -> dict[str, str] | None:
        if getattr(plant, "readings_unavailable", False):
            return None
        try:
            connection = plant.epiasconnection
        except EpiasConnection.DoesNotExist:
            return None
        if not connection.enabled and not is_operator_hold(connection):
            return None
        return {"code": connection.eic, "registered_name": connection.name}

    class Meta:
        model = Plant
        fields = (
            "id",
            "name",
            "region_id",
            "current_configuration",
            "parameters",
            "market_code",
            "readings_unavailable",
            "parameters_revision",
            "forecast_interval_minutes",
            "capacity",
            "regime",
            "display_units",
            "created_at",
        )
        read_only_fields = fields


class PanelCareSerializer(InputSerializer):
    parameters_revision = serializers.IntegerField(min_value=1)
    panel_washing = serializers.ChoiceField(choices=PanelWashing.choices, allow_null=True)
    snow_clearing = serializers.ChoiceField(choices=SnowClearing.choices, allow_null=True)

    @classmethod
    def of(cls, plant: Plant) -> dict[str, Any]:
        return cls(
            {
                "parameters_revision": plant.parameters_revision,
                "panel_washing": plant.panel_washing,
                "snow_clearing": plant.snow_clearing,
            }
        ).data


class PlantForecastIntervalInput(InputSerializer):
    forecast_interval_minutes = serializers.ChoiceField(
        choices=[(minutes, str(minutes)) for minutes in FORECAST_INTERVAL_MINUTES]
    )


class PlantConflict(serializers.Serializer[dict[str, Any]]):
    code = serializers.ChoiceField(choices=ErrorCode.choices)
    message = serializers.CharField()
    current = PlantOutput()


class ObservationImportOutput(serializers.Serializer[dict[str, Any]]):
    created = serializers.IntegerField()
    existing = serializers.IntegerField()
    count = serializers.IntegerField()
    ids = serializers.ListField(child=serializers.IntegerField())


class ProductionChangePreviewRow(InputSerializer):
    starts_at = AwareDateTime()
    ends_at = AwareDateTime()
    expected_revision_id = serializers.IntegerField(min_value=1, allow_null=True)
    action = serializers.ChoiceField(choices=ProductionChangeAction.choices)
    energy = FiniteDecimal(min_value=0, required=False)
    quality = serializers.ChoiceField(
        choices=ObservationQuality.choices, default=ObservationQuality.VALID
    )
    source = serializers.CharField(max_length=200, default="operator")  # type: ignore[assignment]

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        if attrs["action"] == ProductionChangeAction.SET and "energy" not in attrs:
            raise serializers.ValidationError({"energy": ENTER_A_VALUE})
        return attrs


class ProductionChangeRow(ProductionChangePreviewRow):
    expected_revert_token = serializers.CharField(max_length=100, required=False, allow_blank=False)

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        attrs = super().validate(attrs)
        if attrs["action"] == ProductionChangeAction.SET:
            if "expected_revert_token" in attrs:
                raise serializers.ValidationError({"expected_revert_token": [UNEXPECTED]})
        elif "expected_revert_token" not in attrs:
            raise serializers.ValidationError({"expected_revert_token": [UNEXPECTED]})
        return attrs


class ProductionChangesPreviewInput(InputSerializer):
    configuration_id = serializers.IntegerField(min_value=1)
    unit = serializers.ChoiceField(choices=("MWh", "kWh"))
    changes: Any = serializers.ListSerializer(
        child=ProductionChangePreviewRow(), allow_empty=False, max_length=PRODUCTION_BATCH_LIMIT
    )


class ProductionChangesInput(InputSerializer):
    configuration_id = serializers.IntegerField(min_value=1)
    unit = serializers.ChoiceField(choices=("MWh", "kWh"))
    changes: Any = serializers.ListSerializer(
        child=ProductionChangeRow(), allow_empty=False, max_length=PRODUCTION_BATCH_LIMIT
    )


class ProductionCommitInput(ProductionChangesInput):
    confirm_implausible = serializers.BooleanField(default=False)


class ObservationOutput(serializers.ModelSerializer[ProductionObservation]):
    configuration_id = serializers.IntegerField()
    supersedes_id = serializers.IntegerField(allow_null=True)
    energy_mwh = serializers.FloatField(read_only=True)

    class Meta:
        model = ProductionObservation
        fields = (
            "id",
            "configuration_id",
            "measurement_basis",
            "starts_at",
            "ends_at",
            "energy_mwh",
            "quality",
            "source",
            "created_at",
            "supersedes_id",
            "is_reverted",
        )
        read_only_fields = fields


class ProductionQuery(InputSerializer):
    start_date = serializers.DateField(required=False)
    end_date = serializers.DateField(required=False)
    resolution_minutes = serializers.ChoiceField(choices=SUPPORTED_INTERVAL_MINUTES, default=60)
    daylight_only = serializers.BooleanField(default=False)
    native_intervals = serializers.BooleanField(default=False)


FORECAST_TIME_PATTERN = rf"^{CLOCK_PATTERN.pattern}(?![\s\S])"


class PlantExportQuery(InputSerializer):
    start_date = serializers.DateField(required=False)
    end_date = serializers.DateField(required=False)


class MarketChoiceField(SingleQueryValue, serializers.ChoiceField):
    pass


class PerformanceQuery(InputSerializer):
    start_date = serializers.DateField(required=False)
    end_date = serializers.DateField(required=False)
    gate = MarketChoiceField(
        choices=MARKET_CHOICES,
        default="plan",
        help_text="The market decision whose forecast is compared. One that these days do not"
        " offer is answered with `plan`.",
    )


class IssueOutput(serializers.Serializer[Any]):
    slot_at = serializers.DateTimeField()
    issued_at = serializers.DateTimeField()
    weather_arrived_at = serializers.DateTimeField(allow_null=True, required=False, default=None)


class PerformanceHour(serializers.Serializer[dict[str, Any]]):
    start = serializers.DateTimeField()
    end = serializers.DateTimeField()
    actual_energy_mwh = serializers.FloatField(allow_null=True)
    forecast_energy_mwh = serializers.FloatField(allow_null=True)
    planned_energy_mwh = serializers.FloatField(allow_null=True)
    forecast_error_mwh = serializers.FloatField(allow_null=True)
    plan_error_mwh = serializers.FloatField(allow_null=True)
    lower_error = serializers.ChoiceField(choices=COMPARISON_SIDES, allow_null=True)
    provisional_production = serializers.BooleanField()
    outage = serializers.BooleanField()
    price_stop = serializers.BooleanField(
        required=False, help_text="Low prices are the only recorded outage of the hour."
    )
    rejected_price = serializers.FloatField(
        required=False, help_text="Final PTF below the offer minimum in TL/MWh."
    )
    zero_price = serializers.BooleanField(
        required=False,
        help_text="The final day-ahead price that the plant is paid was zero or less.",
    )
    curtailed = serializers.BooleanField()
    scored = serializers.BooleanField()


class AssumedStateOutput(serializers.Serializer[dict[str, Any]]):
    stations_in_service = serializers.IntegerField(allow_null=True)
    station_count = serializers.IntegerField(allow_null=True)
    panels_mwp = serializers.FloatField()
    since = serializers.DateField(allow_null=True)
    whole_plant = serializers.BooleanField()
    stations_back = serializers.IntegerField(
        help_text="Stations out on the day before that this day counts as in service."
    )


class ForecastBasisOutput(serializers.Serializer[dict[str, Any]]):
    panel_capacity_mwp = serializers.FloatField()
    limit_mw = serializers.FloatField(allow_null=True)
    limit_kind = serializers.ChoiceField(
        choices=("export_limit", "inverter_capacity"), allow_null=True
    )
    measurement_basis = serializers.ChoiceField(choices=MeasurementBasis.choices)
    history_from = serializers.DateField(allow_null=True)
    history_through = serializers.DateField(allow_null=True)
    meter_days = serializers.IntegerField(allow_null=True)
    simulated = serializers.BooleanField()
    configuration_assumed = serializers.BooleanField(allow_null=True)


class ForecastDayBasisOutput(ForecastBasisOutput):
    latest_usable_production_day = serializers.DateField(
        allow_null=True, required=False, default=None
    )


class PlanForecastMatchOutput(serializers.Serializer[dict[str, Any]]):
    kind = serializers.ChoiceField(choices=PLAN_MATCH_KINDS)
    forecast_time = serializers.RegexField(FORECAST_TIME_PATTERN, allow_null=True)


class ScoreEvidenceOutput(serializers.Serializer[Any]):
    provisional = serializers.ChoiceField(choices=("none", "some", "all"))
    calculated_afterwards_days = serializers.IntegerField()
    gap_mwh = serializers.FloatField(allow_null=True)
    per_interval = serializers.BooleanField()


class WorstIntervalOutput(serializers.Serializer[Any]):
    start = serializers.DateTimeField()
    ties = serializers.IntegerField()


class PerformanceDay(serializers.Serializer[dict[str, Any]]):
    evidence = ScoreEvidenceOutput()
    worst_forecast = WorstIntervalOutput(allow_null=True)
    worst_plan = WorstIntervalOutput(allow_null=True)
    date = serializers.DateField()
    forecast_name = serializers.ChoiceField(choices=FORECAST_NAMES)
    reason = serializers.ChoiceField(choices=DayReason.choices, allow_null=True)
    forecast_slot_at = serializers.DateTimeField(allow_null=True)
    forecast_updated_at = serializers.DateTimeField(allow_null=True)
    forecast_update_state = serializers.ChoiceField(choices=("updating", "failed"), required=False)
    forecast_calculated_afterwards = serializers.BooleanField()
    assumed_state = AssumedStateOutput(allow_null=True)
    provisional_production = serializers.ChoiceField(choices=("none", "some", "all"))
    provisional_record_days = serializers.IntegerField(allow_null=True)
    plan_state = serializers.ChoiceField(choices=PLAN_COMPARISON_STATES)
    compared_intervals = serializers.IntegerField()
    forecast_error_total_mwh = serializers.FloatField(allow_null=True)
    forecast_error_average_mwh = serializers.FloatField(allow_null=True)
    forecast_error_share = serializers.FloatField(allow_null=True)
    plan_error_share = serializers.FloatField(allow_null=True)
    plan_error_total_mwh = serializers.FloatField(allow_null=True)
    plan_error_average_mwh = serializers.FloatField(allow_null=True)
    lower_error = serializers.ChoiceField(choices=COMPARISON_SIDES, allow_null=True)
    plan_matches_forecast = PlanForecastMatchOutput(allow_null=True)
    score_intervals = serializers.IntegerField()
    hours = PerformanceHour(many=True)


class PerformanceMonth(serializers.Serializer[dict[str, Any]]):
    start_date = serializers.DateField()
    end_date = serializers.DateField()
    requested_days = serializers.IntegerField()
    compared_days = serializers.IntegerField()
    daylight_intervals = serializers.IntegerField()
    compared_intervals = serializers.IntegerField()
    forecast_name = serializers.ChoiceField(choices=FORECAST_NAMES)
    plan_state = serializers.ChoiceField(choices=PLAN_COMPARISON_STATES)
    forecast_error_share = serializers.FloatField(allow_null=True)
    plan_error_share = serializers.FloatField(allow_null=True)
    lower_error = serializers.ChoiceField(choices=COMPARISON_SIDES, allow_null=True)


class PerformanceOutput(PerformanceMonth):
    evidence = ScoreEvidenceOutput()
    tenant_id = serializers.IntegerField()
    workspace_name = serializers.CharField()
    region_id = serializers.IntegerField()
    plant_id = serializers.IntegerField()
    configuration_id = serializers.IntegerField(allow_null=True)
    timezone = serializers.CharField()
    first_forecast_date = serializers.DateField(allow_null=True)
    first_daily_forecast_date = serializers.DateField(allow_null=True)
    evaluated_at = serializers.DateTimeField()
    gate = serializers.ChoiceField(
        choices=MARKET_CHOICES,
        allow_null=True,
        help_text="The choice that is answered, null where there is none to make.",
    )
    gates = serializers.ListField(child=serializers.ChoiceField(choices=MARKET_CHOICES))
    beside = serializers.ChoiceField(
        choices=BESIDE,
        allow_null=True,
        help_text="What every plan field and `lower_error: plan` hold: the filed plan, or our own"
        " forecast that stood when the plan was due.",
    )
    comparison_interval_minutes = serializers.ChoiceField(choices=FORECAST_INTERVAL_MINUTES)
    all_provisional = serializers.BooleanField()
    forecast_error_total_mwh = serializers.FloatField(allow_null=True)
    forecast_error_average_mwh = serializers.FloatField(allow_null=True)
    plan_error_total_mwh = serializers.FloatField(allow_null=True)
    plan_error_average_mwh = serializers.FloatField(allow_null=True)
    display_units = DisplayUnitsOutput()
    months = PerformanceMonth(many=True)
    days = PerformanceDay(many=True)


class DaylightWindowOutput(serializers.Serializer[dict[str, Any]]):
    starts_at = serializers.DateTimeField()
    ends_at = serializers.DateTimeField()


class ProductionDayOutput(serializers.Serializer[dict[str, Any]]):
    date = serializers.DateField()
    daylight_windows = DaylightWindowOutput(many=True)
    total_mwh = serializers.FloatField(allow_null=True)
    complete = serializers.BooleanField()


class ProductionValueOutput(serializers.Serializer[dict[str, Any]]):
    energy_mwh = serializers.FloatField()
    quality = serializers.CharField()
    source = serializers.CharField()  # type: ignore[assignment]
    source_kind = serializers.CharField()
    provisional = serializers.BooleanField()
    aggregated = serializers.BooleanField()


class RevertIntervalOutput(serializers.Serializer[dict[str, Any]]):
    starts_at = serializers.DateTimeField()
    ends_at = serializers.DateTimeField()
    energy_mwh = serializers.FloatField()
    quality = serializers.ChoiceField(choices=ObservationQuality.choices)
    source_kind = serializers.ChoiceField(choices=("earlier_entered", "meter"))
    provisional = serializers.BooleanField()


class RevertOutcomeOutput(serializers.Serializer[dict[str, Any]]):
    intervals = RevertIntervalOutput(many=True)
    token = serializers.CharField()


class ProductionChangePreviewOutput(serializers.Serializer[dict[str, Any]]):
    starts_at = serializers.DateTimeField()
    ends_at = serializers.DateTimeField()
    revert_effective = RevertOutcomeOutput(allow_null=True)


class ProductionChangesPreviewOutput(serializers.Serializer[dict[str, Any]]):
    changes = ProductionChangePreviewOutput(many=True)


class ProductionProviderOutput(serializers.Serializer[dict[str, Any]]):
    starts_at = serializers.DateTimeField()
    ends_at = serializers.DateTimeField()
    energy_mwh = serializers.FloatField()
    quality = serializers.CharField()
    source_kind = serializers.CharField()
    provisional = serializers.BooleanField()


class ProductionIntervalOutput(serializers.Serializer[dict[str, Any]]):
    starts_at = serializers.DateTimeField()
    ends_at = serializers.DateTimeField()
    observation = ObservationOutput(allow_null=True)
    other_basis_observations = ObservationOutput(many=True)
    revision_id = serializers.IntegerField(allow_null=True)
    effective = ProductionValueOutput(allow_null=True)
    revert_effective = RevertOutcomeOutput(allow_null=True)
    provider_originals = ProductionProviderOutput(many=True)
    can_edit = serializers.BooleanField()
    can_revert = serializers.BooleanField()
    edit_unavailable_reason = serializers.CharField(allow_null=True)
    can_propose = serializers.BooleanField()
    can_propose_revert = serializers.BooleanField()
    proposal_unavailable_reason = serializers.CharField(allow_null=True)
    pending_request_id = serializers.IntegerField(allow_null=True)


class ProductionHistoryOutput(serializers.Serializer[dict[str, Any]]):
    plant_id = serializers.IntegerField()
    configuration_id = serializers.IntegerField(allow_null=True)
    timezone = serializers.CharField()
    start_date = serializers.DateField()
    end_date = serializers.DateField()
    resolution_minutes = serializers.ChoiceField(choices=SUPPORTED_INTERVAL_MINUTES)
    native_intervals = serializers.BooleanField()
    days = ProductionDayOutput(many=True)
    intervals = ProductionIntervalOutput(many=True)


class EmptyInput(InputSerializer):
    pass


class PlantForecastQuery(InputSerializer):
    date = serializers.DateField()
    forecast_id = serializers.IntegerField(min_value=1, required=False)
    resolution_minutes = SingleChoice(
        choices=[(minutes, str(minutes)) for minutes in FORECAST_INTERVAL_MINUTES],
        required=False,
    )


class SelectedFigureQuery(PlantForecastQuery):
    expected_stamp = serializers.RegexField(r"^[0-9a-f]{16}$", required=False)


class PlantForecastExportQuery(SelectedFigureQuery):
    offer = serializers.DecimalField(
        max_digits=12,
        decimal_places=2,
        required=False,
        help_text="Expected minimum in TL/MWh for a day-ahead offer upload.",
    )


class PlantReturnHoursQuery(SelectedFigureQuery):
    return_at = serializers.RegexField(r"^\d+(,\d+){0,2}$", required=False)

    def validate_return_at(self, value: str) -> tuple[int, ...]:
        return tuple(int(part) for part in value.split(","))


class RetrospectiveIntervalOutput(serializers.Serializer[dict[str, Any]]):
    start = serializers.DateTimeField()
    end = serializers.DateTimeField()
    mean_power_mw = serializers.FloatField(allow_null=True, required=False)
    energy_mwh = serializers.FloatField(allow_null=True, required=False)
    partial_energy_mwh = serializers.FloatField(allow_null=True, required=False)
    coverage_fraction = serializers.FloatField(allow_null=True, required=False)
    complete = serializers.BooleanField(required=False)


class PowerIntervalOutput(RetrospectiveIntervalOutput):
    quality_flags = serializers.ListField(child=serializers.CharField(), required=False)


class PlantResultConfigurationOutput(serializers.Serializer[dict[str, Any]]):
    id = serializers.IntegerField()
    revision = serializers.IntegerField()
    dc_capacity_mw = serializers.FloatField(allow_null=True)
    export_limit_mw = serializers.FloatField(allow_null=True)
    inverter_capacity_mw = serializers.FloatField(allow_null=True)
    measurement_basis = serializers.CharField()


class RetrospectiveOutput(serializers.Serializer[dict[str, Any]]):
    start = serializers.DateTimeField(required=False)
    end = serializers.DateTimeField(required=False)
    resolution_minutes = serializers.IntegerField(required=False)
    energy_mwh = serializers.FloatField(allow_null=True, required=False)
    partial_energy_mwh = serializers.FloatField(allow_null=True, required=False)
    coverage_fraction = serializers.FloatField(allow_null=True, required=False)
    complete = serializers.BooleanField(required=False)
    daylight = DaylightOutput(required=False)
    intervals = RetrospectiveIntervalOutput(many=True, required=False)


class PlantForecastResultOutput(RetrospectiveOutput):
    """Energy in MWh and mean power in MW on the measurement basis of the plant."""

    limit_mw = serializers.FloatField(allow_null=True, required=False)
    quality_flags = serializers.ListField(child=serializers.CharField(), required=False)
    intervals = PowerIntervalOutput(many=True, required=False)
    configuration = PlantResultConfigurationOutput(required=False)


class OutageScenarioOutput(serializers.Serializer[dict[str, Any]]):
    evaluated_at = serializers.DateTimeField()
    status = serializers.ChoiceField(choices=SCENARIO_STATUSES)
    incident_revision_ids = serializers.ListField(child=serializers.IntegerField())
    incidents = serializers.ListField(child=serializers.DictField())
    result = PlantForecastResultOutput()


FIGURE_KEYS: Allowlist = dict.fromkeys(
    (
        "start",
        "end",
        "resolution_minutes",
        "energy_mwh",
        "partial_energy_mwh",
        "coverage_fraction",
        "complete",
    )
)
INTERVAL_KEYS: Allowlist = dict.fromkeys(
    (
        "start",
        "end",
        "mean_power_mw",
        "energy_mwh",
        "partial_energy_mwh",
        "coverage_fraction",
        "complete",
    )
)
RETROSPECTIVE_KEYS: Allowlist = {
    **FIGURE_KEYS,
    "daylight": {
        **dict.fromkeys(
            (
                "status",
                "sunrise",
                "sunset",
                "duration_seconds",
                "coverage_seconds",
                "valid_coverage_seconds",
                "coverage_fraction",
                "input_coverage_seconds",
                "input_coverage_fraction",
                "complete",
                "energy_mwh",
                "partial_energy_mwh",
            )
        ),
        "windows": dict.fromkeys(("start", "end")),
    },
    "intervals": INTERVAL_KEYS,
}
RESULT_KEYS: Allowlist = {
    **RETROSPECTIVE_KEYS,
    **dict.fromkeys(("limit_mw", "quality_flags")),
    "intervals": {**INTERVAL_KEYS, "quality_flags": None},
    "configuration": dict.fromkeys(
        (
            "id",
            "revision",
            "dc_capacity_mw",
            "inverter_capacity_mw",
            "export_limit_mw",
            "measurement_basis",
        )
    ),
}
SCENARIO_KEYS: Allowlist = {
    **dict.fromkeys(("evaluated_at", "status", "incident_revision_ids", "result")),
    "incidents": dict.fromkeys(
        (
            "id",
            "incident_id",
            "revision_id",
            "revision",
            "recorded_at",
            "kind",
            "starts_at",
            "ends_at",
            "effect",
            "stations_out",
            "available_dc_mw",
            "grid_limit_mw",
            "available_inverter_mw",
            "available_export_mw",
            "declared_configuration_id",
            "cancelled_at",
        )
    ),
}


def _project_figure(value: Any, keys: Allowlist) -> dict[str, Any]:
    result: dict[str, Any] = projected(value, keys)
    if (daylight := result.get("daylight")) is not None:
        daylight.setdefault("input_coverage_seconds", None)
        daylight.setdefault("input_coverage_fraction", None)
    return result


def _forecast_result(value: Any) -> dict[str, Any]:
    result = _project_figure(value, RESULT_KEYS)
    for interval in result["intervals"]:
        interval.setdefault("quality_flags", [])
    return result


@extend_schema_field(PlantForecastResultOutput(allow_null=True))
class PlantForecastResultField(serializers.JSONField):
    def to_representation(self, value: Any) -> Any:
        return _forecast_result(super().to_representation(value))


class RetrospectiveValueOutput(RetrospectiveOutput):
    assumed_state = AssumedStateOutput(allow_null=True)
    forecast_basis = ForecastDayBasisOutput(allow_null=True)


@extend_schema_field(RetrospectiveValueOutput(allow_null=True))
class RetrospectiveField(serializers.JSONField):
    def to_representation(self, value: Any) -> Any:
        result = _project_figure(super().to_representation(value), RETROSPECTIVE_KEYS)
        for key, serializer in (
            ("assumed_state", AssumedStateOutput),
            ("forecast_basis", ForecastDayBasisOutput),
        ):
            item = value.get(key)
            result[key] = serializer(item).data if item else None
        return result


@extend_schema_field(OutageScenarioOutput(allow_null=True))
class OutageScenarioField(serializers.JSONField):
    def to_representation(self, value: Any) -> Any:
        scenario = projected(super().to_representation(value), SCENARIO_KEYS)
        scenario["result"] = _forecast_result(scenario["result"])
        return scenario


class OtherFigureOutput(serializers.Serializer[dict[str, Any]]):
    assumption = serializers.ChoiceField(
        choices=("outage_over", "outage_goes_on", "no_outage"),
        help_text="What the figure assumes instead: the outage without an end is over, the one "
        "with an end goes on, or there is none.",
    )
    result = PlantForecastResultOutput()


@extend_schema_field(OtherFigureOutput(allow_null=True))
class OtherFigureField(serializers.JSONField):
    def to_representation(self, value: Any) -> Any:
        figure: Any = super().to_representation(value)
        return {
            "assumption": figure["assumption"],
            "result": _forecast_result(figure["result"]),
        }


class ForecastUpdateOutput(serializers.Serializer[dict[str, Any]]):
    state = serializers.ChoiceField(choices=("none", "updated", "updating", "failed"))
    updated_at = serializers.DateTimeField(allow_null=True)
    late = serializers.BooleanField(default=False)


class LastMailOutput(serializers.Serializer[dict[str, Any]]):
    state = serializers.ChoiceField(
        choices=("trial", "ends", "goes_on"),
        help_text="`ends` once the firm was told, `goes_on` when the day it was told fell away.",
    )
    day = serializers.DateField()


COUNTED_OUTAGE_EFFECTS = ("plant_stopped", "stations_out", "reduced_capacity", "grid_limit")


class DayOutageOutput(serializers.Serializer[dict[str, Any]]):
    effect = serializers.ChoiceField(choices=COUNTED_OUTAGE_EFFECTS)
    starts_at = serializers.DateTimeField()
    ends_at = serializers.DateTimeField(allow_null=True)
    stations_out = serializers.ListField(child=serializers.IntegerField(min_value=1))
    available_dc_mw = serializers.FloatField(allow_null=True)
    grid_limit_mw = serializers.FloatField(required=False)
    low_price = serializers.BooleanField(required=False)


class ReturnHourChoiceOutput(serializers.Serializer[dict[str, Any]]):
    value = serializers.CharField()

    def get_fields(self) -> dict[str, serializers.Field[Any, Any, Any, Any]]:
        return {**super().get_fields(), "label": serializers.CharField()}


class ReturnHourOutageOutput(serializers.Serializer[dict[str, Any]]):
    choice = serializers.CharField()

    def get_fields(self) -> dict[str, serializers.Field[Any, Any, Any, Any]]:
        return {**super().get_fields(), "label": serializers.CharField()}


class ReturnHourTrialOutput(serializers.Serializer[dict[str, Any]]):
    outages = ReturnHourOutageOutput(many=True)
    choices = ReturnHourChoiceOutput(many=True)
    result = PlantForecastResultOutput()
    plan_column = serializers.CharField(allow_null=True)


class ReturnHoursEnvelopeOutput(serializers.Serializer[dict[str, Any]]):
    figure_stamp = serializers.CharField(allow_null=True)
    trial = ReturnHourTrialOutput(allow_null=True)


class ReferenceHourOutput(serializers.Serializer[dict[str, Any]]):
    start = serializers.DateTimeField()
    energy_mwh = serializers.FloatField(allow_null=True)
    delta_mwh = serializers.FloatField(allow_null=True)


class ForecastReferenceOutput(serializers.Serializer[dict[str, Any]]):
    kind = serializers.ChoiceField(choices=("kgup_forecast", "confirmed", "published"))
    at = serializers.DateTimeField()
    hours = ReferenceHourOutput(many=True)


class PlanDeadlinesOutput(serializers.Serializer[dict[str, Any]]):
    sale = serializers.DateTimeField()
    plan = serializers.DateTimeField()
    intraday_open = serializers.DateTimeField()
    day_start = serializers.DateTimeField()
    revision_minutes = serializers.IntegerField()
    intraday_minutes = serializers.IntegerField()


class ActualHourOutput(serializers.Serializer[dict[str, Any]]):
    start = serializers.DateTimeField()
    end = serializers.DateTimeField()
    energy_mwh = serializers.FloatField()
    provisional = serializers.BooleanField()


class HourlyOfferOutput(serializers.Serializer[dict[str, Any]]):
    upload = serializers.BooleanField()
    grid_unknown = serializers.BooleanField()
    minimum = serializers.FloatField()
    levels = serializers.ListField(child=serializers.FloatField())
    lots = serializers.ListField(child=serializers.ListField(child=serializers.IntegerField()))


class PlantForecastOutput(SelectedForecastEnvelope):
    offer = HourlyOfferOutput(required=False)
    kgup_eligible = serializers.BooleanField(default=False)
    inverter_capacity_mw = serializers.FloatField(allow_null=True, default=None)
    reference = ForecastReferenceOutput(allow_null=True, default=None)
    plan_deadlines = PlanDeadlinesOutput(allow_null=True, default=None)
    actual_hours = ActualHourOutput(many=True, default=list)
    tenant_id = serializers.IntegerField()
    workspace_name = serializers.CharField()
    region_id = serializers.IntegerField()
    plant_name = serializers.CharField()
    forecast_basis = ForecastDayBasisOutput(allow_null=True)
    assumed_state = AssumedStateOutput(allow_null=True, default=None)
    provisional_record_days = serializers.IntegerField(allow_null=True, default=None)
    production_by_upload = serializers.BooleanField(default=False)
    has_confirmed_file = serializers.BooleanField(
        default=False,
        help_text="True until a forecast counts the plant's newest confirmed production file.",
    )
    old_production_day = serializers.DateField(allow_null=True, default=None)
    forecasts_off_since = serializers.DateField(
        allow_null=True,
        default=None,
        help_text="Set on a coming day that is not shown because the plant's forecasts are off.",
    )
    last_mail = LastMailOutput(
        allow_null=True,
        default=None,
        help_text="The plant's last forecast email, where one is named.",
    )
    readings_unavailable = serializers.BooleanField(
        default=False,
        help_text="True while the plant's readings cannot be read: what the page tells from them "
        "(old production, latest usable day, reasons for the wait) is unknown.",
    )
    forecast_update = ForecastUpdateOutput()
    refresh_state = serializers.ChoiceField(
        choices=("none", "calculating", "failed"), default="none"
    )
    forecast_reasons = ForecastReasonOutput(many=True)
    plant_id = serializers.IntegerField()
    as_of = serializers.DateTimeField(
        help_text="How far the forecast itself reaches: on a past day its cutoff, not the present."
    )
    answered_at = serializers.DateTimeField(help_text="When the server gave this answer.")
    configuration_id = serializers.IntegerField(allow_null=True)
    issue = IssueOutput(allow_null=True, default=None)
    result = PlantForecastResultField(allow_null=True)
    outage_scenario = OutageScenarioField(allow_null=True, default=None)
    other_figure = OtherFigureField(allow_null=True, default=None)
    return_hours_available = serializers.BooleanField(default=False)
    day_outages = DayOutageOutput(many=True, default=list)
    price_awaited = serializers.BooleanField(
        default=False,
        help_text="Final prices, by which the system enters low-price stops, are still to come.",
    )
    zero_price_hours = serializers.ListField(
        child=serializers.DateTimeField(),
        default=list,
        help_text="Starts of the daylight hours whose final day-ahead price, which the plant is "
        "paid, is zero or less.",
    )
    retrospective = RetrospectiveField(allow_null=True, default=None)
    figure_stamp = serializers.CharField(allow_null=True, default=None)


ROWS_PER_DAY_LIMIT = 104


class ForecastDayRowOutput(serializers.Serializer[Any]):
    """Energy in MWh on the measurement basis of the plant."""

    start = serializers.DateTimeField()
    end = serializers.DateTimeField()
    mwh = serializers.FloatField(allow_null=True)
    affected_mwh = serializers.FloatField(allow_null=True)


AFFECTED_DAY_STATUSES = ("outage_over", "outage_goes_on", "no_outage", "unknown_impact")


class AffectedDayOutput(serializers.Serializer[Any]):
    status = serializers.ChoiceField(choices=AFFECTED_DAY_STATUSES)
    total_mwh = serializers.FloatField(allow_null=True)

    def get_fields(self) -> dict[str, serializers.Field[Any, Any, Any, Any]]:
        return {**super().get_fields(), "partial": serializers.BooleanField()}


class DayUnavailableReason(models.TextChoices):
    CONFIGURATION_UNAVAILABLE = "configuration_unavailable"
    FORECAST_UNAVAILABLE = "forecast_unavailable"
    CALCULATION_OUT_OF_RANGE = ErrorCode.CALCULATION_OUT_OF_RANGE.value


class ForecastDayOutput(ForecastEnvelope):
    day_outages = DayOutageOutput(many=True, required=False)
    assumed_state = AssumedStateOutput(allow_null=True)
    forecast_basis = ForecastDayBasisOutput(allow_null=True)
    provisional_record_days = serializers.IntegerField(allow_null=True, default=None)
    updated_at = serializers.DateTimeField(allow_null=True)
    calculated_afterwards = serializers.BooleanField()
    outage_unknown = serializers.BooleanField(default=False)
    full_stop = serializers.BooleanField(default=False)
    daylight_windows = DaylightWindowOutput(many=True, allow_null=True, required=False)
    unavailable_reason = serializers.ChoiceField(
        choices=DayUnavailableReason.choices, allow_null=True
    )
    issue = IssueOutput(allow_null=True, default=None)
    rule = serializers.ChoiceField(choices=SELECTION_RULES, allow_null=True)
    total_mwh = serializers.FloatField(allow_null=True)

    def get_fields(self) -> dict[str, serializers.Field[Any, Any, Any, Any]]:
        return {
            **super().get_fields(),
            "partial": serializers.BooleanField(),
            "affected": AffectedDayOutput(allow_null=True),
            "rows": serializers.ListField(
                child=ForecastDayRowOutput(), max_length=ROWS_PER_DAY_LIMIT
            ),
        }


class ProductionDayRowOutput(serializers.Serializer[Any]):
    start = serializers.DateTimeField()
    end = serializers.DateTimeField()
    mwh = serializers.FloatField(allow_null=True)
    quality = serializers.CharField(allow_null=True)

    def get_fields(self) -> dict[str, serializers.Field[Any, Any, Any, Any]]:
        return {
            **super().get_fields(),
            "source": serializers.CharField(allow_null=True),
            "provisional": serializers.BooleanField(allow_null=True),
        }


class SavedProductionDayOutput(serializers.Serializer[Any]):
    date = serializers.DateField()
    timezone = serializers.CharField()
    daylight_windows = DaylightWindowOutput(many=True, allow_null=True, required=False)
    total_mwh = serializers.FloatField(allow_null=True)
    complete = serializers.BooleanField()
    rows = serializers.ListField(child=ProductionDayRowOutput(), max_length=ROWS_PER_DAY_LIMIT)


class PlantDaysOutput(serializers.Serializer[Any]):
    tenant_id = serializers.IntegerField()
    workspace_name = serializers.CharField()
    region_id = serializers.IntegerField()
    plant_id = serializers.IntegerField()
    name = serializers.CharField()
    today = serializers.DateField()
    timezone = serializers.CharField()
    display_units = DisplayUnitsOutput()
    forecast = ForecastDayOutput(many=True)
    production = SavedProductionDayOutput(many=True)


class ErrorCostQuery(InputSerializer):
    month = serializers.CharField(required=False)


class ErrorCostDisplayQuery(ErrorCostQuery):
    whole_tl = serializers.BooleanField(default=False)


class ErrorCostPairOutput(serializers.Serializer[Any]):
    imbalance_tl = serializers.CharField(allow_null=True)
    kupst_tl = serializers.CharField(allow_null=True)


class ErrorCostPlanOutput(ErrorCostPairOutput):
    imbalance_hours = serializers.IntegerField()
    kupst_hours = serializers.IntegerField()
    kupst_lower_bound = serializers.BooleanField()


class BillingSegmentOutput(serializers.Serializer[Any]):
    seller = serializers.ChoiceField(choices=("self", "aggregator", "other"))
    seller_other = serializers.CharField(allow_null=True)
    from_day = serializers.DateField()
    to_day = serializers.DateField()


class FaultSurchargeSegmentOutput(serializers.Serializer[Any]):
    threshold = serializers.IntegerField()
    increase_percent = serializers.IntegerField()
    from_day = serializers.DateField()
    to_day = serializers.DateField()


class MonthRateNoteOutput(serializers.Serializer[Any]):
    code = serializers.CharField()
    title = serializers.CharField()
    unit = serializers.CharField()
    value = serializers.CharField()
    from_day = serializers.DateField()
    to_day = serializers.DateField()
    decision_first_day = serializers.DateField()
    decision_title = serializers.CharField()
    article = serializers.CharField()
    gazette_url = serializers.URLField()
    is_final = serializers.BooleanField()


class SupportLossOutput(serializers.Serializer[Any]):
    total_tl = serializers.CharField(allow_null=True)
    priced_hours = serializers.IntegerField()
    plan_tl = serializers.CharField(allow_null=True)
    forecast_tl = serializers.CharField(allow_null=True)
    difference_tl = serializers.CharField(allow_null=True)
    hours = serializers.IntegerField()
    plan_only_hours = serializers.IntegerField()
    plan_only_tl = serializers.CharField(allow_null=True)
    plan_mwh = serializers.FloatField(allow_null=True)
    candidate_mwh = serializers.FloatField(allow_null=True)
    lower_bound = serializers.BooleanField()
    provisional = serializers.BooleanField()
    not_calculated_by_reason = serializers.DictField(child=serializers.IntegerField())


class HourErrorCostOutput(serializers.Serializer[Any]):
    support_loss = SupportLossOutput(required=False)
    final_plan_mwh = serializers.FloatField(allow_null=True, required=False)
    start = serializers.DateTimeField()
    end = serializers.DateTimeField()
    outage = serializers.BooleanField()
    group = serializers.ChoiceField(choices=("compared", "no_forecast", "not_calculated"))
    reason = serializers.ChoiceField(
        choices=(
            "quarter_hour",
            "rate_missing",
            "curtailed",
            "grid_outage",
            "missing_output",
            "missing_plan",
            "price_out_of_range",
            "missing_price",
        ),
        allow_null=True,
    )
    actual_energy_mwh = serializers.FloatField(allow_null=True)
    planned_energy_mwh = serializers.FloatField(allow_null=True)
    forecast_energy_mwh = serializers.FloatField(allow_null=True)
    ptf = serializers.CharField(allow_null=True)
    smf = serializers.CharField(allow_null=True)
    direction = serializers.ChoiceField(choices=("short", "surplus", "balanced"), allow_null=True)
    plan_imbalance_tl = serializers.CharField(allow_null=True)
    plan_kupst_tl = serializers.CharField(allow_null=True)
    forecast_imbalance_tl = serializers.CharField(allow_null=True)
    forecast_kupst_tl = serializers.CharField(allow_null=True)
    provisional_production = serializers.BooleanField()
    imbalance_open = serializers.BooleanField()


class DayErrorCostOutput(serializers.Serializer[Any]):
    support_loss = SupportLossOutput(required=False)
    support_pending = serializers.BooleanField(required=False)
    compared_basis = serializers.ChoiceField(choices=("settled", "provisional", "none"))
    excluded_basis = serializers.ChoiceField(choices=("settled", "provisional", "none"))
    date = serializers.DateField()
    compared_hours = serializers.IntegerField()
    outage_hours = serializers.IntegerField()
    no_forecast_hours = serializers.IntegerField()
    not_calculated_hours = serializers.IntegerField()
    not_calculated_by_reason = serializers.DictField(child=serializers.IntegerField())
    compared_plan = ErrorCostPlanOutput(allow_null=True)
    compared_forecast = ErrorCostPairOutput(allow_null=True)
    compared_difference = ErrorCostPairOutput(allow_null=True)
    no_forecast_plan = ErrorCostPlanOutput(allow_null=True)
    compared_plan_imbalance_open = serializers.BooleanField()
    compared_forecast_imbalance_open = serializers.BooleanField()
    no_forecast_imbalance_open = serializers.BooleanField()
    forecast_slot_at = serializers.DateTimeField(allow_null=True)
    forecast_calculated_afterwards = serializers.BooleanField()
    provisional_production = serializers.BooleanField()
    hours = HourErrorCostOutput(many=True)


class ErrorCostOutput(serializers.Serializer[Any]):
    support_loss = SupportLossOutput(required=False)
    support_pending = serializers.BooleanField(required=False)
    compared_basis = serializers.ChoiceField(choices=("settled", "provisional", "none"))
    excluded_basis = serializers.ChoiceField(choices=("settled", "provisional", "none"))
    tenant_id = serializers.IntegerField()
    workspace_name = serializers.CharField()
    region_id = serializers.IntegerField()
    plant_id = serializers.IntegerField()
    timezone = serializers.CharField()
    month = serializers.CharField()
    start_date = serializers.DateField()
    end_date = serializers.DateField()
    month_end = serializers.DateField()
    is_partial_month = serializers.BooleanField()
    evaluated_at = serializers.DateTimeField()
    display_units = DisplayUnitsOutput()
    quarter_hour_unsupported = serializers.BooleanField()
    rates_missing_all = serializers.BooleanField()
    kupst_plan = serializers.ChoiceField(choices=("first", "last"), required=False)
    plan_mode = serializers.ChoiceField(choices=("paired", "no_plan", "unpublished_2027"))
    production_basis = serializers.ChoiceField(choices=("settled", "provisional", "none"))
    compared_hours = serializers.IntegerField()
    compared_days = serializers.IntegerField()
    calculated_afterwards_days = serializers.IntegerField()
    compared_plan = ErrorCostPlanOutput(allow_null=True)
    compared_forecast = ErrorCostPairOutput(allow_null=True)
    compared_difference = ErrorCostPairOutput(allow_null=True)
    outage_hours = serializers.IntegerField()
    no_forecast_hours = serializers.IntegerField()
    no_forecast_plan = ErrorCostPlanOutput(allow_null=True)
    not_calculated_hours = serializers.IntegerField()
    not_calculated_by_reason = serializers.DictField(child=serializers.IntegerField())
    billing_segments = BillingSegmentOutput(many=True)
    compared_billing = BillingSegmentOutput(many=True)
    excluded_billing = BillingSegmentOutput(many=True)
    has_fixed_support = serializers.BooleanField()
    support_billing = BillingSegmentOutput(many=True, required=False)
    compared_plan_imbalance_open = serializers.BooleanField()
    compared_forecast_imbalance_open = serializers.BooleanField()
    no_forecast_imbalance_open = serializers.BooleanField()
    any_rate_not_final = serializers.BooleanField()
    fault_surcharge_segments = FaultSurchargeSegmentOutput(many=True)
    rates_used = MonthRateNoteOutput(many=True)
    days = DayErrorCostOutput(many=True)
