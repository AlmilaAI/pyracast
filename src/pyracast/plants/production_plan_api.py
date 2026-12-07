from datetime import UTC
from decimal import Decimal
from typing import Any

from django.utils.translation import gettext
from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.request import Request
from rest_framework.response import Response

from pyracast.api.serializers import InputSerializer
from pyracast.plants.api import ScopedView
from pyracast.plants.models import MeasurementBasis, Plant
from pyracast.plants.production_plan_import import (
    PlanHourInput,
    PlanImportResult,
    PlanInput,
    import_production_plans,
)
from pyracast.plants.serializers import AwareDateTime


class ProductionPlanHourInput(InputSerializer):
    starts_at = AwareDateTime(default_timezone=UTC)
    energy_mwh = serializers.DecimalField(max_digits=15, decimal_places=6, min_value=Decimal(0))
    shortfall_cost_per_mwh = serializers.DecimalField(
        max_digits=15, decimal_places=6, required=False, allow_null=True
    )
    surplus_cost_per_mwh = serializers.DecimalField(
        max_digits=15, decimal_places=6, required=False, allow_null=True
    )
    currency = serializers.RegexField(r"\A[A-Z]{3}\Z", required=False, allow_null=True)

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        supplied = sum(
            attrs.get(key) is not None
            for key in ("shortfall_cost_per_mwh", "surplus_cost_per_mwh", "currency")
        )
        if supplied not in {0, 3}:
            raise serializers.ValidationError(
                gettext("Enter both directional costs and the currency together.")
            )
        return attrs


class ProductionPlanInput(InputSerializer):
    target_date = serializers.DateField()
    decision_at = AwareDateTime(default_timezone=UTC)
    measurement_basis = serializers.ChoiceField(choices=MeasurementBasis.choices)
    source_version = serializers.CharField(max_length=120)
    hours = serializers.ListField(child=ProductionPlanHourInput(), allow_empty=False, max_length=25)

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        hours = attrs["hours"]
        if len({hour["starts_at"] for hour in hours}) != len(hours):
            raise serializers.ValidationError({"hours": gettext("Enter one value per hour.")})
        if attrs["measurement_basis"] != MeasurementBasis.NET_EXPORT and any(
            hour.get("currency") is not None for hour in hours
        ):
            raise serializers.ValidationError(
                {"measurement_basis": gettext("Directional costs require a grid delivery plan.")}
            )
        return attrs


class ProductionPlanBatchInput(InputSerializer):
    plans = serializers.ListField(child=ProductionPlanInput(), allow_empty=False, max_length=366)

    @staticmethod
    def validate_plans(plans: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if sum(len(plan["hours"]) for plan in plans) > 2000:
            raise serializers.ValidationError(gettext("Enter no more than 2,000 hours per import."))
        if len({(plan["target_date"], plan["decision_at"]) for plan in plans}) != len(plans):
            raise serializers.ValidationError(
                gettext("Enter one plan per delivery day and decision time.")
            )
        return plans


class ProductionPlanImportOutput(serializers.Serializer[PlanImportResult]):
    plans_recorded = serializers.IntegerField()
    plans_enriched = serializers.IntegerField()
    plans_unchanged = serializers.IntegerField()


class ProductionPlanImportView(ScopedView[Plant]):
    @extend_schema(
        request=ProductionPlanBatchInput,
        responses={200: ProductionPlanImportOutput, 409: {"$ref": "#/components/schemas/Error"}},
    )
    def post(self, request: Request, **_kwargs: Any) -> Response:
        scope = self.scope()
        data = ProductionPlanBatchInput(data=request.data)
        data.is_valid(raise_exception=True)
        plans = [
            PlanInput(
                target_date=plan["target_date"],
                decision_at=plan["decision_at"],
                measurement_basis=plan["measurement_basis"],
                source_version=plan["source_version"],
                hours=[PlanHourInput(**hour) for hour in plan["hours"]],
            )
            for plan in data.validated_data["plans"]
        ]
        return Response(ProductionPlanImportOutput(import_production_plans(*scope, plans)).data)
