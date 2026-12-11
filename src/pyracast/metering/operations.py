from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Literal, overload

from django.contrib.auth.models import User
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from pyracast.accounts.acting import ActingRole
from pyracast.accounts.authorization import (
    ActedBy,
    Platform,
    lock_platform_operator,
    platform_actor,
)
from pyracast.eic import is_eic
from pyracast.epias import MAX_MARKET_ID
from pyracast.errors import DomainError, ErrorCode
from pyracast.metering.lookup_models import (
    EicLookup,
    EicVerification,
    LookupOutcome,
    VerificationAction,
)
from pyracast.metering.meter_periods import next_meter_period_start
from pyracast.metering.models import (
    EpiasConnection,
    EpiasConnectionRevision,
)
from pyracast.plants.events import DisconnectCause
from pyracast.plants.models import Plant, PlantEventAction
from pyracast.plants.operations import configuration_is_current
from pyracast.plants.parameters import declaration
from pyracast.regions.models import Region


def _held_eic(plant_id: int) -> str:
    return (
        EpiasConnection.objects.filter(plant_id=plant_id).values_list("eic", flat=True).first()
        or ""
    )


def declaration_eic(plant: Plant) -> str:
    record = declaration(plant)
    return record.eic if record is not None else ""


def lock_metering_codes(plant: Plant, *codes: str) -> None:
    EicLookup.lock_codes(*codes, _held_eic(plant.pk))


def locked_metering_plant(plant_id: int, *, region_id: int | None = None) -> Plant | None:
    if region_id is None:
        region_id = Plant.objects.filter(pk=plant_id).values_list("region_id", flat=True).first()
    if (
        region_id is None
        or not Region.objects.active().select_for_update().filter(pk=region_id).exists()
    ):
        return None
    return (
        Plant.objects.select_for_update(of=("self",))
        .select_related("region", "current_configuration", "submission")
        .filter(pk=plant_id, region_id=region_id)
        .first()
    )


def locked_connection(plant: Plant) -> EpiasConnection | None:
    return EpiasConnection.objects.select_for_update().filter(plant=plant).first()


def metering_configuration_is_current(plant: Plant) -> bool:
    configuration = plant.current_configuration
    return configuration is not None and configuration_is_current(configuration)


@dataclass(frozen=True)
class EicOwnership:
    owner: Plant | None
    competing: tuple[Plant, ...]
    previous_workspace: bool


def code_held_continuously(
    plant: Plant, eic: str, *, since: EpiasConnectionRevision, through: datetime
) -> bool:
    other_code_here = (
        EpiasConnectionRevision.objects.filter(
            connection_id=since.connection_id,
            revision__gt=since.revision,
            connected_at__lte=through,
        )
        .exclude(eic=eic)
        .exists()
    )
    code_elsewhere = (
        EpiasConnectionRevision.objects.filter(
            eic=eic, connected_at__gt=since.connected_at, connected_at__lte=through
        )
        .exclude(connection__plant=plant)
        .exists()
    )
    return not other_code_here and not code_elsewhere


def eic_ownership(plant: Plant, eic: str) -> EicOwnership:
    owner = (
        Plant.objects.active()
        .filter(epiasconnection__eic=eic, epiasconnection__enabled=True)
        .exclude(pk=plant.pk)
        .order_by("name", "pk")
        .first()
    )
    claimants = (
        EicLookup.objects.current()
        .filter(eic=eic, outcome=LookupOutcome.MATCHED, manual_only=False)
        .values("plant_id")
    )
    competing = tuple(
        Plant.objects.active().filter(pk__in=claimants).exclude(pk=plant.pk).order_by("name", "pk")
    )
    last_workspace = (
        EpiasConnectionRevision.objects.filter(eic=eic)
        .order_by("-connected_at", "-pk")
        .values_list("connection__plant__region__tenant_id", flat=True)
        .first()
    )
    return EicOwnership(owner, competing, last_workspace not in (None, plant.region.tenant_id))


@dataclass(frozen=True)
class VerifiedMeter:
    eic: str
    provider_plant_id: int
    settlement_plant_id: int | None
    name: str


class ConnectionWriteKind(StrEnum):
    NONE = "none"
    ENRICH_SETTLEMENT = "enrich_settlement"
    NEW_REVISION = "new_revision"


@dataclass(frozen=True)
class NoConnectionWrite:
    revision: int
    settlement_plant_id: int | None
    meter_period_start: None = None
    kind: Literal[ConnectionWriteKind.NONE] = ConnectionWriteKind.NONE


@dataclass(frozen=True)
class SettlementEnrichmentWrite:
    revision: int
    settlement_plant_id: int
    meter_period_start: None = None
    kind: Literal[ConnectionWriteKind.ENRICH_SETTLEMENT] = ConnectionWriteKind.ENRICH_SETTLEMENT


