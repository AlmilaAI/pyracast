import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Literal
from zoneinfo import ZoneInfo

from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.core.serializers.json import DjangoJSONEncoder
from django.db import models, transaction
from django.utils import timezone
from django.utils.translation import gettext_lazy

from pyracast.accounts.authorization import (
    WorkspaceAccess,
    authorize_change,
    lock_platform_operator,
    require_platform_admin,
)
from pyracast.accounts.event_mail import enqueue_review_mail
from pyracast.accounts.models import Tenant, WorkspaceRole
from pyracast.connections.models import BindingHealth, Provider, ProviderAccount, SiteBinding
from pyracast.errors import ConflictError, DomainError, ErrorCode
from pyracast.forecasts.models import CollectionEndpoint, CollectionJob
from pyracast.metering.official_subscriptions import reconcile_subscriptions
from pyracast.plants.capacity import details, plant_capacity, with_latest_capacity
from pyracast.plants.models import (
    CONFIGURATION_PARAMETERS,
    Plant,
    PlantConfiguration,
    PlantRegime,
    PlantRegimeEvidence,
    PlantSubmission,
    wake_forecast_updates,
)
from pyracast.plants.operations import activate_submitted_plants, set_region_metering
from pyracast.plants.parameters import declaration, without_negative_zero
from pyracast.plants.regime import plant_regime, regime_details, with_latest_regime
from pyracast.regions.audit import OPTIONAL_MARKET_CODE_EVIDENCE, record_audit
from pyracast.regions.models import (
    AuditAction,
    LocationChangeStatus,
    Region,
    RegionLocationChangeRequest,
    RegionStatus,
)
from pyracast.regions.review import SETUP_CHANGED, require_seen_status, set_review_status

DECLARED_FIELDS = frozenset(CONFIGURATION_PARAMETERS)
UNDECLARED_FIELDS = frozenset(
    {"id", "plant", "submitted_by", "base_configuration", "created_at", "updated_at"}
)

DECLARATION_CHANGED = gettext_lazy(
    "The declared plant details changed after this page opened. "
    "The details shown now are the current ones; review them before approving."
)
NOT_RESUBMITTABLE = gettext_lazy(
    "Only a plant that Pyracast did not approve can be sent for approval again."
)
REVIEW_REASON_MAX_LENGTH = 500


class ApprovalBlocker(StrEnum):
    NOT_VALIDATED = "not_validated"
    LAST_VALIDATION_FAILED = "last_validation_failed"
    KEY_REJECTED = "key_rejected"
    ACCOUNT_UNAVAILABLE = "account_unavailable"
    SETTINGS_UNCONFIRMED = "settings_unconfirmed"
    REGIME_EVIDENCE_REQUIRED = "regime_evidence_required"


BLOCKER_MESSAGES = {
    ApprovalBlocker.NOT_VALIDATED: gettext_lazy(
        "Validate the current setup and key revision before approval."
    ),
    ApprovalBlocker.LAST_VALIDATION_FAILED: gettext_lazy(
        "The last validation failed. Validate the connection again before approval."
    ),
    ApprovalBlocker.KEY_REJECTED: gettext_lazy(
        "The provider rejected this account's current key. Replace it, then validate again."
    ),
    ApprovalBlocker.ACCOUNT_UNAVAILABLE: gettext_lazy(
        "The provider account is disabled or not authorized for this service."
    ),
    ApprovalBlocker.SETTINGS_UNCONFIRMED: gettext_lazy(
        "Confirm the provider site settings and installation date before approval."
    ),
    ApprovalBlocker.REGIME_EVIDENCE_REQUIRED: gettext_lazy(
        "Record the licence or connection evidence you checked, "
        "or verify the plant's market code before approval."
    ),
}


class ReviewDecision(models.TextChoices):
    REJECT = "reject"
    SUSPEND = "suspend"


DECISIONS = {
    ReviewDecision.REJECT: (RegionStatus.REJECTED, AuditAction.REGION_REJECTED),
    ReviewDecision.SUSPEND: (RegionStatus.SUSPENDED, AuditAction.REGION_SUSPENDED),
}


