from typing import Any

from django.conf import settings
from django.http import Http404
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from pyracast.accounts.authorization import member_of
from pyracast.api.serializers import InputSerializer
from pyracast.links.connections import change, dashboard
from pyracast.links.contract import Row
from pyracast.links.overview import STATES


class LinkOutput(serializers.Serializer[Row]):
    account = serializers.IntegerField()
    state = serializers.ChoiceField(choices=STATES)
    last = serializers.DateTimeField(allow_null=True)
    deadline = serializers.DateField(allow_null=True)


class GrantedPlantOutput(serializers.Serializer[Row]):
    site = serializers.IntegerField()
    plant = serializers.IntegerField()
    name = serializers.CharField()
    code = serializers.CharField()
    station = serializers.CharField()
    missing = serializers.BooleanField()
    link = LinkOutput()


class StationOutput(serializers.Serializer[Row]):
    name = serializers.CharField()
    capacity_kwp = serializers.FloatField(allow_null=True)
    code = serializers.CharField()
    proposal = serializers.IntegerField(allow_null=True)


class LinkAccountOutput(serializers.Serializer[Row]):
    id = serializers.IntegerField()
    username = serializers.CharField(required=False)
    code = serializers.CharField(required=False)
    phase = serializers.ChoiceField(choices=["guide", "checking", "choose", "active", "reconnect"])
    revision = serializers.IntegerField()
    step = serializers.IntegerField()
    deadline = serializers.DateField(allow_null=True)
    failure = serializers.CharField()
    owned = serializers.BooleanField()
    host = serializers.CharField(required=False)
    next_attempt = serializers.DateTimeField(allow_null=True)
    plants = GrantedPlantOutput(many=True)
    stations = StationOutput(many=True)


class LinkPlantOutput(serializers.Serializer[Row]):
    id = serializers.IntegerField()
    name = serializers.CharField()
    capacity_kwp = serializers.FloatField()
    restricted = serializers.BooleanField()


class ConnectionsOutput(serializers.Serializer[Row]):
    accounts = LinkAccountOutput(many=True)
    plants = LinkPlantOutput(many=True)
    hosts = serializers.ListField(child=serializers.CharField())


class LinkQuery(InputSerializer):
    account = serializers.IntegerField(required=False, min_value=1, max_value=2**63 - 1)


class MatchedStation(InputSerializer):
    code = serializers.CharField(max_length=128)
    plant = serializers.IntegerField(min_value=1, max_value=2**63 - 1)


class LinkAction(LinkQuery):
    action = serializers.ChoiceField(
        choices=[
            "start",
            "guide",
            "check",
            "choose",
            "extend",
            "retry",
            "replace",
            "remove",
            "unlink",
            "cancel",
        ]
    )
    revision = serializers.IntegerField(required=False, min_value=1)
    station = serializers.CharField(max_length=128, required=False)
    choices = MatchedStation(many=True, required=False, allow_empty=False)
    step = serializers.IntegerField(min_value=1, max_value=4, required=False)
    deadline = serializers.DateField(required=False)
    host = serializers.CharField(required=False, max_length=128)

    @staticmethod
    def validate_choices(value: list[Row]) -> dict[str, int]:
        choices = {match["code"]: match["plant"] for match in value}
        if len(choices) != len(value):
            raise serializers.ValidationError({"choices": "invalid"})
        return choices


class LinkChanged(serializers.Serializer[Row]):
    id = serializers.IntegerField()


@method_decorator(never_cache, name="dispatch")
class ConnectionsView(APIView):
    def initial(self, request: Request, *args: Any, **kwargs: Any) -> None:
        if not settings.PYRACAST_PLANT_LINKS:
            raise Http404
        super().initial(request, *args, **kwargs)

    @extend_schema(parameters=[LinkQuery], responses=ConnectionsOutput)
    def get(self, request: Request, tenant_id: int) -> Response:
        query = LinkQuery(data=request.query_params)
        query.is_valid(raise_exception=True)
        result = dashboard(tenant_id, query.validated_data.get("account"))
        return Response(ConnectionsOutput(result).data)

    @extend_schema(request=LinkAction, responses=LinkChanged)
    def post(self, request: Request, tenant_id: int) -> Response:
        data = LinkAction(data=request.data)
        data.is_valid(raise_exception=True)
        pk = change(member_of(request._request), tenant_id, **data.validated_data)
        return Response({"id": pk})