@dataclass(frozen=True)
class NewRevisionWrite:
    revision: int
    settlement_plant_id: int | None
    meter_period_start: int
    kind: Literal[ConnectionWriteKind.NEW_REVISION] = ConnectionWriteKind.NEW_REVISION


type ConnectionWrite = NoConnectionWrite | SettlementEnrichmentWrite | NewRevisionWrite


def connect_epias(
    plant_id: int,
    *,
    access: Platform,
    provider_plant_id: int,
    expected_eic: str,
    parameters_revision: int,
    connection_revision: int | None,
    settlement_plant_id: int | None = None,
) -> bool:
    actor = platform_actor(access)
    eic = expected_eic.strip().upper()
    if not _valid_market_id(provider_plant_id) or not is_eic(eic):
        raise DomainError(ErrorCode.INVALID_EPIAS_PLANT)
    with transaction.atomic():
        operator, plant, connection = _lock_operator_target(actor, plant_id, parameters_revision)
        if declaration_eic(plant) != eic:
            raise DomainError(ErrorCode.EPIAS_PLANT_IDENTITY_MISMATCH)
        _check_revision(connection, connection_revision)
        if (
            connection is not None
            and connection.reconnect_required
            and connection.eic == eic
            and not _reviewed_realtime_replacement(plant, connection, provider_plant_id)
        ):
            raise DomainError(ErrorCode.CONFIGURATION_UNAVAILABLE)
        return _queue_verification(
            plant,
            operator,
            VerificationAction.CONNECT,
            VerifiedMeter(eic, provider_plant_id, settlement_plant_id, ""),
            connection_revision,
        )


def _reviewed_realtime_replacement(
    plant: Plant, connection: EpiasConnection, provider_plant_id: int
) -> bool:
    return provider_plant_id != connection.provider_plant_id and (
        EicLookup.objects.current()
        .filter(plant=plant, eic=connection.eic)
        .filter(
            Q(
                manual_error=ErrorCode.EPIAS_PLANT_IDENTITY_MISMATCH,
                manual_candidates__contains=[{"directory": "realtime", "id": provider_plant_id}],
            )
            | Q(
                verification__action=VerificationAction.CONNECT,
                verification__connection_revision=connection.revision,
                verification__provider_plant_id=provider_plant_id,
            ),
        )
        .exists()
    )


def reconnect_epias(
    plant_id: int,
    *,
    access: Platform,
    parameters_revision: int,
    connection_revision: int,
    settlement_plant_id: int | None = None,
) -> bool:
    actor = platform_actor(access)
    with transaction.atomic():
        operator, plant, connection = _lock_operator_target(actor, plant_id, parameters_revision)
        _check_revision(connection, connection_revision)
        if connection is None or not _can_reconnect(plant, connection):
            raise DomainError(ErrorCode.CONFIGURATION_UNAVAILABLE)
        return _queue_verification(
            plant,
            operator,
            VerificationAction.RECONNECT,
            VerifiedMeter(connection.eic, connection.provider_plant_id, settlement_plant_id, ""),
            connection_revision,
        )


def _can_reconnect(plant: Plant, connection: EpiasConnection) -> bool:
    eic = declaration_eic(plant)
    return eic == connection.eic or (
        not eic and (connection.enabled or connection.reconnect_required)
    )


def _valid_market_id(value: int) -> bool:
    return type(value) is int and 1 <= value <= MAX_MARKET_ID


def _lock_operator_target(
    actor: User, plant_id: int, revision: int, *, needs_configuration: bool = True
) -> tuple[User, Plant, EpiasConnection | None]:
    operator = lock_platform_operator(actor.pk)
    if operator is None:
        raise PermissionDenied
    plant = locked_metering_plant(plant_id)
    if plant is None:
        raise Plant.DoesNotExist
    if revision != plant.parameters_revision:
        raise DomainError(ErrorCode.CONFIGURATION_CHANGED)
    if needs_configuration and not metering_configuration_is_current(plant):
        raise DomainError(
            ErrorCode.CONFIGURATION_CHANGED
            if plant.current_configuration_id is not None
            else ErrorCode.CONFIGURATION_UNAVAILABLE
        )
    lock_metering_codes(plant, declaration_eic(plant))
    return operator, plant, locked_connection(plant)


def _check_revision(connection: EpiasConnection | None, revision: int | None) -> None:
    if (connection.revision if connection is not None else None) != revision:
        raise DomainError(ErrorCode.CONFIGURATION_CHANGED)


