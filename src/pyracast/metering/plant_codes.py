from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, NoReturn

from django.db import IntegrityError, transaction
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
from pyracast.db import violated_constraint
from pyracast.eic import AcceptedEic, EicRefusal, check_eic, check_eic_format, normalize_eic
from pyracast.epias import EpiasPlant
from pyracast.errors import DomainError, ErrorCode, ForbiddenError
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
    allows_manual_selection,
    code_review,
    is_bin_reservation,
    is_hidden_operator_check,
    is_operator_hold,
    is_released_connection,
    other_code_holder,
    plant_code_state,
    stopped_by_pyracast,
    workspace_code_state,
)
from pyracast.metering.meter_periods import unresolved_contradictions
from pyracast.metering.models import EpiasCollectionJob, EpiasConnection, MeterEvidenceSource
from pyracast.metering.operations import (
    NewRevisionWrite,
    VerifiedMeter,
    _apply_connection_write,
    _retire_proposal,
    evidence_head,
    lock_metering_codes,
    locked_connection,
    locked_metering_plant,
    locked_open_proposal,
    metering_configuration_is_current,
    plan_connection_write,
    planned_run,
)
from pyracast.metering.plant_code_models import (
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
from pyracast.regions.models import Region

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
    "record_proposal_result",
    "remove_code",
    "require_acceptable_new_code",
    "require_eic_format",
    "stopped_by_pyracast",
    "withdraw_proposal",
    "workspace_code_state",
]

CONTACT_EMAIL = "info@pyracast.app"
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
                if own_connection_code and normalized == own_connection_code:
                    return normalized, False
                if confirmed_as_registered and allow_confirmation:
                    return normalized, True
                _refuse(field, EIC_MISTYPED)
            _refuse(field, EIC_REFUSALS[refused.reason])


def _require_expected_version(expected_version: str) -> str:
    if not expected_version or not expected_version.strip():
        raise DomainError(ErrorCode.INVALID_REQUEST, field="expected_version")
    return expected_version


def _state_for(access: WorkspaceAccess, plant: Plant) -> PlantCodeState:
    if isinstance(access, Platform):
        return plant_code_state(plant)
    return workspace_code_state(plant)


def _lock_plant_target(
    access: WorkspaceAccess,
    tenant_id: int,
    region_id: int,
    plant_id: int,
) -> Plant:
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


def propose_code(
    access: WorkspaceAccess,
    tenant_id: int,
    region_id: int,
    plant_id: int,
    code: str,
    expected_version: str = "",
    *,
    confirmed_as_registered: bool = False,
    from_creation: bool = False,
    field: str = "code",
) -> PlantCodeState:
    version = "" if from_creation else _require_expected_version(expected_version)
    normalized = normalize_eic(code)
    if not normalized:
        _refuse(field, EIC_REFUSALS[EicRefusal.LENGTH])
    is_platform = isinstance(access, Platform)
    if confirmed_as_registered and not is_platform:
        raise ForbiddenError(ErrorCode.PLATFORM_ADMIN_REQUIRED)
    with transaction.atomic():
        plant = _lock_plant_target(access, tenant_id, region_id, plant_id)
        existing_connection = EpiasConnection.objects.filter(plant=plant).first()
        own_code = existing_connection.eic if existing_connection is not None else ""
        canonical, used_confirmation = require_acceptable_new_code(
            code,
            own_connection_code=own_code,
            confirmed_as_registered=confirmed_as_registered,
            allow_confirmation=is_platform,
            field=field,
        )
        # Outside plant creation, platform console proposals confirm a mistyped-looking code only.
        if is_platform and not from_creation and not used_confirmation:
            raise ForbiddenError(ErrorCode.PERMISSION_DENIED)
        if not is_platform and stopped_by_pyracast(existing_connection, canonical):
            _refuse(field, STOPPED_BY_PYRACAST_MESSAGE % {"contact": CONTACT_EMAIL})
        if is_platform:
            lock_metering_codes(plant, canonical)
        connection = locked_connection(plant)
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
        if open_proposal is not None:
            _retire_proposal(open_proposal, ProposalResolution.REPLACED, now)
        created = PlantCodeProposal.objects.create(
            plant=plant,
            eic=canonical,
            proposed_by=by.person,
            proposed_at=now,
            origin=by.role,
            available_at=now,
        )
        record_plant_event(
            plant_id=plant.pk,
            actor=by.person,
            action=PlantEventAction.PLANT_CODE_PROPOSED,
            details={
                "proposal_id": created.pk,
                "code": canonical,
                "origin": by.role.value,
                "eic_confirmed_as_registered": used_confirmation,
            },
        )
        record_support_change(access)
        return _state_for(access, plant)


