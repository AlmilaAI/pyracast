from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, NoReturn

from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from pyracast.accounts.acting import ActingRole
from pyracast.accounts.authorization import (
    ActedBy,
    Platform,
    WorkspaceAccess,
    authorize_under_lock,
    lock_platform_operator,
    record_support_change,
)
from pyracast.accounts.models import WorkspaceRole
from pyracast.eic import AcceptedEic, EicRefusal, check_eic, check_eic_format, normalize_eic
from pyracast.epias import EpiasPlant
from pyracast.errors import CONTACT_EMAIL, DomainError, ErrorCode, ForbiddenError
from pyracast.metering.code_state import (
    CONSOLE_CONNECTABLE_REASONS,
    AcceptedProposal,
    CheckingProposal,
    ConnectionState,
    FoundProposal,
    LiveConnection,
    NeedsReviewProposal,
    NoConnection,
    NoProposal,
    NotFoundProposal,
    PlantCodeState,
    ProposalState,
    ReviewReason,
    StalePlantCodeError,
    acceptance_matches,
    allows_manual_selection,
    code_review,
    intact_identity,
    is_bin_reservation,
    is_hidden_operator_check,
    is_operator_hold,
    is_released_connection,
    plant_code_state,
    realtime_only_match,
    receipt_digest,
    stopped_by_pyracast,
    verify_root_receipt,
    workspace_code_state,
)
from pyracast.metering.directory_models import DirectoryEdition, DirectoryScope
from pyracast.metering.market_directory import (
    edition_is_fresh_for_positive,
    entries,
    lock_directory_heads_for_share,
    request_directory_refresh,
)
from pyracast.metering.meter_periods import unresolved_contradictions
from pyracast.metering.models import EpiasCollectionJob, EpiasConnection, MeterEvidenceSource
from pyracast.metering.official_schedule_knowledge import record_knowledge
from pyracast.metering.operations import (
    NewRevisionWrite,
    VerifiedMeter,
    _apply_connection_write,
    _retire_proposal,
    evidence_head,
    locked_connection,
    locked_metering_plant,
    locked_open_proposal,
    metering_configuration_is_current,
    plan_connection_write,
    planned_run,
    require_expected_version,
)
from pyracast.metering.plant_code_models import (
    ACCEPTANCE_FIELDS,
    OFFER_FIELDS,
    DirectoryCandidate,
    EicVerification,
    LookupOutcome,
    PlantCodeProposal,
    ProposalResolution,
    VerificationAction,
)
from pyracast.plants.events import DisconnectCause, record_plant_event
from pyracast.plants.models import Plant, PlantConfiguration, PlantEventAction
from pyracast.plants.operations import (
    EDIT_BLOCK_MESSAGES,
    activate_configuration,
    configuration_is_current,
    plant_edit_block,
)
from pyracast.plants.parameters import PlantParameters
from pyracast.regions.models import AuditAction, AuditEvent, Region

if TYPE_CHECKING:
    from django_stubs_ext import StrOrPromise

__all__ = [
    "CONSOLE_CONNECTABLE_REASONS",
    "CONTACT_EMAIL",
    "EIC_MISTYPED",
    "EIC_REFUSALS",
    "STOPPED_BY_PYRACAST_MESSAGE",
    "AcceptedProposal",
    "CheckingProposal",
    "ConnectionState",
    "DirectoryMatches",
    "FoundProposal",
    "LiveConnection",
    "NeedsReviewProposal",
    "NoConnection",
    "NoProposal",
    "NotFoundProposal",
    "PlantCodeState",
    "ProposalState",
    "ReviewReason",
    "StalePlantCodeError",
    "_connect_proposal",
    "allows_manual_selection",
    "code_review",
    "connect_accepted_proposal",
    "connect_proposal",
    "is_hidden_operator_check",
    "plant_code_state",
    "propose_code",
    "propose_restored_code",
    "recheck_carried_acceptance",
    "recheck_local_consent_root",
    "record_proposal_result",
    "remove_code",
    "require_acceptable_new_code",
    "require_eic_format",
    "stopped_by_pyracast",
    "withdraw_proposal",
    "workspace_code_state",
]

EIC_MISTYPED = _("This code looks mistyped. Check each character.")
EIC_REFUSALS: Mapping[EicRefusal, StrOrPromise] = {
    EicRefusal.LENGTH: _("Enter 16 characters."),
    EicRefusal.CHARACTERS: _("Use only letters A-Z, digits or hyphens."),
    EicRefusal.SHAPE: EIC_MISTYPED,
    EicRefusal.MISTYPED: EIC_MISTYPED,
}
STOPPED_BY_PYRACAST_MESSAGE = _(
    "Pyracast stopped this code's connection. To connect it again, write to Pyracast: %(contact)s"
)


@dataclass(frozen=True)
class DirectoryMatches:
    realtime: tuple[EpiasPlant, ...]
    settlement: tuple[EpiasPlant, ...] = ()

    @property
    def unambiguous(self) -> bool:
        return len(self.realtime) == 1 and len(self.settlement) <= 1

    def single_match(self) -> EpiasPlant | None:
        if self.unambiguous:
            return self.realtime[0]
        return None

    def confirms(self, proposal: PlantCodeProposal) -> bool:
        if not proposal.operator_verified and not self.unambiguous:
            return False
        if not any(
            row.id == proposal.provider_plant_id and row.name == proposal.epias_name
            for row in self.realtime
        ):
            return False
        if proposal.settlement_plant_id is None or realtime_only_match(proposal):
            return not self.settlement
        return any(row.id == proposal.settlement_plant_id for row in self.settlement)

    def candidates(self) -> list[DirectoryCandidate]:
        return [
            *(
                DirectoryCandidate(directory="realtime", id=row.id, name=row.name)
                for row in self.realtime
            ),
            *(
                DirectoryCandidate(directory="settlement", id=row.id, name=row.name)
                for row in self.settlement
            ),
        ]


def _refuse(field: str, message: StrOrPromise) -> NoReturn:
    raise DomainError(ErrorCode.INVALID_REQUEST, message, field=field)


def require_eic_format(value: str, *, field: str = "code") -> str:
    if not normalize_eic(value):
        return ""
    match check_eic_format(value):
        case AcceptedEic(code=code):
            return code
        case refused:
            _refuse(field, EIC_REFUSALS[refused.reason])


