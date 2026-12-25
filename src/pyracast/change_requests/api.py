from collections.abc import Callable
from typing import Any, cast

from django.db import transaction
from drf_spectacular.utils import extend_schema
from rest_framework.generics import GenericAPIView
from rest_framework.request import Request
from rest_framework.response import Response

from pyracast.accounts.authorization import access_of, authorize, member_of
from pyracast.api.parsers import DecimalJSONParser
from pyracast.change_requests import operations
from pyracast.change_requests.models import ChangeRequest
from pyracast.change_requests.queries import (
    inbox,
    request_detail,
    request_summaries,
    request_summary,
)
from pyracast.change_requests.serializers import (
    ApprovalInput,
    ChangeRequestOutput,
    ChangeRequestSummaryOutput,
    InboxQuery,
    IncidentRequestInput,
    ProductionRequestInput,
    RejectionInput,
    SeenAllOutput,
)
from pyracast.incidents.api import IncidentConflict, change_receipts, current_on_conflict
from pyracast.method_forecasts.forecast_update_impact import ForecastUpdateImpact
from pyracast.plants.production_changes import ProductionChange
from pyracast.plants.serializers import EmptyInput


class RequestView(GenericAPIView[ChangeRequest]):
    serializer_class = ChangeRequestOutput  # type: ignore[assignment]

    def summary(
        self,
        request: Request,
        tenant_id: int,
        act: Callable[[], ChangeRequest],
        *,
        status: int = 200,
    ) -> Response:
        with transaction.atomic():
            data = request_summary(access_of(request._request), tenant_id, act())
        return Response(ChangeRequestSummaryOutput(data).data, status=status)


class ProductionRequestsView(RequestView):
    parser_classes = (DecimalJSONParser,)

    @extend_schema(request=ProductionRequestInput, responses={201: ChangeRequestSummaryOutput})
    def post(self, request: Request, tenant_id: int, region_id: int, plant_id: int) -> Response:
        data = ProductionRequestInput(data=request.data)
        data.is_valid(raise_exception=True)
        values = data.validated_data.copy()
        values["changes"] = [ProductionChange(**row) for row in values["changes"]]
        return self.summary(
            request,
            tenant_id,
            lambda: operations.submit_production(
                member_of(request._request), tenant_id, region_id, plant_id, **values
            ),
            status=201,
        )


class IncidentRequestsView(RequestView):
    @extend_schema(
        request=IncidentRequestInput,
        responses={201: ChangeRequestSummaryOutput, 409: IncidentConflict},
    )
    def post(self, request: Request, tenant_id: int, region_id: int, plant_id: int) -> Response:
        data = IncidentRequestInput(data=request.data)
        data.is_valid(raise_exception=True)
        with current_on_conflict(access_of(request._request), tenant_id):
            return self.summary(
                request,
                tenant_id,
                lambda: operations.submit_incident(
                    member_of(request._request),
                    tenant_id,
                    region_id,
                    plant_id,
                    **data.validated_data,
                ),
                status=201,
            )


class InboxView(RequestView):
    @extend_schema(parameters=[InboxQuery], responses=ChangeRequestSummaryOutput(many=True))
    def get(self, request: Request, tenant_id: int) -> Response:
        filters = request.query_params.copy()
        filters.pop("page", None)
        query = InboxQuery(data=filters)
        query.is_valid(raise_exception=True)
        authority = authorize(access_of(request._request), tenant_id)
        page = self.paginate_queryset(inbox(authority, **query.validated_data))
        rows = request_summaries(authority, list(page or []))
        return self.get_paginated_response(
            ChangeRequestSummaryOutput(cast(Any, rows), many=True).data
        )


class SeenAllView(RequestView):
    @extend_schema(
        request=EmptyInput,
        responses=SeenAllOutput,
        operation_id="tenants_change_requests_seen_all_create",
    )
    def post(self, request: Request, tenant_id: int) -> Response:
        data = EmptyInput(data=request.data)
        data.is_valid(raise_exception=True)
        marked = operations.mark_all_seen(member_of(request._request), tenant_id)
        return Response(SeenAllOutput({"marked": marked}).data)


class DetailView(RequestView):
    @extend_schema(responses=ChangeRequestOutput)
    def get(self, request: Request, tenant_id: int, request_id: int) -> Response:
        return Response(
            ChangeRequestOutput(
                request_detail(access_of(request._request), tenant_id, request_id)
            ).data
        )


class ApproveView(RequestView):
    @extend_schema(request=ApprovalInput, responses=ChangeRequestSummaryOutput)
    def post(self, request: Request, tenant_id: int, request_id: int) -> Response:
        data = ApprovalInput(data=request.data)
        data.is_valid(raise_exception=True)
        impacts: list[ForecastUpdateImpact] = []
        with transaction.atomic():
            approved = operations.approve_request(
                access_of(request._request),
                tenant_id,
                request_id,
                on_forecast_update=impacts.append,
                **data.validated_data,
            )
            summary = request_summary(access_of(request._request), tenant_id, approved)
        summary.update(change_receipts(approved.plant, impacts))
        return Response(ChangeRequestSummaryOutput(summary).data)


class RejectView(RequestView):
    @extend_schema(request=RejectionInput, responses=ChangeRequestSummaryOutput)
    def post(self, request: Request, tenant_id: int, request_id: int) -> Response:
        data = RejectionInput(data=request.data)
        data.is_valid(raise_exception=True)
        return self.summary(
            request,
            tenant_id,
            lambda: operations.reject_request(
                access_of(request._request), tenant_id, request_id, **data.validated_data
            ),
        )


class WithdrawView(RequestView):
    @extend_schema(request=EmptyInput, responses=ChangeRequestSummaryOutput)
    def post(self, request: Request, tenant_id: int, request_id: int) -> Response:
        data = EmptyInput(data=request.data)
        data.is_valid(raise_exception=True)
        return self.summary(
            request,
            tenant_id,
            lambda: operations.withdraw_request(member_of(request._request), tenant_id, request_id),
        )


class SeenView(RequestView):
    @extend_schema(request=EmptyInput, responses=ChangeRequestSummaryOutput)
    def post(self, request: Request, tenant_id: int, request_id: int) -> Response:
        data = EmptyInput(data=request.data)
        data.is_valid(raise_exception=True)
        return self.summary(
            request,
            tenant_id,
            lambda: operations.mark_seen(member_of(request._request), tenant_id, request_id),
        )
