from dataclasses import dataclass
from datetime import datetime

from django.contrib.auth.models import User
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from pyracast.accounts.acting import ActingRole
from pyracast.accounts.authorization import (
    ActedBy,
    Platform,
    lock_platform_operator,
    platform_actor,
)
from pyracast.epias import MAX_MARKET_ID
from pyracast.errors import DomainError, ErrorCode, ForbiddenError
from pyracast.metering.code_runs import code_run_start, next_code_run_start
from pyracast.metering.code_state import (
    AcceptedProposal,
    FoundProposal,
    StalePlantCodeError,
    allows_manual_selection,
    is_operator_hold,
    other_code_holder,
    plant_code_state,
)
from pyracast.metering.meter_periods import next_meter_period_start
from pyracast.metering.models import (
    EpiasConnection,
    EpiasConnectionRevision,
)
from pyracast.metering.official_schedule_knowledge import record_knowledge
from pyracast.metering.plant_code_models import (
    EicVerification,
    LookupOutcome,
    PlantCodeProposal,
    ProposalResolution,
    VerificationAction,
)
from pyracast.plants.events import DisconnectCause
from pyracast.plants.models import Plant, PlantEventAction
from pyracast.plants.operations import configuration_is_current
from pyracast.regions.models import Region

__all__ = [
    "RECHECK_BLOCKED_BY_PROPOSAL",
    "ConnectionWrite",
    "NewRevisionWrite",
    "NoConnectionWrite",
    "SettlementEnrichmentWrite",
    "VerifiedMeter",
    "_apply_connection_write",
    "_enrich_settlement",
    "code_held_continuously",
    "connect_epias",
    "disconnect_epias",
    "lock_metering_codes",
    "locked_connection",
    "locked_metering_plant",
    "metering_configuration_is_current",
    "plan_connection_write",
    "planned_run",
    "proposed_settlement_id",
    "reconnect_epias",
    "retry_eic_lookup",
    "verification_is_current",
]

RECHECK_BLOCKED_BY_PROPOSAL = _(
    "Withdraw the open proposal for another code in a support visit "
    "before checking this connection again."
)


def _held_eic(plant_id: int) -> str:
    return (
        EpiasConnection.objects.filter(plant_id=plant_id).values_list("eic", flat=True).first()
        or ""
    )


def _open_proposal_eic(plant_id: int) -> str:
    return (
        PlantCodeProposal.objects.open()
        .filter(plant_id=plant_id)
        .values_list("eic", flat=True)
        .first()
        or ""
    )


def lock_metering_codes(plant: Plant, *codes: str) -> None:
    PlantCodeProposal.lock_codes(*codes, _held_eic(plant.pk), _open_proposal_eic(plant.pk))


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


def locked_open_proposal(plant: Plant) -> PlantCodeProposal | None:
    return (
        PlantCodeProposal.objects.open()
        .select_for_update(of=("self",))
        .select_related("verification")
        .filter(plant=plant)
        .first()
    )


def metering_configuration_is_current(plant: Plant) -> bool:
    configuration = plant.current_configuration
    return configuration is not None and configuration_is_current(configuration)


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


@dataclass(frozen=True)
class VerifiedMeter:
    eic: str
    provider_plant_id: int
    settlement_plant_id: int | None
    name: str


@dataclass(frozen=True)
class NoConnectionWrite:
    revision: int
    settlement_plant_id: int | None
    meter_period_start: None = None
    code_run_start: None = None


@dataclass(frozen=True)
class SettlementEnrichmentWrite:
    revision: int
    settlement_plant_id: int
    meter_period_start: None = None
    code_run_start: None = None


@dataclass(frozen=True)
class NewRevisionWrite:
    revision: int
    settlement_plant_id: int | None
    meter_period_start: int
    code_run_start: int


type ConnectionWrite = NoConnectionWrite | SettlementEnrichmentWrite | NewRevisionWrite


def planned_run(connection: EpiasConnection | None, plan: ConnectionWrite) -> int:
    match plan:
        case NewRevisionWrite(code_run_start=start):
            return start
        case _:
            if connection is None:
                raise ValueError("A connection is required when no new revision is planned.")
            return code_run_start(connection)


def _valid_market_id(value: int) -> bool:
    return type(value) is int and 1 <= value <= MAX_MARKET_ID