def require_acceptable_new_code(
    value: str,
    *,
    own_connection_code: str = "",
    admitted_code: str = "",
    confirmed_as_registered: bool = False,
    allow_confirmation: bool = False,
    field: str = "code",
) -> tuple[str, bool]:
    normalized = normalize_eic(value)
    if not normalized:
        _refuse(field, EIC_REFUSALS[EicRefusal.LENGTH])
    match check_eic(value):
        case AcceptedEic(code=code):
            return code, False
        case refused:
            if refused.reason == EicRefusal.MISTYPED:
                if normalized in (own_connection_code, admitted_code):
                    return normalized, False
                if confirmed_as_registered and allow_confirmation:
                    return normalized, True
                _refuse(field, EIC_MISTYPED)
            _refuse(field, EIC_REFUSALS[refused.reason])


def _state_for(access: WorkspaceAccess, plant: Plant) -> PlantCodeState:
    if isinstance(access, Platform):
        return plant_code_state(plant)
    return workspace_code_state(plant)


def _lock_region_target(access: WorkspaceAccess, tenant_id: int, region_id: int) -> Region:
    if isinstance(access, Platform):
        operator = lock_platform_operator(access.user.pk)
        if operator is None:
            raise ForbiddenError(ErrorCode.PLATFORM_ADMIN_REQUIRED)
    authorize_under_lock(access, tenant_id, role=WorkspaceRole.ADMIN)
    region = (
        Region.objects.active()
        .select_for_update()
        .filter(pk=region_id, tenant_id=tenant_id)
        .first()
    )
    if region is None:
        raise Region.DoesNotExist
    return region


def _lock_plant_target(region: Region, plant_id: int) -> Plant:
    plant = (
        Plant.objects.select_for_update(of=("self",))
        .select_related("region", "current_configuration", "submission")
        .filter(pk=plant_id, region=region)
        .first()
    )
    if plant is None:
        raise Plant.DoesNotExist
    if (block := plant_edit_block(region)) is not None:
        raise DomainError(ErrorCode.PLANT_EDIT_BLOCKED, EDIT_BLOCK_MESSAGES[block])
    return plant


def _replace_open_proposal(
    plant: Plant,
    current: PlantCodeProposal | None,
    code: str,
    now: datetime,
    *,
    proposed_by_id: int | None,
    proposed_at: datetime | None,
    origin: str,
    agreed_by_id: int | None = None,
    agreed_at: datetime | None = None,
    agreed_origin: str = "",
    agreed_registered_name: str = "",
    restored_from: PlantCodeProposal | None = None,
    manual_only: bool = False,
    requested_at: datetime | None = None,
    realtime_edition: DirectoryEdition | None = None,
    settlement_edition: DirectoryEdition | None = None,
) -> PlantCodeProposal:
    if current is not None:
        _retire_proposal(current, ProposalResolution.REPLACED, now)
    return PlantCodeProposal.objects.create(
        plant=plant,
        eic=code,
        proposed_by_id=proposed_by_id,
        proposed_at=proposed_at,
        origin=origin,
        agreed_by_id=agreed_by_id,
        agreed_at=agreed_at,
        agreed_origin=agreed_origin,
        agreed_registered_name=agreed_registered_name,
        restored_from=restored_from,
        manual_only=manual_only,
        requested_at=requested_at or now,
        available_at=now,
        realtime_edition=realtime_edition,
        settlement_edition=settlement_edition,
    )


def propose_code(
    access: WorkspaceAccess,
    tenant_id: int,
    region_id: int,
    plant_id: int,
    code: str,
    expected_version: str = "",
    *,
    confirmed_as_registered: bool = False,
    confirm_registered_name: str = "",
    from_creation: bool = False,
    field: str = "code",
) -> PlantCodeState:
    version = "" if from_creation else require_expected_version(expected_version)
    normalized = normalize_eic(code)
    if not normalized:
        _refuse(field, EIC_REFUSALS[EicRefusal.LENGTH])
    is_platform = isinstance(access, Platform)
    if confirmed_as_registered and not is_platform:
        raise ForbiddenError(ErrorCode.PLATFORM_ADMIN_REQUIRED)
    with transaction.atomic():
        region = _lock_region_target(access, tenant_id, region_id)
        # The region lock stabilizes this plant's existing exception for a registered code.
        own_code = Plant.objects.values_list("epiasconnection__eic", flat=True).get(
            pk=plant_id, region=region
        )
        canonical, used_confirmation = require_acceptable_new_code(
            code,
            own_connection_code=own_code or "",
            confirmed_as_registered=confirmed_as_registered,
            allow_confirmation=is_platform,
            field=field,
        )
        # Outside plant creation, platform console proposals confirm a mistyped-looking code only.
        if is_platform and not from_creation and not used_confirmation:
            raise ForbiddenError(ErrorCode.PERMISSION_DENIED)
        plant = _lock_plant_target(region, plant_id)
        connection = locked_connection(plant)
        if not is_platform and stopped_by_pyracast(connection, canonical):
            _refuse(field, STOPPED_BY_PYRACAST_MESSAGE % {"contact": CONTACT_EMAIL})
        open_proposal = locked_open_proposal(plant)
        state = _state_for(access, plant)
        if from_creation:
            version = state.version
        hidden = not is_platform and is_hidden_operator_check(connection, open_proposal)
        visible_proposal = None if hidden else open_proposal
        if visible_proposal is not None and visible_proposal.eic == canonical:
            return state
        if version != state.version:
            raise StalePlantCodeError(state)
        by = ActedBy.of(access)
        now = timezone.now()
        if connection is not None and connection.enabled and connection.eic == canonical:
            if visible_proposal is None:
                return state
            _retire_proposal(visible_proposal, ProposalResolution.WITHDRAWN, now)
            record_plant_event(
                plant_id=plant.pk,
                actor=by.person,
                action=PlantEventAction.PLANT_CODE_PROPOSAL_WITHDRAWN,
                details={
                    "proposal_id": visible_proposal.pk,
                    "code": visible_proposal.eic,
                    "origin": by.role.value,
                },
            )
            record_support_change(access)
            return _state_for(access, plant)
        agreed_name = (
            confirm_registered_name.strip()
            if from_creation and not is_platform and confirm_registered_name.strip()
            else ""
        )
        _record_proposal(
            plant,
            open_proposal,
            canonical,
            by,
            now,
            confirmed_as_registered=used_confirmation,
            agreed_registered_name=agreed_name,
        )
        record_support_change(access)
        return _state_for(access, plant)


def _collapse_spaces(text: str) -> str:
    return " ".join(text.split())


