from typing import Any

from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.request import Request
from rest_framework.response import Response

from pyracast.api.serializers import InputSerializer, SingleQueryValue
from pyracast.method_forecasts.market_clock import plant_market_clock
from pyracast.plants.api import ScopedView
from pyracast.plants.models import MeasurementBasis, Plant
from pyracast.plants.serializers import DisplayUnitsOutput

CAUSE_CHOICES = (
    "weather_update",
    "outage_edit",
    "export_limit",
    "both",
    "unchanged",
    "missing_morning",
)
UNAVAILABLE_REASON_CHOICES = (
    "configuration_unavailable",
    "forecast_unavailable",
    "forecasts_off",
)


class SingleDate(SingleQueryValue, serializers.DateField):
    pass


class MarketClockQuery(InputSerializer):
    date = SingleDate(required=False)


class MarketClockGateOutput(serializers.Serializer[dict[str, Any]]):
    closes_at = serializers.DateTimeField()
    open = serializers.BooleanField()


class MarketClockGatesOutput(serializers.Serializer[dict[str, Any]]):
    timezone = serializers.CharField()
    standard_schedule = serializers.BooleanField()
    gop = MarketClockGateOutput()
    kgup = MarketClockGateOutput()
    last_plan_update = MarketClockGateOutput()


class MarketClockSnapshotOutput(serializers.Serializer[dict[str, Any]]):
    issued_at = serializers.DateTimeField()
    updated_at = serializers.DateTimeField(allow_null=True)
    provisional_record_days = serializers.IntegerField(allow_null=True)
    outage_adjusted = serializers.BooleanField()


class MarketClockHourOutput(serializers.Serializer[dict[str, Any]]):
    start = serializers.DateTimeField()
    end = serializers.DateTimeField()
    morning_mwh = serializers.FloatField(allow_null=True)
    latest_mwh = serializers.FloatField(allow_null=True)
    delta_mwh = serializers.FloatField(allow_null=True)
    cause = serializers.ChoiceField(choices=CAUSE_CHOICES, allow_null=True)
    plan_update_closes_at = serializers.DateTimeField()
    plan_update_open = serializers.BooleanField()


class MarketClockOutput(serializers.Serializer[dict[str, Any]]):
    plant_id = serializers.IntegerField()
    date = serializers.DateField()
    timezone = serializers.CharField()
    as_of = serializers.DateTimeField()
    measurement_basis = serializers.ChoiceField(choices=MeasurementBasis.choices, allow_null=True)
    display_units = DisplayUnitsOutput()
    unavailable_reason = serializers.ChoiceField(
        choices=UNAVAILABLE_REASON_CHOICES, allow_null=True
    )
    forecasts_off_since = serializers.DateField(allow_null=True)
    morning = MarketClockSnapshotOutput(allow_null=True)
    latest = MarketClockSnapshotOutput(allow_null=True)
    cause = serializers.ChoiceField(choices=CAUSE_CHOICES, allow_null=True)
    gates = MarketClockGatesOutput(allow_null=True)
    hours = MarketClockHourOutput(many=True)


class PlantForecastMarketClockView(ScopedView[Plant]):
    @extend_schema(parameters=[MarketClockQuery], responses=MarketClockOutput)
    def get(self, request: Request, **_kwargs: Any) -> Response:
        scope = self.scope()
        query = MarketClockQuery(data=request.query_params)
        query.is_valid(raise_exception=True)
        result = plant_market_clock(*scope, target_date=query.validated_data.get("date"))
        return Response(MarketClockOutput(result).data)
