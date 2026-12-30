from typing import Any, cast

from django.utils import timezone
from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.generics import GenericAPIView
from rest_framework.request import Request
from rest_framework.response import Response

from pyracast.accounts.attribution import shown_actor
from pyracast.accounts.authorization import member_of
from pyracast.api.serializers import InputSerializer
from pyracast.db import read_snapshot
from pyracast.incidents.acknowledgements import (
    AcknowledgementHistoryEntry,
    AcknowledgementStatus,
    OutageAcknowledgementSummary,
    acknowledge_incident,
    acknowledgement_status_for,
    history_entries,
    incident_acknowledgement_history,
    is_revision_author,
    outage_acknowledgement_summaries,
    workspace_outage_acknowledgements,
)
from pyracast.incidents.api import (
    AcknowledgedByOutput,
    IncidentConflict,
    RevisionInput,
    current_on_conflict,
)
from pyracast.incidents.models import (
    IncidentAcknowledgement,
    IncidentKind,
    OutageEffect,
    PlantIncident,
)
from pyracast.method_forecasts.outage_impact import estimate_incident_impact, read_impact_inputs
from pyracast.plants.api import ScopedView


class IncidentAcknowledgementOutput(serializers.Serializer[dict[str, Any]]):
    incident_id = serializers.IntegerField()
    revision_acknowledged = serializers.IntegerField()
    acknowledged_at = serializers.DateTimeField()
    acknowledged_by = AcknowledgedByOutput()
    is_revision_author = serializers.BooleanField()
    estimated_impact_mwh = serializers.FloatField(allow_null=True)


class OutageAcknowledgementItemOutput(serializers.Serializer[dict[str, Any]]):
    region_id = serializers.IntegerField()
    plant_id = serializers.IntegerField()
    plant_name = serializers.CharField()
    incident_id = serializers.IntegerField()
    revision = serializers.IntegerField()
    kind = serializers.ChoiceField(choices=IncidentKind.choices)
    title = serializers.CharField()
    notes = serializers.CharField()
    effect = serializers.ChoiceField(choices=OutageEffect.choices)
    starts_at = serializers.DateTimeField()
    ends_at = serializers.DateTimeField(allow_null=True)
    planned = serializers.BooleanField()
    stations_out = serializers.ListField(child=serializers.IntegerField())
    available_dc_mw = serializers.FloatField(allow_null=True)
    grid_limit_mw = serializers.FloatField(allow_null=True)
    acknowledgement_status = serializers.ChoiceField(choices=AcknowledgementStatus.choices)
    acknowledgement_status_label = serializers.CharField()
    acknowledgement = IncidentAcknowledgementOutput(allow_null=True)
    last_acknowledged_revision = serializers.IntegerField(allow_null=True)


class OutageAcknowledgementHistoryItemOutput(IncidentAcknowledgementOutput):
    kind = serializers.ChoiceField(choices=IncidentKind.choices)
    title = serializers.CharField()
    notes = serializers.CharField()
    effect = serializers.ChoiceField(choices=OutageEffect.choices)
    starts_at = serializers.DateTimeField()
    ends_at = serializers.DateTimeField(allow_null=True)
    planned = serializers.BooleanField()
    stations_out = serializers.ListField(child=serializers.IntegerField())
    available_dc_mw = serializers.FloatField(allow_null=True)
    grid_limit_mw = serializers.FloatField(allow_null=True)


class WorkspaceOutageAcknowledgementQuery(InputSerializer):
    page = serializers.IntegerField(min_value=1, required=False)
    scope = serializers.ChoiceField(choices=("pending", "all"), default="pending")


class OutageAcknowledgementHistoryQuery(InputSerializer):
    page = serializers.IntegerField(min_value=1, required=False)


class WorkspaceOutageAcknowledgementPage(serializers.Serializer[dict[str, Any]]):
    count = serializers.IntegerField()
    next = serializers.URLField(allow_null=True)
    previous = serializers.URLField(allow_null=True)
    results = OutageAcknowledgementItemOutput(many=True)


class OutageAcknowledgementHistoryPage(serializers.Serializer[dict[str, Any]]):
    count = serializers.IntegerField()
    next = serializers.URLField(allow_null=True)
    previous = serializers.URLField(allow_null=True)
    incident_id = serializers.IntegerField()
    revision = serializers.IntegerField()
    acknowledgement_status = serializers.ChoiceField(choices=AcknowledgementStatus.choices)
    acknowledgement_status_label = serializers.CharField()
    results = OutageAcknowledgementHistoryItemOutput(many=True)


def _serialize_ack(ack: IncidentAcknowledgement) -> dict[str, Any]:
    return {
        "incident_id": ack.revision.incident_id,
        "revision_acknowledged": ack.revision.revision,
        "acknowledged_at": ack.acknowledged_at,
        "acknowledged_by": {"name": shown_actor(ack.acknowledged_by)},
        "is_revision_author": is_revision_author(ack),
        "estimated_impact_mwh": ack.estimated_impact_mwh,
    }