def _complete_agreed_acceptance(
    plant: Plant,
    proposal: PlantCodeProposal,
    realtime: EpiasPlant | None,
) -> None:
    if (
        realtime is None
        or proposal.accepted_at is not None
        or proposal.agreed_by_id is None
        or proposal.agreed_at is None
        or proposal.agreed_origin not in (ActingRole.WORKSPACE, ActingRole.SUPPORT_VISIT)
        or not proposal.agreed_registered_name.strip()
    ):
        return
    if not realtime.name.strip() or _collapse_spaces(realtime.name) != _collapse_spaces(
        proposal.agreed_registered_name
    ):
        return
    state = workspace_code_state(plant)
    if not isinstance(state.proposal, FoundProposal) or state.proposal.id != proposal.pk:
        return
    agreed_by = proposal.agreed_by
    if agreed_by is None:
        return
    _record_acceptance(
        proposal,
        ActedBy(agreed_by, ActingRole(proposal.agreed_origin)),
        proposal.agreed_at,
        state.version,
        receipt_digest(state.version, state.proposal),
    )
    proposal.save(update_fields=ACCEPTANCE_FIELDS)


def propose_restored_code(
    plant: Plant,
    code: str,
    *,
    by: ActedBy,
    restored_from: PlantCodeProposal | None,
    admitted_code: str = "",
) -> PlantCodeProposal:
    connection = locked_connection(plant)
    own_code = connection.eic if connection is not None else ""
    canonical, _ = require_acceptable_new_code(
        code, own_connection_code=own_code, admitted_code=admitted_code
    )
    open_proposal = locked_open_proposal(plant)
    now = timezone.now()
    return _record_proposal(plant, open_proposal, canonical, by, now, restored_from=restored_from)


def _record_proposal(
    plant: Plant,
    open_proposal: PlantCodeProposal | None,
    code: str,
    by: ActedBy,
    now: datetime,
    *,
    restored_from: PlantCodeProposal | None = None,
    confirmed_as_registered: bool = False,
    agreed_registered_name: str = "",
) -> PlantCodeProposal:
    agreed = bool(agreed_registered_name)
    created = _replace_open_proposal(
        plant,
        open_proposal,
        code,
        now,
        proposed_by_id=by.person.pk,
        proposed_at=now,
        origin=by.role,
        agreed_by_id=by.person.pk if agreed else None,
        agreed_at=now if agreed else None,
        agreed_origin=by.role if agreed else "",
        agreed_registered_name=agreed_registered_name,
        restored_from=restored_from,
    )
    record_plant_event(
        plant_id=plant.pk,
        actor=by.person,
        action=PlantEventAction.PLANT_CODE_PROPOSED,
        details={
            "proposal_id": created.pk,
            "code": code,
            "origin": by.role.value,
            "eic_confirmed_as_registered": confirmed_as_registered,
        },
    )
    return created


def withdraw_proposal(
    access: WorkspaceAccess,
    tenant_id: int,
    region_id: int,
    plant_id: int,
    proposal_id: int,
    expected_version: str,
) -> PlantCodeState:
    version = require_expected_version(expected_version)
    if isinstance(access, Platform):
        raise ForbiddenError(ErrorCode.PERMISSION_DENIED)
    with transaction.atomic():
        region = _lock_region_target(access, tenant_id, region_id)
        plant = _lock_plant_target(region, plant_id)
        connection = locked_connection(plant)
        target = (
            PlantCodeProposal.objects.select_for_update(of=("self",))
            .filter(pk=proposal_id, plant=plant)
            .first()
        )
        if target is None or is_hidden_operator_check(connection, target):
            raise PlantCodeProposal.DoesNotExist
        state = workspace_code_state(plant)
        if target.retired_at is not None and target.resolution == ProposalResolution.WITHDRAWN:
            return state
        if version != state.version:
            raise StalePlantCodeError(state)
        if target.retired_at is not None:
            raise StalePlantCodeError(state)
        by = ActedBy.of(access)
        _retire_proposal(target, ProposalResolution.WITHDRAWN, timezone.now())
        if connection is not None and is_bin_reservation(connection):
            connection.reconnect_required = False
            connection.disconnect_cause = DisconnectCause.CODE_REMOVED
            connection.save(update_fields=("reconnect_required", "disconnect_cause", "updated_at"))
            connection.record_event(
                PlantEventAction.EPIAS_DISCONNECTED, by, DisconnectCause.CODE_REMOVED
            )
        record_plant_event(
            plant_id=plant.pk,
            actor=by.person,
            action=PlantEventAction.PLANT_CODE_PROPOSAL_WITHDRAWN,
            details={
                "proposal_id": target.pk,
                "code": target.eic,
                "origin": by.role.value,
            },
        )
        record_support_change(access)
        return workspace_code_state(plant)


def connect_proposal(
    access: WorkspaceAccess,
    tenant_id: int,
    region_id: int,
    plant_id: int,
    proposal_id: int,
    expected_version: str,
) -> PlantCodeState:
    version = require_expected_version(expected_version)
    result = _confirm_locked(access, tenant_id, region_id, plant_id, proposal_id, version)
    if isinstance(result, StalePlantCodeError):
        raise result
    if isinstance(result, StaleEvidence):
        transaction.on_commit(
            lambda: request_directory_refresh(result.scopes, timezone.now(), observed=result.heads)
        )
        raise DomainError(ErrorCode.MARKET_EVIDENCE_STALE)
    return result


