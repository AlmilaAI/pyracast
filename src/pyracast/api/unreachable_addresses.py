from django.utils import timezone
from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from pyracast.accounts.authorization import access_of
from pyracast.api.serializers import InputSerializer
from pyracast.notifications.models import UnreachableState
from pyracast.notifications.unreachable_decisions import (
    CardKind,
    Decision,
    UnreachableCard,
    decide,
    unreachable_cards,
)


class UnreachableCardOutput(serializers.Serializer[UnreachableCard]):
    id = serializers.IntegerField()
    kind = serializers.ChoiceField(choices=[kind.value for kind in CardKind])
    address = serializers.CharField()
    came_back = serializers.ListField(child=serializers.CharField())
    state = serializers.ChoiceField(choices=UnreachableState.choices)
    returned_on = serializers.DateField()
    user_id = serializers.IntegerField(allow_null=True)
    changed_to = serializers.CharField(allow_blank=True)
    mailed = serializers.BooleanField()
    only_reader_of = serializers.ListField(child=serializers.CharField())


class UnreachableAddressesOutput(serializers.Serializer[dict[str, object]]):
    addresses = UnreachableCardOutput(many=True)


class UnreachableDecisionInput(InputSerializer):
    decision = serializers.ChoiceField(choices=[decision.value for decision in Decision])


class UnreachableAddressesView(APIView):
    @extend_schema(responses=UnreachableAddressesOutput)
    def get(self, _request: Request, tenant_id: int) -> Response:
        cards = unreachable_cards(tenant_id)
        return Response(UnreachableAddressesOutput({"addresses": cards}).data)


class UnreachableAddressView(APIView):
    @extend_schema(request=UnreachableDecisionInput, responses={204: None})
    def post(self, request: Request, tenant_id: int, entry_id: int) -> Response:
        data = UnreachableDecisionInput(data=request.data)
        data.is_valid(raise_exception=True)
        decide(
            access_of(request._request),
            tenant_id,
            entry_id,
            Decision(data.validated_data["decision"]),
            timezone.now(),
        )
        return Response(status=204)
