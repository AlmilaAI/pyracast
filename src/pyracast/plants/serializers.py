from dataclasses import fields as dataclass_fields
from datetime import time
from math import isfinite
from typing import Any

from django.db import models
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.utils.translation import gettext
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from pyracast.api.public import Allowlist, projected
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
from pyracast.errors import ENTER_A_VALUE, UNEXPECTED, UNKNOWN_FORECAST_TIME, DomainError, ErrorCode
from pyracast.forecasts.selection import REQUESTED_MODES, SELECTION_RULES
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
    plant_forecast_reasons,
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
from pyracast.plants.compared_hours import ComparedHour, DisplayedComparedHour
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
    Plant,
    PlantConfiguration,
    ProductionObservation,
    SellerKind,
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
    COMPARISON_CLOSERS,
    PLAN_AVAILABILITIES,
    PLAN_MODES,
    ComparisonVerdict,
    PlanComparisonDay,
    PlanComparisonHour,
    PlanComparisonSummary,
    PlanSource,
)
from pyracast.plants.plan_financial_scenario import PlanFinancialScenario
from pyracast.plants.plan_source import MARKET_GATES
from pyracast.plants.production_changes import PRODUCTION_BATCH_LIMIT
from pyracast.plants.regime_api import (
    RegimeOutput,
    serialize_plant_regime,
)
from pyracast.plants.registration_rules import (
    CHOOSE_ONE,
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
    SurplusToGrid,
)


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


class PermittedPowerField(FiniteFloat):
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
    dc_capacity_mw = CapacityValueField()
    permitted_power_mw = PermittedPowerField(required=False, default=None)
    surplus_to_grid = serializers.ChoiceField(
        choices=SurplusToGrid.choices,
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
            and data.get("mount_card") in (MountCard.TRACKER, MountCard.OTHER)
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
            dc_capacity_mw=data["dc_capacity_mw"],
            permitted_power_mw=data.get("permitted_power_mw"),
            surplus_to_grid=data.get("surplus_to_grid"),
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
    meter_hours = serializers.IntegerField(min_value=0)
    required_meter_hours = serializers.IntegerField(min_value=0)
    daylight_hours = serializers.IntegerField(min_value=0, allow_null=True)
    required_daylight_hours = serializers.IntegerField(min_value=0)
    as_of = serializers.DateField()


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


class RegistrationPreviewOutput(serializers.Serializer[dict[str, Any]]):
    timezone = serializers.CharField()
    measurement_basis = serializers.ChoiceField(choices=MeasurementBasis.choices)
    measurement_basis_source = serializers.ChoiceField(choices=ValueSource.choices)
    arrays = CapacityArrayOutput(many=True)
    inverter_capacity_mw = serializers.FloatField(allow_null=True)
    inverter_capacity_source = serializers.ChoiceField(choices=ValueSource.choices, allow_null=True)
    export_limit_mw = serializers.FloatField(allow_null=True)
    export_limit_source = serializers.ChoiceField(choices=ValueSource.choices, allow_null=True)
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
    payload = {
        "timezone": timezone_name,
        "measurement_basis": built.measurement_basis,
        "measurement_basis_source": built.measurement_basis_source,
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
        "export_limit_mw": without_negative_zero(built.export_limit_mw),
        "export_limit_source": built.export_limit_source,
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
            plant, include_commercial_terms=bool(self.context.get("include_commercial_terms", True))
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
            else plant_forecast_reasons(plant),
            "production_start": record.production_start,
        }
        return dict(PlantParametersOutput(payload).data)

    @extend_schema_field(MarketCodeOutput(allow_null=True))
    def get_market_code(self, plant: Plant) -> dict[str, str] | None:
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
            "parameters_revision",
            "forecast_interval_minutes",
            "capacity",
            "regime",
            "display_units",
            "created_at",
        )
        read_only_fields = fields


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


class ForecastTimeField(SingleQueryValue, serializers.RegexField):
    pass