@transaction.atomic
def _confirm_locked(
    access: WorkspaceAccess,
    tenant_id: int,
    region_id: int,
    plant_id: int,
    proposal_id: int,
    version: str,
) -> PlantCodeState | StaleEvidence | StalePlantCodeError:
    is_platform = isinstance(access, Platform)
    region = _lock_region_target(access, tenant_id, region_id)
    plant = _lock_plant_target(region, plant_id)
    connection = locked_connection(plant)
    target = (
        PlantCodeProposal.objects.select_for_update(of=("self",))
        .select_related("verification")
        .filter(pk=proposal_id, plant=plant)
        .first()
    )
    if target is None or (not is_platform and is_hidden_operator_check(connection, target)):
        raise PlantCodeProposal.DoesNotExist
    if target.retired_at is None and not recheck_carried_acceptance(plant, connection, target):
        return StalePlantCodeError(_state_for(access, plant))
    state = _state_for(access, plant)
    if target.accepted_version == version and is_platform == (
        target.accepted_origin == ActingRole.PLATFORM
    ):
        if (
            not is_platform
            and target.retired_at is None
            and isinstance(state.proposal, AcceptedProposal)
        ):
            return state
        if (
            target.resolution == ProposalResolution.CONNECTED
            and connection is not None
            and connection.enabled
            and connection.revision == target.connected_revision
            and connection.eic == target.eic
            and connection.provider_plant_id == target.provider_plant_id
            and isinstance(state.proposal, NoProposal)
        ):
            return state
    if version != state.version or target.retired_at is not None:
        raise StalePlantCodeError(state)
    by = ActedBy.of(access)
    if is_platform:
        if state.contradiction and target.eic == state.contradiction.eic:
            raise DomainError(ErrorCode.CONFIGURATION_UNAVAILABLE)
        if not metering_configuration_is_current(plant):
            raise DomainError(ErrorCode.CONFIGURATION_UNAVAILABLE)
        if state.proposal.state == "found":
            raise ForbiddenError(ErrorCode.PERMISSION_DENIED)
        if (
            not isinstance(state.proposal, NeedsReviewProposal)
            or not state.proposal.connectable_by_console
        ):
            raise StalePlantCodeError(state)
        match _activate_if_available(plant, connection, target, by, version):
            case ChangedEvidence():
                raise StalePlantCodeError(state)
            case StaleEvidence() as evidence:
                return evidence
    else:
        if state.proposal.state != "found":
            raise StalePlantCodeError(state)
        _record_acceptance(
            target, by, timezone.now(), version, receipt_digest(version, state.proposal)
        )
        target.save(update_fields=ACCEPTANCE_FIELDS)
    record_support_change(access)
    return _state_for(access, plant)


def remove_code(
    access: WorkspaceAccess,
    tenant_id: int,
    region_id: int,
    plant_id: int,
    code: str,
    expected_version: str,
) -> PlantCodeState:
    version = require_expected_version(expected_version)
    canonical = normalize_eic(code)
    if not canonical:
        _refuse("code", EIC_REFUSALS[EicRefusal.LENGTH])
    is_platform = isinstance(access, Platform)
    with transaction.atomic():
        region = _lock_region_target(access, tenant_id, region_id)
        plant = _lock_plant_target(region, plant_id)
        connection = locked_connection(plant)
        open_proposal = locked_open_proposal(plant)
        state = _state_for(access, plant)
        if (
            connection is not None
            and not connection.enabled
            and not connection.reconnect_required
            and connection.eic == canonical
        ):
            return state
        if version != state.version:
            raise StalePlantCodeError(state)
        if connection is None or connection.eic != canonical:
            raise StalePlantCodeError(state)
        if is_platform:
            if state.contradiction or not is_operator_hold(connection):
                raise ForbiddenError(ErrorCode.PERMISSION_DENIED)
        else:
            if not connection.enabled:
                raise StalePlantCodeError(state)
        by = ActedBy.of(access)
        now = timezone.now()
        connection.release_declaration(by=by, cause=DisconnectCause.CODE_REMOVED)
        record_knowledge(plant.pk)
        if open_proposal is not None:
            _retire_proposal(open_proposal, ProposalResolution.SUPERSEDED, now)
        record_plant_event(
            plant_id=plant.pk,
            actor=by.person,
            action=PlantEventAction.PLANT_CODE_REMOVED,
            details={"code": canonical, "origin": by.role.value},
        )
        record_support_change(access)
        return _state_for(access, plant)


def _record_acceptance(
    proposal: PlantCodeProposal,
    by: ActedBy,
    now: datetime,
    accepted_version: str,
    accepted_receipt_digest: bytes | None = None,
) -> None:
    proposal.accepted_by = by.person
    proposal.accepted_at = now
    proposal.accepted_origin = by.role
    proposal.accepted_version = accepted_version
    proposal.accepted_receipt_digest = accepted_receipt_digest
    proposal.accepted_eic = proposal.eic
    proposal.accepted_realtime_id = proposal.provider_plant_id
    proposal.accepted_settlement_id = proposal.settlement_plant_id
    proposal.accepted_registered_name = proposal.epias_name


@dataclass(frozen=True)
class StaleEvidence:
    scopes: tuple[DirectoryScope, ...]
    heads: dict[DirectoryScope, DirectoryEdition]


class ChangedEvidence: ...


class Activated: ...


def _activate_if_available(
    plant: Plant,
    connection: EpiasConnection | None,
    proposal: PlantCodeProposal,
    by: ActedBy,
    version: str,
) -> Activated | StaleEvidence | ChangedEvidence:
    heads = lock_directory_heads_for_share()
    now = timezone.now()
    stale = tuple(
        scope
        for scope in DirectoryScope
        if not edition_is_fresh_for_positive(heads.get(scope), now)
    )
    if stale:
        return StaleEvidence(stale, heads)
    rt, st = heads[DirectoryScope.REALTIME], heads[DirectoryScope.SETTLEMENT]
    matches = DirectoryMatches(entries(rt, proposal.eic), entries(st, proposal.eic))
    if not matches.confirms(proposal):
        return ChangedEvidence()
    proposal.realtime_edition = rt
    proposal.settlement_edition = st
    _connect_proposal(plant, connection, proposal, by, accepted_version=version)
    EpiasConnection.objects.filter(plant=plant).update(
        realtime_edition=rt, settlement_edition=st, settlement_checked_at=now
    )
    return Activated()


