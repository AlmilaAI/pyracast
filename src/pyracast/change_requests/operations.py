from collections.abc import Callable
from dataclasses import asdict
from datetime import datetime
from decimal import Decimal
from typing import Any, cast
from uuid import UUID

from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from pyracast.accounts.authorization import (
    Authority,
    Member,
    WorkspaceAccess,
    authorize_change,
    own_membership,
)
from pyracast.accounts.models import WorkspaceRole
from pyracast.change_requests.models import (
    INCIDENT_EDITS,
    ChangeRequest,
    ChangeRequestKind,
    ChangeRequestStatus,
    IncidentChange,
    IncidentChangeAction,
    ProductionChangeAction,
    ProductionChangeItem,
)
from pyracast.change_requests.policy import (
    is_author,
    is_unread,
    outage_proposal_refusal,
    pending_limit_reached,
    request_for,
    unread_requests,
)
from pyracast.change_requests.preparation import (
    INCIDENT_FIELDS,
    decision_context,
    digest,
    incident_values,
    prepare_incident_change,
    production_changes,
    production_context,
    validate_request,
)
from pyracast.energy import ZERO_ENERGY_MWH, quantize_energy_mwh
from pyracast.errors import ConflictError, DomainError, ErrorCode
from pyracast.incidents.models import IncidentRevision, PlantIncident
from pyracast.incidents.operations import (
    finish_incident,
    lock_incident_plant,
    save_incident,
)
from pyracast.method_forecasts.forecast_update_impact import (
    LARGE_UPDATE_CONFIRMATION_THRESHOLD,
    ForecastUpdateImpact,
    incident_impact_for_write,
)
from pyracast.plants.display_units import plant_display_units
from pyracast.plants.models import Plant
from pyracast.plants.production_changes import (
    AuditContext,
    ProductionChange,
    canonical_energy_mwh,
    change_production,
    lock_production_configuration,
    prepare_production_changes,
    verify_revert_outcomes,
)


def _reason(reason: str, *, required: bool = False) -> str:
    if (
        not isinstance(reason, str)
        or len(reason.strip()) > 500
        or (required and not reason.strip())
    ):
        raise DomainError(
            ErrorCode.INVALID_REQUEST,
            _("Enter a reason of at most 500 characters."),
            field="reason",
        )
    return reason.strip()


def _replay(authority: Authority, key: UUID, payload_hash: str) -> ChangeRequest | None:
    previous = ChangeRequest.objects.filter(
        proposer_membership_id=own_membership(authority).pk, idempotency_key=key
    ).first()
    if previous is not None and previous.payload_sha256 != payload_hash:
        raise ConflictError(ErrorCode.IDEMPOTENCY_KEY_REUSED)
    return previous


def _create(
    authority: Authority,
    plant: Plant,
    configuration_id: int,
    kind: str,
    reason: str,
    key: UUID,
    payload_hash: str,
    *,
    limit_checked: bool = False,
) -> ChangeRequest:
    if not limit_checked and pending_limit_reached(authority, plant):
        raise ConflictError(ErrorCode.PENDING_REQUEST_LIMIT)
    return ChangeRequest.objects.create(
        plant=plant,
        configuration_id=configuration_id,
        kind=kind,
        proposed_by=authority.user,
        proposer_membership_id=own_membership(authority).pk,
        reason=reason,
        idempotency_key=key,
        payload_sha256=payload_hash,
    )


def _refuse_outage_proposal(authority: Authority, plant: Plant) -> None:
    refusal = outage_proposal_refusal(authority, plant)
    if refusal == ErrorCode.PENDING_REQUEST_LIMIT:
        raise ConflictError(refusal)
    if refusal is not None:
        raise DomainError(refusal)


def _payload_change(row: ProductionChange, unit: str) -> dict[str, Any]:
    data = asdict(row)
    if row.action == "revert":
        data["energy"] = f"{ZERO_ENERGY_MWH:.6f}"
    else:
        raw_mwh, quantized_mwh = canonical_energy_mwh(row.energy, unit)
        data["energy"] = f"{quantized_mwh:.6f}" if raw_mwh == quantized_mwh else str(raw_mwh)
        data.pop("expected_revert_token", None)
    return data