def _require_expected_version(expected_version: str) -> str:
    if not expected_version or not expected_version.strip():
        raise DomainError(ErrorCode.INVALID_REQUEST, field="expected_version")
    return expected_version


def _lock_operator_plant(
    actor: User, plant_id: int, *, needs_configuration: bool = True
) -> tuple[User, Plant, EpiasConnection | None, PlantCodeProposal | None]:
    operator = lock_platform_operator(actor.pk)
    if operator is None:
        raise PermissionDenied
    plant = locked_metering_plant(plant_id)
    if plant is None:
        raise Plant.DoesNotExist
    if needs_configuration and not metering_configuration_is_current(plant):
        raise DomainError(
            ErrorCode.CONFIGURATION_CHANGED
            if plant.current_configuration_id is not None
            else ErrorCode.CONFIGURATION_UNAVAILABLE
        )
    lock_metering_codes(plant)
    return operator, plant, locked_connection(plant), locked_open_proposal(plant)


def _retire_proposal(
    proposal: PlantCodeProposal, resolution: ProposalResolution, now: datetime
) -> None:
    EicVerification.objects.filter(lookup=proposal).delete()
    proposal.retired_at = now
    proposal.resolution = resolution
    proposal.lease_token = None
    proposal.lease_expires_at = None
    proposal.manual_error = ""
    proposal.manual_candidates = []
    proposal.manual_last_call = ""
    proposal.manual_last_call_status = ""
    proposal.operator_verified = False
    proposal.save(
        update_fields=(
            "retired_at",
            "resolution",
            "lease_token",
            "lease_expires_at",
            "manual_error",
            "manual_candidates",
            "manual_last_call",
            "manual_last_call_status",
            "operator_verified",
        )
    )


def _verification_values(
    operator: User,
    action: VerificationAction,
    identity: VerifiedMeter,
    connection_revision: int | None,
) -> dict[str, object]:
    return {
        "operator_id": operator.pk,
        "action": action,
        "connection_revision": connection_revision,
        "expected_eic": identity.eic,
        "provider_plant_id": identity.provider_plant_id,
        "settlement_plant_id": identity.settlement_plant_id,
    }


def _queue_verification(
    plant: Plant,
    proposal: PlantCodeProposal,
    operator: User,
    action: VerificationAction,
    identity: VerifiedMeter,
    connection_revision: int | None,
) -> bool:
    if other_code_holder(plant, identity.eic) is not None:
        raise DomainError(ErrorCode.EIC_CONNECTED_ELSEWHERE)
    values = _verification_values(operator, action, identity, connection_revision)
    if EicVerification.objects.filter(lookup=proposal, **values).exists():
        return False
    EicVerification.objects.filter(lookup=proposal).delete()
    EicVerification.objects.create(lookup=proposal, available_at=timezone.now(), **values)
    return True