def _connect_proposal(
    plant: Plant,
    connection: EpiasConnection | None,
    proposal: PlantCodeProposal,
    by: ActedBy,
    *,
    accepted_version: str,
    resolves: int | None = None,
) -> None:
    now = timezone.now()
    config = plant.current_configuration
    if config is None or not configuration_is_current(config):
        raise DomainError(ErrorCode.CONFIGURATION_UNAVAILABLE)
    if proposal.provider_plant_id is None or not proposal.epias_name.strip():
        raise ValueError(
            "Connecting a proposal requires a matched realtime plant and registered name."
        )
    previous_code = (
        connection.eic
        if connection is not None and (connection.enabled or is_operator_hold(connection))
        else ""
    )
    retained_only = realtime_only_match(proposal) and proposal.settlement_plant_id is not None
    meter = VerifiedMeter(
        proposal.eic,
        proposal.provider_plant_id,
        None if retained_only else proposal.settlement_plant_id,
        proposal.epias_name,
    )
    source = (
        MeterEvidenceSource.CONTRADICTION_RESOLUTION if resolves else MeterEvidenceSource.ACTIVATION
    )
    plan = plan_connection_write(
        connection,
        meter,
        prior=evidence_head(connection),
        source=source,
        resolves=resolves,
        retained_settlement_id=proposal.settlement_plant_id if retained_only else None,
    )
    run = planned_run(connection, plan)
    new_configuration_id: int | None = None
    released = (
        resolves is not None and connection is not None and is_released_connection(connection)
    )
    if not released and config.code_run == 0 and config.eic in ("", proposal.eic):
        PlantConfiguration.objects.filter(pk=config.pk, code_run=0).update(
            eic=proposal.eic, code_run=run
        )
        config.eic = proposal.eic
        config.code_run = run
    elif not released and config.code_run != run:
        config_actor = by.user if by.user is not None else proposal.accepted_by
        if config_actor is None:
            raise ValueError("A system-made configuration requires a recorded acceptor.")
        previous_configuration_id = config.pk
        parameters = PlantParameters.of(plant.name, config)
        new_config = activate_configuration(
            config_actor,
            plant,
            plant.region,
            parameters,
            eic=proposal.eic,
            code_run=run,
            event_actor=by.user,
        )
        EpiasCollectionJob.supersede_configuration(previous_configuration_id)
        plant.current_configuration = new_config
        if connection is not None:
            connection.plant = plant
        new_configuration_id = new_config.pk
    changed = _apply_connection_write(
        plant,
        connection,
        meter,
        plan,
        by,
        source=source,
        observed_at=proposal.looked_up_at,
        accepted_by=proposal.accepted_by,
    )
    EicVerification.objects.filter(lookup=proposal).delete()
    if by.role == ActingRole.PLATFORM:
        proposal.freeze_offer()
        _record_acceptance(proposal, by, now, accepted_version)
        proposal.offer_settlement_id = proposal.accepted_settlement_id = plan.settlement_plant_id
    # A connected proposal attests only the IDs returned at looked_up_at.
    if realtime_only_match(proposal):
        proposal.settlement_plant_id = None
    proposal.retired_at = now
    proposal.resolution = ProposalResolution.CONNECTED
    proposal.connected_revision = plan.revision
    proposal.save(
        update_fields=(
            *OFFER_FIELDS,
            *ACCEPTANCE_FIELDS,
            "settlement_plant_id",
            "retired_at",
            "resolution",
            "connected_revision",
            "realtime_edition",
            "settlement_edition",
        )
    )
    if changed and not released:
        deferred = by.user is None
        record_plant_event(
            plant_id=plant.pk,
            actor=by.user,
            action=PlantEventAction.PLANT_CODE_CHANGED,
            details={
                "proposal_id": proposal.pk,
                "previous_code": previous_code,
                "code": proposal.eic,
                "configuration_id": new_configuration_id,
                "origin": by.role.value,
                "accepted_by": proposal.accepted_by_id if deferred else None,
                "accepted_origin": proposal.accepted_origin if deferred else "",
                "restored_from": (
                    proposal.restored_from_id
                    if deferred and proposal.restored_from_id is not None
                    else None
                ),
            },
        )


@transaction.atomic
def connect_accepted_proposal(proposal_id: int) -> bool:
    plant_id = (
        PlantCodeProposal.objects.open()
        .filter(pk=proposal_id, accepted_at__isnull=False)
        .values_list("plant_id", flat=True)
        .first()
    )
    if plant_id is None:
        return False
    plant = locked_metering_plant(plant_id)
    if plant is None:
        return False
    if plant_edit_block(plant.region) is not None or not metering_configuration_is_current(plant):
        return False
    connection = locked_connection(plant)
    proposal = locked_open_proposal(plant)
    if (
        proposal is None
        or proposal.pk != proposal_id
        or proposal.accepted_at is None
        or hasattr(proposal, "verification")
    ):
        return False
    if (
        proposal.outcome != LookupOutcome.MATCHED
        or proposal.manual_only
        or proposal.operator_verified
        or proposal.manual_error
    ):
        if proposal.outcome != LookupOutcome.PENDING or proposal.realtime_edition_id is not None:
            proposal.clear_acceptance()
        return False
    if (
        connection is not None
        and connection.eic == proposal.eic
        and not is_released_connection(connection)
        and unresolved_contradictions().filter(connection=connection).exists()
    ):
        return False
    if not recheck_carried_acceptance(plant, connection, proposal):
        return False
    if not intact_identity(proposal):
        current = _successor(plant, proposal, timezone.now())
        current.outcome = LookupOutcome.MATCHED
        current.provider_plant_id = proposal.provider_plant_id
        current.settlement_plant_id = proposal.settlement_plant_id
        current.epias_name = proposal.epias_name
        current.candidates = proposal.candidates
        current.looked_up_at = proposal.looked_up_at
        if current.epias_name.strip():
            current.freeze_offer()
        current.save()
        return False
    if not acceptance_matches(plant, connection, proposal):
        proposal.clear_acceptance()
        return False
    return isinstance(
        _activate_if_available(
            plant, connection, proposal, ActedBy.system(), proposal.accepted_version
        ),
        Activated,
    )


def _recorded_restoration(
    plant: Plant, proposal: PlantCodeProposal, source: PlantCodeProposal
) -> bool:
    details = (
        AuditEvent.objects.filter(region_id=plant.region_id, action=AuditAction.REGION_TRASHED)
        .order_by("-pk")
        .values_list("details", flat=True)
        .first()
        or {}
    )
    if "interrupted_proposal_id" not in details:
        return (
            source.resolution == ProposalResolution.CONNECTED
            and not PlantCodeProposal.objects.filter(
                plant=plant, pk__gt=source.pk, pk__lt=proposal.pk
            ).exists()
        )
    if details.get("acceptance_source_id") != source.pk:
        return False
    interrupted = details["interrupted_proposal_id"]
    if interrupted is None:
        return source.resolution == ProposalResolution.CONNECTED
    if interrupted == source.pk:
        return source.resolution == ProposalResolution.SUPERSEDED
    return PlantCodeProposal.objects.filter(
        plant=plant,
        pk=interrupted,
        eic=proposal.eic,
        restored_from=source,
        resolution=ProposalResolution.SUPERSEDED,
        looked_up_at=None,
        accepted_at=None,
    ).exists()


def _accepted_settlement(source: PlantCodeProposal) -> int | None:
    return (
        source.accepted_settlement_id
        if source.accepted_realtime_id is not None
        else source.settlement_plant_id
    )


