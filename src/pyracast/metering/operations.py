from dataclasses import dataclass
from datetime import datetime

from django.contrib.auth.models import User
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from pyracast.accounts.acting import ActingRole
from pyracast.accounts.authorization import (
    ActedBy,
    Platform,
    lock_platform_operator,
    platform_actor,
)
from pyracast.accounts.support import has_live_support_visit
from pyracast.epias import MAX_MARKET_ID
from pyracast.errors import DomainError, ErrorCode, ForbiddenError
from pyracast.metering.code_runs import code_run_start
from pyracast.metering.code_state import (
    AcceptedProposal,
    FoundProposal,
    StalePlantCodeError,
    allows_manual_selection,
    is_operator_hold,
    is_released_connection,
    other_code_holder,
    plant_code_state,
)
from pyracast.metering.meter_periods import held_since, unresolved_contradictions
from pyracast.metering.models import (
    EpiasConnection,
    EpiasConnectionRevision,
    EpiasMeterEvidence,
    LocalReplacementReason,
    MeterEvidenceKind,
    MeterEvidenceSource,
)
from pyracast.metering.models import (
    SettlementEvidenceOutcome as Outcome,
)
from pyracast.metering.official_schedule_knowledge import record_knowledge
from pyracast.metering.plant_code_models import (
    DirectoryCandidate,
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
    "EvidenceUpdateWrite",
    "NewRevisionWrite",
    "NoConnectionWrite",
    "VerifiedMeter",
    "_apply_connection_write",
    "code_held_continuously",
    "connect_epias",
    "disconnect_epias",
    "evidence_head",
    "lock_metering_codes",
    "locked_connection",
    "locked_metering_plant",
    "metering_configuration_is_current",
    "plan_connection_write",
    "planned_run",
    "reconnect_epias",
    "resolve_settlement_contradiction",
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
class EvidenceUpdateWrite:
    revision: int
    settlement_plant_id: int | None
    outcome: Outcome = Outcome.ESTABLISHED
    candidates: tuple[DirectoryCandidate, ...] = ()
    resolves: int | None = None
    meter_period_start: None = None
    code_run_start: None = None


@dataclass(frozen=True)
class NewRevisionWrite:
    revision: int
    settlement_plant_id: int | None
    meter_period_start: int
    code_run_start: int
    reason: str = ""
    resolves: int | None = None


type ConnectionWrite = NoConnectionWrite | EvidenceUpdateWrite | NewRevisionWrite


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
    proposal.manual_error = ""
    proposal.manual_candidates = []
    proposal.operator_verified = False
    proposal.save(
        update_fields=(
            "retired_at",
            "resolution",
            "manual_error",
            "manual_candidates",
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
    *,
    contradiction_id: int | None = None,
) -> bool:
    if contradiction_id is None and other_code_holder(plant, identity.eic) is not None:
        raise DomainError(ErrorCode.EIC_CONNECTED_ELSEWHERE)
    values = _verification_values(operator, action, identity, connection_revision)
    values["contradiction_id"] = contradiction_id
    if EicVerification.objects.filter(lookup=proposal, **values).exists():
        return False
    EicVerification.objects.filter(lookup=proposal).delete()
    EicVerification.objects.create(lookup=proposal, requested_at=timezone.now(), **values)
    return True


def _reviewed_held_choice(
    proposal: PlantCodeProposal, connection: EpiasConnection, identity: VerifiedMeter
) -> bool:
    if proposal.manual_error != ErrorCode.EPIAS_PLANT_IDENTITY_MISMATCH:
        return False
    candidates = {(row["directory"], row["id"]) for row in proposal.manual_candidates}
    if ("realtime", identity.provider_plant_id) not in candidates:
        return False
    return identity.provider_plant_id != connection.provider_plant_id or (
        proposal.manual_only
        and identity.settlement_plant_id is not None
        and ("settlement", identity.settlement_plant_id) in candidates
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
        if state.contradiction and (proposal is None or proposal.eic == state.contradiction.eic):
            raise DomainError(ErrorCode.CONFIGURATION_UNAVAILABLE)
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
                and not _reviewed_held_choice(proposal, connection, identity)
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
                requested_at=now,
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


def resolve_settlement_contradiction(
    plant_id: int,
    *,
    access: Platform,
    expected_version: str,
    contradiction_id: int,
    provider_plant_id: int,
    settlement_plant_id: int | None = None,
) -> bool:
    actor = platform_actor(access)
    version = _require_expected_version(expected_version)
    if not _valid_market_id(provider_plant_id) or (
        settlement_plant_id is not None and not _valid_market_id(settlement_plant_id)
    ):
        raise DomainError(ErrorCode.INVALID_EPIAS_PLANT)
    with transaction.atomic():
        operator, plant, connection, proposal = _lock_operator_plant(actor, plant_id)
        if has_live_support_visit(operator.pk):
            raise ForbiddenError(ErrorCode.PERMISSION_DENIED)
        state = plant_code_state(plant)
        hold = state.contradiction
        if (
            version != state.version
            or connection is None
            or hold is None
            or hold.evidence_id != contradiction_id
            or connection.eic != hold.eic
        ):
            raise StalePlantCodeError(state)
        if hold.pending_reactivation:
            raise DomainError(ErrorCode.CONFLICT)
        if proposal is not None and proposal.eic != hold.eic:
            raise DomainError(ErrorCode.CONFLICT, RECHECK_BLOCKED_BY_PROPOSAL)
        now = timezone.now()
        if proposal is not None and (not proposal.manual_only or proposal.proposed_by_id is None):
            _retire_proposal(proposal, ProposalResolution.REPLACED, now)
            proposal = None
        if proposal is None:
            proposal = PlantCodeProposal.objects.create(
                plant=plant,
                eic=hold.eic,
                proposed_by=operator,
                proposed_at=now,
                origin=ActingRole.PLATFORM,
                manual_only=True,
                requested_at=now,
                available_at=now,
            )
        return _queue_verification(
            plant,
            proposal,
            operator,
            VerificationAction.RESOLVE_CONTRADICTION,
            VerifiedMeter(hold.eic, provider_plant_id, settlement_plant_id, ""),
            connection.revision,
            contradiction_id=contradiction_id,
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
        if (
            state.contradiction
            or connection is None
            or not (connection.enabled or is_operator_hold(connection))
        ):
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
                requested_at=now,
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
        if state.contradiction and proposal.eic == state.contradiction.eic:
            raise DomainError(ErrorCode.CONFIGURATION_UNAVAILABLE)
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
        now = timezone.now()
        return bool(
            PlantCodeProposal.objects.open()
            .filter(pk=proposal.pk, manual_only=False, verification__isnull=True)
            .update(
                outcome=LookupOutcome.PENDING,
                available_at=now,
                requested_at=now,
                realtime_edition=None,
                settlement_edition=None,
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
    if connection is not None and connection.eic == intent.expected_eic:
        holds = unresolved_contradictions().filter(connection=connection)
        if intent.action == VerificationAction.RESOLVE_CONTRADICTION:
            return (
                intent.contradiction_id is not None
                and holds.filter(pk=intent.contradiction_id).exists()
            )
        if holds.exists():
            return False
    if intent.action == VerificationAction.CONNECT:
        return True
    return (
        connection is not None
        and (connection.enabled or is_operator_hold(connection))
        and (connection.eic, connection.provider_plant_id)
        == (intent.expected_eic, intent.provider_plant_id)
    )


@dataclass(frozen=True)
class MeterEvidenceHead:
    revision: EpiasConnectionRevision | None
    latest: EpiasMeterEvidence | None
    hold_id: int | None
    intervening_holder: bool


def evidence_head(connection: EpiasConnection | None) -> MeterEvidenceHead:
    if connection is None:
        return MeterEvidenceHead(None, None, None, False)
    revision = (
        EpiasConnectionRevision.objects.filter(connection=connection).order_by("-revision").first()
    )
    latest = (
        EpiasMeterEvidence.objects.filter(connection_revision=revision)
        .order_by("-effective_at", "-known_at", "-pk")
        .first()
    )
    hold_id = (
        unresolved_contradictions()
        .filter(connection=connection)
        .values_list("pk", flat=True)
        .first()
    )
    return MeterEvidenceHead(
        revision, latest, hold_id, revision is not None and held_since(revision)
    )


def plan_connection_write(
    connection: EpiasConnection | None,
    meter: VerifiedMeter,
    *,
    prior: MeterEvidenceHead,
    replace: bool = True,
    source: MeterEvidenceSource = MeterEvidenceSource.ACTIVATION,
    candidates: tuple[DirectoryCandidate, ...] = (),
    resolves: int | None = None,
    retained_settlement_id: int | None = None,
) -> ConnectionWrite:
    previous = prior.revision
    if connection is None:
        return NewRevisionWrite(1, meter.settlement_plant_id or retained_settlement_id, 1, 1)
    unchanged = NoConnectionWrite(connection.revision, connection.settlement_plant_id)
    same_code = connection.eic == meter.eic
    same_meter = same_code and connection.provider_plant_id == meter.provider_plant_id
    retained = connection.settlement_plant_id if same_meter else None
    settlement = meter.settlement_plant_id
    scheduled = source == MeterEvidenceSource.SCHEDULED_SETTLEMENT
    released = is_released_connection(connection)
    if prior.hold_id is not None:
        if scheduled:
            return unchanged
        if source == MeterEvidenceSource.CONTRADICTION_RESOLUTION and resolves == prior.hold_id:
            if released:
                confirmed = same_meter and settlement == retained
                return EvidenceUpdateWrite(
                    connection.revision,
                    connection.settlement_plant_id,
                    Outcome.ESTABLISHED if confirmed else Outcome.ABSENT,
                    resolves=resolves,
                )
        elif source == MeterEvidenceSource.ACTIVATION and (not same_code or released):
            resolves = prior.hold_id
        else:
            raise DomainError(ErrorCode.CONFIGURATION_UNAVAILABLE)
    elif resolves is not None:
        raise DomainError(ErrorCode.CONFIGURATION_UNAVAILABLE)

    identifier = (
        settlement
        if settlement is not None
        else (retained_settlement_id if retained_settlement_id is not None else retained)
    )
    reason: str
    if not same_code:
        reason = LocalReplacementReason.EIC_CHANGED
    elif not same_meter:
        reason = LocalReplacementReason.REALTIME_CHANGED
    elif retained is not None and identifier is not None and retained != identifier:
        reason = LocalReplacementReason.SETTLEMENT_CHANGED
    else:
        reason = ""
    if connection.enabled and reason and not replace:
        return unchanged
    if scheduled and reason:
        return EvidenceUpdateWrite(connection.revision, retained, Outcome.CONTRADICTED, candidates)

    outcome = (
        Outcome.ESTABLISHED
        if settlement is not None
        else (Outcome.AMBIGUOUS if candidates else Outcome.ABSENT)
    )
    if connection.enabled and not reason:
        latest = prior.latest
        if (
            latest is not None
            and latest.outcome == outcome
            and latest.settlement_plant_id == identifier
            and latest.settlement_candidates == list(candidates)
            and resolves is None
        ):
            return unchanged
        return EvidenceUpdateWrite(connection.revision, identifier, outcome, candidates, resolves)
    revision = connection.revision + 1
    continues = (
        previous is not None
        and previous.revision == connection.revision
        and previous.eic == meter.eic
        and not prior.intervening_holder
    )
    return NewRevisionWrite(
        revision,
        identifier,
        previous.meter_period_start if previous and continues and not reason else revision,
        previous.code_run_start if previous and continues else revision,
        reason,
        resolves,
    )


def _apply_connection_write(
    plant: Plant,
    connection: EpiasConnection | None,
    identity: VerifiedMeter,
    plan: ConnectionWrite,
    by: ActedBy,
    *,
    source: MeterEvidenceSource = MeterEvidenceSource.ACTIVATION,
    observed_at: datetime | None = None,
    accepted_by: User | None = None,
    now: datetime | None = None,
) -> bool:
    from pyracast.metering.scheduler import enqueue_initial_backfill, enqueue_settlement_backfill

    moment = now or timezone.now()
    observed = observed_at or moment
    scheduled = source == MeterEvidenceSource.SCHEDULED_SETTLEMENT
    if isinstance(plan, NewRevisionWrite):
        if connection is None:
            connection = EpiasConnection(plant=plant)
        else:
            connection.supersede_open_jobs()
            connection.unsubscribe_schedules()
        connection.revision = plan.revision
        connection.provider_plant_id = identity.provider_plant_id
        connection.settlement_plant_id = plan.settlement_plant_id
        connection.settlement_checked_at = observed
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
        revision = EpiasConnectionRevision.objects.create(
            connection=connection,
            revision=plan.revision,
            provider_plant_id=connection.provider_plant_id,
            eic=connection.eic,
            connected_at=at,
            meter_period_start=plan.meter_period_start,
            code_run_start=plan.code_run_start,
        )
        EpiasMeterEvidence.objects.create(
            connection=connection,
            connection_revision=revision,
            entry_kind=MeterEvidenceKind.OPENING,
            source=source,
            outcome=Outcome.ESTABLISHED
            if identity.settlement_plant_id is not None
            else Outcome.ABSENT,
            settlement_plant_id=plan.settlement_plant_id,
            local_replacement_reason=plan.reason,
            known_at=max(at, timezone.now()),
            effective_at=at,
            observed_at=observed,
            operator=by.user or accepted_by,
            resolves_id=plan.resolves,
        )
        record_knowledge(plant.pk)
        enqueue_initial_backfill(connection, timezone.now())
        return True

    if connection is None:
        raise ValueError("Meter evidence requires an existing connection.")
    if scheduled:
        connection.settlement_checked_at = observed
        connection.save(update_fields=("settlement_checked_at",))
    elif (
        isinstance(plan, NoConnectionWrite)
        and connection.provider_plant_id == identity.provider_plant_id
        and connection.eic == identity.eic
        and connection.name != identity.name
        and identity.name
        and connection.enabled
    ):
        connection.name = identity.name
        connection.save(update_fields=("name",))
    if isinstance(plan, NoConnectionWrite):
        return False
    revision = EpiasConnectionRevision.objects.get(connection=connection, revision=plan.revision)
    latest = (
        EpiasMeterEvidence.objects.filter(connection_revision=revision)
        .order_by("-effective_at", "-known_at", "-pk")
        .first()
    )
    # A confirmed proposal or scheduled edition may predate a more recent evidence row.
    floor = max(revision.connected_at, latest.effective_at) if latest else revision.connected_at
    effective = max(observed if scheduled else moment, floor)
    known = max(moment, effective, observed, latest.known_at if latest else floor)
    EpiasMeterEvidence.objects.create(
        connection=connection,
        connection_revision=revision,
        entry_kind=MeterEvidenceKind.UPDATE,
        source=source,
        outcome=plan.outcome,
        settlement_plant_id=plan.settlement_plant_id,
        settlement_candidates=list(plan.candidates),
        effective_at=effective,
        observed_at=observed,
        known_at=known,
        operator=by.user,
        resolves_id=plan.resolves,
    )
    if plan.outcome != Outcome.CONTRADICTED:
        connection.settlement_plant_id = plan.settlement_plant_id
        connection.settlement_candidates = list(plan.candidates)
        connection.settlement_checked_at = observed
        connection.save(
            update_fields=("settlement_plant_id", "settlement_candidates", "settlement_checked_at")
        )
    if plan.outcome == Outcome.ESTABLISHED and connection.enabled:
        enqueue_settlement_backfill(connection, moment)
    else:
        connection.supersede_open_jobs(settlement_only=True)
    return True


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
