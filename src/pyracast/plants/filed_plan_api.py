from datetime import UTC
from decimal import Decimal
from typing import Any

from django.utils.translation import gettext
from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.request import Request
from rest_framework.response import Response

from pyracast.accounts.attribution import shown_actor
from pyracast.accounts.authorization import member_of
from pyracast.api.errors import current_on_conflict
from pyracast.api.parsers import DecimalJSONParser
from pyracast.api.serializers import InputSerializer, SingleQueryValue
from pyracast.errors import ErrorCode
from pyracast.method_forecasts.other_figure import current_outage_figure
from pyracast.plants.api import OFFICIAL_PLAN_READ, ScopedView
from pyracast.plants.filed_plan import (
    CopiedFigure,
    Declaration,
    FiledHour,
    FiledPlanConflictError,
    FiledPlanStatus,
    filed_plan_status,
    record_filed_plan,
)
from pyracast.plants.models import FiledPlanAction, MeasurementBasis, Plant
from pyracast.plants.serializers import AwareDateTime


class SingleDate(SingleQueryValue, serializers.DateField):
    pass


class FiledPlanQuery(InputSerializer):
    date = SingleDate()


class FiledHourInput(InputSerializer):
    starts_at = AwareDateTime(default_timezone=UTC)
    energy_mwh = serializers.DecimalField(
        max_digits=15, decimal_places=6, min_value=Decimal(0), max_value=Decimal("999999999.999999")
    )


class CopiedFigureInput(InputSerializer):
    forecast_id = serializers.IntegerField(min_value=1, max_value=2**63 - 1)
    figure_stamp = serializers.RegexField(r"\A[0-9a-f]{16}\Z")
    copied_at = AwareDateTime(default_timezone=UTC)
    copied_from_trial = serializers.BooleanField()

    def run_validation(self, data: Any = serializers.empty) -> Any:
        # An absent nested figure may be explicit null, unlike a null request body.
        return None if data is None else super().run_validation(data)


class FiledPlanConfirmInput(InputSerializer):
    target_date = serializers.DateField()
    action = serializers.ChoiceField(
        choices=(FiledPlanAction.COPIED_FORECAST, FiledPlanAction.ENTERED_VALUES)
    )
    expected_revision = serializers.IntegerField(min_value=0, allow_null=True)
    declared_filed_at = AwareDateTime(default_timezone=UTC, required=False, allow_null=True)
    hours = serializers.ListField(child=FiledHourInput(), allow_empty=False, max_length=25)
    copied_figure = CopiedFigureInput(required=False, allow_null=True)

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        copied = attrs["action"] == FiledPlanAction.COPIED_FORECAST
        if copied != (attrs.get("copied_figure") is not None):
            raise serializers.ValidationError(
                {
                    "copied_figure": gettext(
                        "Include the forecast only when confirming copied values."
                    )
                }
            )
        return attrs


class FiledPlanRetractInput(InputSerializer):
    target_date = serializers.DateField()
    expected_revision = serializers.IntegerField(min_value=0)


class FiledHourOutput(serializers.Serializer[FiledHour]):
    starts_at = serializers.DateTimeField()
    ends_at = serializers.DateTimeField()
    energy_mwh = serializers.FloatField()


class FiledPlanStatusOutput(serializers.Serializer[FiledPlanStatus]):
    target_date = serializers.DateField()
    status = serializers.ChoiceField(choices=("none", "confirmed", "retracted"))
    outcome = serializers.ChoiceField(
        choices=("recorded", "revised", "retracted", "unchanged"), allow_null=True
    )
    revision = serializers.IntegerField()
    action = serializers.ChoiceField(
        source="latest.action", choices=FiledPlanAction.choices, allow_null=True
    )
    measurement_basis = serializers.ChoiceField(
        source="latest.measurement_basis", choices=MeasurementBasis.choices, allow_null=True
    )
    total_mwh = serializers.FloatField(allow_null=True)
    recorded_at = serializers.DateTimeField(source="latest.recorded_at", allow_null=True)
    declared_filed_at = serializers.DateTimeField(
        source="latest.declared_filed_at", allow_null=True
    )
    recorded_by = serializers.SerializerMethodField()
    copied_from_trial = serializers.BooleanField()
    hours = FiledHourOutput(many=True)

    @staticmethod
    def get_recorded_by(value: FiledPlanStatus) -> str | None:
        return shown_actor(value.latest.recorded_by) if value.latest else None


class FiledPlanConflictOutput(serializers.Serializer[dict[str, Any]]):
    code = serializers.ChoiceField(choices=ErrorCode.choices)
    message = serializers.CharField()
    current = FiledPlanStatusOutput()


class FiledPlanWriteView(ScopedView[Plant]):
    parser_classes = (DecimalJSONParser,)

    def save(
        self,
        request: Request,
        plant: Plant,
        values: dict[str, Any],
        declaration: Declaration | None,
    ) -> Response:
        with current_on_conflict(
            FiledPlanConflictError, lambda stale: FiledPlanStatusOutput(stale.current).data
        ):
            status = record_filed_plan(
                member_of(request._request),
                plant.region.tenant_id,
                plant.region_id,
                plant.pk,
                target_date=values["target_date"],
                expected_revision=values["expected_revision"],
                declaration=declaration,
                official_plan_read=OFFICIAL_PLAN_READ,
                replay=current_outage_figure,
            )
        return Response(FiledPlanStatusOutput(status).data)


class FiledPlanView(FiledPlanWriteView):
    @extend_schema(parameters=[FiledPlanQuery], responses=FiledPlanStatusOutput)
    def get(self, request: Request, **_kwargs: Any) -> Response:
        plant = self.plant()
        query = FiledPlanQuery(data=request.query_params)
        query.is_valid(raise_exception=True)
        status = filed_plan_status(plant, query.validated_data["date"])
        return Response(FiledPlanStatusOutput(status).data)

    @extend_schema(
        request=FiledPlanConfirmInput,
        responses={200: FiledPlanStatusOutput, 409: FiledPlanConflictOutput},
    )
    def post(self, request: Request, **_kwargs: Any) -> Response:
        plant = self.plant()
        data = FiledPlanConfirmInput(data=request.data)
        data.is_valid(raise_exception=True)
        values = data.validated_data
        copied = values.get("copied_figure")
        declaration = Declaration(
            hours=tuple(FiledHour(**hour) for hour in values["hours"]),
            declared_filed_at=values.get("declared_filed_at"),
            copied=CopiedFigure(**copied) if copied else None,
        )
        return self.save(request, plant, values, declaration)


class FiledPlanRetractView(FiledPlanWriteView):
    @extend_schema(
        request=FiledPlanRetractInput,
        responses={200: FiledPlanStatusOutput, 409: FiledPlanConflictOutput},
    )
    def post(self, request: Request, **_kwargs: Any) -> Response:
        plant = self.plant()
        data = FiledPlanRetractInput(data=request.data)
        data.is_valid(raise_exception=True)
        return self.save(request, plant, data.validated_data, None)