def _clear_rejected_chain_rows(plant: Plant, proposal_ids: Iterable[int]) -> None:
    ids = sorted(set(proposal_ids))
    if not ids:
        return
    for locked in (
        PlantCodeProposal.objects.select_for_update().filter(plant=plant, pk__in=ids).order_by("pk")
    ):
        if locked.accepted_at is not None:
            locked.clear_acceptance()
        else:
            locked.restored_from = None
            locked.save(update_fields=("restored_from",))


def _offending_local_rows(
    plant: Plant, start: PlantCodeProposal, visited: Iterable[int] = ()
) -> list[int]:
    rows = list(visited)
    node: PlantCodeProposal | None = start
    seen: set[int] = set()
    while node is not None and (parent_id := node.restored_from_id) is not None:
        seen.add(node.pk)
        parent = (
            None
            if parent_id in seen
            else PlantCodeProposal.objects.filter(pk=parent_id, plant=plant).first()
        )
        if parent is None:
            rows.append(node.pk)
            break
        node = parent
    return rows


def recheck_local_consent_root(
    plant: Plant,
    connection: EpiasConnection | None,
    source: PlantCodeProposal,
) -> bool:
    node = source
    visited: list[int] = []
    seen: set[int] = set()
    while not node.accepted_version:
        seen.add(node.pk)
        visited.append(node.pk)
        if (parent_id := node.restored_from_id) is None or parent_id in seen:
            _clear_rejected_chain_rows(plant, visited)
            return False
        parent = PlantCodeProposal.objects.filter(
            pk=parent_id,
            plant=plant,
            accepted_by_id=node.accepted_by_id,
            accepted_at=node.accepted_at,
            accepted_origin=node.accepted_origin,
            eic=node.eic,
            provider_plant_id=node.provider_plant_id,
            epias_name=node.epias_name,
        ).first()
        if parent is None:
            _clear_rejected_chain_rows(plant, _offending_local_rows(plant, node, visited))
            return False
        known = {
            parent.accepted_settlement_id,
            parent.offer_settlement_id,
            parent.settlement_plant_id,
            node.accepted_settlement_id,
            node.offer_settlement_id,
            node.settlement_plant_id,
        } - {None}
        known_id = next(iter(known), None)
        if (
            parent.resolution not in (ProposalResolution.CONNECTED, ProposalResolution.SUPERSEDED)
            or (parent.accepted_realtime_id is not None and not intact_identity(parent))
            or len(known) > 1
            or node.accepted_settlement_id not in (_accepted_settlement(parent), known_id)
        ):
            _clear_rejected_chain_rows(plant, _offending_local_rows(plant, parent, visited))
            return False
        node = parent
    if node.accepted_receipt_digest is None and node.resolution == ProposalResolution.SUPERSEDED:
        node = PlantCodeProposal.objects.select_for_update().get(plant=plant, pk=node.pk)
    checked = verify_root_receipt(connection, node)
    if checked.matches:
        if checked.reproduced_digest is not None:
            node.accepted_receipt_digest = checked.reproduced_digest
            node.save(update_fields=("accepted_receipt_digest",))
        return True
    _clear_rejected_chain_rows(plant, _offending_local_rows(plant, node, visited))
    return False


def _has_valid_carried_acceptance(
    plant: Plant, connection: EpiasConnection | None, proposal: PlantCodeProposal
) -> bool:
    if proposal.accepted_at is None or proposal.accepted_version:
        return True
    proof = _restoration_source(plant, connection, proposal)
    if proof is None or not intact_identity(proposal):
        return False
    source, known = proof
    return (
        proposal.accepted_by_id == source.accepted_by_id
        and proposal.accepted_at == source.accepted_at
        and proposal.accepted_origin == source.accepted_origin
        and proposal.accepted_settlement_id in (_accepted_settlement(source), known)
        and proposal.settlement_plant_id == known
    )


def recheck_carried_acceptance(
    plant: Plant, connection: EpiasConnection | None, proposal: PlantCodeProposal
) -> bool:
    if _has_valid_carried_acceptance(plant, connection, proposal):
        return True
    proposal.clear_acceptance()
    return False


def _restoration_source(
    plant: Plant, connection: EpiasConnection | None, proposal: PlantCodeProposal
) -> tuple[PlantCodeProposal, int | None] | None:
    if (source_id := proposal.restored_from_id) is None:
        return None
    source = PlantCodeProposal.objects.filter(
        pk=source_id,
        plant=plant,
        accepted_by__isnull=False,
        eic=proposal.eic,
        provider_plant_id=proposal.provider_plant_id,
        epias_name=proposal.epias_name,
    ).first()
    if source is None or source.accepted_origin == ActingRole.SYSTEM:
        return None
    if not _recorded_restoration(plant, proposal, source):
        return None
    same_meter = (
        connection is not None
        and connection.eic == proposal.eic
        and connection.provider_plant_id == proposal.provider_plant_id
    )
    if source.resolution == ProposalResolution.CONNECTED:
        if (
            connection is None
            or not same_meter
            or not is_bin_reservation(connection)
            or source.connected_revision != connection.revision
        ):
            return None
    elif source.resolution != ProposalResolution.SUPERSEDED or source.accepted_realtime_id is None:
        return None
    if source.accepted_realtime_id is not None and not intact_identity(source):
        return None
    if not recheck_local_consent_root(plant, connection, source):
        return None
    known = {
        source.accepted_settlement_id,
        source.offer_settlement_id,
        source.settlement_plant_id,
        connection.settlement_plant_id if connection is not None and same_meter else None,
        proposal.settlement_plant_id,
    } - {None}
    if len(known) > 1:
        return None
    return source, next(iter(known), None)


def _carry_restored_acceptance(
    plant: Plant,
    connection: EpiasConnection | None,
    proposal: PlantCodeProposal,
    realtime: EpiasPlant | None,
) -> None:
    if (
        realtime is None
        or proposal.accepted_at is not None
        or not isinstance(workspace_code_state(plant).proposal, FoundProposal)
    ):
        _clear_rejected_chain_rows(plant, _offending_local_rows(plant, proposal))
        return
    proof = _restoration_source(plant, connection, proposal)
    if proof is None:
        _clear_rejected_chain_rows(plant, _offending_local_rows(plant, proposal))
        return
    source, known = proof
    _retain_settlement(proposal, realtime, known)
    proposal.offer_settlement_id = proposal.settlement_plant_id
    proposal.accepted_by_id = source.accepted_by_id
    proposal.accepted_at = source.accepted_at
    proposal.accepted_origin = source.accepted_origin
    proposal.accepted_version = ""
    proposal.accepted_receipt_digest = None
    proposal.accepted_eic = source.eic
    proposal.accepted_realtime_id = source.provider_plant_id
    proposal.accepted_registered_name = source.epias_name
    proposal.accepted_settlement_id = _accepted_settlement(source)
    proposal.save(
        update_fields=(
            *ACCEPTANCE_FIELDS,
            "offer_settlement_id",
            "settlement_plant_id",
            "candidates",
        )
    )


