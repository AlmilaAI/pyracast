from collections.abc import Callable
from contextlib import AbstractContextManager
from typing import Any, cast

from django.utils import timezone
from drf_spectacular.utils import extend_schema, extend_schema_field
from rest_framework import serializers
from rest_framework.fields import SkipField
from rest_framework.request import Request
from rest_framework.response import Response

from pyracast.accounts.authorization import Authority, WorkspaceAccess, access_of, authorize
from pyracast.api import errors
from pyracast.api.serializers import FiniteFloat, InputSerializer
from pyracast.change_requests.queries import OwnPendingOutage, outage_proposal, own_pending_outages
from pyracast.errors import ConflictError, ErrorCode
from pyracast.incidents import operations
from pyracast.incidents.models import (
    PARTIAL_EFFECTS,
    IncidentKind,
    IncidentStatus,
    OutageEffect,
    PlantIncident,
)
from pyracast.method_forecasts.forecast_update_impact import (
    LARGE_UPDATE_CONFIRMATION_THRESHOLD,
    incident_impact_for_write,
)
from pyracast.plants.api import ScopedView
from pyracast.plants.models import MOST_INVERTER_STATIONS, Plant
from pyracast.plants.serializers import AwareDateTime


class ForecastUpdateImpactOutput(serializers.Serializer[dict[str, Any]]):
    changed_days = serializers.IntegerField()
    first_date = serializers.DateField()
    last_date = serializers.DateField()


def _impact_checker(
    *, confirm_large_update: bool, holder: list[dict[str, object] | None]
) -> Callable[[Plant, PlantIncident], None]:
    def check(plant: Plant, row: PlantIncident) -> None:
        impact = incident_impact_for_write(plant, row, timezone.now())
        if not confirm_large_update and impact.changed_days > LARGE_UPDATE_CONFIRMATION_THRESHOLD:
            raise ConflictError(
                ErrorCode.OUTAGE_UPDATE_CONFIRMATION_REQUIRED,
                details=impact.confirmation_details(),
            )
        holder.append(impact.receipt())

    return check


class IncidentInput(InputSerializer):
    kind = serializers.ChoiceField(choices=IncidentKind.choices)
    title = serializers.CharField(max_length=200)
    notes = serializers.CharField(max_length=2000, allow_blank=True, default="")
    starts_at = AwareDateTime()
    ends_at = AwareDateTime(allow_null=True, default=None)
    effect = serializers.ChoiceField(choices=OutageEffect.choices)
    stations_out = serializers.ListField(
        child=serializers.IntegerField(min_value=1, max_value=MOST_INVERTER_STATIONS),
        max_length=MOST_INVERTER_STATIONS,
        default=list,
    )
    available_dc_mw = FiniteFloat(min_value=0, allow_null=True, default=None)

    def validate_stations_out(self, value: list[int]) -> list[int]:
        return sorted(set(value))


class IncidentCreate(IncidentInput):
    idempotency_key = serializers.UUIDField(required=False)
    confirm_large_update = serializers.BooleanField(default=False)


class IncidentUpdate(IncidentInput):
    expected_revision = serializers.IntegerField(min_value=1)
    confirm_large_update = serializers.BooleanField(default=False)


class RevisionInput(InputSerializer):
    expected_revision = serializers.IntegerField(min_value=1)
    confirm_large_update = serializers.BooleanField(default=False)


class ResolveInput(RevisionInput):
    ends_at = AwareDateTime()


@extend_schema_field(ForecastUpdateImpactOutput(allow_null=True))
class _OptionalForecastUpdateField(serializers.Field[Any, Any, Any, Any]):
    def get_attribute(self, instance: Any) -> Any:
        if "forecast_update" not in self.context:
            raise SkipField
        return self.context["forecast_update"]

    def to_representation(self, value: Any) -> dict[str, Any] | None:
        return ForecastUpdateImpactOutput(value).data if value else None