_CUSTOMER_PLAN_SOURCES: dict[PlanSource, str] = {
    "epias_first_kgup": "first_kgup",
    "company": "company",
}
_INTERNAL_PLAN_SOURCES = {public: internal for internal, public in _CUSTOMER_PLAN_SOURCES.items()}


class _ComparisonSourceOutput(serializers.ChoiceField):
    def to_representation(self, value: Any) -> Any:
        return _CUSTOMER_PLAN_SOURCES.get(value, value)


class PerformanceQuery(InputSerializer):
    start_date = serializers.DateField(required=False)
    end_date = serializers.DateField(required=False)
    forecast_time = ForecastTimeField(
        FORECAST_TIME_PATTERN,
        required=False,
        trim_whitespace=False,
        error_messages={"invalid": UNKNOWN_FORECAST_TIME, "blank": UNKNOWN_FORECAST_TIME},
    )
    plan_mode = SingleChoice(choices=PLAN_MODES, default="live")
    plan_source = SingleChoice(choices=tuple(_INTERNAL_PLAN_SOURCES), required=False)

    @staticmethod
    def validate_forecast_time(value: str) -> time:
        return time.fromisoformat(value)

    @staticmethod
    def validate_plan_source(value: str) -> PlanSource:
        return _INTERNAL_PLAN_SOURCES[value]

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        if attrs["plan_mode"] == "automatic" and attrs.get("plan_source") == "company":
            message = gettext("Automatic plan comparison requires First KGÜP.")
            raise serializers.ValidationError({"plan_source": message})
        return attrs


class IssueOutput(serializers.Serializer[Any]):
    slot_at = serializers.DateTimeField()
    issued_at = serializers.DateTimeField()


class PerformanceHour(serializers.Serializer[ComparedHour | DisplayedComparedHour]):
    start = serializers.DateTimeField()
    end = serializers.DateTimeField()
    measured_energy_mwh = serializers.FloatField(allow_null=True)
    predicted_energy_mwh = serializers.FloatField(allow_null=True)
    error_mwh = serializers.FloatField(allow_null=True)
    provisional_production = serializers.BooleanField()
    scored = serializers.BooleanField()


class PlanCostOutput(serializers.CharField):
    def to_representation(self, value: object) -> str:
        if not value:
            return "0"
        digits = format(value, "f")
        return digits.rstrip("0").rstrip(".") if "." in digits else digits


class ComparisonVerdictOutput(serializers.Serializer[ComparisonVerdict]):
    closer = serializers.ChoiceField(choices=COMPARISON_CLOSERS)
    margin_mwh = serializers.FloatField()
    error_reduction_percent = serializers.IntegerField(allow_null=True)


class PlanComparisonHourOutput(serializers.Serializer[PlanComparisonHour]):
    start = serializers.DateTimeField()
    end = serializers.DateTimeField()
    planned_energy_mwh = serializers.FloatField()
    forecast_energy_mwh = serializers.FloatField(allow_null=True)
    actual_energy_mwh = serializers.FloatField(allow_null=True)
    plan_error_mwh = serializers.FloatField(allow_null=True)
    forecast_error_mwh = serializers.FloatField(allow_null=True)
    closer = serializers.ChoiceField(choices=COMPARISON_CLOSERS, allow_null=True)
    provisional_production = serializers.BooleanField()
    scored = serializers.BooleanField()
    plan_cost = PlanCostOutput(allow_null=True)
    pyracast_cost = PlanCostOutput(allow_null=True)
    savings = PlanCostOutput(allow_null=True)
    currency = serializers.CharField(allow_null=True)


class AssumedStateOutput(serializers.Serializer[dict[str, Any]]):
    stations_in_service = serializers.IntegerField(allow_null=True)
    station_count = serializers.IntegerField(allow_null=True)
    panels_mwp = serializers.FloatField()
    since = serializers.DateField(allow_null=True)
    whole_plant = serializers.BooleanField()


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


