from typing import TYPE_CHECKING, Any, ClassVar, cast

from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.validators import ProhibitNullCharactersValidator
from django.db import models
from django.http import QueryDict
from django.utils.translation import gettext_lazy
from rest_framework import serializers

from pyracast.accounts.forms import (
    WORKSPACE_NAME_INVISIBLE_CHARACTER,
    WORKSPACE_NAME_MAX_LENGTH,
    WORKSPACE_NAME_REQUIRED,
    workspace_name,
)
from pyracast.accounts.models import Tenant, WorkspaceRole
from pyracast.errors import ENTER_A_VALUE, UNEXPECTED
from pyracast.plants.forecast_selection import SELECTION_MODES, SELECTION_RULES
from pyracast.regions.models import (
    NAME_INVISIBLE_CHARACTER,
    NAME_MAX_LENGTH,
    Region,
    RegionLocationChangeRequest,
)

if TYPE_CHECKING:
    from django_stubs_ext import StrOrPromise


class InputSerializer(serializers.Serializer[dict[str, Any]]):
    def run_validation(self, data: Any = serializers.empty) -> Any:
        if data is None:
            # DRF's own refusal of a null body is an untranslated literal.
            raise serializers.ValidationError({"non_field_errors": [UNEXPECTED]})
        return super().run_validation(data)

    def to_internal_value(self, data: Any) -> dict[str, Any]:
        if isinstance(data, dict) and data.keys() - self.fields.keys():
            raise serializers.ValidationError({"non_field_errors": [UNEXPECTED]})
        return cast(dict[str, Any], super().to_internal_value(data))


class FiniteFloat(serializers.FloatField):
    default_error_messages: ClassVar[dict[str, StrOrPromise]] = {
        "required": ENTER_A_VALUE,
        "above": gettext_lazy("Enter a number greater than %(limit)s."),
    }

    def __init__(self, *, above: float | None = None, **kwargs: Any) -> None:
        self.above = above
        super().__init__(**kwargs)

    def to_internal_value(self, data: Any) -> float:
        if isinstance(data, bool):
            self.fail("invalid")
        value = super().to_internal_value(data)
        if self.above is not None and value <= self.above:
            raise serializers.ValidationError(self.error_messages["above"] % {"limit": self.above})
        return value


class FiniteDecimal(serializers.DecimalField):
    default_error_messages: ClassVar[dict[str, StrOrPromise]] = {
        "required": ENTER_A_VALUE,
    }

    def __init__(self, **kwargs: Any) -> None:
        kwargs.setdefault("max_digits", None)
        kwargs.setdefault("decimal_places", None)
        kwargs.setdefault("coerce_to_string", False)
        super().__init__(**kwargs)


class PlantName(serializers.CharField):
    def __init__(self) -> None:
        super().__init__(max_length=NAME_MAX_LENGTH)
        self.validators = [
            ProhibitNullCharactersValidator(NAME_INVISIBLE_CHARACTER)
            if isinstance(validator, ProhibitNullCharactersValidator)
            else validator
            for validator in self.validators
        ]


class WorkspaceName(serializers.CharField):
    default_error_messages: ClassVar[dict[str, StrOrPromise]] = {
        "required": WORKSPACE_NAME_REQUIRED,
        "blank": WORKSPACE_NAME_REQUIRED,
        "null": WORKSPACE_NAME_REQUIRED,
    }

    def __init__(self) -> None:
        super().__init__(max_length=WORKSPACE_NAME_MAX_LENGTH)
        self.validators = [
            ProhibitNullCharactersValidator(WORKSPACE_NAME_INVISIBLE_CHARACTER)
            if isinstance(validator, ProhibitNullCharactersValidator)
            else validator
            for validator in self.validators
        ]


class TenantInput(InputSerializer):
    name = WorkspaceName()

    def validate_name(self, value: str) -> str:
        try:
            return workspace_name(value)
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages) from exc


class TenantOutput(serializers.ModelSerializer[Tenant]):
    role = serializers.ChoiceField(choices=WorkspaceRole.choices, read_only=True)
    plant_links = serializers.BooleanField(required=False)
    pending_review_count = serializers.IntegerField(allow_null=True, read_only=True)
    unread_outcome_count = serializers.IntegerField(read_only=True)
    support_changed_at = serializers.DateTimeField(allow_null=True, read_only=True)
    terms_to_accept = serializers.DateField(allow_null=True, read_only=True)

    class Meta:
        model = Tenant
        fields = (
            "id",
            "name",
            "role",
            "plant_links",
            "pending_review_count",
            "unread_outcome_count",
            "support_changed_at",
            "terms_to_accept",
        )
        read_only_fields = fields


