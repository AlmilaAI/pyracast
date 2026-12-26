from typing import Any

from django.core.validators import MinLengthValidator
from drf_spectacular.utils import PolymorphicProxySerializer, extend_schema
from rest_framework import serializers
from rest_framework.generics import GenericAPIView
from rest_framework.request import Request
from rest_framework.response import Response

from pyracast.accounts.authorization import access_of
from pyracast.api.errors import current_on_conflict
from pyracast.api.serializers import InputSerializer
from pyracast.db import read_snapshot
from pyracast.errors import ENTER_A_VALUE, UNEXPECTED, ErrorCode
from pyracast.metering.code_state import workspace_code_payload
from pyracast.metering.directory_search import (
    MINIMUM_LETTERS,
    MOST_RESULTS,
    RegisteredPlant,
    RegisteredPlants,
    folded,
    plants_named,
)
from pyracast.metering.plant_codes import (
    PlantCodeState,
    StalePlantCodeError,
    connect_proposal,
    propose_code,
    remove_code,
    withdraw_proposal,
    workspace_code_state,
)
from pyracast.plants.api import ScopedView
from pyracast.plants.known_plants import KnownPlantFacts
from pyracast.plants.models import Plant, SchemeKind, SellerKind
from pyracast.plants.registration_rules import MountCard, PanelDirection, SiteEquipmentChoice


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
    agreed_registered_name = serializers.CharField(required=False, allow_blank=True)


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
    return workspace_code_payload(state.connection, state.proposal) | {"version": state.version}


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
                case _:
                    state = remove_code(
                        access,
                        tenant_id,
                        region_id,
                        plant_id,
                        validated["code"],
                        expected_version,
                    )
        return Response(serialize_workspace_code(state))


class RegisteredPlantsQuery(InputSerializer):
    name = serializers.CharField(min_length=MINIMUM_LETTERS, max_length=100)

    def validate_name(self, name: str) -> str:
        MinLengthValidator(MINIMUM_LETTERS)(folded(name))
        return name


class KnownPlantFactsOutput(serializers.Serializer[KnownPlantFacts]):
    name = serializers.CharField(allow_null=True, read_only=True)
    province = serializers.CharField(allow_null=True, read_only=True)
    latitude = serializers.FloatField(allow_null=True, read_only=True)
    longitude = serializers.FloatField(allow_null=True, read_only=True)
    mount_card = serializers.ChoiceField(choices=MountCard.choices, allow_null=True, read_only=True)
    direction = serializers.ChoiceField(
        choices=PanelDirection.choices, allow_null=True, read_only=True
    )
    dc_capacity_mw = serializers.FloatField(allow_null=True, read_only=True)
    permitted_power_mw = serializers.FloatField(allow_null=True, read_only=True)
    production_start = serializers.DateField(allow_null=True, read_only=True)
    site_equipment = serializers.ChoiceField(
        choices=SiteEquipmentChoice.choices, allow_null=True, read_only=True
    )
    seller = serializers.ChoiceField(choices=SellerKind.choices, allow_null=True, read_only=True)
    scheme = serializers.ChoiceField(choices=SchemeKind.choices, allow_null=True, read_only=True)
    scheme_ends_on = serializers.DateField(allow_null=True, read_only=True)


class RegisteredPlantOutput(serializers.Serializer[RegisteredPlant]):
    name = serializers.CharField(read_only=True)
    code = serializers.CharField(read_only=True)
    known_facts = KnownPlantFactsOutput(allow_null=True, read_only=True)


class RegisteredPlantsOutput(serializers.Serializer[RegisteredPlants]):
    plants = RegisteredPlantOutput(
        many=True,
        read_only=True,
        help_text=f"The closest name or code matches first, at most {MOST_RESULTS}.",
    )
    more = serializers.BooleanField(
        read_only=True, help_text="Further plants match this search too."
    )
    list_held = serializers.BooleanField(read_only=True)


class RegisteredPlantsView(GenericAPIView[Plant]):
    @extend_schema(parameters=[RegisteredPlantsQuery], responses=RegisteredPlantsOutput)
    def get(self, request: Request, tenant_id: int) -> Response:
        del tenant_id
        query = RegisteredPlantsQuery(data=request.query_params)
        query.is_valid(raise_exception=True)
        found = plants_named(query.validated_data["name"])
        return Response(RegisteredPlantsOutput(found).data)