def _reviewed_realtime_replacement(
    proposal: PlantCodeProposal, connection: EpiasConnection, provider_plant_id: int
) -> bool:
    return provider_plant_id != connection.provider_plant_id and (
        PlantCodeProposal.objects.open()
        .filter(pk=proposal.pk, eic=connection.eic)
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


def connect_epias(
    plant_id: int,
    *,
    access: Platform,
    provider_plant_id: int,
    expected_version: str,
    proposal_id: int | None = None,
    settlement_plant_id: int | None = None,
) -> bool:
    actor = platform_actor(access)
    version = _require_expected_version(expected_version)
    if not _valid_market_id(provider_plant_id):
        raise DomainError(ErrorCode.INVALID_EPIAS_PLANT)
    if settlement_plant_id is not None and not _valid_market_id(settlement_plant_id):
        raise DomainError(ErrorCode.INVALID_EPIAS_PLANT)
    with transaction.atomic():
        operator, plant, connection, proposal = _lock_operator_plant(actor, plant_id)
        state = plant_code_state(plant)
        if version != state.version:
            raise StalePlantCodeError(state)
        if proposal_id is not None:
            if proposal is None or proposal.pk != proposal_id:
                raise StalePlantCodeError(state)
            eic = proposal.eic
            identity = VerifiedMeter(eic, provider_plant_id, settlement_plant_id, "")
            connection_revision = connection.revision if connection is not None else None
            if EicVerification.objects.filter(
                lookup=proposal,
                **_verification_values(
                    operator, VerificationAction.CONNECT, identity, connection_revision
                ),
            ).exists():
                return False
            if isinstance(state.proposal, (FoundProposal, AcceptedProposal)):
                raise ForbiddenError(ErrorCode.PERMISSION_DENIED)
            if not allows_manual_selection(state.proposal):
                raise StalePlantCodeError(state)
            if (
                connection is not None
                and is_operator_hold(connection)
                and connection.eic == eic
                and not _reviewed_realtime_replacement(proposal, connection, provider_plant_id)
            ):
                raise DomainError(ErrorCode.CONFIGURATION_UNAVAILABLE)
        else:
            if proposal is not None:
                raise StalePlantCodeError(state)
            if connection is None or not connection.enabled:
                raise DomainError(ErrorCode.CONFIGURATION_UNAVAILABLE)
            now = timezone.now()
            eic = connection.eic
            identity = VerifiedMeter(eic, provider_plant_id, settlement_plant_id, "")
            connection_revision = connection.revision
            proposal = PlantCodeProposal.objects.create(
                plant=plant,
                eic=eic,
                proposed_by=operator,
                proposed_at=now,
                origin=ActingRole.PLATFORM,
                manual_only=True,
                available_at=now,
            )
        return _queue_verification(
            plant,
            proposal,
            operator,
            VerificationAction.CONNECT,
            identity,
            connection_revision,
        )


def reconnect_epias(
    plant_id: int,
    *,
    access: Platform,
    expected_version: str,
    settlement_plant_id: int | None = None,
) -> bool:
    actor = platform_actor(access)
    version = _require_expected_version(expected_version)
    if settlement_plant_id is not None and not _valid_market_id(settlement_plant_id):
        raise DomainError(ErrorCode.INVALID_EPIAS_PLANT)
    with transaction.atomic():
        operator, plant, connection, proposal = _lock_operator_plant(actor, plant_id)
        state = plant_code_state(plant)
        if version != state.version:
            raise StalePlantCodeError(state)
        if connection is None or not (connection.enabled or is_operator_hold(connection)):
            raise DomainError(ErrorCode.CONFIGURATION_UNAVAILABLE)
        now = timezone.now()
        if proposal is not None:
            if proposal.eic != connection.eic:
                # An enabled connection refuses Check again while a non-platform open proposal
                # of another code exists; a platform-origin proposal or any proposal on a held
                # connection is retired replaced.
                if connection.enabled and proposal.origin != ActingRole.PLATFORM:
                    raise DomainError(ErrorCode.CONFLICT, RECHECK_BLOCKED_BY_PROPOSAL)
                _retire_proposal(proposal, ProposalResolution.REPLACED, now)
                proposal = None
            elif not proposal.manual_only:
                _retire_proposal(proposal, ProposalResolution.REPLACED, now)
                proposal = None
        if proposal is None:
            proposal = PlantCodeProposal.objects.create(
                plant=plant,
                eic=connection.eic,
                proposed_by=operator,
                proposed_at=now,
                origin=ActingRole.PLATFORM,
                manual_only=True,
                available_at=now,
            )
        return _queue_verification(
            plant,
            proposal,
            operator,
            VerificationAction.RECONNECT,
            VerifiedMeter(connection.eic, connection.provider_plant_id, settlement_plant_id, ""),
            connection.revision,
        )


def retry_eic_lookup(
    plant_id: int,
    *,
    access: Platform,
    proposal_id: int,
    expected_version: str,
) -> bool:
    actor = platform_actor(access)
    version = _require_expected_version(expected_version)
    with transaction.atomic():
        operator, plant, connection, proposal = _lock_operator_plant(
            actor, plant_id, needs_configuration=False
        )
        state = plant_code_state(plant)
        if version != state.version:
            raise StalePlantCodeError(state)
        if proposal is None or proposal.pk != proposal_id:
            raise StalePlantCodeError(state)
        if EicVerification.objects.filter(lookup=proposal).exists():
            return False
        if proposal.manual_only:
            if (
                connection is None
                or not (connection.enabled or is_operator_hold(connection))
                or connection.eic != proposal.eic
                or not metering_configuration_is_current(plant)
            ):
                return False
            return _queue_verification(
                plant,
                proposal,
                operator,
                VerificationAction.RECONNECT,
                VerifiedMeter(connection.eic, connection.provider_plant_id, None, ""),
                connection.revision,
            )
        if proposal.outcome == LookupOutcome.PENDING:
            return False
        return bool(
            PlantCodeProposal.objects.open()
            .filter(pk=proposal.pk, manual_only=False, verification__isnull=True)
            .update(
                outcome=LookupOutcome.PENDING,
                attempts=0,
                available_at=timezone.now(),
                lease_token=None,
                lease_expires_at=None,
                operator_verified=False,
            )
        )


def verification_is_current(
    intent: EicVerification,
    proposal: PlantCodeProposal,
    plant: Plant,
    connection: EpiasConnection | None,
) -> bool:
    if (
        proposal.retired_at is not None
        or proposal.eic != intent.expected_eic
        or (connection.revision if connection is not None else None) != intent.connection_revision
        or not metering_configuration_is_current(plant)
    ):
        return False
    if intent.action == VerificationAction.CONNECT:
        return True
    return (
        connection is not None
        and (connection.enabled or is_operator_hold(connection))
        and (connection.eic, connection.provider_plant_id)
        == (intent.expected_eic, intent.provider_plant_id)
    )


def proposed_settlement_id(
    connection: EpiasConnection | None, eic: str, provider_plant_id: int, settlement_id: int | None
) -> int | None:
    if (
        connection is not None
        and connection.eic == eic
        and settlement_id is None
        and (
            connection.provider_plant_id == provider_plant_id
            or connection.enabled
            or is_operator_hold(connection)
        )
    ):
        return connection.settlement_plant_id
    return settlement_id


def plan_connection_write(
    connection: EpiasConnection | None,
    meter: VerifiedMeter,
    *,
    replace: bool,
) -> ConnectionWrite:
    """Decides what a connection write will do without writing; read under the code lock."""
    settlement_id = proposed_settlement_id(
        connection, meter.eic, meter.provider_plant_id, meter.settlement_plant_id
    )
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
        next_code_run_start(previous, meter.eic, revision),
    )