def _retain_settlement(
    proposal: PlantCodeProposal, realtime: EpiasPlant, known: int | None
) -> None:
    if known is not None and proposal.settlement_plant_id is None:
        # Only a carried ID makes the effective offer differ from the directory result.
        proposal.candidates = DirectoryMatches((realtime,)).candidates()
        proposal.settlement_plant_id = known


def _successor(plant: Plant, proposal: PlantCodeProposal, now: datetime) -> PlantCodeProposal:
    return _replace_open_proposal(
        plant,
        proposal,
        proposal.eic,
        now,
        proposed_by_id=proposal.proposed_by_id,
        proposed_at=proposal.proposed_at,
        origin=proposal.origin,
        manual_only=proposal.manual_only,
        requested_at=proposal.requested_at,
        realtime_edition=proposal.realtime_edition,
        settlement_edition=proposal.settlement_edition,
    )


def _row_for_result(
    plant: Plant,
    connection: EpiasConnection | None,
    proposal: PlantCodeProposal,
    realtime: EpiasPlant | None,
    settlement_id: int | None,
    now: datetime,
) -> PlantCodeProposal:
    known = None
    if (
        realtime is not None
        and connection is not None
        and connection.eic == proposal.eic
        and connection.provider_plant_id == realtime.id
    ):
        known = connection.settlement_plant_id
    if proposal.offer_realtime_id is not None:
        pins = {
            settlement_id,
            proposal.offer_settlement_id,
            proposal.accepted_settlement_id,
        }
        if connection is not None and (connection.enabled or connection.reconnect_required):
            pins.add(known)
        if (
            realtime is None
            or realtime.id != proposal.offer_realtime_id
            or realtime.name != proposal.offer_registered_name
            or len(pins - {None}) > 1
            or not intact_identity(proposal)
        ):
            proposal = _successor(plant, proposal, now)
    if realtime is not None:
        proposal.outcome = LookupOutcome.MATCHED
        proposal.provider_plant_id = realtime.id
        proposal.settlement_plant_id = settlement_id
        proposal.epias_name = realtime.name
        proposal.candidates = []
        _retain_settlement(proposal, realtime, proposal.offer_settlement_id or known)
        if realtime.name.strip():
            proposal.freeze_offer()
    return proposal


def record_proposal_result(
    plant: Plant,
    connection: EpiasConnection | None,
    proposal: PlantCodeProposal,
    matches: DirectoryMatches,
    now: datetime,
    *,
    verification: EicVerification | None = None,
) -> None:
    if verification is None:
        _record_automatic_result(plant, connection, proposal, matches, now)
        return
    if verification.action == VerificationAction.RESOLVE_CONTRADICTION:
        _record_contradiction_resolution(plant, connection, proposal, verification, matches, now)
        return
    if verification.action == VerificationAction.RECONNECT:
        _record_reconnect_verification(plant, connection, proposal, verification, matches, now)
        return
    _record_connect_verification(plant, connection, proposal, verification, matches, now)


@dataclass(frozen=True)
class AutomaticResult:
    outcome: LookupOutcome
    provider_plant_id: int | None = None
    settlement_plant_id: int | None = None
    name: str = ""
    candidates: tuple[DirectoryCandidate, ...] = ()


def automatic_result(matches: DirectoryMatches) -> AutomaticResult:
    if not matches.realtime:
        return AutomaticResult(LookupOutcome.NOT_FOUND)
    if len(matches.realtime) > 1:
        return AutomaticResult(
            LookupOutcome.AMBIGUOUS,
            candidates=tuple(DirectoryMatches(matches.realtime).candidates()),
        )
    (realtime,) = matches.realtime
    if len(matches.settlement) > 1:
        return AutomaticResult(
            LookupOutcome.AMBIGUOUS,
            realtime.id,
            name=realtime.name,
            candidates=tuple(DirectoryMatches((), matches.settlement).candidates()),
        )
    return AutomaticResult(
        LookupOutcome.MATCHED,
        realtime.id,
        matches.settlement[0].id if matches.settlement else None,
        realtime.name,
    )


def _record_automatic_result(
    plant: Plant,
    connection: EpiasConnection | None,
    proposal: PlantCodeProposal,
    matches: DirectoryMatches,
    now: datetime,
) -> None:
    first_lookup = proposal.looked_up_at is None
    match = matches.single_match()
    proposal = _row_for_result(
        plant,
        connection,
        proposal,
        match,
        matches.settlement[0].id if matches.settlement else None,
        now,
    )
    proposal.looked_up_at = now
    proposal.operator_verified = False
    if match is None:
        result = automatic_result(matches)
        proposal.outcome = result.outcome
        proposal.provider_plant_id = result.provider_plant_id
        proposal.settlement_plant_id = result.settlement_plant_id
        proposal.epias_name = result.name
        proposal.candidates = list(result.candidates)
    proposal.save(
        update_fields=(
            "looked_up_at",
            "operator_verified",
            "outcome",
            "provider_plant_id",
            "settlement_plant_id",
            "epias_name",
            "candidates",
            *OFFER_FIELDS,
        )
    )
    if first_lookup:
        _carry_restored_acceptance(plant, connection, proposal, match)
        _complete_agreed_acceptance(plant, proposal, match)