@transaction.atomic
def submit_production(
    member: Member,
    tenant_id: int,
    region_id: int,
    plant_id: int,
    *,
    configuration_id: int,
    unit: str,
    changes: list[ProductionChange],
    idempotency_key: UUID,
    reason: str = "",
) -> ChangeRequest:
    authority = authorize_change(member, tenant_id, role=WorkspaceRole.VIEWER)
    reason = _reason(reason)
    if not 1 <= len(changes) <= 100:
        raise DomainError(
            ErrorCode.INVALID_REQUEST,
            _("Send 1 to 100 values in one change request."),
            field="changes",
        )
    payload_hash = digest(
        {
            "plant": plant_id,
            "region": region_id,
            "configuration": configuration_id,
            "changes": [_payload_change(row, unit) for row in changes],
            "reason": reason,
        }
    )
    previous = _replay(authority, idempotency_key, payload_hash)
    if previous is not None:
        return previous
    configuration = lock_production_configuration(tenant_id, region_id, plant_id, configuration_id)
    prepared = prepare_production_changes(
        configuration,
        unit,
        changes,
        allow_replay=False,
        hourly_units=plant_display_units(configuration.plant),
    )
    verify_revert_outcomes(configuration, prepared, changes)
    request = _create(
        authority,
        configuration.plant,
        configuration.pk,
        ChangeRequestKind.PRODUCTION,
        reason,
        idempotency_key,
        payload_hash,
    )
    for row in prepared:
        ProductionChangeItem.objects.create(
            request=request,
            starts_at=row.starts_at,
            ends_at=row.ends_at,
            action=ProductionChangeAction.REVERT if row.reverted else ProductionChangeAction.SET,
            energy_mwh=row.energy_mwh,
            quality=row.quality,
            source=row.source,
            expected_head=row.previous,
        )
    for context in production_context(request):
        current = context["current"]
        ProductionChangeItem.objects.filter(pk=context["id"]).update(
            baseline_energy_mwh=quantize_energy_mwh(Decimal(repr(current["energy_mwh"])))
            if current
            else None,
            baseline_source_kind=current["source_kind"] if current else "",
        )
    return request


@transaction.atomic
def submit_incident(
    member: Member,
    tenant_id: int,
    region_id: int,
    plant_id: int,
    *,
    action: str,
    idempotency_key: UUID,
    reason: str = "",
    incident_id: int | None = None,
    expected_revision: int | None = None,
    values: dict[str, Any] | None = None,
    ends_at: datetime | None = None,
    confirm_large_update: bool = False,
) -> ChangeRequest:
    authority = authorize_change(member, tenant_id, role=WorkspaceRole.VIEWER)
    reason = _reason(reason)
    payload_hash = digest(
        {
            "plant": plant_id,
            "region": region_id,
            "action": action,
            "incident": incident_id,
            "expected_revision": expected_revision,
            # Older proposals had no grid field. A blank retry has the same identity.
            "values": values
            if values is None
            else {
                name: value
                for name, value in values.items()
                if name != "grid_limit_mw" or value is not None
            },
            "ends_at": ends_at,
            "reason": reason,
        }
    )
    previous = _replay(authority, idempotency_key, payload_hash)
    if previous is not None:
        return previous
    plant = lock_incident_plant(tenant_id, region_id, plant_id)
    creating = action == IncidentChangeAction.CREATE
    if creating:
        _refuse_outage_proposal(authority, plant)
    prepared = prepare_incident_change(
        authority.user,
        plant,
        action=action,
        incident_id=incident_id,
        expected_revision=expected_revision,
        values=values,
        ends_at=ends_at,
    )
    if not confirm_large_update:
        impact = incident_impact_for_write(plant, prepared, timezone.now())
        if impact.changed_days > LARGE_UPDATE_CONFIRMATION_THRESHOLD:
            raise ConflictError(
                ErrorCode.OUTAGE_UPDATE_CONFIRMATION_REQUIRED,
                details=impact.confirmation_details(),
            )
    request = _create(
        authority,
        plant,
        prepared.declared_configuration_id,
        ChangeRequestKind.INCIDENT,
        reason,
        idempotency_key,
        payload_hash,
        limit_checked=creating,
    )
    IncidentChange.objects.create(
        request=request,
        action=action,
        incident_id=incident_id,
        expected_revision=expected_revision,
        **(
            {field: getattr(prepared, field) for field in INCIDENT_FIELDS}
            if action in INCIDENT_EDITS
            else {"ends_at": ends_at}
        ),
    )
    return request


def _terminal(request: ChangeRequest, status: str) -> bool:
    if request.status == status:
        return True
    if request.status != ChangeRequestStatus.PENDING:
        raise ConflictError(ErrorCode.REQUEST_ALREADY_CLOSED)
    return False


def validated_change(
    actor: User, request: ChangeRequest, plant: Plant, *, lock: bool = True
) -> PlantIncident | None:
    try:
        return validate_request(actor, request, plant, lock=lock)
    except ValidationError as error:
        raise ConflictError(ErrorCode.REQUEST_CONFLICT, " ".join(error.messages)) from error