class IncidentOutput(serializers.ModelSerializer[PlantIncident]):
    declared_configuration_id = serializers.IntegerField()
    status = serializers.SerializerMethodField()
    forecast_update = _OptionalForecastUpdateField(required=False, allow_null=True)

    @extend_schema_field(serializers.ChoiceField(choices=IncidentStatus.choices))
    def get_status(self, obj: PlantIncident) -> str:
        if obj.cancelled_at:
            return IncidentStatus.CANCELLED
        return IncidentStatus.RESOLVED if obj.ends_at else IncidentStatus.ACTIVE

    class Meta:
        model = PlantIncident
        fields: tuple[str, ...] = (
            "id",
            "revision",
            "kind",
            "title",
            "notes",
            "starts_at",
            "ends_at",
            "effect",
            "stations_out",
            "available_dc_mw",
            "declared_configuration_id",
            "status",
            "created_at",
            "updated_at",
            "forecast_update",
        )
        read_only_fields = tuple(f for f in fields if f != "forecast_update")


class IncidentListOutput(IncidentOutput):
    pending_request_id = serializers.SerializerMethodField()
    pending_return_request_id = serializers.SerializerMethodField()

    def _pending(self, obj: PlantIncident) -> OwnPendingOutage:
        pending: dict[int, OwnPendingOutage] = self.context["pending"]
        return pending.get(obj.pk, OwnPendingOutage())

    @extend_schema_field(serializers.IntegerField(allow_null=True))
    def get_pending_request_id(self, obj: PlantIncident) -> int | None:
        return self._pending(obj).latest

    @extend_schema_field(serializers.IntegerField(allow_null=True))
    def get_pending_return_request_id(self, obj: PlantIncident) -> int | None:
        if obj.cancelled_at or obj.ends_at or obj.effect not in PARTIAL_EFFECTS:
            return None
        return self._pending(obj).latest_return

    class Meta(IncidentOutput.Meta):
        fields = (
            *(f for f in IncidentOutput.Meta.fields if f != "forecast_update"),
            "pending_request_id",
            "pending_return_request_id",
        )
        read_only_fields = fields


class IncidentConflict(serializers.Serializer[dict[str, Any]]):
    code = serializers.ChoiceField(choices=ErrorCode.choices)
    message = serializers.CharField()
    current = IncidentListOutput(required=False)
    changed_days = serializers.IntegerField(required=False)
    first_date = serializers.DateField(required=False)
    last_date = serializers.DateField(required=False)


def outage_rows(
    authority: Authority, plant_id: int, rows: list[PlantIncident]
) -> list[dict[str, Any]]:
    pending = own_pending_outages(authority, plant_id, [row.pk for row in rows])
    output = serializers.ListSerializer(
        rows, child=IncidentListOutput(), context={"pending": pending}
    )
    return output.data


def current_on_conflict(access: WorkspaceAccess, tenant_id: int) -> AbstractContextManager[None]:
    """A stale outage write answers with the outage it lost to as the actor's outage list shows
    it; the caller is already authorized."""
    return errors.current_on_conflict(
        operations.StaleIncidentError,
        lambda stale: outage_rows(
            authorize(access, tenant_id), stale.current.plant_id, [stale.current]
        )[0],
    )


class IncidentListQuery(InputSerializer):
    page = serializers.IntegerField(min_value=1, required=False)
    scope = serializers.ChoiceField(choices=("all", "open_partial"), default="all")


class IncidentPage(serializers.Serializer[dict[str, Any]]):
    count = serializers.IntegerField()
    next = serializers.URLField(allow_null=True)
    previous = serializers.URLField(allow_null=True)
    can_propose = serializers.BooleanField()
    proposal_unavailable_reason = serializers.CharField(allow_null=True)
    results = IncidentListOutput(many=True)