def _serialize_summary(summary: OutageAcknowledgementSummary) -> dict[str, Any]:
    row = summary.incident
    return {
        "region_id": row.plant.region_id,
        "plant_id": row.plant_id,
        "plant_name": row.plant.name,
        "incident_id": row.pk,
        "revision": row.revision,
        "kind": row.kind,
        "title": row.title,
        "notes": row.notes,
        "effect": row.effect,
        "starts_at": row.starts_at,
        "ends_at": row.ends_at,
        "planned": row.planned,
        "stations_out": list(row.stations_out),
        "available_dc_mw": row.available_dc_mw,
        "grid_limit_mw": row.grid_limit_mw,
        "acknowledgement_status": summary.status.value,
        "acknowledgement_status_label": str(summary.status.label),
        "acknowledgement": (
            None if summary.acknowledgement is None else _serialize_ack(summary.acknowledgement)
        ),
        "last_acknowledged_revision": summary.last_acknowledged_revision,
    }


def _serialize_history_entry(entry: AcknowledgementHistoryEntry) -> dict[str, Any]:
    evidence = entry.evidence
    return {
        **_serialize_ack(entry.acknowledgement),
        "kind": evidence.kind,
        "title": evidence.title,
        "notes": evidence.notes,
        "effect": evidence.effect.value,
        "starts_at": evidence.starts_at,
        "ends_at": evidence.ends_at,
        "planned": evidence.planned,
        "stations_out": list(evidence.stations_out),
        "available_dc_mw": evidence.available_dc_mw,
        "grid_limit_mw": evidence.grid_limit_mw,
    }


class OutageAcknowledgeView(ScopedView[PlantIncident]):
    @extend_schema(
        operation_id="tenants_regions_plants_outages_acknowledge_create",
        request=RevisionInput,
        responses={200: IncidentAcknowledgementOutput, 409: IncidentConflict},
    )
    def post(self, request: Request, **kwargs: Any) -> Response:
        member = member_of(request._request)
        data = RevisionInput(data=request.data)
        data.is_valid(raise_exception=True)
        with current_on_conflict(member, kwargs["tenant_id"]):
            ack = acknowledge_incident(
                member,
                kwargs["tenant_id"],
                kwargs["region_id"],
                kwargs["plant_id"],
                incident_id=kwargs["incident_id"],
                expected_revision=data.validated_data["expected_revision"],
                estimate_impact=estimate_incident_impact,
                read_impact_inputs=read_impact_inputs,
            )
        return Response(IncidentAcknowledgementOutput(_serialize_ack(ack)).data)


class OutageAcknowledgementHistoryView(ScopedView[IncidentAcknowledgement]):
    @extend_schema(
        operation_id="tenants_regions_plants_outages_acknowledgements_list",
        parameters=[OutageAcknowledgementHistoryQuery],
        responses=OutageAcknowledgementHistoryPage,
    )
    def get(self, request: Request, **kwargs: Any) -> Response:
        query = OutageAcknowledgementHistoryQuery(data=request.query_params)
        query.is_valid(raise_exception=True)
        with read_snapshot():
            incident, history = incident_acknowledgement_history(
                kwargs["tenant_id"],
                kwargs["region_id"],
                kwargs["plant_id"],
                kwargs["incident_id"],
            )
            page = cast(list[IncidentAcknowledgement], self.paginate_queryset(history))
            latest = (
                page[0] if page and query.validated_data.get("page", 1) == 1 else history.first()
            )
            status, _, _ = acknowledgement_status_for(incident, latest)
            entries = [_serialize_history_entry(entry) for entry in history_entries(page)]
        response = self.get_paginated_response(
            OutageAcknowledgementHistoryItemOutput(cast(Any, entries), many=True).data
        )
        response.data.update(
            {
                "incident_id": incident.pk,
                "revision": incident.revision,
                "acknowledgement_status": status.value,
                "acknowledgement_status_label": str(status.label),
            }
        )
        return response


class WorkspaceOutageAcknowledgementsView(GenericAPIView[PlantIncident]):
    @extend_schema(
        operation_id="tenants_outage_acknowledgements_list",
        parameters=[WorkspaceOutageAcknowledgementQuery],
        responses=WorkspaceOutageAcknowledgementPage,
    )
    def get(self, request: Request, tenant_id: int) -> Response:
        query = WorkspaceOutageAcknowledgementQuery(data=request.query_params)
        query.is_valid(raise_exception=True)
        with read_snapshot():
            rows = workspace_outage_acknowledgements(
                tenant_id,
                scope=query.validated_data["scope"],
                now=timezone.now(),
            )
            page = cast(list[PlantIncident], self.paginate_queryset(rows))
            summaries = [
                _serialize_summary(item) for item in outage_acknowledgement_summaries(page)
            ]
        return self.get_paginated_response(
            OutageAcknowledgementItemOutput(cast(Any, summaries), many=True).data
        )
