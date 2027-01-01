from typing import Any

from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from rest_framework import serializers

from pyracast.api.serializers import FiniteDecimal, FiniteFloat, InputSerializer
from pyracast.errors import ENTER_A_VALUE, UNEXPECTED
from pyracast.plants.capacity import in_force, local_day, row_state
from pyracast.plants.models import (
    GridLevel,
    LicenceKind,
    Plant,
    SchemeKind,
    SellerKind,
    SupportPriceUnit,
    ValueSource,
)
from pyracast.plants.regime import (
    SELLER_REQUIRED,
    AddRegime,
    CorrectRegime,
    DeleteRegime,
    RegimeOperation,
    RegimeRow,
    RegimeWarning,
    plant_regime,
    regime_details,
    regime_warnings,
)

LICENCE_KIND_REQUIRED = _("Choose whether the plant is licensed or unlicensed.")


class RegimeOperationInput(InputSerializer):
    operation = serializers.ChoiceField(choices=("add", "correct", "delete"))
    revision = serializers.IntegerField(min_value=1, required=False, allow_null=True, default=None)
    entry = serializers.IntegerField(min_value=1, required=False)
    first_day = serializers.DateField(required=False)
    licence_kind = serializers.ChoiceField(choices=LicenceKind.choices, required=False)
    licence_power_mwe = FiniteFloat(
        min_value=0, above=0, required=False, allow_null=True, default=None
    )
    connection_power_mw = FiniteFloat(min_value=0, required=False, allow_null=True, default=None)
    seller = serializers.ChoiceField(choices=SellerKind.choices, required=False)
    seller_other = serializers.CharField(
        max_length=200, required=False, allow_null=True, allow_blank=True, default=None
    )
    scheme = serializers.ChoiceField(
        choices=SchemeKind.choices, required=False, allow_null=True, default=None
    )
    scheme_ends_on = serializers.DateField(required=False, allow_null=True, default=None)
    support_price = FiniteDecimal(
        max_digits=12, decimal_places=6, required=False, allow_null=True, default=None
    )
    support_price_unit = serializers.ChoiceField(
        choices=SupportPriceUnit.choices, required=False, allow_null=True, default=None
    )
    purchase_start = serializers.DateField(required=False, allow_null=True, default=None)
    grid_level = serializers.ChoiceField(
        choices=GridLevel.choices, required=False, allow_null=True, default=None
    )
    feeds_consumer_at_connection_point = serializers.BooleanField(
        required=False, allow_null=True, default=None
    )

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        operation = attrs["operation"]
        if operation == "delete":
            extra = set(self.initial_data.keys()) - {"operation", "revision", "entry"}
            if extra:
                raise serializers.ValidationError({"non_field_errors": [UNEXPECTED]})
            errors: dict[str, list[Any]] = {}
            if attrs.get("revision") is None:
                errors["revision"] = [ENTER_A_VALUE]
            if "entry" not in attrs:
                errors["entry"] = [ENTER_A_VALUE]
            if errors:
                raise serializers.ValidationError(errors)
            return attrs

        required_messages = {
            "first_day": ENTER_A_VALUE,
            "licence_kind": LICENCE_KIND_REQUIRED,
        }
        if operation == "add" and attrs.get("revision") is None:
            required_messages["seller"] = SELLER_REQUIRED
        if operation == "correct":
            required_messages["entry"] = ENTER_A_VALUE
        errors = {}
        if operation == "correct" and attrs.get("revision") is None:
            errors["revision"] = [ENTER_A_VALUE]
        for name, message in sorted(required_messages.items()):
            if name not in attrs:
                errors[name] = [message]
        if errors:
            raise serializers.ValidationError(errors)
        return attrs

    def change(self) -> RegimeOperation:
        data = self.validated_data
        if data["operation"] == "delete":
            return DeleteRegime(data["entry"])
        row = RegimeRow(
            entry=data.get("entry", 0),
            first_day=data["first_day"],
            licence_kind=data["licence_kind"],
            licence_power_mwe=data.get("licence_power_mwe"),
            connection_power_mw=data.get("connection_power_mw"),
            seller=data.get("seller", ""),
            seller_other=data.get("seller_other"),
            scheme=data.get("scheme"),
            scheme_ends_on=data.get("scheme_ends_on"),
            support_price=data.get("support_price"),
            support_price_unit=data.get("support_price_unit"),
            purchase_start=data.get("purchase_start"),
            grid_level=data.get("grid_level"),
            feeds_consumer_at_connection_point=data.get("feeds_consumer_at_connection_point"),
        )
        provided = frozenset(self.initial_data.keys())
        return (
            AddRegime(row, provided=provided)
            if data["operation"] == "add"
            else CorrectRegime(row, provided=provided)
        )


class RegimeRowOutput(serializers.Serializer[dict[str, Any]]):
    entry = serializers.IntegerField()
    first_day = serializers.DateField()
    state = serializers.ChoiceField(choices=("current", "planned", "past"))
    licence_kind = serializers.ChoiceField(choices=LicenceKind.choices)
    licence_power_mwe = serializers.FloatField(allow_null=True)
    connection_power_mw = serializers.FloatField(allow_null=True)
    seller = serializers.ChoiceField(choices=SellerKind.choices)
    seller_other = serializers.CharField(allow_null=True)
    scheme = serializers.ChoiceField(choices=SchemeKind.choices, allow_null=True)
    scheme_ends_on = serializers.DateField(allow_null=True)
    support_price = serializers.FloatField(allow_null=True)
    support_price_unit = serializers.ChoiceField(choices=SupportPriceUnit.choices, allow_null=True)
    purchase_start = serializers.DateField(allow_null=True)
    grid_level = serializers.ChoiceField(choices=GridLevel.choices, allow_null=True)
    feeds_consumer_at_connection_point = serializers.BooleanField(allow_null=True)
    field_sources = serializers.DictField(
        child=serializers.ChoiceField(choices=ValueSource.choices)
    )
    warnings = serializers.ListField(child=serializers.ChoiceField(choices=RegimeWarning.choices))


class RegimeOutput(serializers.Serializer[dict[str, Any]]):
    revision = serializers.IntegerField()
    rows = RegimeRowOutput(many=True)


def serialize_plant_regime(plant: Plant, *, include_warnings: bool = True) -> dict[str, Any] | None:
    loaded = plant_regime(plant)
    if loaded is None:
        return None
    revision, rows = loaded
    today = local_day(timezone.now(), plant.region.timezone)
    current = in_force(rows, today)
    serialized = [
        {
            "entry": row.entry,
            "state": row_state(row, current, today),
            **regime_details(row),
            "warnings": (
                [warning.value for warning in regime_warnings(row)] if include_warnings else []
            ),
        }
        for row in reversed(rows)
    ]
    return {"revision": revision, "rows": serialized}