def _verification_result(
    plant: Plant,
    connection: EpiasConnection | None,
    proposal: PlantCodeProposal,
    verification: EicVerification,
    matches: DirectoryMatches,
    now: datetime,
    selected: EpiasPlant | None,
    settlement_id: int | None,
) -> None:
    verification.delete()
    match = selected
    if (
        match is None
        and verification.action == VerificationAction.CONNECT
        and proposal.offer_realtime_id is not None
    ):
        match = matches.single_match()
        settlement_id = matches.settlement[0].id if matches.settlement else None
    current = _row_for_result(plant, connection, proposal, match, settlement_id, now)
    if match is not None:
        current.looked_up_at = now
    elif verification.action == VerificationAction.RECONNECT or current.pk != proposal.pk:
        current.outcome = (
            LookupOutcome.NOT_FOUND if not matches.realtime else LookupOutcome.AMBIGUOUS
        )
        current.provider_plant_id = None
        current.settlement_plant_id = None
        current.epias_name = ""
        current.candidates = []
        current.looked_up_at = now
    if selected is None:
        current.operator_verified = False
        current.manual_error = ErrorCode.EPIAS_PLANT_IDENTITY_MISMATCH
        current.manual_candidates = matches.candidates()
    else:
        current.operator_verified = verification.action == VerificationAction.CONNECT
        current.manual_error = ""
        current.manual_candidates = []
    current.save()


def _save_verified_match(
    proposal: PlantCodeProposal,
    realtime: EpiasPlant,
    settlement_id: int | None,
    now: datetime,
    *,
    operator_verified: bool,
) -> None:
    proposal.outcome = LookupOutcome.MATCHED
    proposal.provider_plant_id = realtime.id
    proposal.settlement_plant_id = settlement_id
    proposal.epias_name = realtime.name
    proposal.looked_up_at = now
    proposal.candidates = []
    proposal.operator_verified = operator_verified
    proposal.manual_error = ""
    proposal.manual_candidates = []
    proposal.save(
        update_fields=(
            "outcome",
            "provider_plant_id",
            "settlement_plant_id",
            "epias_name",
            "looked_up_at",
            "candidates",
            "operator_verified",
            "manual_error",
            "manual_candidates",
        )
    )


def _save_mismatch(proposal: PlantCodeProposal, matches: DirectoryMatches) -> None:
    proposal.operator_verified = False
    proposal.manual_error = ErrorCode.EPIAS_PLANT_IDENTITY_MISMATCH
    proposal.manual_candidates = matches.candidates()
    proposal.save(
        update_fields=(
            "operator_verified",
            "manual_error",
            "manual_candidates",
        )
    )


def _record_contradiction_resolution(
    plant: Plant,
    connection: EpiasConnection | None,
    proposal: PlantCodeProposal,
    verification: EicVerification,
    matches: DirectoryMatches,
    now: datetime,
) -> None:
    settlement = verification.settlement_plant_id
    if (
        len(matches.realtime) != 1
        or matches.realtime[0].id != verification.provider_plant_id
        or not matches.realtime[0].name.strip()
        or tuple(row.id for row in matches.settlement)
        != (() if settlement is None else (settlement,))
    ):
        _save_mismatch(proposal, matches)
        verification.delete()
        return
    version = plant_code_state(plant).version
    _save_verified_match(proposal, matches.realtime[0], settlement, now, operator_verified=True)
    _connect_proposal(
        plant,
        connection,
        proposal,
        ActedBy(verification.operator, ActingRole.PLATFORM),
        accepted_version=version,
        resolves=verification.contradiction_id,
    )
    EpiasConnection.objects.filter(plant=plant).update(
        realtime_edition_id=proposal.realtime_edition_id,
        settlement_edition_id=proposal.settlement_edition_id,
    )


def _record_reconnect_verification(
    plant: Plant,
    connection: EpiasConnection | None,
    proposal: PlantCodeProposal,
    verification: EicVerification,
    matches: DirectoryMatches,
    now: datetime,
) -> None:
    settlement_id = matches.settlement[0].id if len(matches.settlement) == 1 else None
    valid = matches.unambiguous and verification.settlement_plant_id in (None, settlement_id)
    if not valid:
        if (
            connection is not None
            and connection.enabled
            and len(matches.realtime) == 1
            and matches.realtime[0].id == connection.provider_plant_id
            and len(matches.settlement) != 1
        ):
            meter = VerifiedMeter(
                proposal.eic, connection.provider_plant_id, None, matches.realtime[0].name
            )
            plan = plan_connection_write(
                connection,
                meter,
                prior=evidence_head(connection),
                source=MeterEvidenceSource.RECONNECT,
                candidates=tuple(c for c in matches.candidates() if c["directory"] == "settlement"),
            )
            if not isinstance(plan, NewRevisionWrite):
                _apply_connection_write(
                    plant,
                    connection,
                    meter,
                    plan,
                    ActedBy(verification.operator, ActingRole.PLATFORM),
                    source=MeterEvidenceSource.RECONNECT,
                    now=now,
                )
            connection.realtime_edition_id = proposal.realtime_edition_id
            connection.settlement_edition_id = proposal.settlement_edition_id
            connection.save(update_fields=("realtime_edition", "settlement_edition"))
        _verification_result(plant, connection, proposal, verification, matches, now, None, None)
        return
    (realtime,) = matches.realtime
    if connection is not None and connection.enabled and connection.eic == proposal.eic:
        meter = VerifiedMeter(proposal.eic, realtime.id, settlement_id, realtime.name)
        plan = plan_connection_write(
            connection, meter, prior=evidence_head(connection), source=MeterEvidenceSource.RECONNECT
        )
        if not isinstance(plan, NewRevisionWrite):
            _apply_connection_write(
                plant,
                connection,
                meter,
                plan,
                ActedBy(verification.operator, ActingRole.PLATFORM),
                source=MeterEvidenceSource.RECONNECT,
                now=now,
            )
            connection.realtime_edition_id = proposal.realtime_edition_id
            connection.settlement_edition_id = proposal.settlement_edition_id
            connection.save(update_fields=("realtime_edition", "settlement_edition"))
            _retire_proposal(proposal, ProposalResolution.SUPERSEDED, now)
            return
    _verification_result(
        plant, connection, proposal, verification, matches, now, realtime, settlement_id
    )


def _record_connect_verification(
    plant: Plant,
    connection: EpiasConnection | None,
    proposal: PlantCodeProposal,
    verification: EicVerification,
    matches: DirectoryMatches,
    now: datetime,
) -> None:
    selected = [row for row in matches.realtime if row.id == verification.provider_plant_id]
    settlement = [
        row for row in matches.settlement if verification.settlement_plant_id in (None, row.id)
    ]
    valid = (
        len(selected) == 1
        and len(settlement) <= 1
        and (verification.settlement_plant_id is None or bool(settlement))
    )
    _verification_result(
        plant,
        connection,
        proposal,
        verification,
        matches,
        now,
        selected[0] if valid else None,
        settlement[0].id if settlement else None,
    )