class LocationInput(InputSerializer):
    latitude = FiniteFloat(min_value=-90, max_value=90)
    longitude = FiniteFloat(min_value=-180, max_value=180)


class RegionInput(LocationInput):
    name = PlantName()


class RegionOutput(serializers.ModelSerializer[Region]):
    """Reads `regions.review.with_review_outcome` annotations."""

    reviewed_at = serializers.DateTimeField(allow_null=True, read_only=True)
    review_reason = serializers.CharField(allow_null=True, read_only=True)

    class Meta:
        model = Region
        fields = (
            "id",
            "name",
            "latitude",
            "longitude",
            "timezone",
            "revision",
            "status",
            "reviewed_at",
            "review_reason",
        )
        read_only_fields = fields


class ResubmitInput(InputSerializer):
    expected_revision = serializers.IntegerField(min_value=1)


class LocationChangeInput(LocationInput):
    expected_revision = serializers.IntegerField(min_value=1)
    reason = serializers.CharField(max_length=1000, required=False, default="", allow_blank=True)


class LocationChangeOutput(serializers.ModelSerializer[RegionLocationChangeRequest]):
    class Meta:
        model = RegionLocationChangeRequest
        fields = (
            "id",
            "base_revision",
            "latitude",
            "longitude",
            "timezone",
            "reason",
            "status",
            "created_at",
            "reviewed_at",
            "decision_reason",
        )
        read_only_fields = fields


class SingleQueryValue(serializers.Field[Any, Any, Any, Any]):
    # DRF treats blank optional query values as absent, and Django returns the last repeated value.
    def get_value(self, dictionary: Any) -> Any:
        name = cast(str, self.field_name)
        if isinstance(dictionary, QueryDict) and name in dictionary:
            values = dictionary.getlist(name)
            return values[0] if len(values) == 1 else values
        return super().get_value(dictionary)


class SingleChoice(SingleQueryValue, serializers.ChoiceField):
    pass


def _optional_number() -> serializers.FloatField:
    return serializers.FloatField(allow_null=True, required=False)


class TimeWindowOutput(serializers.Serializer[dict[str, Any]]):
    start = serializers.DateTimeField()
    end = serializers.DateTimeField()


class DaylightOutput(serializers.Serializer[dict[str, Any]]):
    status = serializers.ChoiceField(choices=("normal", "polar_day", "polar_night"))
    sunrise = serializers.DateTimeField(allow_null=True, required=False)
    sunset = serializers.DateTimeField(allow_null=True, required=False)
    windows = TimeWindowOutput(many=True, required=False)
    duration_seconds = _optional_number()
    coverage_seconds = _optional_number()
    valid_coverage_seconds = _optional_number()
    coverage_fraction = _optional_number()
    input_coverage_seconds = _optional_number()
    input_coverage_fraction = _optional_number()
    complete = serializers.BooleanField(required=False)
    energy_mwh = _optional_number()
    partial_energy_mwh = _optional_number()


class Freshness(models.TextChoices):
    FRESH = "fresh"
    STALE = "stale"
    MISSING = "missing"
    ARCHIVED = "archived"


class StaleReason(models.TextChoices):
    COLLECTION_OVERDUE = "collection_overdue"


class ForecastOptionOutput(serializers.Serializer[Any]):
    forecast_id = serializers.IntegerField()
    fetched_at = serializers.DateTimeField()
    slot_at = serializers.DateTimeField(allow_null=True)


class ForecastSelectionOutput(serializers.Serializer[Any]):
    """Which forecast the answer shows: chosen automatically by `rule`, or by the reader."""

    mode = serializers.ChoiceField(choices=SELECTION_MODES)
    rule = serializers.ChoiceField(choices=SELECTION_RULES, allow_null=True)
    forecast_id = serializers.IntegerField(allow_null=True)
    options = ForecastOptionOutput(many=True)


class ForecastEnvelope(serializers.Serializer[dict[str, Any]]):
    date = serializers.DateField()
    timezone = serializers.CharField()
    freshness = serializers.ChoiceField(choices=Freshness.choices)
    stale_reason = serializers.ChoiceField(choices=StaleReason.choices, allow_null=True)
    unavailable_reason = serializers.ChoiceField(
        choices=(
            "configuration_unavailable",
            "forecast_unavailable",
        ),
        allow_null=True,
    )


class SelectedForecastEnvelope(ForecastEnvelope):
    selection = ForecastSelectionOutput(allow_null=True)
