from drf_spectacular.utils import extend_schema
from rest_framework.generics import GenericAPIView
from rest_framework.request import Request
from rest_framework.response import Response

from pyracast.accounts.authorization import access_of, is_workspace_administrator
from pyracast.api.errors import current_on_conflict
from pyracast.plants.models import MarketParticipant
from pyracast.plants.participant import (
    MarketParticipantConflictError,
    participant_snapshot,
    save_balance_group_membership,
    save_participant,
)
from pyracast.plants.regime_api import (
    BalanceGroupOperationInput,
    MarketParticipantConflict,
    MarketParticipantInput,
    MarketParticipantOutput,
    serialize_participant,
)


class MarketParticipantView(GenericAPIView[MarketParticipant]):
    @extend_schema(responses=MarketParticipantOutput)
    def get(self, request: Request, tenant_id: int) -> Response:
        return Response(
            serialize_participant(
                participant_snapshot(
                    tenant_id,
                    include_warnings=is_workspace_administrator(request._request),
                )
            )
        )

    @extend_schema(
        request=MarketParticipantInput,
        responses={200: MarketParticipantOutput, 409: MarketParticipantConflict},
    )
    def put(self, request: Request, tenant_id: int) -> Response:
        data = MarketParticipantInput(data=request.data)
        data.is_valid(raise_exception=True)
        validated = data.validated_data
        with current_on_conflict(
            MarketParticipantConflictError,
            lambda stale: serialize_participant(stale.current),
        ):
            snapshot = save_participant(
                access_of(request._request),
                tenant_id,
                expected_revision=validated["expected_revision"],
                organization_id=validated.get("organization_id"),
                name=validated.get("name"),
            )
        return Response(serialize_participant(snapshot))


class BalanceGroupMembershipView(GenericAPIView[MarketParticipant]):
    @extend_schema(
        request=BalanceGroupOperationInput,
        responses={200: MarketParticipantOutput, 409: MarketParticipantConflict},
    )
    def post(self, request: Request, tenant_id: int) -> Response:
        data = BalanceGroupOperationInput(data=request.data)
        data.is_valid(raise_exception=True)
        validated = data.validated_data
        with current_on_conflict(
            MarketParticipantConflictError,
            lambda stale: serialize_participant(stale.current),
        ):
            snapshot = save_balance_group_membership(
                access_of(request._request),
                tenant_id,
                expected_revision=validated["expected_revision"],
                operation=validated["operation"],
                membership_id=validated.get("membership_id"),
                starts_on=validated.get("starts_on"),
                ends_before=validated.get("ends_before"),
                group_name=validated.get("group_name"),
                group_code=validated.get("group_code"),
                damping_pct=validated.get("damping_pct"),
            )
        return Response(serialize_participant(snapshot))
