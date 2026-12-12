from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import TypedDict

from django.contrib.auth.models import User
from django.contrib.postgres.expressions import ArraySubquery
from django.db import IntegrityError, transaction
from django.db.models import F, OuterRef, Subquery, TextField
from django.db.models.functions import Cast, JSONObject
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from pyracast.accounts.authorization import WorkspaceAccess, authorize_change
from pyracast.accounts.models import Tenant, WorkspaceRole
from pyracast.db import violated_constraint
from pyracast.epias import MAX_MARKET_ID
from pyracast.errors import ConflictError, DomainError, ErrorCode
from pyracast.plants.models import (
    BalanceGroupMembership,
    MarketParticipant,
    Plant,
    PlantRegime,
    PlantRegimeRow,
    SellerKind,
    ValueSource,
    active_plant,
)
from pyracast.plants.regime import PCT_QUANTUM, PERCENT_RANGE, RegimeWarning, ranges_overlap

ENDS_BEFORE_INVALID = _("The end date must be after the start date.")
ORGANIZATION_ID_POSITIVE = _("Enter a positive market organization ID.")


class BalanceGroupRowJSON(TypedDict):
    id: int
    starts_on: str
    ends_before: str | None
    group_name: str | None
    group_code: str | None
    damping_pct: str | None
    field_sources: dict[str, str]


@dataclass(frozen=True)
class BalanceGroupSnapshot:
    id: int
    starts_on: date
    ends_before: date | None
    group_name: str | None
    group_code: str | None
    damping_pct: Decimal | None
    field_sources: Mapping[str, str]
    warnings: tuple[RegimeWarning, ...] = ()


@dataclass(frozen=True)
class ParticipantSnapshot:
    revision: int
    organization_id: int | None
    name: str | None
    field_sources: Mapping[str, str]
    balance_groups: tuple[BalanceGroupSnapshot, ...]


class MarketParticipantConflictError(ConflictError):
    def __init__(self, current: ParticipantSnapshot) -> None:
        super().__init__(ErrorCode.PARTICIPANT_CHANGED)
        self.current = current


def _clean_text(value: str | None) -> str | None:
    if value is None:
        return None
    stripped = value.strip()
    return stripped or None


def _aggregator_periods_for_tenant(tenant_id: int) -> list[tuple[date, date | None]]:
    latest_ids = (
        PlantRegime.objects.filter(plant_id=OuterRef("pk")).order_by("-revision").values("pk")[:1]
    )
    active_regime_ids = (
        Plant.objects.filter(active_plant(), region__tenant_id=tenant_id)
        .annotate(latest_regime_id=Subquery(latest_ids))
        .exclude(latest_regime_id__isnull=True)
        .values_list("latest_regime_id", flat=True)
    )
    rows = list(
        PlantRegimeRow.objects.filter(regime_id__in=active_regime_ids)
        .order_by("plant_id", "first_day")
        .values_list("plant_id", "first_day", "seller")
    )
    periods: list[tuple[date, date | None]] = []
    for index, (plant_id, first_day, seller) in enumerate(rows):
        if seller != SellerKind.AGGREGATOR:
            continue
        next_day = (
            rows[index + 1][1] if index + 1 < len(rows) and rows[index + 1][0] == plant_id else None
        )
        periods.append((first_day, next_day))
    return periods