def _queue_verification(
    plant: Plant,
    operator: User,
    action: VerificationAction,
    identity: VerifiedMeter,
    connection_revision: int | None,
) -> bool:
    if identity.settlement_plant_id is not None and not _valid_market_id(
        identity.settlement_plant_id
    ):
        raise DomainError(ErrorCode.INVALID_EPIAS_PLANT)
    if eic_ownership(plant, identity.eic).owner is not None:
        raise DomainError(ErrorCode.EIC_CONNECTED_ELSEWHERE)
    lookup, _ = EicLookup.objects.get_or_create(
        plant=plant,
        parameters_revision=plant.parameters_revision,
        defaults={
            "eic": identity.eic,
            "manual_only": not declaration_eic(plant),
            "available_at": timezone.now(),
        },
    )
    values = {
        "operator_id": operator.pk,
        "action": action,
        "parameters_revision": plant.parameters_revision,
        "connection_revision": connection_revision,
        "expected_eic": identity.eic,
        "provider_plant_id": identity.provider_plant_id,
        "settlement_plant_id": identity.settlement_plant_id,
    }
    if EicVerification.objects.filter(lookup=lookup, **values).exists():
        return False
    EicVerification.objects.filter(lookup=lookup).delete()
    EicVerification.objects.create(lookup=lookup, available_at=timezone.now(), **values)
    EicLookup.objects.filter(pk=lookup.pk).update(manual_error="", manual_candidates=[])
    return True


def retry_eic_lookup(plant_id: int, *, access: Platform, parameters_revision: int) -> bool:
    actor = platform_actor(access)
    with transaction.atomic():
        _, plant, _ = _lock_operator_target(
            actor, plant_id, parameters_revision, needs_configuration=False
        )
        return bool(
            EicLookup.objects.current()
            .filter(
                plant=plant,
                manual_only=False,
                outcome=LookupOutcome.FAILED,
                verification__isnull=True,
            )
            .update(outcome=LookupOutcome.PENDING, attempts=0, available_at=timezone.now())
        )


def verification_is_current(
    intent: EicVerification,
    lookup: EicLookup,
    plant: Plant,
    connection: EpiasConnection | None,
) -> bool:
    if (
        intent.parameters_revision != plant.parameters_revision
        or lookup.eic != intent.expected_eic
        or (connection.revision if connection is not None else None) != intent.connection_revision
        or not metering_configuration_is_current(plant)
    ):
        return False
    if intent.action == VerificationAction.CONNECT:
        return declaration_eic(plant) == intent.expected_eic
    return (
        connection is not None
        and _can_reconnect(plant, connection)
        and (connection.eic, connection.provider_plant_id)
        == (intent.expected_eic, intent.provider_plant_id)
    )


def _apply_verified_connection(
    plant: Plant,
    connection: EpiasConnection | None,
    identity: VerifiedMeter,
    by: ActedBy,
) -> bool:
    if eic_ownership(plant, identity.eic).owner is not None:
        raise DomainError(ErrorCode.EIC_CONNECTED_ELSEWHERE)
    return _write_connection(plant, connection, identity, by, replace=True)


@transaction.atomic
def connect_matched_eic(lookup_id: int) -> bool:
    entry = EicLookup.objects.filter(pk=lookup_id).values("plant_id", "eic").first()
    if entry is None or (plant := locked_metering_plant(entry["plant_id"])) is None:
        return False
    if not metering_configuration_is_current(plant) or declaration_eic(plant) != entry["eic"]:
        return False
    lock_metering_codes(plant, entry["eic"])
    connection = locked_connection(plant)
    lookup = (
        EicLookup.objects.current()
        .select_for_update(of=("self",))
        .filter(pk=lookup_id, manual_only=False, outcome=LookupOutcome.MATCHED)
        .first()
    )
    if (
        lookup is None
        or lookup.provider_plant_id is None
        or EicVerification.objects.filter(lookup=lookup).exists()
    ):
        return False
    if connection is not None and connection.reconnect_required and connection.eic == lookup.eic:
        return False
    ownership = eic_ownership(plant, lookup.eic)
    owns_enabled = connection is not None and connection.enabled and connection.eic == lookup.eic
    if ownership.owner is not None or (
        not owns_enabled and (ownership.competing or ownership.previous_workspace)
    ):
        return False
    written = _write_connection(
        plant,
        connection,
        VerifiedMeter(
            lookup.eic, lookup.provider_plant_id, lookup.settlement_plant_id, lookup.epias_name
        ),
        ActedBy.system(),
        replace=False,
    )
    if written and not owns_enabled and lookup.manual_error:
        EicLookup.objects.filter(pk=lookup.pk).update(
            manual_error="", manual_candidates=[], manual_last_call="", manual_last_call_status=""
        )
    return written