def _apply_connection_write(
    plant: Plant,
    connection: EpiasConnection | None,
    identity: VerifiedMeter,
    plan: ConnectionWrite,
    by: ActedBy,
) -> bool:
    match plan:
        case NoConnectionWrite():
            return False
        case SettlementEnrichmentWrite(settlement_plant_id=settlement_id):
            if connection is None:
                raise ValueError("Settlement enrichment requires an existing connection.")
            _enrich_settlement(connection, settlement_id)
            return True
        case new_revision:
            if connection is None:
                connection = EpiasConnection(plant=plant, connected_by=by.user)
            else:
                connection.supersede_open_jobs()
            connection.revision = new_revision.revision
            connection.provider_plant_id = identity.provider_plant_id
            connection.settlement_plant_id = new_revision.settlement_plant_id
            connection.settlement_checked_at = timezone.now()
            connection.settlement_candidates = []
            connection.eic = identity.eic
            connection.name = identity.name
            connection.connected_by = by.user
            connection.disconnected_by = None
            connection.disconnect_cause = ""
            connection.reconnect_required = False
            connection.enabled = True
            connection.save()
            at = connection.record_event(PlantEventAction.EPIAS_CONNECTED, by)
            EpiasConnectionRevision.objects.create(
                connection=connection,
                revision=new_revision.revision,
                provider_plant_id=connection.provider_plant_id,
                eic=connection.eic,
                connected_at=at,
                meter_period_start=new_revision.meter_period_start,
                code_run_start=new_revision.code_run_start,
            )
            from pyracast.metering.scheduler import enqueue_initial_backfill

            record_knowledge(plant.pk)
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
    expected_version: str,
) -> bool:
    actor = platform_actor(access)
    version = _require_expected_version(expected_version)
    with transaction.atomic():
        operator, plant, connection, proposal = _lock_operator_plant(
            actor, plant_id, needs_configuration=False
        )
        state = plant_code_state(plant)
        if version != state.version:
            raise StalePlantCodeError(state)
        if connection is None or not connection.enabled:
            return False
        now = timezone.now()
        if proposal is not None:
            if proposal.manual_only and proposal.eic == connection.eic:
                _retire_proposal(proposal, ProposalResolution.SUPERSEDED, now)
            else:
                EicVerification.objects.filter(lookup=proposal).delete()
        changed = connection.disable(
            by=ActedBy(operator, ActingRole.PLATFORM), cause=DisconnectCause.OPERATOR
        )
        record_knowledge(plant.pk)
        if changed and proposal is not None and proposal.retired_at is None:
            proposal.clear_acceptance()
        return changed
