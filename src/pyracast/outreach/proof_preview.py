import hashlib
import json
import unicodedata
from dataclasses import dataclass
from datetime import date

from django.db.models import Exists, OuterRef, Q, QuerySet
from django.utils import timezone

from pyracast.accounts.authorization import Platform, platform_actor
from pyracast.accounts.event_mail import reachable_members
from pyracast.accounts.models import Membership
from pyracast.eic import AcceptedEic, check_eic
from pyracast.epias import TIMEZONE
from pyracast.errors import ConflictError, ErrorCode
from pyracast.metering.directory_models import DirectoryEntry, DirectoryHead, DirectoryScope
from pyracast.metering.official_schedules import production_plant_code_expression
from pyracast.outreach.customer_proof_payload import CustomerProofPayload, customer_pack_payload
from pyracast.outreach.models import ProofRequest
from pyracast.outreach.pack_guardrails import default_settled_month, validate_period
from pyracast.outreach.pack_types import EvidenceRequest, PackRefusal, PackScope
from pyracast.outreach.sales_packs import build_evidence_pack
from pyracast.plants.models import Plant


@dataclass(frozen=True)
class Mapping:
    scope: PackScope
    eic: str
    configuration_id: int | None
    internal: bool


@dataclass(frozen=True)
class Selection:
    plant_id: int | None
    first_day: date
    last_day: date


@dataclass(frozen=True)
class Preview:
    mapping: Mapping | None
    period: Selection
    payload: CustomerProofPayload

    @property
    def digest(self) -> str:
        figures = {k: v for k, v in self.payload.items() if k != "generated_at"}
        # Bind the preview even when two mappings have identical public figures.
        identity = (self.period.plant_id, self.mapping.eic if self.mapping else "")
        return hashlib.sha256(
            json.dumps([identity, figures], sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()


def memberships(row: ProofRequest, tenant_id: int | OuterRef) -> QuerySet[Membership]:
    return reachable_members(tenant_id).filter(user__email__iexact=row.requester_email)


def eligible_mappings(row: ProofRequest, plant_id: int | None = None) -> list[Mapping]:
    plants = (
        Plant.objects.active()
        .filter(
            Q(region__tenant__is_internal=True)
            | Exists(memberships(row, OuterRef("region__tenant_id")))
        )
        .annotate(market_code=production_plant_code_expression())
    )
    if plant_id is not None:
        plants = plants.filter(pk=plant_id)
    if row.requested_eic:
        plants = plants.filter(market_code=row.requested_eic)
    return [
        Mapping(PackScope(tenant, pk, region), code, configuration, internal)
        for pk, region, tenant, internal, code, configuration in plants.order_by(
            "-region__tenant__is_internal", "market_code", "pk"
        ).values_list(
            "pk",
            "region_id",
            "region__tenant_id",
            "region__tenant__is_internal",
            "market_code",
            "current_configuration_id",
        )
        if code and isinstance(check_eic(code), AcceptedEic)
    ]


def suggested_selection(row: ProofRequest, choices: list[Mapping]) -> Selection:
    plant_id = next((m.scope.plant_id for m in choices if m.scope.plant_id == row.plant_id), None)
    if plant_id is None and row.requested_eic and choices:
        plant_id = choices[0].scope.plant_id
    if row.period_first_day and row.period_last_day:
        return Selection(plant_id, row.period_first_day, row.period_last_day)
    period = default_settled_month(timezone.now().astimezone(TIMEZONE).date())
    if isinstance(period, PackRefusal):
        raise ConflictError(ErrorCode.PROOF_NOT_READY)
    return Selection(plant_id, *period)


def _public_name(row: ProofRequest, mapping: Mapping | None) -> str:
    if mapping:
        for scope in (DirectoryScope.SETTLEMENT, DirectoryScope.REALTIME):
            head = DirectoryHead.objects.filter(scope=scope).values("current_edition__content_id")
            entry = DirectoryEntry.objects.filter(
                scope=scope, content_id__in=head, match_eic=mapping.eic
            ).first()
            if entry:
                name = " ".join((entry.name or entry.short_name).split())
                if (
                    name
                    and len(name) <= 200
                    and not any(unicodedata.category(c) in ("Cc", "Cf") for c in name)
                ):
                    return name
    return row.requested_plant_name


def preview_customer_proof(access: Platform, row: ProofRequest, period: Selection) -> Preview:
    platform_actor(access)
    now = timezone.now()
    if row.erased_at or validate_period(
        period.first_day, period.last_day, now.astimezone(TIMEZONE).date()
    ):
        raise ConflictError(ErrorCode.PROOF_NOT_READY)
    mapping = None
    result = None
    if period.plant_id is not None:
        choices = eligible_mappings(row, period.plant_id)
        if not choices:
            raise ConflictError(ErrorCode.PROOF_NOT_READY)
        mapping = choices[0]
        result = build_evidence_pack(
            access,
            mapping.scope,
            EvidenceRequest(
                first_day=period.first_day, last_day=period.last_day, allow_provisional=False
            ),
            now=now,
        )
    payload = customer_pack_payload(
        result,
        generated_at=now,
        plant_name=_public_name(row, mapping),
        first_day=period.first_day,
        last_day=period.last_day,
    )
    return Preview(mapping, period, payload)