@dataclass(frozen=True)
class ReviewedMarketCode:
    kind: Literal["connection", "proposal"]
    code: str
    realtime_id: int
    settlement_id: int | None
    registered_name: str
    connection_revision: int | None = None
    proposal_id: int | None = None
    proposal_state: Literal["", "found", "accepted"] = ""
    accepted_origin: str = ""

    def __post_init__(self) -> None:
        if not OPTIONAL_MARKET_CODE_EVIDENCE.accepts(self.audit_details()):
            raise ValueError("Invalid reviewed market identity.")

    def audit_details(self) -> dict[str, object]:
        details: dict[str, object] = {
            "kind": self.kind,
            "code": self.code,
            "realtime_id": self.realtime_id,
            "settlement_id": self.settlement_id,
            "registered_name": self.registered_name,
        }
        if self.connection_revision is not None:
            details["connection_revision"] = self.connection_revision
        if self.proposal_id is not None or self.proposal_state != "" or self.accepted_origin != "":
            details.update(
                proposal_id=self.proposal_id,
                proposal_state=self.proposal_state,
                accepted_origin=self.accepted_origin,
            )
        return details


@dataclass(frozen=True)
class ReviewSnapshot:
    status: str
    revision: int
    declaration: str | None = None


@dataclass(frozen=True)
class Approval:
    job: CollectionJob | None
    changed: bool


def approval_blockers(binding: SiteBinding, account: ProviderAccount) -> list[ApprovalBlocker]:
    checks = {
        ApprovalBlocker.NOT_VALIDATED: binding.validated_at is None
        or binding.validated_credential_revision != account.credential_revision,
        ApprovalBlocker.LAST_VALIDATION_FAILED: binding.health == BindingHealth.ERROR,
        ApprovalBlocker.KEY_REJECTED: account.authentication_failed_revision
        == account.credential_revision,
        ApprovalBlocker.ACCOUNT_UNAVAILABLE: not account.enabled or account.authorized_at is None,
        ApprovalBlocker.SETTINGS_UNCONFIRMED: account.provider == Provider.SOLCAST
        and (not binding.settings_verification_reference or binding.installation_date is None),
    }
    return [blocker for blocker, blocked in checks.items() if blocked]


type Declarations = list[tuple[Plant, PlantSubmission | PlantConfiguration | None]]


def declarations(region_id: int) -> Declarations:
    """Each plant of the region with the record its approval activates."""
    plants = with_latest_regime(
        with_latest_capacity(
            Plant.objects.filter(region_id=region_id)
            .select_related("submission__submitted_by", "current_configuration")
            .order_by("pk")
        )
    )
    return [(plant, declaration(plant)) for plant in plants]


def _regime_fingerprint(plant: Plant) -> list[dict[str, object]] | None:
    loaded = plant_regime(plant)
    if loaded is None:
        return None
    return [regime_details(row) for row in loaded[1]]


def fingerprint_of(rows: Declarations, *, market_code: ReviewedMarketCode | None = None) -> str:
    """Hashes the values, not the rows holding them: equal values are an equal declaration."""
    values = [
        [
            plant.pk,
            plant.name,
            [
                {field: without_negative_zero(value) for field, value in details(row).items()}
                for row in plant_capacity(plant)[1]
            ],
            _regime_fingerprint(plant),
            *(
                without_negative_zero(getattr(record, field, None))
                for field in sorted(DECLARED_FIELDS)
            ),
        ]
        for plant, record in rows
    ]
    evidence = (values, market_code.audit_details() if market_code else None)
    return hashlib.sha256(json.dumps(evidence, cls=DjangoJSONEncoder).encode()).hexdigest()


def declaration_fingerprint(
    region_id: int, *, market_code: ReviewedMarketCode | None = None
) -> str:
    return fingerprint_of(declarations(region_id), market_code=market_code)


def _require_seen(region: Region, seen: ReviewSnapshot | None) -> None:
    if seen is None:
        return
    require_seen_status(region, seen.status)
    if region.revision != seen.revision:
        raise ConflictError(ErrorCode.CONFLICT, SETUP_CHANGED)


def regime_evidence_missing(plant_ids: list[int], *, verified_market_code: bool) -> bool:
    if verified_market_code or not plant_ids:
        return False
    declared = set(
        PlantRegime.objects.filter(plant_id__in=plant_ids).values_list("plant_id", flat=True)
    )
    if not declared:
        return False
    evidenced = set(
        PlantRegimeEvidence.objects.filter(plant_id__in=declared).values_list("plant_id", flat=True)
    )
    return bool(declared - evidenced)


