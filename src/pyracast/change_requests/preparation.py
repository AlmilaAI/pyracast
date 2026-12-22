import hashlib
import json
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.db.models import Q
from django.utils import timezone
from django.utils.translation import gettext

from pyracast.change_requests.models import (
    DECIDED,
    INCIDENT_EDITS,
    ChangeRequest,
    ChangeRequestKind,
    IncidentChange,
    IncidentChangeAction,
    ProductionChangeAction,
)
from pyracast.errors import UNEXPECTED
from pyracast.incidents.models import PlantIncident
from pyracast.incidents.open_losses import latest_open_loss_answer_id
from pyracast.incidents.operations import prepare_incident, prepare_incident_finish
from pyracast.plants.capacity import capacity_rows, current_capacity
from pyracast.plants.capacity import details as capacity_details
from pyracast.plants.measurements import (
    combine_with_incidents,
    revert_outcome,
    select_measurements,
    select_provider_measurements,
    unbound_observation_floor,
)
from pyracast.plants.models import Plant, PlantCapacity, PlantConfiguration
from pyracast.plants.observations import manual_observation_scope
from pyracast.plants.parameters import without_negative_zero
from pyracast.plants.production import slot_value
from pyracast.plants.production_changes import (
    PreparedChange,
    ProductionChange,
    capacity_warnings,
    effective_manual_after_changes,
    local_hour_span,
    lock_production_configuration,
    prepare_production_changes,
    utc_hour_bounds,
)

INCIDENT_FIELDS = (
    "kind",
    "title",
    "notes",
    "starts_at",
    "ends_at",
    "expected_return_on",
    "effect",
    "stations_out",
    "available_dc_mw",
)


def digest(value: object) -> str:
    try:
        encoded = json.dumps(
            value, sort_keys=True, separators=(",", ":"), default=str, allow_nan=False
        )
    except ValueError as error:
        raise ValidationError(UNEXPECTED) from error
    return hashlib.sha256(encoded.encode()).hexdigest()


def production_changes(
    request: ChangeRequest, reviewed_items: list[dict[str, Any]] | None = None
) -> list[ProductionChange]:
    tokens = {
        row["id"]: row["revert_effective"]["token"]
        for row in (reviewed_items or ())
        if row.get("revert_effective") is not None
    }
    return [
        ProductionChange(
            row.starts_at,
            row.ends_at,
            row.expected_head_id,
            "revert" if row.action == ProductionChangeAction.REVERT else "set",
            row.energy_mwh,
            row.quality,
            row.source,
            expected_revert_token=tokens.get(row.pk),
        )
        for row in request.production_items.order_by("starts_at", "pk")
    ]


def incident_values(change: IncidentChange) -> dict[str, Any]:
    return {field: getattr(change, field) for field in INCIDENT_FIELDS}


def prepare_incident_change(
    actor: User,
    plant: Plant,
    *,
    action: str,
    incident_id: int | None,
    expected_revision: int | None,
    values: dict[str, Any] | None,
    ends_at: datetime | None,
    lock: bool = True,
    stated_at: datetime | None = None,
) -> PlantIncident:
    if action not in IncidentChangeAction.values:
        raise ValidationError(UNEXPECTED)
    if (
        action == IncidentChangeAction.CREATE
        and (incident_id is not None or expected_revision is not None)
    ) or (
        action != IncidentChangeAction.CREATE and (incident_id is None or expected_revision is None)
    ):
        raise ValidationError(UNEXPECTED)
    if action in INCIDENT_EDITS:
        if values is None or ends_at is not None:
            raise ValidationError(UNEXPECTED)
        return prepare_incident(
            actor,
            plant,
            incident_id=incident_id,
            expected_revision=expected_revision,
            values=values,
            lock=lock,
            stated_at=stated_at,
        )
    if (
        values is not None
        or incident_id is None
        or expected_revision is None
        or (action == IncidentChangeAction.CANCEL and ends_at is not None)
    ):
        raise ValidationError(UNEXPECTED)
    return prepare_incident_finish(
        actor,
        plant,
        incident_id=incident_id,
        expected_revision=expected_revision,
        ends_at=ends_at,
        cancel=action == IncidentChangeAction.CANCEL,
        lock=lock,
    )