@overload
def plan_connection_write(
    connection: None, meter: VerifiedMeter, *, replace: bool
) -> NewRevisionWrite: ...


@overload
def plan_connection_write(
    connection: EpiasConnection, meter: VerifiedMeter, *, replace: bool
) -> ConnectionWrite: ...


@overload
def plan_connection_write(
    connection: EpiasConnection | None, meter: VerifiedMeter, *, replace: bool
) -> ConnectionWrite: ...


def plan_connection_write(
    connection: EpiasConnection | None,
    meter: VerifiedMeter,
    *,
    replace: bool,
) -> ConnectionWrite:
    """Decides what a connection write will do without writing; read under the code lock."""
    settlement_id = meter.settlement_plant_id
    if connection is not None and connection.eic == meter.eic:
        settlement_id = settlement_id or connection.settlement_plant_id
    if connection is not None and connection.enabled:
        same_meter = (connection.eic, connection.provider_plant_id) == (
            meter.eic,
            meter.provider_plant_id,
        )
        if same_meter and connection.settlement_plant_id is None and settlement_id is not None:
            return SettlementEnrichmentWrite(connection.revision, settlement_id)
        if not replace or (same_meter and connection.settlement_plant_id == settlement_id):
            return NoConnectionWrite(connection.revision, connection.settlement_plant_id)
    previous = None
    previous_settlement_id = None
    if connection is None:
        revision = 1
    else:
        previous = (
            EpiasConnectionRevision.objects.filter(connection=connection)
            .order_by("-revision")
            .first()
        )
        previous_settlement_id = connection.settlement_plant_id
        revision = connection.revision + 1
    return NewRevisionWrite(
        revision,
        settlement_id,
        next_meter_period_start(previous, previous_settlement_id, meter, settlement_id, revision),
    )


def _write_connection(
    plant: Plant,
    connection: EpiasConnection | None,
    identity: VerifiedMeter,
    by: ActedBy,
    *,
    replace: bool,
) -> bool:
    if connection is None:
        plan: NewRevisionWrite = plan_connection_write(None, identity, replace=replace)
        connection = EpiasConnection(plant=plant, connected_by=by.user)
    else:
        planned = plan_connection_write(connection, identity, replace=replace)
        if planned.kind == ConnectionWriteKind.NONE:
            return False
        if planned.kind == ConnectionWriteKind.ENRICH_SETTLEMENT:
            _enrich_settlement(connection, planned.settlement_plant_id)
            return True
        plan = planned
        connection.supersede_open_jobs()
    connection.revision = plan.revision
    connection.provider_plant_id = identity.provider_plant_id
    connection.settlement_plant_id = plan.settlement_plant_id
    connection.settlement_checked_at = timezone.now()
    connection.settlement_candidates = []
    connection.eic = identity.eic
    connection.name = identity.name
    connection.connected_by = by.user
    connection.disconnected_by = None
    connection.reconnect_required = False
    connection.enabled = True
    connection.save()
    at = connection.record_event(PlantEventAction.EPIAS_CONNECTED, by)
    EpiasConnectionRevision.objects.create(
        connection=connection,
        revision=plan.revision,
        provider_plant_id=connection.provider_plant_id,
        eic=connection.eic,
        connected_at=at,
        meter_period_start=plan.meter_period_start,
    )
    from pyracast.metering.scheduler import enqueue_initial_backfill

    enqueue_initial_backfill(connection, timezone.now())
    return True


def _enrich_settlement(connection: EpiasConnection, settlement_id: int) -> None:
    from pyracast.metering.scheduler import enqueue_settlement_backfill

    connection.settlement_plant_id = settlement_id
    connection.settlement_candidates = []
    connection.save(update_fields=("settlement_plant_id", "settlement_candidates"))
    enqueue_settlement_backfill(connection, timezone.now())


def disconnect_epias(
    plant_id: int,
    *,
    access: Platform,
    parameters_revision: int,
    connection_revision: int,
) -> bool:
    actor = platform_actor(access)
    with transaction.atomic():
        operator, plant, connection = _lock_operator_target(
            actor, plant_id, parameters_revision, needs_configuration=False
        )
        _check_revision(connection, connection_revision)
        lookup = EicLookup.objects.filter(plant=plant, parameters_revision=parameters_revision)
        EicVerification.objects.filter(lookup__in=lookup).delete()
        lookup.update(
            manual_error="", manual_candidates=[], manual_last_call="", manual_last_call_status=""
        )
        return (
            connection is not None
            and (connection.enabled or _can_reconnect(plant, connection))
            and connection.disable(
                by=ActedBy(operator, ActingRole.PLATFORM), cause=DisconnectCause.OPERATOR
            )
        )
