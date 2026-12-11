from typing import Any

from drf_spectacular.utils import PolymorphicProxySerializer, extend_schema
from rest_framework import serializers
from rest_framework.request import Request
from rest_framework.response import Response

from pyracast.accounts.authorization import access_of
from pyracast.api.errors import current_on_conflict
from pyracast.api.serializers import InputSerializer
from pyracast.db import read_snapshot
from pyracast.errors import ENTER_A_VALUE, UNEXPECTED, ErrorCode
from pyracast.metering.plant_codes import (
    AcceptedProposal,
    CheckingProposal,
    FoundProposal,
    LiveConnection,
    NeedsReviewProposal,
    NoConnection,
    NoProposal,
    NotFoundProposal,
    PlantCodeState,
    StalePlantCodeError,
    connect_proposal,
    propose_code,
    remove_code,
    withdraw_proposal,
    workspace_code_state,
)
from pyracast.plants.api import ScopedView
from pyracast.plants.models import Plant


class NoPlantCodeConnectionOutput(serializers.Serializer[dict[str, Any]]):
    state = serializers.CharField(read_only=True)


class LivePlantCodeConnectionOutput(serializers.Serializer[dict[str, Any]]):
    state = serializers.CharField(read_only=True)
    code = serializers.CharField()
    registered_name = serializers.CharField(allow_blank=True)
    revision = serializers.IntegerField(min_value=1)


class NoPlantCodeProposalOutput(serializers.Serializer[dict[str, Any]]):
    state = serializers.CharField(read_only=True)


class CheckingPlantCodeProposalOutput(serializers.Serializer[dict[str, Any]]):
    state = serializers.CharField(read_only=True)
    id = serializers.IntegerField(min_value=1)
    code = serializers.CharField()


class NotFoundPlantCodeProposalOutput(serializers.Serializer[dict[str, Any]]):
    state = serializers.CharField(read_only=True)
    id = serializers.IntegerField(min_value=1)
    code = serializers.CharField()


class NeedsReviewPlantCodeProposalOutput(serializers.Serializer[dict[str, Any]]):
    state = serializers.CharField(read_only=True)
    id = serializers.IntegerField(min_value=1)
    code = serializers.CharField()


class FoundPlantCodeProposalOutput(serializers.Serializer[dict[str, Any]]):
    state = serializers.CharField(read_only=True)
    id = serializers.IntegerField(min_value=1)
    code = serializers.CharField()
    registered_name = serializers.CharField()


class AcceptedPlantCodeProposalOutput(serializers.Serializer[dict[str, Any]]):
    state = serializers.CharField(read_only=True)
    id = serializers.IntegerField(min_value=1)
    code = serializers.CharField()
    registered_name = serializers.CharField()
    awaits_approval = serializers.BooleanField()


class PlantCodeOutput(serializers.Serializer[dict[str, Any]]):
    connection = PolymorphicProxySerializer(
        component_name="PlantCodeConnection",
        serializers={
            "none": NoPlantCodeConnectionOutput,
            "connected": LivePlantCodeConnectionOutput,
            "held": LivePlantCodeConnectionOutput,
        },
        resource_type_field_name="state",
    )
    proposal = PolymorphicProxySerializer(
        component_name="PlantCodeProposal",
        serializers={
            "none": NoPlantCodeProposalOutput,
            "checking": CheckingPlantCodeProposalOutput,
            "not_found": NotFoundPlantCodeProposalOutput,
            "needs_review": NeedsReviewPlantCodeProposalOutput,
            "found": FoundPlantCodeProposalOutput,
            "accepted": AcceptedPlantCodeProposalOutput,
        },
        resource_type_field_name="state",
    )
    version = serializers.CharField()


class PlantCodeConflict(serializers.Serializer[dict[str, Any]]):
    code = serializers.ChoiceField(choices=ErrorCode.choices)
    message = serializers.CharField()
    current = PlantCodeOutput()