class PlanComparisonDayOutput(serializers.Serializer[PlanComparisonDay]):
    forecast_basis = ForecastBasisOutput(allow_null=True)
    source = _ComparisonSourceOutput(choices=tuple(_INTERNAL_PLAN_SOURCES))  # type: ignore[assignment]
    measurement_basis = serializers.ChoiceField(choices=MeasurementBasis.choices, allow_null=True)
    measurement_basis_matches = serializers.BooleanField()
    decision_at = serializers.DateTimeField(allow_null=True)
    comparison_cutoff_at = serializers.DateTimeField()
    forecast_slot_at = serializers.DateTimeField(allow_null=True)
    forecast_issued_at = serializers.DateTimeField(allow_null=True)
    forecast_calculated_at = serializers.DateTimeField(allow_null=True)
    forecast_configuration_assumed = serializers.BooleanField(allow_null=True)
    planned_hours = serializers.IntegerField()
    matched_hours = serializers.IntegerField()
    planned_energy_mwh = serializers.FloatField(allow_null=True)
    forecast_energy_mwh = serializers.FloatField(allow_null=True)
    plan_error_mwh = serializers.FloatField(allow_null=True)
    forecast_error_mwh = serializers.FloatField(allow_null=True)
    plan_hourly_mae_mwh = serializers.FloatField(allow_null=True)
    forecast_hourly_mae_mwh = serializers.FloatField(allow_null=True)
    hourly_verdict = ComparisonVerdictOutput(allow_null=True)
    daily_verdict = ComparisonVerdictOutput(allow_null=True)
    hours = PlanComparisonHourOutput(many=True)


class PlanFinancialScenarioOutput(serializers.Serializer[PlanFinancialScenario]):
    status = serializers.ChoiceField(choices=("available", "unavailable"))
    reason = serializers.ChoiceField(
        choices=(
            "no_matched_hours",
            "missing_costs",
            "mixed_currencies",
            "unsupported_basis",
            "out_of_range",
        ),
        allow_null=True,
    )
    currency = serializers.CharField(allow_null=True)
    matched_hours = serializers.IntegerField()
    priced_hours = serializers.IntegerField()
    plan_cost = PlanCostOutput(allow_null=True)
    pyracast_cost = PlanCostOutput(allow_null=True)
    savings = PlanCostOutput(allow_null=True)


class PlanComparisonOutput(serializers.Serializer[PlanComparisonSummary]):
    mode = serializers.ChoiceField(choices=PLAN_MODES)
    source = _ComparisonSourceOutput(choices=tuple(_INTERNAL_PLAN_SOURCES))  # type: ignore[assignment]
    availability = serializers.ChoiceField(choices=PLAN_AVAILABILITIES)
    live_forecast_days = serializers.IntegerField()
    historical_forecast_days = serializers.IntegerField()
    historical_assumed_days = serializers.IntegerField()
    incompatible_plan_days = serializers.IntegerField()
    matched_hours = serializers.IntegerField()
    planned_hours = serializers.IntegerField()
    provisional_hours = serializers.IntegerField()
    compared_hour_days = serializers.IntegerField()
    forecast_closer_days = serializers.IntegerField()
    plan_closer_days = serializers.IntegerField()
    equal_days = serializers.IntegerField()
    compared_plan_days = serializers.IntegerField()
    plan_daily_mae_mwh = serializers.FloatField(allow_null=True)
    forecast_daily_mae_mwh = serializers.FloatField(allow_null=True)
    plan_hourly_mae_mwh = serializers.FloatField(allow_null=True)
    forecast_hourly_mae_mwh = serializers.FloatField(allow_null=True)
    plan_hourly_error_sum_mwh = serializers.FloatField(allow_null=True)
    forecast_hourly_error_sum_mwh = serializers.FloatField(allow_null=True)
    hourly_verdict = ComparisonVerdictOutput(allow_null=True)
    hourly_total_verdict = ComparisonVerdictOutput(allow_null=True)
    daily_verdict = ComparisonVerdictOutput(allow_null=True)
    financial_scenario = PlanFinancialScenarioOutput(allow_null=True)