@transaction.atomic
def approve_request(
    access: WorkspaceAccess,
    tenant_id: int,
    request_id: int,
    *,
    review_fingerprint: str,
    on_forecast_update: Callable[[ForecastUpdateImpact], None] | None = None,
) -> ChangeRequest:
    authority = authorize_change(access, tenant_id, role=WorkspaceRole.ADMIN)
    scoped = request_for(authority, request_id)
    plant = lock_incident_plant(tenant_id, scoped.plant.region_id, scoped.plant_id)
    request = request_for(authority, request_id, lock=True)
    if _terminal(request, ChangeRequestStatus.APPROVED):
        return request
    context = decision_context(request, plant)
    if review_fingerprint != "v1:" + digest(context["context"]):
        raise ConflictError(ErrorCode.REVIEW_CONTEXT_CHANGED)
    validated_change(authority.user, request, plant)
    request.reviewed_context = context
    request.save(update_fields=("reviewed_context",))
    scope = access, tenant_id, plant.region_id, plant.pk
    if request.kind == ChangeRequestKind.PRODUCTION:
        result = change_production(
            *scope,
            configuration_id=request.configuration_id,
            unit="MWh",
            changes=production_changes(request, context["production_items"]),
            audit=AuditContext("change_request"),
            confirm_implausible=True,
        )
        for item, observation_id in zip(
            request.production_items.order_by("starts_at", "pk"), result["ids"], strict=True
        ):
            item.applied_observation_id = observation_id
            item.save(update_fields=("applied_observation",))
    else:
        change = request.incident_change

        def record_receipt(locked_plant: Plant, row: PlantIncident) -> None:
            if on_forecast_update is not None:
                on_forecast_update(incident_impact_for_write(locked_plant, row, timezone.now()))

        if change.action in INCIDENT_EDITS:
            incident = save_incident(
                *scope,
                incident_id=change.incident_id,
                expected_revision=change.expected_revision,
                check_impact=record_receipt,
                stated_at=request.created_at,
                **incident_values(change),
            )
        else:
            incident = finish_incident(
                *scope,
                incident_id=cast(int, change.incident_id),
                expected_revision=cast(int, change.expected_revision),
                ends_at=change.ends_at,
                cancel=change.action == IncidentChangeAction.CANCEL,
                check_impact=record_receipt,
                proposed_at=request.created_at,
            )
        change.applied_revision = IncidentRevision.objects.get(
            incident=incident, revision=incident.revision
        )
        change.save(update_fields=("applied_revision",))
    _close(request, ChangeRequestStatus.APPROVED, authority.user)
    return request


def _close(request: ChangeRequest, status: str, actor: User | None, reason: str = "") -> None:
    request.status, request.reviewed_by, request.decision_reason = status, actor, reason
    request.closed_at = timezone.now()
    if actor is not None and actor.pk == request.proposed_by_id:
        request.outcome_seen_at = request.closed_at
    request.save(
        update_fields=("status", "reviewed_by", "closed_at", "decision_reason", "outcome_seen_at")
    )


@transaction.atomic
def reject_request(
    access: WorkspaceAccess, tenant_id: int, request_id: int, *, reason: str
) -> ChangeRequest:
    authority = authorize_change(access, tenant_id, role=WorkspaceRole.ADMIN)
    scoped = request_for(authority, request_id)
    plant = lock_incident_plant(tenant_id, scoped.plant.region_id, scoped.plant_id)
    request = request_for(authority, request_id, lock=True)
    if not _terminal(request, ChangeRequestStatus.REJECTED):
        reason = _reason(reason, required=True)
        request.reviewed_context = decision_context(request, plant)
        request.save(update_fields=("reviewed_context",))
        _close(request, ChangeRequestStatus.REJECTED, authority.user, reason)
    return request


@transaction.atomic
def withdraw_request(member: Member, tenant_id: int, request_id: int) -> ChangeRequest:
    authority = authorize_change(member, tenant_id)
    request = request_for(authority, request_id, lock=True)
    if not is_author(request, authority):
        raise ChangeRequest.DoesNotExist
    if not _terminal(request, ChangeRequestStatus.WITHDRAWN):
        _close(request, ChangeRequestStatus.WITHDRAWN, None)
    return request


@transaction.atomic
def mark_all_seen(member: Member, tenant_id: int) -> int:
    authority = authorize_change(member, tenant_id)
    return unread_requests(authority).update(outcome_seen_at=timezone.now())


@transaction.atomic
def mark_seen(member: Member, tenant_id: int, request_id: int) -> ChangeRequest:
    authority = authorize_change(member, tenant_id)
    request = request_for(authority, request_id, lock=True)
    if not is_author(request, authority):
        raise ChangeRequest.DoesNotExist
    if is_unread(request, authority):
        request.outcome_seen_at = timezone.now()
        request.save(update_fields=("outcome_seen_at",))
    return request