def participant_snapshot(tenant_id: int, *, include_warnings: bool = True) -> ParticipantSnapshot:
    active_groups = (
        BalanceGroupMembership.objects.filter(
            participant_id=OuterRef("pk"),
            revoked_at__isnull=True,
        )
        .order_by("starts_on", "id")
        .values(
            item=JSONObject(
                id=F("pk"),
                starts_on=F("starts_on"),
                ends_before=F("ends_before"),
                group_name=F("group_name"),
                group_code=F("group_code"),
                damping_pct=Cast("damping_pct", TextField()),
                field_sources=F("field_sources"),
            )
        )
    )
    row = (
        MarketParticipant.objects.filter(tenant_id=tenant_id)
        .annotate(active_balance_groups=ArraySubquery(active_groups))
        .values("revision", "organization_id", "name", "field_sources", "active_balance_groups")
        .first()
    )
    if row is None:
        return ParticipantSnapshot(
            revision=0,
            organization_id=None,
            name=None,
            field_sources={},
            balance_groups=(),
        )
    raw_groups: list[BalanceGroupRowJSON] = row["active_balance_groups"]
    aggregator_periods = (
        _aggregator_periods_for_tenant(tenant_id) if include_warnings and raw_groups else []
    )
    groups: list[BalanceGroupSnapshot] = []
    for item in raw_groups:
        starts_on = date.fromisoformat(item["starts_on"])
        ends_before = (
            date.fromisoformat(item["ends_before"]) if item["ends_before"] is not None else None
        )
        damping_pct = Decimal(item["damping_pct"]) if item["damping_pct"] is not None else None
        groups.append(
            BalanceGroupSnapshot(
                id=item["id"],
                starts_on=starts_on,
                ends_before=ends_before,
                group_name=item["group_name"],
                group_code=item["group_code"],
                damping_pct=damping_pct,
                field_sources=dict(item["field_sources"]),
                warnings=(
                    (RegimeWarning.AGGREGATOR_WITH_BALANCE_GROUP,)
                    if any(
                        ranges_overlap(starts_on, ends_before, agg_start, agg_end)
                        for agg_start, agg_end in aggregator_periods
                    )
                    else ()
                ),
            )
        )
    return ParticipantSnapshot(
        revision=row["revision"],
        organization_id=row["organization_id"],
        name=row["name"],
        field_sources=dict(row["field_sources"]),
        balance_groups=tuple(groups),
    )


def _participant_sources(organization_id: int | None, name: str | None) -> dict[str, str]:
    sources: dict[str, str] = {}
    if organization_id is not None:
        sources["organization_id"] = ValueSource.DECLARED
    if name is not None:
        sources["name"] = ValueSource.DECLARED
    return sources


def _balance_group_sources(
    ends_before: date | None,
    group_name: str | None,
    group_code: str | None,
    damping_pct: Decimal | None,
) -> dict[str, str]:
    sources: dict[str, str] = {"starts_on": ValueSource.DECLARED}
    if ends_before is not None:
        sources["ends_before"] = ValueSource.DECLARED
    if group_name is not None:
        sources["group_name"] = ValueSource.DECLARED
    if group_code is not None:
        sources["group_code"] = ValueSource.DECLARED
    if damping_pct is not None:
        sources["damping_pct"] = ValueSource.DECLARED
    return sources


def save_participant(
    access: WorkspaceAccess,
    tenant_id: int,
    *,
    expected_revision: int,
    organization_id: int | None,
    name: str | None,
) -> ParticipantSnapshot:
    cleaned_name = _clean_text(name)
    if organization_id is not None and (
        isinstance(organization_id, bool) or organization_id <= 0 or organization_id > MAX_MARKET_ID
    ):
        raise DomainError(
            ErrorCode.INVALID_REQUEST, ORGANIZATION_ID_POSITIVE, field="organization_id"
        )
    with transaction.atomic():
        actor = authorize_change(access, tenant_id, role=WorkspaceRole.ADMIN).user
        tenant = Tenant.objects.select_for_update().get(pk=tenant_id)
        participant = MarketParticipant.objects.select_for_update().filter(tenant=tenant).first()
        current_rev = participant.revision if participant is not None else 0
        if expected_revision < 0 or expected_revision > current_rev:
            raise DomainError(ErrorCode.INVALID_REQUEST, field="expected_revision")
        current_org = participant.organization_id if participant is not None else None
        current_name = participant.name if participant is not None else None
        if (current_org, current_name) == (organization_id, cleaned_name):
            return participant_snapshot(tenant_id)
        if expected_revision != current_rev:
            raise MarketParticipantConflictError(participant_snapshot(tenant_id))
        sources = _participant_sources(organization_id, cleaned_name)
        if participant is None:
            MarketParticipant.objects.create(
                tenant=tenant,
                organization_id=organization_id,
                name=cleaned_name,
                revision=1,
                field_sources=sources,
                updated_by=actor,
            )
        else:
            participant.organization_id = organization_id
            participant.name = cleaned_name
            participant.field_sources = sources
            participant.revision += 1
            participant.updated_by = actor
            participant.save(
                update_fields=(
                    "organization_id",
                    "name",
                    "field_sources",
                    "revision",
                    "updated_by",
                    "updated_at",
                )
            )
    return participant_snapshot(tenant_id)