class CountedGateHourOutput(serializers.Serializer[dict[str, Any]]):
    start = serializers.DateTimeField()
    end = serializers.DateTimeField()
    energy_mwh = serializers.FloatField(allow_null=True)


class CountedGateForecastOutput(serializers.Serializer[dict[str, Any]]):
    gate = serializers.ChoiceField(choices=MARKET_GATES)
    gate_at = serializers.DateTimeField()
    availability_limit_at = serializers.DateTimeField()
    forecast_slot_at = serializers.DateTimeField(allow_null=True)
    energy_mwh = serializers.FloatField(allow_null=True)
    reason = serializers.ChoiceField(choices=DayReason.choices, allow_null=True)
    hours = CountedGateHourOutput(many=True)


class CountedDayForecastsOutput(serializers.Serializer[dict[str, Any]]):
    sale = CountedGateForecastOutput()
    plan = CountedGateForecastOutput()


class PerformanceDay(serializers.Serializer[dict[str, Any]]):
    forecast_basis = ForecastBasisOutput(allow_null=True)
    date = serializers.DateField()
    status = serializers.ChoiceField(choices=("matched", "missing"))
    reason = serializers.ChoiceField(choices=DayReason.choices, allow_null=True)
    issue = IssueOutput(allow_null=True, default=None)
    forecast_slot_at = serializers.DateTimeField(allow_null=True)
    comparison_interval_minutes = serializers.ChoiceField(choices=FORECAST_INTERVAL_MINUTES)
    measured_energy_mwh = serializers.FloatField(allow_null=True)
    predicted_energy_mwh = serializers.FloatField(allow_null=True)
    error_mwh = serializers.FloatField(allow_null=True)
    provisional_production = serializers.ChoiceField(choices=("none", "some", "all"))
    matched_intervals = serializers.IntegerField()
    interval_mae_mw = serializers.FloatField(allow_null=True)
    hours = PerformanceHour(many=True)
    plan_comparison = PlanComparisonDayOutput(allow_null=True)
    counted_forecasts = CountedDayForecastsOutput(allow_null=True)


class PerformanceOutput(serializers.Serializer[dict[str, Any]]):
    tenant_id = serializers.IntegerField()
    workspace_name = serializers.CharField()
    region_id = serializers.IntegerField()
    plant_id = serializers.IntegerField()
    configuration_id = serializers.IntegerField(allow_null=True)
    timezone = serializers.CharField()
    start_date = serializers.DateField()
    end_date = serializers.DateField()
    evaluated_at = serializers.DateTimeField()
    forecast_times = serializers.ListField(child=serializers.RegexField(FORECAST_TIME_PATTERN))
    forecast_time = serializers.RegexField(FORECAST_TIME_PATTERN, allow_null=True)
    comparison_interval_minutes = serializers.ChoiceField(choices=FORECAST_INTERVAL_MINUTES)
    requested_days = serializers.IntegerField()
    matched_days = serializers.IntegerField()
    daily_mae_mwh = serializers.FloatField(allow_null=True)
    matched_intervals = serializers.IntegerField()
    interval_mae_mw = serializers.FloatField(
        allow_null=True, help_text="Mean absolute power error over compared daylight intervals."
    )
    plan_comparison = PlanComparisonOutput()
    display_units = DisplayUnitsOutput()
    days = PerformanceDay(many=True)


class DaylightWindowOutput(serializers.Serializer[dict[str, Any]]):
    starts_at = serializers.DateTimeField()
    ends_at = serializers.DateTimeField()