def propose_restored_code(
    plant: Plant,
    code: str,
    *,
    by: ActedBy,
    restored_from: PlantCodeProposal | None,
) -> PlantCodeProposal:
    lock_metering_codes(plant, code)
    connection = locked_connection(plant)
    own_code = connection.eic if connection is not None else ""
    canonical, _ = require_acceptable_new_code(code, own_connection_code=own_code, field="code")
    open_proposal = locked_open_proposal(plant)
    now = timezone.now()
    if open_proposal is not None:
        _retire_proposal(open_proposal, ProposalResolution.REPLACED, now)
    created = PlantCodeProposal.objects.create(
        plant=plant,
        eic=canonical,
        proposed_by=by.person,
        proposed_at=now,
        origin=by.role,
        restored_from=restored_from,
        available_at=now,
    )
    record_plant_event(
        plant_id=plant.pk,
        actor=by.person,
        action=PlantEventAction.PLANT_CODE_PROPOSED,
        details={
            "proposal_id": created.pk,
            "code": canonical,
            "origin": by.role.value,
            "eic_confirmed_as_registered": False,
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
    version = _require_expected_version(expected_version)
    if isinstance(access, Platform):
        raise ForbiddenError(ErrorCode.PERMISSION_DENIED)
    with transaction.atomic():
        plant = _lock_plant_target(access, tenant_id, region_id, plant_id)
        reservation = EpiasConnection.objects.filter(plant=plant).first()
        if reservation is not None and is_bin_reservation(reservation):
            PlantCodeProposal.lock_codes(reservation.eic)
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
    version = _require_expected_version(expected_version)
    is_platform = isinstance(access, Platform)
    with transaction.atomic():
        plant = _lock_plant_target(access, tenant_id, region_id, plant_id)
        if is_platform:
            lock_metering_codes(plant)
        connection = locked_connection(plant)
        target = (
            PlantCodeProposal.objects.select_for_update(of=("self",))
            .select_related("verification")
            .filter(pk=proposal_id, plant=plant)
            .first()
        )
        if target is None or (not is_platform and is_hidden_operator_check(connection, target)):
            raise PlantCodeProposal.DoesNotExist
        state = _state_for(access, plant)
        if (
            target.resolution == ProposalResolution.CONNECTED
            and target.accepted_version == version
            and connection is not None
            and connection.enabled
            and connection.revision == target.connected_revision
        ):
            return state
        if (
            not is_platform
            and target.retired_at is None
            and target.accepted_at is not None
            and state.proposal.state == "accepted"
            and target.accepted_version == version
            and workspace_code_state(plant, as_unaccepted=True).version == version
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
            if not _activate_if_available(plant, connection, target, by, version):
                raise DomainError(ErrorCode.EIC_CONNECTED_ELSEWHERE)
        else:
            if state.proposal.state != "found":
                raise StalePlantCodeError(state)
            _record_acceptance(target, by, timezone.now(), version)
            target.save(
                update_fields=("accepted_by", "accepted_at", "accepted_origin", "accepted_version")
            )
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
    version = _require_expected_version(expected_version)
    canonical = normalize_eic(code)
    if not canonical:
        _refuse("code", EIC_REFUSALS[EicRefusal.LENGTH])
    is_platform = isinstance(access, Platform)
    with transaction.atomic():
        plant = _lock_plant_target(access, tenant_id, region_id, plant_id)
        lock_metering_codes(plant)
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
    proposal: PlantCodeProposal, by: ActedBy, now: datetime, accepted_version: str
) -> None:
    proposal.accepted_by = by.person
    proposal.accepted_at = now
    proposal.accepted_origin = by.role
    proposal.accepted_version = accepted_version


def _activate_if_available(
    plant: Plant,
    connection: EpiasConnection | None,
    proposal: PlantCodeProposal,
    by: ActedBy,
    version: str,
) -> bool:
    if other_code_holder(plant, proposal.eic) is not None:
        return False
    try:
        with transaction.atomic():
            _connect_proposal(plant, connection, proposal, by, accepted_version=version)
    except IntegrityError as error:
        if violated_constraint(error) != "epiasconnection_held_code_uniq":
            raise
        return False
    return True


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
    meter = VerifiedMeter(
        proposal.eic,
        proposal.provider_plant_id,
        proposal.settlement_plant_id,
        proposal.epias_name,
    )
    source = (
        MeterEvidenceSource.CONTRADICTION_RESOLUTION if resolves else MeterEvidenceSource.ACTIVATION
    )
    plan = plan_connection_write(
        connection, meter, prior=evidence_head(connection), source=source, resolves=resolves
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
    if proposal.accepted_at is None:
        _record_acceptance(proposal, by, now, accepted_version)
    proposal.retired_at = now
    proposal.resolution = ProposalResolution.CONNECTED
    proposal.connected_revision = plan.revision
    proposal.lease_token = None
    proposal.lease_expires_at = None
    proposal.save(
        update_fields=(
            "accepted_by",
            "accepted_at",
            "accepted_origin",
            "accepted_version",
            "retired_at",
            "resolution",
            "connected_revision",
            "lease_token",
            "lease_expires_at",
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
    entry = (
        PlantCodeProposal.objects.open()
        .filter(pk=proposal_id, accepted_at__isnull=False)
        .values("plant_id", "eic")
        .first()
    )
    if entry is None:
        return False
    plant = locked_metering_plant(entry["plant_id"])
    if plant is None:
        return False
    if plant_edit_block(plant.region) is not None or not metering_configuration_is_current(plant):
        return False
    lock_metering_codes(plant, entry["eic"])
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
        connection is not None
        and connection.eic == proposal.eic
        and not is_released_connection(connection)
        and unresolved_contradictions().filter(connection=connection).exists()
    ):
        return False
    unaccepted = workspace_code_state(plant, as_unaccepted=True)
    if unaccepted.proposal.state != "found" or unaccepted.version != proposal.accepted_version:
        proposal.clear_acceptance()
        return False
    return _activate_if_available(
        plant, connection, proposal, ActedBy.system(), proposal.accepted_version
    )


def _carry_restored_acceptance(
    plant: Plant,
    connection: EpiasConnection | None,
    proposal: PlantCodeProposal,
    current: PlantCodeState,
) -> None:
    if (
        proposal.restored_from_id is None
        or proposal.accepted_at is not None
        or current.proposal.state != "found"
    ):
        return
    source = PlantCodeProposal.objects.filter(pk=proposal.restored_from_id, plant=plant).first()
    if (
        source is None
        or source.accepted_by_id is None
        or source.accepted_at is None
        or not source.accepted_origin
        or source.eic != proposal.eic
        or source.epias_name != proposal.epias_name
        or source.provider_plant_id != proposal.provider_plant_id
    ):
        return
    known_settlement = source.settlement_plant_id or (
        connection.settlement_plant_id
        if connection is not None
        and connection.eic == proposal.eic
        and connection.provider_plant_id == proposal.provider_plant_id
        else None
    )
    if known_settlement is not None and proposal.settlement_plant_id not in (
        None,
        known_settlement,
    ):
        return
    proposal.accepted_by_id = source.accepted_by_id
    proposal.accepted_at = source.accepted_at
    proposal.accepted_origin = source.accepted_origin
    proposal.accepted_version = current.version
    proposal.save(
        update_fields=("accepted_by", "accepted_at", "accepted_origin", "accepted_version")
    )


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
    _record_connect_verification(plant, proposal, verification, matches, now)


def _record_automatic_result(
    plant: Plant,
    connection: EpiasConnection | None,
    proposal: PlantCodeProposal,
    matches: DirectoryMatches,
    now: datetime,
) -> None:
    first_lookup = proposal.looked_up_at is None
    was_accepted = proposal.accepted_at is not None
    proposal.looked_up_at = now
    proposal.lease_token = None
    proposal.lease_expires_at = None
    proposal.last_call = ""
    proposal.last_call_status = ""
    proposal.operator_verified = False
    if not matches.realtime:
        proposal.outcome = LookupOutcome.NOT_FOUND
        proposal.provider_plant_id = None
        proposal.settlement_plant_id = None
        proposal.epias_name = ""
        proposal.candidates = []
    elif len(matches.realtime) > 1:
        proposal.outcome = LookupOutcome.AMBIGUOUS
        proposal.provider_plant_id = None
        proposal.settlement_plant_id = None
        proposal.epias_name = ""
        proposal.candidates = [
            candidate for candidate in matches.candidates() if candidate["directory"] == "realtime"
        ]
    elif len(matches.settlement) > 1:
        (realtime,) = matches.realtime
        proposal.outcome = LookupOutcome.AMBIGUOUS
        proposal.provider_plant_id = realtime.id
        proposal.settlement_plant_id = None
        proposal.epias_name = realtime.name
        proposal.candidates = [
            candidate
            for candidate in matches.candidates()
            if candidate["directory"] == "settlement"
        ]
    else:
        (realtime,) = matches.realtime
        proposal.outcome = LookupOutcome.MATCHED
        proposal.provider_plant_id = realtime.id
        proposal.settlement_plant_id = matches.settlement[0].id if matches.settlement else None
        proposal.epias_name = realtime.name
        proposal.candidates = []
    proposal.save(
        update_fields=(
            "looked_up_at",
            "lease_token",
            "lease_expires_at",
            "last_call",
            "last_call_status",
            "operator_verified",
            "outcome",
            "provider_plant_id",
            "settlement_plant_id",
            "epias_name",
            "candidates",
        )
    )
    if was_accepted:
        if workspace_code_state(plant, as_unaccepted=True).version != proposal.accepted_version:
            proposal.clear_acceptance()
    elif first_lookup and proposal.restored_from_id is not None:
        current = workspace_code_state(plant, as_unaccepted=True)
        _carry_restored_acceptance(plant, connection, proposal, current)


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
    proposal.manual_last_call = ""
    proposal.manual_last_call_status = ""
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
            "manual_last_call",
            "manual_last_call_status",
        )
    )


def _save_mismatch(
    proposal: PlantCodeProposal, verification: EicVerification, matches: DirectoryMatches
) -> None:
    proposal.operator_verified = False
    proposal.manual_error = ErrorCode.EPIAS_PLANT_IDENTITY_MISMATCH
    proposal.manual_candidates = matches.candidates()
    proposal.manual_last_call = verification.last_call
    proposal.manual_last_call_status = verification.last_call_status
    proposal.save(
        update_fields=(
            "operator_verified",
            "manual_error",
            "manual_candidates",
            "manual_last_call",
            "manual_last_call_status",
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
        _save_mismatch(proposal, verification, matches)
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


def _record_reconnect_verification(
    plant: Plant,
    connection: EpiasConnection | None,
    proposal: PlantCodeProposal,
    verification: EicVerification,
    matches: DirectoryMatches,
    now: datetime,
) -> None:
    if verification.settlement_plant_id is not None:
        settlement = [
            row for row in matches.settlement if row.id == verification.settlement_plant_id
        ]
        valid = len(matches.realtime) == 1 and len(settlement) == 1
    else:
        settlement = list(matches.settlement)
        valid = len(matches.realtime) == 1 and len(settlement) <= 1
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
            _apply_connection_write(
                plant,
                connection,
                meter,
                plan,
                ActedBy(verification.operator, ActingRole.PLATFORM),
                source=MeterEvidenceSource.RECONNECT,
                now=now,
            )
        proposal.outcome = (
            LookupOutcome.NOT_FOUND if not matches.realtime else LookupOutcome.AMBIGUOUS
        )
        proposal.provider_plant_id = None
        proposal.settlement_plant_id = None
        proposal.epias_name = ""
        proposal.candidates = []
        proposal.operator_verified = False
        proposal.looked_up_at = now
        proposal.manual_error = ErrorCode.EPIAS_PLANT_IDENTITY_MISMATCH
        proposal.manual_candidates = matches.candidates()
        proposal.manual_last_call = verification.last_call
        proposal.manual_last_call_status = verification.last_call_status
        proposal.save(
            update_fields=(
                "outcome",
                "provider_plant_id",
                "settlement_plant_id",
                "epias_name",
                "candidates",
                "operator_verified",
                "looked_up_at",
                "manual_error",
                "manual_candidates",
                "manual_last_call",
                "manual_last_call_status",
            )
        )
        proposal.clear_acceptance()
        verification.delete()
        return
    (realtime,) = matches.realtime
    settlement_id = settlement[0].id if settlement else None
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
            _retire_proposal(proposal, ProposalResolution.SUPERSEDED, now)
            return
    _save_verified_match(proposal, realtime, settlement_id, now, operator_verified=False)
    verification.delete()
    proposal.clear_acceptance()


def _record_connect_verification(
    plant: Plant,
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
    if valid:
        (realtime,) = selected
        _save_verified_match(
            proposal,
            realtime,
            settlement[0].id if settlement else None,
            now,
            operator_verified=True,
        )
    else:
        _save_mismatch(proposal, verification, matches)
    verification.delete()
    proposal.clear_acceptance()