class IncidentsView(ScopedView[PlantIncident]):
    serializer_class = IncidentOutput

    @extend_schema(
        operation_id="tenants_regions_plants_outages_list",
        parameters=[IncidentListQuery],
        responses=IncidentPage,
    )
    def get(self, request: Request, **_kwargs: Any) -> Response:
        plant = self.plant()
        authority = authorize(access_of(request._request), self.kwargs["tenant_id"])
        query = IncidentListQuery(data=request.query_params)
        query.is_valid(raise_exception=True)
        rows = PlantIncident.objects.filter(plant=plant).order_by("-starts_at", "-id")
        if query.validated_data["scope"] == "open_partial":
            rows = rows.filter(
                cancelled_at__isnull=True, ends_at__isnull=True, effect__in=PARTIAL_EFFECTS
            )
        page = cast(list[PlantIncident], self.paginate_queryset(rows))
        response = self.get_paginated_response(outage_rows(authority, plant.pk, page))
        response.data.update(outage_proposal(authority, plant))
        return response

    @extend_schema(
        request=IncidentCreate,
        responses={201: IncidentOutput, 409: IncidentConflict},
    )
    def post(self, request: Request, **_kwargs: Any) -> Response:
        scope = self.scope()
        data = IncidentCreate(data=request.data)
        data.is_valid(raise_exception=True)
        values = data.validated_data.copy()
        confirm = values.pop("confirm_large_update")
        receipts: list[dict[str, object] | None] = []
        row = operations.create_incident(
            *scope,
            check_impact=_impact_checker(confirm_large_update=confirm, holder=receipts),
            **values,
        )
        return Response(
            IncidentOutput(
                row, context={"forecast_update": receipts[0] if receipts else None}
            ).data,
            status=201,
        )


class IncidentView(ScopedView[PlantIncident]):
    serializer_class = IncidentOutput

    @extend_schema(request=IncidentUpdate, responses={200: IncidentOutput, 409: IncidentConflict})
    def put(self, request: Request, **kwargs: Any) -> Response:
        scope = self.scope()
        data = IncidentUpdate(data=request.data)
        data.is_valid(raise_exception=True)
        values = data.validated_data.copy()
        confirm = values.pop("confirm_large_update")
        receipts: list[dict[str, object] | None] = []
        with current_on_conflict(access_of(request._request), kwargs["tenant_id"]):
            row = operations.save_incident(
                *scope,
                incident_id=kwargs["incident_id"],
                check_impact=_impact_checker(confirm_large_update=confirm, holder=receipts),
                **values,
            )
        return Response(
            IncidentOutput(row, context={"forecast_update": receipts[0] if receipts else None}).data
        )


class ResolveView(ScopedView[PlantIncident]):
    serializer_class = IncidentOutput

    @extend_schema(request=ResolveInput, responses={200: IncidentOutput, 409: IncidentConflict})
    def post(self, request: Request, **kwargs: Any) -> Response:
        scope = self.scope()
        data = ResolveInput(data=request.data)
        data.is_valid(raise_exception=True)
        values = data.validated_data.copy()
        confirm = values.pop("confirm_large_update")
        receipts: list[dict[str, object] | None] = []
        with current_on_conflict(access_of(request._request), kwargs["tenant_id"]):
            row = operations.finish_incident(
                *scope,
                incident_id=kwargs["incident_id"],
                check_impact=_impact_checker(confirm_large_update=confirm, holder=receipts),
                **values,
            )
        return Response(
            IncidentOutput(row, context={"forecast_update": receipts[0] if receipts else None}).data
        )


class CancelView(ScopedView[PlantIncident]):
    serializer_class = IncidentOutput

    @extend_schema(request=RevisionInput, responses={200: IncidentOutput, 409: IncidentConflict})
    def post(self, request: Request, **kwargs: Any) -> Response:
        scope = self.scope()
        data = RevisionInput(data=request.data)
        data.is_valid(raise_exception=True)
        values = data.validated_data.copy()
        confirm = values.pop("confirm_large_update")
        receipts: list[dict[str, object] | None] = []
        with current_on_conflict(access_of(request._request), kwargs["tenant_id"]):
            row = operations.finish_incident(
                *scope,
                incident_id=kwargs["incident_id"],
                cancel=True,
                check_impact=_impact_checker(confirm_large_update=confirm, holder=receipts),
                **values,
            )
        return Response(
            IncidentOutput(row, context={"forecast_update": receipts[0] if receipts else None}).data
        )
