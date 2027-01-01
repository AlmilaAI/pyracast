from typing import Any, cast

from django.conf import settings
from django.contrib.auth.models import User
from django.db.models import QuerySet
from django.shortcuts import get_object_or_404
from drf_spectacular.utils import extend_schema
from rest_framework.generics import GenericAPIView
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from pyracast import trash
from pyracast.accounts import support
from pyracast.accounts.authorization import Support, WorkspaceRequest, access_of
from pyracast.accounts.models import (
    Membership,
    SupportVisit,
    Tenant,
    WorkspaceRole,
    active_workspace,
)
from pyracast.accounts.terms import terms_to_accept
from pyracast.api.permissions import visit_act
from pyracast.api.schema import LOCATION_REFUSAL
from pyracast.api.serializers import (
    LocationChangeInput,
    LocationChangeOutput,
    RegionOutput,
    ResubmitInput,
    TenantInput,
    TenantOutput,
)
from pyracast.change_requests.policy import pending_reviews, workspace_counters
from pyracast.plants.approval import resubmit_region
from pyracast.plants.serializers import EmptyInput
from pyracast.regions.models import Region, RegionLocationChangeRequest
from pyracast.regions.operations import request_location_change, withdraw_location_change
from pyracast.regions.review import with_review_outcome
from pyracast.regions.workspaces import open_workspace


def tenant_region(tenant_id: int, region_id: int) -> Region:
    return get_object_or_404(Region.objects.active(), pk=region_id, tenant_id=tenant_id)


def _visited_row(visit: SupportVisit) -> dict[str, Any]:
    # A visit sees the workspace as its administrator does; unread outcomes belong to a person.
    return {
        "id": visit.tenant_id,
        "name": Tenant.objects.get(pk=visit.tenant_id).name,
        "role": WorkspaceRole.ADMIN,
        "pending_review_count": pending_reviews(visit.tenant_id),
        "unread_outcome_count": 0,
        "terms_to_accept": None,
    }


class TenantsView(GenericAPIView[Membership]):
    def get_queryset(self) -> QuerySet[Membership]:
        return (
            Membership.objects.filter(
                active_workspace("tenant__"), user=cast(User, self.request.user)
            )
            .select_related("tenant")
            .order_by("tenant_id")
        )

    def _member_rows(self, request: Request) -> list[dict[str, Any]]:
        user = cast(User, request.user)
        page = list(self.paginate_queryset(self.get_queryset()) or [])
        counters = workspace_counters(user, page)
        terms = (
            terms_to_accept(user)
            if any(membership.role == WorkspaceRole.ADMIN for membership in page)
            else None
        )
        return [
            {
                **({"plant_links": True} if settings.PYRACAST_PLANT_LINKS else {}),
                "id": membership.tenant_id,
                "name": membership.tenant.name,
                "role": membership.role,
                "pending_review_count": counters[membership.tenant_id][0],
                "unread_outcome_count": counters[membership.tenant_id][1],
                "terms_to_accept": terms if membership.role == WorkspaceRole.ADMIN else None,
            }
            for membership in page
        ]

    @extend_schema(responses=TenantOutput(many=True))
    def get(self, request: Request) -> Response:
        visit = support.visiting(request._request)
        if visit is not None:
            # Recorded and checked again after the answer, as every read of a visit.
            cast(WorkspaceRequest, request._request).workspace_access = Support(
                visit, visit_act(request)
            )
        rows = (
            list(self.paginate_queryset(cast(Any, [_visited_row(visit)])) or [])
            if visit is not None
            else self._member_rows(request)
        )
        changed = support.changed_at([row["id"] for row in rows])
        rows = [{**row, "support_changed_at": changed.get(row["id"])} for row in rows]
        return self.get_paginated_response(TenantOutput(cast(Any, rows), many=True).data)

    @extend_schema(
        request=TenantInput,
        responses={201: TenantOutput, 409: {"$ref": "#/components/schemas/Error"}},
    )
    def post(self, request: Request) -> Response:
        serializer = TenantInput(data=request.data)
        serializer.is_valid(raise_exception=True)
        user = cast(User, request.user)
        membership = open_workspace(user, serializer.validated_data["name"])
        return Response(
            TenantOutput(
                cast(
                    Any,
                    {
                        **({"plant_links": True} if settings.PYRACAST_PLANT_LINKS else {}),
                        "id": membership.tenant_id,
                        "name": membership.tenant.name,
                        "role": membership.role,
                        "pending_review_count": 0,
                        "unread_outcome_count": 0,
                        "support_changed_at": None,
                        "terms_to_accept": (
                            terms_to_accept(user)
                            if membership.role == WorkspaceRole.ADMIN
                            else None
                        ),
                    },
                )
            ).data,
            status=201,
        )


class RegionView(APIView):
    @extend_schema(responses={204: None})
    def delete(self, request: Request, tenant_id: int, region_id: int) -> Response:
        trash.trash_region(access_of(request._request), tenant_id, region_id)
        return Response(status=204)


class RegionResubmitView(APIView):
    @extend_schema(request=ResubmitInput, responses=RegionOutput)
    def post(self, request: Request, tenant_id: int, region_id: int) -> Response:
        tenant_region(tenant_id, region_id)
        data = ResubmitInput(data=request.data)
        data.is_valid(raise_exception=True)
        resubmit_region(access_of(request._request), tenant_id, region_id, **data.validated_data)
        region = with_review_outcome(Region.objects.all()).get(pk=region_id)
        return Response(RegionOutput(region).data)


class LocationChangeRequestsView(GenericAPIView[RegionLocationChangeRequest]):
    serializer_class = LocationChangeOutput

    def get_region(self) -> Region:
        return tenant_region(self.kwargs["tenant_id"], self.kwargs["region_id"])

    def get_queryset(self) -> QuerySet[RegionLocationChangeRequest]:
        return RegionLocationChangeRequest.objects.filter(region=self.get_region()).order_by("-id")

    @extend_schema(responses=LocationChangeOutput(many=True))
    def get(self, _request: Request, **_kwargs: Any) -> Response:
        page = self.paginate_queryset(self.get_queryset())
        return self.get_paginated_response(LocationChangeOutput(page, many=True).data)

    @extend_schema(
        request=LocationChangeInput, responses={201: LocationChangeOutput, 400: LOCATION_REFUSAL}
    )
    def post(self, request: Request, tenant_id: int, region_id: int) -> Response:
        self.get_region()
        data = LocationChangeInput(data=request.data)
        data.is_valid(raise_exception=True)
        change = request_location_change(
            access_of(request._request), region_id, tenant_id, **data.validated_data
        )
        return Response(LocationChangeOutput(change).data, status=201)


class LocationChangeWithdrawView(APIView):
    @extend_schema(request=EmptyInput, responses=LocationChangeOutput)
    def post(self, request: Request, tenant_id: int, region_id: int, request_id: int) -> Response:
        tenant_region(tenant_id, region_id)
        data = EmptyInput(data=request.data)
        data.is_valid(raise_exception=True)
        change = withdraw_location_change(
            access_of(request._request), tenant_id, region_id, request_id
        )
        return Response(LocationChangeOutput(change).data)