class ProductionDayOutput(serializers.Serializer[dict[str, Any]]):
    date = serializers.DateField()
    available_count = serializers.IntegerField()
    recorded_count = serializers.IntegerField()
    missing_count = serializers.IntegerField()
    sunrise = serializers.DateTimeField(allow_null=True)
    sunset = serializers.DateTimeField(allow_null=True)
    daylight_status = serializers.ChoiceField(choices=("normal", "polar_day", "polar_night"))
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
    available_start_date = serializers.DateField(allow_null=True)
    available_end_date = serializers.DateField(allow_null=True)
    start_date = serializers.DateField()
    end_date = serializers.DateField()
    resolution_minutes = serializers.ChoiceField(choices=SUPPORTED_INTERVAL_MINUTES)
    native_intervals = serializers.BooleanField()
    slot_scope = serializers.ChoiceField(choices=("daylight", "full_day"))
    daylight_policy = serializers.CharField()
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
    selection_mode = SingleChoice(choices=REQUESTED_MODES, required=False)
    as_issued = serializers.BooleanField(default=False)

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        if "forecast_id" in attrs and "selection_mode" in attrs:
            raise serializers.ValidationError({"selection_mode": [UNEXPECTED]})
        return attrs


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
    status = serializers.ChoiceField(choices=("estimated", "unknown_impact"))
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
    forecast_basis = ForecastBasisOutput(allow_null=True)


@extend_schema_field(RetrospectiveValueOutput(allow_null=True))
class RetrospectiveField(serializers.JSONField):
    def to_representation(self, value: Any) -> Any:
        result = _project_figure(super().to_representation(value), RETROSPECTIVE_KEYS)
        for key, serializer in (
            ("assumed_state", AssumedStateOutput),
            ("forecast_basis", ForecastBasisOutput),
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


class ForecastUpdateOutput(serializers.Serializer[dict[str, Any]]):
    state = serializers.ChoiceField(choices=("none", "updated", "updating", "failed"))
    updated_at = serializers.DateTimeField(allow_null=True)
    as_issued_available = serializers.BooleanField()
    showing_as_issued = serializers.BooleanField()


class PlantForecastOutput(SelectedForecastEnvelope):
    tenant_id = serializers.IntegerField()
    workspace_name = serializers.CharField()
    region_id = serializers.IntegerField()
    plant_name = serializers.CharField()
    forecast_basis = ForecastBasisOutput(allow_null=True)
    assumed_state = AssumedStateOutput(allow_null=True, default=None)
    forecast_update = ForecastUpdateOutput()
    forecast_reasons = ForecastReasonOutput(many=True)
    plant_id = serializers.IntegerField()
    as_of = serializers.DateTimeField()
    configuration_id = serializers.IntegerField(allow_null=True)
    issue = IssueOutput(allow_null=True, default=None)
    result = PlantForecastResultField(allow_null=True)
    outage_scenario = OutageScenarioField(allow_null=True, default=None)
    retrospective = RetrospectiveField(allow_null=True, default=None)


ROWS_PER_DAY_LIMIT = 104


class ForecastDayRowOutput(serializers.Serializer[Any]):
    """Energy in MWh on the measurement basis of the plant."""

    start = serializers.DateTimeField()
    end = serializers.DateTimeField()
    mwh = serializers.FloatField(allow_null=True)
    affected_mwh = serializers.FloatField(allow_null=True)


class AffectedDayOutput(serializers.Serializer[Any]):
    status = serializers.ChoiceField(choices=("estimated", "unknown_impact"))
    total_mwh = serializers.FloatField(allow_null=True)

    def get_fields(self) -> dict[str, serializers.Field[Any, Any, Any, Any]]:
        return {**super().get_fields(), "partial": serializers.BooleanField()}


class DayUnavailableReason(models.TextChoices):
    CONFIGURATION_UNAVAILABLE = "configuration_unavailable"
    FORECAST_UNAVAILABLE = "forecast_unavailable"
    CALCULATION_OUT_OF_RANGE = ErrorCode.CALCULATION_OUT_OF_RANGE.value


class ForecastDayOutput(ForecastEnvelope):
    assumed_state = AssumedStateOutput(allow_null=True)
    forecast_basis = ForecastBasisOutput(allow_null=True)
    updated_at = serializers.DateTimeField(allow_null=True)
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
