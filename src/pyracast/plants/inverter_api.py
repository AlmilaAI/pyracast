from django.http import Http404
from django.utils import timezone
from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.request import Request
from rest_framework.response import Response

from pyracast.api.links import LinkView
from pyracast.links.contract import Row
from pyracast.links.inverters import inverter_report, plant_readings


class InverterOutput(serializers.Serializer[Row]):
    id = serializers.IntegerField()
    serial = serializers.CharField()
    address = serializers.BooleanField()
    station = serializers.CharField()
    last = serializers.DateTimeField(allow_null=True)
    idle = serializers.BooleanField()
    missing = serializers.BooleanField()
    since = serializers.DateTimeField(allow_null=True)
    power_kw = serializers.FloatField(allow_null=True)
    current = serializers.BooleanField()
    day_kwh = serializers.FloatField(allow_null=True)


class InvertersOutput(serializers.Serializer[Row]):
    as_of = serializers.DateTimeField()
    daylight = serializers.BooleanField()
    quarter = serializers.DateTimeField(allow_null=True)
    observed = serializers.IntegerField()
    unassigned = serializers.IntegerField()
    power_kw = serializers.FloatField(allow_null=True)
    idle_kw = serializers.FloatField(allow_null=True)
    devices = InverterOutput(many=True)


class InvertersView(LinkView):
    @extend_schema(responses=InvertersOutput)
    def get(self, request: Request, tenant_id: int, region_id: int, plant_id: int) -> Response:
        now = timezone.now()
        readings = plant_readings(tenant_id, plant_id, now, region=region_id)
        if readings is None:
            raise Http404
        return Response(InvertersOutput(inverter_report(readings, now)).data)