def _normalize_balance_group_fields(
    *,
    starts_on: date,
    ends_before: date | None,
    group_name: str | None,
    group_code: str | None,
    damping_pct: Decimal | None,
) -> tuple[date, date | None, str | None, str | None, Decimal | None]:
    if ends_before is not None and ends_before <= starts_on:
        raise DomainError(ErrorCode.INVALID_REQUEST, ENDS_BEFORE_INVALID, field="ends_before")
    quantized_damping: Decimal | None = None
    if damping_pct is not None:
        quantized_damping = Decimal(damping_pct).quantize(PCT_QUANTUM)
        if not (Decimal("0") <= quantized_damping <= Decimal("100")):
            raise DomainError(ErrorCode.INVALID_REQUEST, PERCENT_RANGE, field="damping_pct")
    return (
        starts_on,
        ends_before,
        _clean_text(group_name),
        _clean_text(group_code),
        quantized_damping,
    )


def _create_balance_group_membership(
    *,
    participant: MarketParticipant,
    tenant: Tenant,
    actor: User,
    starts_on: date,
    ends_before: date | None,
    group_name: str | None,
    group_code: str | None,
    damping_pct: Decimal | None,
) -> None:
    try:
        with transaction.atomic():
            BalanceGroupMembership.objects.create(
                participant=participant,
                tenant=tenant,
                starts_on=starts_on,
                ends_before=ends_before,
                group_name=group_name,
                group_code=group_code,
                damping_pct=damping_pct,
                field_sources=_balance_group_sources(
                    ends_before, group_name, group_code, damping_pct
                ),
                recorded_by=actor,
            )
    except IntegrityError as error:
        if violated_constraint(error) == "balancegroupmembership_period_excl":
            raise DomainError(ErrorCode.BALANCE_GROUP_OVERLAP, field="starts_on") from error
        raise