def validate_request(
    actor: User, request: ChangeRequest, plant: Plant, *, lock: bool = True
) -> PlantIncident | None:
    if request.kind == ChangeRequestKind.PRODUCTION:
        configuration = lock_production_configuration(
            plant.region.tenant_id, plant.region_id, plant.pk, request.configuration_id, lock=lock
        )
        prepare_production_changes(configuration, "MWh", production_changes(request))
        return None
    change = request.incident_change
    if change.action in INCIDENT_EDITS:
        target = (
            PlantIncident.objects.filter(pk=change.incident_id, plant=plant).first()
            if change.incident_id is not None
            else None
        )
        configuration_id = (
            target.declared_configuration_id
            if target and target.ends_at is not None
            else plant.current_configuration_id
        )
        if configuration_id != request.configuration_id:
            raise ValidationError(
                gettext(
                    "The plant's technical details changed after this change request was "
                    "sent, so it cannot be approved."
                )
            )
    return prepare_incident_change(
        actor,
        plant,
        action=change.action,
        incident_id=change.incident_id,
        expected_revision=change.expected_revision,
        values=incident_values(change) if change.action in INCIDENT_EDITS else None,
        ends_at=change.ends_at if change.action == IncidentChangeAction.RESOLVE else None,
        lock=lock,
        stated_at=request.created_at,
    )


def _production_target(request: ChangeRequest, plant: Plant | None = None) -> PlantConfiguration:
    current = (plant or request.plant).current_configuration
    if current is not None and (
        request.configuration.measurement_basis,
        request.configuration.code_run,
    ) == (current.measurement_basis, current.code_run):
        return current
    return request.configuration


def production_context(request: ChangeRequest) -> list[dict[str, Any]]:
    if request.status in DECIDED and request.reviewed_context.get("production_items"):
        items_by_id = {row.pk: row.applied_observation_id for row in request.production_items.all()}
        return [
            {"revert_effective": None, **row, "applied_observation_id": items_by_id[row["id"]]}
            for row in request.reviewed_context["production_items"]
        ]
    items = list(
        request.production_items.select_related("expected_head").order_by("starts_at", "pk")
    )
    now = timezone.now()
    target = _production_target(request)
    start, end = local_hour_span(items, ZoneInfo(target.timezone))
    effective = select_measurements(target, start, end, now)[0]
    prov_start, prov_end = utc_hour_bounds(start, end)
    providers = select_provider_measurements(target, prov_start, prov_end, now)[0]
    prepared = [
        PreparedChange(
            row.starts_at,
            row.ends_at,
            row.energy_mwh,
            row.quality,
            row.source,
            row.action == ProductionChangeAction.REVERT,
            row.expected_head,
        )
        for row in items
    ]
    manual_after = effective_manual_after_changes(target, start, end, now, prepared)
    warnings = capacity_warnings(target, prepared)
    after_revert = (
        combine_with_incidents(target, start, end, now, manual_after, providers)
        if any(row.reverted for row in prepared)
        else []
    )
    result = [
        {
            "id": row.pk,
            "starts_at": row.starts_at,
            "ends_at": row.ends_at,
            "action": row.action,
            "expected_revision_id": row.expected_head_id,
            "baseline_energy_mwh": float(row.baseline_energy_mwh)
            if row.baseline_energy_mwh is not None
            else None,
            "baseline_source_kind": row.baseline_source_kind,
            "current": slot_value(effective, row.starts_at, row.ends_at),
            "automatic": slot_value(providers, row.starts_at, row.ends_at),
            "provider_intervals": [
                {
                    "starts_at": value.starts_at,
                    "ends_at": value.ends_at,
                    "energy_mwh": value.energy_mwh,
                    "quality": value.quality,
                    "source_kind": value.snapshot.source_kind if value.snapshot else "manual",
                }
                for value in providers
                if value.starts_at < row.ends_at and value.ends_at > row.starts_at
            ],
            "warnings": [
                warning
                for warning in warnings
                if warning["starts_at"] < row.ends_at and warning["ends_at"] > row.starts_at
            ],
            "energy_mwh": float(row.energy_mwh)
            if row.action == ProductionChangeAction.SET
            else None,
            "quality": row.quality,
            "source": row.source,
            "applied_observation_id": row.applied_observation_id,
        }
        for row in items
    ]
    for item, row in zip(items, result, strict=True):
        if row["action"] == ProductionChangeAction.SET:
            row["proposed"] = {
                "energy_mwh": row["energy_mwh"],
                "quality": row["quality"],
                "source": row["source"],
                "source_kind": "manual",
                "provisional": False,
                "aggregated": False,
            }
            row["revert_effective"] = None
        else:
            overlapping = [
                value
                for value in after_revert
                if value.starts_at < item.ends_at and value.ends_at > item.starts_at
            ]
            row["revert_effective"] = revert_outcome(overlapping)
            exact = slot_value(overlapping, item.starts_at, item.ends_at)
            if exact is not None and exact["source_kind"] == "manual":
                exact = {**exact, "source": "earlier_entered"}
            row["proposed"] = exact
    return result


