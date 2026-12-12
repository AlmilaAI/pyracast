from typing import Any, TypedDict, cast

from django.db import transaction
from django.db.models import QuerySet
from drf_spectacular.utils import extend_schema, extend_schema_field
from rest_framework import serializers
from rest_framework.generics import GenericAPIView
from rest_framework.request import Request
from rest_framework.response import Response

from pyracast.accounts.authorization import access_of, is_workspace_administrator
from pyracast.api.schema import LOCATION_REFUSAL
from pyracast.api.serializers import LocationInput, RegionInput
from pyracast.metering.plant_codes import propose_code, workspace_code_state
from pyracast.notifications.overview import reminder_summaries
from pyracast.notifications.serializers import ReminderSummaryOutput
from pyracast.plants.models import Plant
from pyracast.plants.operations import PlantEditBlock
from pyracast.plants.serializers import NewPlantInput, PlantInput, PlantOutput
from pyracast.plants.sites import Site, SiteAttention, site_queryset, sites, submit_site
from pyracast.regions.models import Region, RegionStatus
from pyracast.regions.operations import check_new_location


class Coordinates(TypedDict):
    latitude: float
    longitude: float


class SiteLocationInput(RegionInput):
    def location(self) -> Coordinates:
        return Coordinates(
            latitude=self.validated_data["latitude"], longitude=self.validated_data["longitude"]
        )


class SiteInput(SiteLocationInput, PlantInput):
    pass


class NewSiteInput(SiteInput, NewPlantInput):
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
        rows = serializers.ListSerializer(
            sites(page),
            child=SiteOutput(),
            context={
                "reminders": reminders,
                "include_commercial_terms": is_workspace_administrator(request._request),
            },
        )
        return self.get_paginated_response(rows.data)

    @extend_schema(request=NewSiteInput, responses={201: SiteOutput, 400: LOCATION_REFUSAL})
    def post(self, request: Request, tenant_id: int) -> Response:
        data = NewSiteInput(data=request.data)
        data.is_valid(raise_exception=True)
        eic = data.validated_data.get("eic", "")
        access = access_of(request._request)
        with transaction.atomic():
            region = submit_site(
                access,
                tenant_id,
                data.parameters(),
                data.capacity_values(),
                regime=data.initial_regime(),
                **data.location(),
            )
            if eic:
                plant = Plant.objects.get(region=region)
                propose_code(
                    access,
                    tenant_id,
                    region.pk,
                    plant.pk,
                    eic,
                    workspace_code_state(plant).version,
                    from_creation=True,
                    field="eic",
                )
        return Response(SiteOutput(sites([region])[0]).data, status=201)


class SiteLocationCheckView(GenericAPIView[Region]):
    @extend_schema(request=LocationInput, responses={204: None, 400: LOCATION_REFUSAL})
    def post(self, request: Request, tenant_id: int) -> Response:
        data = LocationInput(data=request.data)
        data.is_valid(raise_exception=True)
        check_new_location(tenant_id, **data.validated_data)
        return Response(status=204)