def save_balance_group_membership(
    access: WorkspaceAccess,
    tenant_id: int,
    *,
    expected_revision: int,
    operation: str,
    membership_id: int | None = None,
    starts_on: date | None = None,
    ends_before: date | None = None,
    group_name: str | None = None,
    group_code: str | None = None,
    damping_pct: Decimal | None = None,
) -> ParticipantSnapshot:
    with transaction.atomic():
        actor = authorize_change(access, tenant_id, role=WorkspaceRole.ADMIN).user
        tenant = Tenant.objects.select_for_update().get(pk=tenant_id)
        participant = MarketParticipant.objects.select_for_update().filter(tenant=tenant).first()
        current_rev = participant.revision if participant is not None else 0
        if expected_revision < 0 or expected_revision > current_rev:
            raise DomainError(ErrorCode.INVALID_REQUEST, field="expected_revision")
        now = timezone.now()

        if operation == "add":
            if starts_on is None:
                raise DomainError(ErrorCode.INVALID_REQUEST, field="starts_on")
            n_start, n_end, n_name, n_code, n_damp = _normalize_balance_group_fields(
                starts_on=starts_on,
                ends_before=ends_before,
                group_name=group_name,
                group_code=group_code,
                damping_pct=damping_pct,
            )
            if (
                participant is not None
                and BalanceGroupMembership.objects.filter(
                    participant=participant,
                    revoked_at__isnull=True,
                    starts_on=n_start,
                    ends_before=n_end,
                    group_name=n_name,
                    group_code=n_code,
                    damping_pct=n_damp,
                ).exists()
            ):
                return participant_snapshot(tenant_id)
            if expected_revision != current_rev:
                raise MarketParticipantConflictError(participant_snapshot(tenant_id))
            if participant is None:
                participant = MarketParticipant.objects.create(
                    tenant=tenant,
                    revision=1,
                    field_sources={},
                    updated_by=actor,
                )
            else:
                participant.revision += 1
                participant.updated_by = actor
                participant.save(update_fields=("revision", "updated_by", "updated_at"))
            _create_balance_group_membership(
                participant=participant,
                tenant=tenant,
                actor=actor,
                starts_on=n_start,
                ends_before=n_end,
                group_name=n_name,
                group_code=n_code,
                damping_pct=n_damp,
            )
        elif operation == "correct":
            if membership_id is None:
                raise DomainError(ErrorCode.INVALID_REQUEST, field="membership_id")
            if starts_on is None:
                raise DomainError(ErrorCode.INVALID_REQUEST, field="starts_on")
            existing = BalanceGroupMembership.objects.filter(
                pk=membership_id, tenant=tenant
            ).first()
            if existing is None:
                raise DomainError(ErrorCode.INVALID_REQUEST, field="membership_id")
            n_start, n_end, n_name, n_code, n_damp = _normalize_balance_group_fields(
                starts_on=starts_on,
                ends_before=ends_before,
                group_name=group_name,
                group_code=group_code,
                damping_pct=damping_pct,
            )
            if existing.revoked_at is not None:
                if (
                    participant is not None
                    and current_rev == expected_revision + 1
                    and existing.revoked_by_id == actor.pk
                    and BalanceGroupMembership.objects.filter(
                        participant=participant,
                        revoked_at__isnull=True,
                        pk__gt=existing.pk,
                        recorded_at__gte=existing.revoked_at,
                        recorded_by=actor,
                        starts_on=n_start,
                        ends_before=n_end,
                        group_name=n_name,
                        group_code=n_code,
                        damping_pct=n_damp,
                    ).exists()
                ):
                    return participant_snapshot(tenant_id)
                raise MarketParticipantConflictError(participant_snapshot(tenant_id))
            if (
                existing.starts_on,
                existing.ends_before,
                existing.group_name,
                existing.group_code,
                existing.damping_pct,
            ) == (n_start, n_end, n_name, n_code, n_damp):
                return participant_snapshot(tenant_id)
            if expected_revision != current_rev or participant is None:
                raise MarketParticipantConflictError(participant_snapshot(tenant_id))
            existing.revoked_at = now
            existing.revoked_by = actor
            existing.save(update_fields=("revoked_at", "revoked_by"))
            participant.revision += 1
            participant.updated_by = actor
            participant.save(update_fields=("revision", "updated_by", "updated_at"))
            _create_balance_group_membership(
                participant=participant,
                tenant=tenant,
                actor=actor,
                starts_on=n_start,
                ends_before=n_end,
                group_name=n_name,
                group_code=n_code,
                damping_pct=n_damp,
            )
        elif operation == "revoke":
            if membership_id is None:
                raise DomainError(ErrorCode.INVALID_REQUEST, field="membership_id")
            existing = BalanceGroupMembership.objects.filter(
                pk=membership_id, tenant=tenant
            ).first()
            if existing is None:
                raise DomainError(ErrorCode.INVALID_REQUEST, field="membership_id")
            if existing.revoked_at is not None:
                return participant_snapshot(tenant_id)
            if expected_revision != current_rev or participant is None:
                raise MarketParticipantConflictError(participant_snapshot(tenant_id))
            existing.revoked_at = now
            existing.revoked_by = actor
            existing.save(update_fields=("revoked_at", "revoked_by"))
            participant.revision += 1
            participant.updated_by = actor
            participant.save(update_fields=("revision", "updated_by", "updated_at"))
        else:
            raise DomainError(ErrorCode.INVALID_REQUEST, field="operation")
    return participant_snapshot(tenant_id)
