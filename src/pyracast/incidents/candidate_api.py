from contextlib import AbstractContextManager
from typing import Any, cast

from django.db.models import Case, QuerySet, Value, When
from drf_spectacular.utils import OpenApiParameter, extend_schema, extend_schema_serializer
from rest_framework import serializers
from rest_framework.request import Request
from rest_framework.response import Response

from pyracast.api.errors import current_on_conflict
from pyracast.errors import ErrorCode
from pyracast.incidents.api import IncidentInput, RevisionInput, impact_checker
from pyracast.incidents.candidates import (
    ConfirmCandidate,
    LinkCandidate,
    RejectCandidate,
    StaleCandidateError,
    available_candidates,
    review_candidate,
    take_back_refusal,
)
from pyracast.incidents.detection_state import DetectionDataStatus, detection_status
from pyracast.incidents.models import OutageCandidate, OutagePriority, OutageReviewStatus
from pyracast.method_forecasts.forecast_update_impact import created_incidents_impact
from pyracast.plants.api import ScopedView
from pyracast.plants.models import Plant


class OutageCandidateConfirm(IncidentInput):
    expected_revision = serializers.IntegerField(min_value=1)
    confirm_large_update = serializers.BooleanField(default=False)


class OutageCandidateLink(RevisionInput):
    incident_id = serializers.IntegerField(min_value=1)


class OutageCandidateReject(RevisionInput):
    reason = serializers.CharField(max_length=2000, allow_blank=True, default="")


@extend_schema_serializer(component_name="OutageCandidate")
class OutageCandidateOutput(serializers.ModelSerializer[OutageCandidate]):
    incident_id = serializers.IntegerField(allow_null=True, read_only=True)

    class Meta:
        model = OutageCandidate
        fields = (
            "id",
            "revision",
            "kind",
            "status",
            "review_status",
            "priority",
            "starts_at",
            "ends_at",
            "observed_through",
            "actual_mwh",
            "expected_mwh",
            "severity",
            "evidence_start",
            "evidence_end",
            "incident_id",
            "reviewed_at",
            "decision_reason",
        )
        read_only_fields = fields


class OutageCandidateConflict(serializers.Serializer[dict[str, Any]]):
    code = serializers.ChoiceField(choices=ErrorCode.choices)
    message = serializers.CharField()
    current = OutageCandidateOutput(required=False)
    changed_days = serializers.IntegerField(required=False)
    first_date = serializers.DateField(required=False)
    last_date = serializers.DateField(required=False)


class OutageCandidatePage(serializers.Serializer[dict[str, Any]]):
    count = serializers.IntegerField()
    next = serializers.URLField(allow_null=True)
    previous = serializers.URLField(allow_null=True)
    results = OutageCandidateOutput(many=True)
    data_status = serializers.ChoiceField(choices=DetectionDataStatus.choices)
    evaluated_at = serializers.DateTimeField(allow_null=True)
    processed_through = serializers.DateField(allow_null=True)


class OutageCandidatesView(ScopedView[OutageCandidate]):
    serializer_class = OutageCandidateOutput

    @extend_schema(
        operation_id="tenants_regions_plants_outage_candidates_list",
        parameters=[
            OpenApiParameter("page", int, description="A page number within the result set.")
        ],
        responses=OutageCandidatePage,
    )
    def get(self, _request: Request, **_kwargs: Any) -> Response:
        plant = self.plant()
        # Status before cards: an answer whose status shows an outage write lists none it hides.
        status = detection_status(plant)
        page = cast(list[OutageCandidate], self.paginate_queryset(_review_order(plant)))
        response = self.get_paginated_response(OutageCandidateOutput(page, many=True).data)
        response.data.update(
            {
                "data_status": status["data_status"],
                "evaluated_at": status["evaluated_at"],
                "processed_through": status["processed_through"],
            }
        )
        return response


def _review_order(plant: Plant) -> QuerySet[OutageCandidate]:
    return (
        available_candidates(plant)
        .alias(
            pending_first=Case(
                When(review_status=OutageReviewStatus.PENDING, then=Value(0)), default=Value(1)
            ),
            red_first=Case(When(priority=OutagePriority.RED, then=Value(0)), default=Value(1)),
        )
        .order_by("pending_first", "red_first", "-starts_at", "-id")
    )


def _current_candidate_on_conflict() -> AbstractContextManager[None]:
    return current_on_conflict(
        StaleCandidateError, lambda stale: OutageCandidateOutput(stale.current).data
    )


class CandidateReviewView(ScopedView[OutageCandidate]):
    serializer_class = OutageCandidateOutput

    def apply(
        self,
        candidate_id: int,
        expected_revision: int,
        decision: ConfirmCandidate | LinkCandidate | RejectCandidate,
    ) -> Response:
        with _current_candidate_on_conflict():
            row = review_candidate(
                *self.scope(),
                candidate_id=candidate_id,
                expected_revision=expected_revision,
                decision=decision,
            )
        return Response(OutageCandidateOutput(row).data)


class OutageCandidateConfirmView(CandidateReviewView):
    @extend_schema(
        request=OutageCandidateConfirm,
        responses={200: OutageCandidateOutput, 409: OutageCandidateConflict},
    )
    def post(self, request: Request, **kwargs: Any) -> Response:
        data = OutageCandidateConfirm(data=request.data)
        data.is_valid(raise_exception=True)
        values = dict(data.validated_data)
        revision = values.pop("expected_revision")
        check = impact_checker(
            created_incidents_impact,
            confirm_large_update=values.pop("confirm_large_update"),
            holder=[],
        )
        return self.apply(kwargs["candidate_id"], revision, ConfirmCandidate(values, check))


class OutageCandidateLinkView(CandidateReviewView):
    @extend_schema(
        request=OutageCandidateLink,
        responses={200: OutageCandidateOutput, 409: OutageCandidateConflict},
    )
    def post(self, request: Request, **kwargs: Any) -> Response:
        data = OutageCandidateLink(data=request.data)
        data.is_valid(raise_exception=True)
        return self.apply(
            kwargs["candidate_id"],
            data.validated_data["expected_revision"],
            LinkCandidate(data.validated_data["incident_id"]),
        )


class OutageCandidateRejectView(CandidateReviewView):
    @extend_schema(
        request=OutageCandidateReject,
        responses={200: OutageCandidateOutput, 409: OutageCandidateConflict},
    )
    def post(self, request: Request, **kwargs: Any) -> Response:
        data = OutageCandidateReject(data=request.data)
        data.is_valid(raise_exception=True)
        return self.apply(
            kwargs["candidate_id"],
            data.validated_data["expected_revision"],
            RejectCandidate(data.validated_data["reason"]),
        )


class OutageCandidateTakeBackView(ScopedView[OutageCandidate]):
    serializer_class = OutageCandidateOutput

    @extend_schema(
        request=RevisionInput,
        responses={200: OutageCandidateOutput, 409: OutageCandidateConflict},
    )
    def post(self, request: Request, **kwargs: Any) -> Response:
        data = RevisionInput(data=request.data)
        data.is_valid(raise_exception=True)
        with _current_candidate_on_conflict():
            row = take_back_refusal(
                *self.scope(),
                candidate_id=kwargs["candidate_id"],
                expected_revision=data.validated_data["expected_revision"],
            )
        return Response(OutageCandidateOutput(row).data)