def _capacity_context(capacity: PlantCapacity) -> dict[str, Any]:
    """Any capacity save between review and approval changes it, so the approval is stale."""
    return {
        "revision": capacity.revision,
        "rows": [
            {key: without_negative_zero(value) for key, value in capacity_details(row).items()}
            for row in capacity_rows(capacity)
        ],
    }


def review_context(
    request: ChangeRequest, plant: Plant, *, production_items: list[dict[str, Any]]
) -> dict[str, Any]:
    context: dict[str, Any] = {
        "request_id": request.pk,
        "payload": request.payload_sha256,
        "configuration_id": plant.current_configuration_id,
    }
    if request.kind == ChangeRequestKind.PRODUCTION:
        target = _production_target(request, plant)
        context["code_run"] = target.code_run
        context["measurement_basis"] = target.measurement_basis
        context["items"] = [
            {
                key: row[key]
                for key in (
                    "starts_at",
                    "ends_at",
                    "current",
                    "automatic",
                    "provider_intervals",
                    "warnings",
                )
            }
            | (
                {"revert_effective": row["revert_effective"]}
                if row["action"] == ProductionChangeAction.REVERT
                else {}
            )
            for row in production_items
        ]
        overlaps = Q(pk__in=[])
        target_zone = ZoneInfo(target.timezone)
        for item in request.production_items.all():
            h_start, h_end = local_hour_span((item,), target_zone)
            overlaps |= Q(starts_at__lt=h_end, ends_at__gt=h_start)
        context["heads"] = list(
            plant.productionobservation_set.filter(
                manual_observation_scope(
                    plant.pk,
                    target.measurement_basis,
                    target.code_run,
                    unbound_floor=unbound_observation_floor(plant.pk, timezone.now()),
                ),
                overlaps,
                is_current=True,
            )
            .order_by("pk")
            .values_list("pk", flat=True)
        )
    else:
        change = request.incident_change
        relevant = Q(pk=change.incident_id)
        if change.action in INCIDENT_EDITS:
            context["capacity"] = _capacity_context(current_capacity(plant.pk))
            overlap = Q(cancelled_at__isnull=True) & (
                Q(ends_at__isnull=True) | Q(ends_at__gt=change.starts_at)
            )
            if change.ends_at is not None:
                overlap &= Q(starts_at__lt=change.ends_at)
            relevant |= overlap
        context["incidents"] = list(
            PlantIncident.objects.filter(relevant, plant=plant)
            .order_by("pk")
            .values_list("pk", "revision")
        )
        if change.incident_id is not None:
            context["open_loss_answer_id"] = latest_open_loss_answer_id(plant, change.incident_id)
    return context


def decision_context(request: ChangeRequest, plant: Plant) -> dict[str, Any]:
    items = production_context(request) if request.kind == ChangeRequestKind.PRODUCTION else []
    return {
        "version": 1,
        "context": review_context(request, plant, production_items=items),
        "production_items": items,
    }