type ApprovalHook = Callable[[Region, tuple[Plant, ...], datetime], None]


def lock_approval_region(region_id: int) -> Region:
    tenant_id = Region.objects.active().values_list("tenant_id", flat=True).get(pk=region_id)
    tenant = Tenant.objects.select_for_update(no_key=True).get(pk=tenant_id)
    region = Region.objects.active().select_for_update().get(pk=region_id, tenant=tenant)
    region.tenant = tenant
    return region


def locked_plant_id(region: Region) -> int | None:
    return (
        Plant.objects.select_for_update(no_key=True)
        .filter(region=region)
        .order_by("pk")
        .values_list("pk", flat=True)
        .first()
    )


def approve_region(
    actor: User,
    region_id: int,
    binding_id: int | None,
    now: datetime,
    *,
    seen: ReviewSnapshot | None = None,
    credential_revision: int | None = None,
    verified_market_code: ReviewedMarketCode | Literal[False] | None,
    on_approved: ApprovalHook | None = None,
    on_before_approve: Callable[[Declarations], None] | None = None,
) -> Approval:
    require_platform_admin(actor)
    market_code = None if verified_market_code is False else verified_market_code
    if market_code is not None and not isinstance(market_code, ReviewedMarketCode):
        raise TypeError("A market exemption requires a reviewed identity.")
    if now.tzinfo is None:
        raise ValidationError("An aware timestamp is required.")
    with transaction.atomic():
        region = lock_approval_region(region_id)
        if seen is not None and seen.revision != region.revision:
            raise ConflictError(ErrorCode.CONFLICT, SETUP_CHANGED)
        binding = SiteBinding.objects.filter(region=region, region_revision=region.revision).first()
        if (binding.pk if binding is not None else None) != binding_id:
            raise ConflictError(ErrorCode.CONFLICT, SETUP_CHANGED)
        if binding is not None:
            account = ProviderAccount.objects.select_for_update().get(
                pk=binding.provider_account_id
            )
            if (
                credential_revision is not None
                and account.credential_revision != credential_revision
            ):
                raise ConflictError(ErrorCode.CONFLICT, SETUP_CHANGED)
            binding.refresh_from_db()
            blockers = approval_blockers(binding, account)
            if blockers:
                raise ConflictError(ErrorCode.CONFLICT, BLOCKER_MESSAGES[blockers[0]])
        if region.status == RegionStatus.APPROVED and region.approved_revision == region.revision:
            job = (
                CollectionJob.objects.filter(binding=binding, endpoint=CollectionEndpoint.FORECASTS)
                .order_by("created_at", "pk")
                .first()
                if binding is not None
                else None
            )
            return Approval(job, False)
        if seen is not None:
            require_seen_status(region, seen.status)
        locked_plants = list(
            Plant.objects.select_for_update(no_key=True).filter(region=region).order_by("pk")
        )
        plant_id = locked_plants[0].pk if locked_plants else None
        records = declarations(region.pk)
        if seen is not None and seen.declaration != fingerprint_of(
            records, market_code=market_code
        ):
            raise ConflictError(ErrorCode.CONFLICT, DECLARATION_CHANGED)
        if regime_evidence_missing(
            [plant.pk for plant, _ in records],
            verified_market_code=market_code is not None,
        ):
            raise ConflictError(
                ErrorCode.CONFLICT, BLOCKER_MESSAGES[ApprovalBlocker.REGIME_EVIDENCE_REQUIRED]
            )
        if binding is None and not any(record is not None for _, record in records):
            raise DomainError(ErrorCode.PLANT_SUBMISSION_REQUIRED)
        if records and on_approved is None:
            raise ValueError("Plant approval requires an on_approved hook.")
        if on_before_approve:
            on_before_approve(records)
        set_review_status(region, RegionStatus.APPROVED, binding=binding, now=now)
        activate_submitted_plants(actor, region)
        wake_forecast_updates(region.pk, now)
        reconcile_subscriptions(now, region_id=region.pk)
        if on_approved is not None and records:
            activated = tuple(
                Plant.objects.filter(region=region)
                .select_related("current_configuration", "region__tenant")
                .order_by("pk")
            )
            on_approved(region, activated, now)
        event = record_audit(
            actor=actor,
            region=region,
            action=AuditAction.REGION_APPROVED,
            revision=region.revision,
            details={
                "binding_id": binding_id,
                "market_code": market_code.audit_details() if market_code else None,
            },
        )
        enqueue_review_mail(
            region.tenant_id, event.pk, RegionStatus.APPROVED, now, plant_id=plant_id
        )
        if binding is None:
            return Approval(None, True)
        job, _ = CollectionJob.objects.get_or_create(
            binding=binding,
            endpoint=CollectionEndpoint.FORECASTS,
            scheduled_for=now,
            defaults={
                "target_date": now.astimezone(ZoneInfo(region.timezone)).date() + timedelta(days=1),
                "available_at": now,
            },
        )
    return Approval(job, True)


