from collections.abc import Callable
from typing import Any, cast

from django.db.models import QuerySet
from django.utils import timezone
from drf_spectacular.utils import extend_schema, extend_schema_field
from rest_framework import serializers
from rest_framework.generics import GenericAPIView
from rest_framework.request import Request
from rest_framework.response import Response

from pyracast.accounts.authorization import (
    Platform,
    WorkspaceAccess,
    access_of,
    is_workspace_administrator,
)
from pyracast.api.schema import LOCATION_REFUSAL
from pyracast.api.serializers import LocationInput, RegionInput
from pyracast.metering.plant_codes import plant_code_state, propose_code, workspace_code_state
from pyracast.method_forecasts.readiness import plants_forecast_reasons, with_readiness
from pyracast.notifications.overview import reminder_summaries
from pyracast.notifications.serializers import ReminderSummaryOutput
from pyracast.plants.capacity import local_day
from pyracast.plants.models import Plant
from pyracast.plants.operations import PlantEditBlock
from pyracast.plants.registration import Coordinates, register_plant
from pyracast.plants.registration_rules import BuiltRegistration, build_registration
from pyracast.plants.serializers import (
    PlantInput,
    PlantOutput,
    PlantRegistrationInput,
    RegistrationPreviewOutput,
    serialize_registration_preview,
)
from pyracast.plants.sites import Site, SiteAttention, site_queryset, sites
from pyracast.regions.models import Region, RegionStatus
from pyracast.regions.operations import canonical_coordinate, check_new_location, validate_location


def propose_registration_eic(
    access: WorkspaceAccess,
    tenant_id: int,
    *,
    confirmed_as_registered: bool = False,
) -> Callable[[Plant, BuiltRegistration], None]:
    """Build the post-create callback that proposes an optional EIC in the same transaction."""

    def propose(plant: Plant, built: BuiltRegistration) -> None:
        if not built.eic:
            return
        version = (
            plant_code_state(plant).version
            if isinstance(access, Platform)
            else workspace_code_state(plant).version
        )
        propose_code(
            access,
            tenant_id,
            plant.region_id,
            plant.pk,
            built.eic,
            version,
            confirmed_as_registered=confirmed_as_registered,
            from_creation=True,
            field="eic",
        )

    return propose


class SiteLocationInput(RegionInput):
    def location(self) -> Coordinates:
        return Coordinates(
            latitude=self.validated_data["latitude"], longitude=self.validated_data["longitude"]
        )


class SiteInput(SiteLocationInput, PlantInput):
    pass


class SiteRegistrationInput(SiteLocationInput, PlantRegistrationInput):
    pass


class SitePreviewInput(SiteRegistrationInput):
    pass


class SiteOutput(serializers.Serializer[Site]):
    id = serializers.IntegerField(source="region.id", read_only=True)
    name = serializers.CharField(source="region.name", read_only=True)
    latitude = serializers.FloatField(source="region.latitude", read_only=True)
    longitude = serializers.FloatField(source="region.longitude", read_only=True)
    timezone = serializers.CharField(source="region.timezone", read_only=True)
    revision = serializers.IntegerField(source="region.revision", read_only=True)
    status = serializers.ChoiceField(
        source="region.status", choices=RegionStatus.choices, read_only=True
    )
    reviewed_at = serializers.DateTimeField(
        source="region.reviewed_at", allow_null=True, read_only=True
    )
    review_reason = serializers.CharField(
        source="region.review_reason", allow_null=True, read_only=True
    )
    plant = PlantOutput(allow_null=True, read_only=True)
    attention = serializers.ChoiceField(
        choices=SiteAttention.choices,
        allow_null=True,
        read_only=True,
        help_text="The first thing the plant needs from the customer; none when nothing.",
    )
    edit_blocked_reason = serializers.ChoiceField(
        choices=PlantEditBlock.choices,
        allow_null=True,
        read_only=True,
        help_text="Why the plant's technical details cannot change now; none when they can.",
    )
    reminder = serializers.SerializerMethodField()

    @extend_schema_field(ReminderSummaryOutput(allow_null=True))
    def get_reminder(self, site: Site) -> dict[str, Any] | None:
        summary = self.context.get("reminders", {}).get(site.region.pk)
        return None if summary is None else dict(ReminderSummaryOutput(summary).data)


class SitesView(GenericAPIView[Region]):
    def get_queryset(self) -> QuerySet[Region]:
        return site_queryset(self.kwargs["tenant_id"])

    @extend_schema(responses=SiteOutput(many=True))
    def get(self, request: Request, tenant_id: int) -> Response:
        page = cast(list[Region], self.paginate_queryset(self.get_queryset()))
        reminders = reminder_summaries(tenant_id, [region.pk for region in page])
        now = timezone.now()
        records = sites(page, with_readiness(Plant.objects.all(), now))
        reasons = plants_forecast_reasons([s.plant for s in records if s.plant], now=now)
        rows = serializers.ListSerializer(
            records,
            child=SiteOutput(),
            context={
                "reminders": reminders,
                "forecast_reasons": reasons,
                "include_commercial_terms": is_workspace_administrator(request._request),
            },
        )
        return self.get_paginated_response(rows.data)

    @extend_schema(
        request=SiteRegistrationInput, responses={201: SiteOutput, 400: LOCATION_REFUSAL}
    )
    def post(self, request: Request, tenant_id: int) -> Response:
        data = SiteRegistrationInput(data=request.data)
        data.is_valid(raise_exception=True)
        access = access_of(request._request)
        plant = register_plant(
            access,
            tenant_id,
            data.registration_answers(),
            location=data.location(),
            on_plant_created=propose_registration_eic(access, tenant_id),
        )
        region = site_queryset(tenant_id).get(pk=plant.region_id)
        records = sites([region], with_readiness(Plant.objects.all(), timezone.now()))
        return Response(SiteOutput(records[0]).data, status=201)


class SitePreviewView(GenericAPIView[Region]):
    @extend_schema(request=SitePreviewInput, responses={200: RegistrationPreviewOutput})
    def post(self, request: Request, tenant_id: int) -> Response:
        del tenant_id
        data = SitePreviewInput(data=request.data)
        data.is_valid(raise_exception=True)
        location = data.location()
        tz_name = validate_location(**location)
        today = local_day(timezone.now(), tz_name)
        latitude = canonical_coordinate(location["latitude"])
        built = build_registration(data.registration_answers(), latitude=latitude, today=today)
        return Response(serialize_registration_preview(built, timezone_name=tz_name), status=200)


class SiteLocationCheckView(GenericAPIView[Region]):
    @extend_schema(request=LocationInput, responses={204: None, 400: LOCATION_REFUSAL})
    def post(self, request: Request, tenant_id: int) -> Response:
        data = LocationInput(data=request.data)
        data.is_valid(raise_exception=True)
        check_new_location(tenant_id, **data.validated_data)
        return Response(status=204)
