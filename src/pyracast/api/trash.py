from datetime import datetime
from typing import Any, cast

from django.db.models import OuterRef, QuerySet, Subquery
from django.db.models.functions import Coalesce
from django.utils import timezone
from drf_spectacular.utils import extend_schema, extend_schema_field
from rest_framework import serializers
from rest_framework.generics import GenericAPIView
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from pyracast import trash
from pyracast.accounts.authorization import access_of
from pyracast.api.serializers import RegionOutput
from pyracast.errors import ErrorCode
from pyracast.plants.models import Plant
from pyracast.plants.serializers import EmptyInput
from pyracast.regions.models import Region
from pyracast.regions.review import with_review_outcome

RESTORE_BLOCKERS = (ErrorCode.TRASH_RETENTION_EXPIRED, ErrorCode.LOCATION_ALREADY_EXISTS)


class TrashedRegionOutput(serializers.ModelSerializer[Region]):
    plant_name = serializers.CharField(
        read_only=True, help_text="The plant's name, else the location's name."
    )
    deleted_at = serializers.DateTimeField()
    purge_after = serializers.SerializerMethodField()
    restore_blocker = serializers.SerializerMethodField()

    def get_purge_after(self, region: Region) -> datetime:
        return cast(datetime, region.deleted_at) + trash.RETENTION

    @extend_schema_field(
        serializers.ChoiceField(
            choices=[(code.value, code.label) for code in RESTORE_BLOCKERS], allow_null=True
        )
    )
    def get_restore_blocker(self, region: Region) -> str | None:
        blocker = trash.restore_blocker(region, timezone.now())
        return None if blocker is None else blocker.value

    class Meta:
        model = Region
        fields = (
            "id",
            "name",
            "plant_name",
            "latitude",
            "longitude",
            "deleted_at",
            "purge_after",
            "restore_blocker",
        )
        read_only_fields = fields


class TrashedRegionsView(GenericAPIView[Region]):
    serializer_class = TrashedRegionOutput

    def get_queryset(self) -> QuerySet[Region]:
        plant = Plant.objects.filter(region=OuterRef("pk")).order_by("pk").values("name")[:1]
        return trash.with_restore_facts(
            Region.objects.trashed()
            .filter(tenant_id=self.kwargs["tenant_id"], purge_started_at__isnull=True)
            .annotate(plant_name=Coalesce(Subquery(plant), "name"))
            .order_by("deleted_at", "id")
        )

    @extend_schema(responses=TrashedRegionOutput(many=True))
    def get(self, _request: Request, **_kwargs: Any) -> Response:
        page = self.paginate_queryset(self.get_queryset())
        return self.get_paginated_response(TrashedRegionOutput(page, many=True).data)


class RestoreRegionView(APIView):
    @extend_schema(request=EmptyInput, responses=RegionOutput)
    def post(self, request: Request, tenant_id: int, region_id: int) -> Response:
        data = EmptyInput(data=request.data)
        data.is_valid(raise_exception=True)
        region = trash.restore_region(access_of(request._request), tenant_id, region_id)
        return Response(
            RegionOutput(with_review_outcome(Region.objects.all()).get(pk=region.pk)).data
        )