class PlantCodeOperationInput(InputSerializer):
    operation = serializers.ChoiceField(choices=("propose", "withdraw", "connect", "remove"))
    expected_version = serializers.CharField(max_length=64, allow_blank=False)
    code = serializers.CharField(
        required=False,
        allow_blank=True,
        trim_whitespace=False,
        help_text=(
            "16 characters once spaces and invisible characters are removed; "
            "letters are upper-cased."
        ),
    )
    proposal_id = serializers.IntegerField(min_value=1, required=False)

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        operation = attrs["operation"]
        required = {
            "propose": {"code"},
            "remove": {"code"},
            "withdraw": {"proposal_id"},
            "connect": {"proposal_id"},
        }[operation]
        provided = attrs.keys() - {"operation", "expected_version"}
        if provided - required:
            raise serializers.ValidationError({"non_field_errors": [UNEXPECTED]})
        if missing := required - provided:
            raise serializers.ValidationError({field: [ENTER_A_VALUE] for field in sorted(missing)})
        return attrs


def serialize_workspace_code(state: PlantCodeState) -> dict[str, Any]:
    match state.connection:
        case NoConnection():
            connection: dict[str, Any] = {"state": "none"}
        case LiveConnection():
            connection = {
                "state": state.connection.state,
                "code": state.connection.code,
                "registered_name": state.connection.registered_name,
                "revision": state.connection.revision,
            }
    match state.proposal:
        case NoProposal():
            proposal: dict[str, Any] = {"state": "none"}
        case CheckingProposal():
            proposal = {"id": state.proposal.id, "code": state.proposal.code, "state": "checking"}
        case NotFoundProposal():
            proposal = {
                "id": state.proposal.id,
                "code": state.proposal.code,
                "state": "not_found",
            }
        case NeedsReviewProposal():
            # D4: workspace roles receive no result, owner, candidate or error detail.
            proposal = {
                "id": state.proposal.id,
                "code": state.proposal.code,
                "state": "needs_review",
            }
        case FoundProposal():
            proposal = {
                "id": state.proposal.id,
                "code": state.proposal.code,
                "state": "found",
                "registered_name": state.proposal.registered_name,
            }
        case AcceptedProposal():
            proposal = {
                "id": state.proposal.id,
                "code": state.proposal.code,
                "state": "accepted",
                "registered_name": state.proposal.registered_name,
                "awaits_approval": state.proposal.awaits_approval,
            }
    return {
        "connection": connection,
        "proposal": proposal,
        "version": state.version,
    }


class PlantCodeView(ScopedView[Plant]):
    @extend_schema(responses={200: PlantCodeOutput})
    def get(self, _request: Request, **_kwargs: Any) -> Response:
        with read_snapshot():
            plant = self.plant()
            return Response(serialize_workspace_code(workspace_code_state(plant)))

    @extend_schema(
        request=PlantCodeOperationInput,
        responses={200: PlantCodeOutput, 409: PlantCodeConflict},
    )
    def post(self, request: Request, **kwargs: Any) -> Response:
        data = PlantCodeOperationInput(data=request.data)
        data.is_valid(raise_exception=True)
        validated = data.validated_data
        access = access_of(request._request)
        tenant_id: int = kwargs["tenant_id"]
        region_id: int = kwargs["region_id"]
        plant_id: int = kwargs["plant_id"]
        expected_version: str = validated["expected_version"]
        with current_on_conflict(
            StalePlantCodeError, lambda stale: serialize_workspace_code(stale.current)
        ):
            match validated["operation"]:
                case "propose":
                    state = propose_code(
                        access,
                        tenant_id,
                        region_id,
                        plant_id,
                        validated["code"],
                        expected_version,
                    )
                case "withdraw":
                    state = withdraw_proposal(
                        access,
                        tenant_id,
                        region_id,
                        plant_id,
                        validated["proposal_id"],
                        expected_version,
                    )
                case "connect":
                    state = connect_proposal(
                        access,
                        tenant_id,
                        region_id,
                        plant_id,
                        validated["proposal_id"],
                        expected_version,
                    )
                case "remove":
                    state = remove_code(
                        access,
                        tenant_id,
                        region_id,
                        plant_id,
                        validated["code"],
                        expected_version,
                    )
        return Response(serialize_workspace_code(state))