def review_reason(reason: str) -> str:
    reason = reason.strip()
    if not reason:
        raise DomainError(ErrorCode.REVIEW_REASON_REQUIRED, field="reason")
    if len(reason) > REVIEW_REASON_MAX_LENGTH:
        raise DomainError(
            ErrorCode.INVALID_REQUEST,
            gettext_lazy("Use at most 500 characters for the reason."),
            field="reason",
        )
    return reason


def _review_decision(
    actor: User,
    region: Region,
    target: RegionStatus,
    action: AuditAction,
    details: dict[str, object],
) -> None:
    plant_id = locked_plant_id(region)
    set_review_status(region, target)
    if target == RegionStatus.SUSPENDED:
        set_region_metering(region.pk, suspended=True)
    event = record_audit(
        actor=actor, region=region, action=action, revision=region.revision, details=details
    )
    enqueue_review_mail(region.tenant_id, event.pk, target, timezone.now(), plant_id=plant_id)


@transaction.atomic
def mark_location_error(
    actor: User,
    region_id: int,
    *,
    reason: str,
    seen: ReviewSnapshot,
    location_change_id: int | None = None,
) -> bool:
    require_platform_admin(actor)
    locked = lock_platform_operator(actor.pk)
    if locked is None:
        raise ConflictError(ErrorCode.PLATFORM_ADMIN_REQUIRED)
    region = Region.objects.active().select_for_update().get(pk=region_id)
    _require_seen(region, seen)
    if region.status != RegionStatus.APPROVED or (
        location_change_id is not None
        and not RegionLocationChangeRequest.objects.filter(
            pk=location_change_id, region=region, status=LocationChangeStatus.PENDING
        ).exists()
    ):
        raise ConflictError(ErrorCode.CONFLICT, SETUP_CHANGED)
    details: dict[str, object] = {"reason": review_reason(reason), "cause": "location_error"}
    details["request_id"] = location_change_id
    _review_decision(locked, region, RegionStatus.SUSPENDED, AuditAction.REGION_SUSPENDED, details)
    return True


def decide_review(
    actor: User,
    region_id: int,
    decision: str,
    *,
    reason: str,
    seen: ReviewSnapshot | None = None,
) -> bool:
    require_platform_admin(actor)
    if decision not in ReviewDecision.values:
        raise ValidationError("Choose a review decision.")
    reason = review_reason(reason)
    target, action = DECISIONS[ReviewDecision(decision)]
    with transaction.atomic():
        region = Region.objects.active().select_for_update().get(pk=region_id)
        if region.status == target:
            return False
        _require_seen(region, seen)
        _review_decision(actor, region, target, action, {"reason": reason})
    return True


def resubmit_region(
    access: WorkspaceAccess, tenant_id: int, region_id: int, *, expected_revision: int
) -> bool:
    """Returns a rejected plant to review; False when it is already in review. Only the
    operator's approval leaves review, so a resubmission never approves a plant."""
    with transaction.atomic():
        actor = authorize_change(access, tenant_id, role=WorkspaceRole.ADMIN).user
        region = Region.objects.active().select_for_update().get(pk=region_id, tenant_id=tenant_id)
        if region.status == RegionStatus.PENDING:
            return False
        if region.status != RegionStatus.REJECTED:
            raise ConflictError(ErrorCode.CONFLICT, NOT_RESUBMITTABLE)
        if region.revision != expected_revision:
            raise ConflictError(ErrorCode.REGION_REVISION_CHANGED)
        set_review_status(region, RegionStatus.PENDING)
        record_audit(
            actor=actor,
            region=region,
            action=AuditAction.REGION_RESUBMITTED,
            revision=region.revision,
        )
    return True
