from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID, uuid4

from django.db import transaction
from django.utils import timezone

from pyracast.accounts.authorization import (
    is_platform_admin,
    lock_platform_operator,
)
from pyracast.background.clock import Clock
from pyracast.background.deadlines import ACTORS, LAST_REQUEST_START
from pyracast.epias import EpiasClient, EpiasCredentialsError, EpiasError
from pyracast.metering import market_admission
from pyracast.metering.client import get_epias_client
from pyracast.metering.eic_directory import matching_plants
from pyracast.metering.market_priority import LiveDue, mark_market_served
from pyracast.metering.models import EpiasConnection, EpiasJobError
from pyracast.metering.operations import (
    lock_metering_codes,
    locked_connection,
    locked_metering_plant,
    verification_is_current,
)
from pyracast.metering.plant_code_models import (
    DirectoryCandidate,
    EicVerification,
    LookupOutcome,
    PlantCodeProposal,
    VerificationAction,
)
from pyracast.metering.plant_codes import DirectoryMatches, record_proposal_result
from pyracast.plants.models import Plant, active_plant

ACTOR = "look_up_eic"
WAIT_MINUTES = (1, 5, 15, 60, 60)
MAX_ATTEMPTS = len(WAIT_MINUTES) + 1


@dataclass(frozen=True)
class Claim:
    lookup_id: int
    token: UUID
    eic: str
    verification_id: int | None = None
    verification_action: VerificationAction | None = None
    operator_id: int | None = None
    provider_plant_id: int | None = None
    settlement_plant_id: int | None = None


def _lock_lookup(lookup_id: int) -> tuple[Plant, EpiasConnection | None, PlantCodeProposal] | None:
    reference = (
        PlantCodeProposal.objects.filter(pk=lookup_id).values_list("plant_id", "eic").first()
    )
    if reference is None or (plant := locked_metering_plant(reference[0])) is None:
        return None
    lock_metering_codes(plant, reference[1])
    connection = locked_connection(plant)
    proposal = (
        PlantCodeProposal.objects.open()
        .select_for_update(of=("self",))
        .filter(pk=lookup_id)
        .first()
    )
    return (plant, connection, proposal) if proposal is not None else None


def _operator_for(lookup_id: int) -> tuple[int, int] | None:
    return (
        EicVerification.objects.filter(lookup_id=lookup_id).values_list("pk", "operator_id").first()
    )


@transaction.atomic
def _claim(lookup_id: int, now: datetime, extra_live_due: LiveDue | None = None) -> Claim | None:
    if not market_admission.may_claim(
        ACTOR, lookup_id, now, require_reservation=True, extra_live_due=extra_live_due
    ):
        return None
    assigned = _operator_for(lookup_id)
    operator = lock_platform_operator(assigned[1]) if assigned is not None else None
    target = _lock_lookup(lookup_id)
    if target is None:
        return None
    plant, connection, proposal = target
    intent = EicVerification.objects.select_for_update().filter(lookup=proposal).first()
    if intent is not None:
        if assigned != (intent.pk, intent.operator_id):
            return None
        if operator is None or not verification_is_current(intent, proposal, plant, connection):
            intent.delete()
            return None
    elif assigned is not None or not _automatic_current(proposal):
        return None

    work = intent if intent is not None else proposal
    if work.available_at > now or (
        work.lease_expires_at is not None and work.lease_expires_at > now
    ):
        return None
    if work.attempts >= MAX_ATTEMPTS:
        _record_failure(work, proposal, now)
        return None
    token = uuid4()
    expires_at = now + ACTORS[ACTOR].lease
    work.attempts += 1
    work.lease_token, work.lease_expires_at = token, expires_at
    work.save(update_fields=("attempts", "lease_token", "lease_expires_at"))
    market_admission.grant(ACTOR, lookup_id, token, expires_at)
    mark_market_served(ACTOR, lookup_id, 3, now)
    if intent is None:
        return Claim(lookup_id, token, proposal.eic)
    return Claim(
        lookup_id,
        token,
        intent.expected_eic,
        intent.pk,
        VerificationAction(intent.action),
        intent.operator_id,
        intent.provider_plant_id,
        intent.settlement_plant_id,
    )


def _automatic_current(proposal: PlantCodeProposal) -> bool:
    return (
        not proposal.manual_only
        and proposal.retired_at is None
        and proposal.outcome == LookupOutcome.PENDING
    )


def _request_is_current(claim: Claim) -> bool:
    proposal = (
        PlantCodeProposal.objects.open()
        .select_related("plant__current_configuration", "plant__submission")
        .filter(active_plant("plant__"), pk=claim.lookup_id)
        .first()
    )
    if proposal is None:
        return False
    if claim.verification_id is None:
        return (
            proposal.lease_token == claim.token
            and _automatic_current(proposal)
            and not EicVerification.objects.filter(lookup=proposal).exists()
        )
    intent = (
        EicVerification.objects.select_related("operator")
        .filter(
            pk=claim.verification_id,
            lookup=proposal,
            lease_token=claim.token,
        )
        .first()
    )
    if intent is None or not is_platform_admin(intent.operator):
        return False
    connection = EpiasConnection.objects.filter(plant=proposal.plant).first()
    return verification_is_current(intent, proposal, proposal.plant, connection)


def _read_directories(client: EpiasClient, claim: Claim, deadline: float) -> DirectoryMatches:
    realtime = matching_plants(client.list_plants(deadline=deadline), claim.eic)
    if claim.verification_action == VerificationAction.CONNECT:
        check_settlement = sum(plant.id == claim.provider_plant_id for plant in realtime) == 1
    else:
        check_settlement = len(realtime) == 1
    if not check_settlement:
        return DirectoryMatches(realtime)
    return DirectoryMatches(
        realtime, matching_plants(client.list_settlement_plants(deadline=deadline), claim.eic)
    )


def run_eic_lookup(
    lookup_id: int, *, client: EpiasClient | None = None, extra_live_due: LiveDue | None = None
) -> None:
    clock = Clock(timezone.now())
    claim = _claim(lookup_id, clock.entered, extra_live_due)
    if claim is None:
        return
    matches = None
    error = None
    try:
        with market_admission.request_scope(claim.token, clock, lambda: _request_is_current(claim)):
            provider = client if client is not None else get_epias_client()
            matches = _read_directories(
                provider, claim, clock.started + LAST_REQUEST_START.total_seconds()
            )
    except EpiasError as refusal:
        error = refusal
    except Exception as failure:
        _finish(claim, clock, None, failure)
        raise
    _finish(claim, clock, matches, error)


@transaction.atomic
def _finish(
    claim: Claim, clock: Clock, matches: DirectoryMatches | None, error: Exception | None
) -> None:
    now = timezone.now()
    if not market_admission.owns_permit(
        claim.token, clock.now()
    ) or not market_admission.finish_permit(claim.token, now, error):
        return
    operator = lock_platform_operator(claim.operator_id) if claim.operator_id is not None else None
    target = _lock_lookup(claim.lookup_id)
    if target is None:
        return
    plant, connection, proposal = target
    if claim.verification_id is None:
        if not _lease_current(proposal, claim.token, clock) or not _automatic_current(proposal):
            return
        if EicVerification.objects.filter(lookup=proposal).exists():
            _clear_lease(proposal)
            return
        if matches is not None:
            record_proposal_result(plant, connection, proposal, matches, now)
        else:
            _refused(proposal, proposal, now, error)
        return
    intent = (
        EicVerification.objects.select_for_update()
        .filter(
            pk=claim.verification_id,
            lookup=proposal,
            lease_token=claim.token,
        )
        .first()
    )
    if intent is None:
        return
    if (
        operator is None
        or intent.operator_id != operator.pk
        or not verification_is_current(intent, proposal, plant, connection)
    ):
        intent.delete()
        return
    if not _lease_current(intent, claim.token, clock):
        return
    if matches is None:
        _refused(intent, proposal, now, error)
        return
    record_proposal_result(plant, connection, proposal, matches, now, verification=intent)


def _lease_current(work: PlantCodeProposal | EicVerification, token: UUID, clock: Clock) -> bool:
    return (
        work.lease_token == token
        and work.lease_expires_at is not None
        and work.lease_expires_at > max(clock.now(), timezone.now())
    )


def _clear_lease(work: PlantCodeProposal | EicVerification) -> None:
    work.lease_token = work.lease_expires_at = None
    work.save(update_fields=("lease_token", "lease_expires_at"))


def _complete_verification(
    proposal: PlantCodeProposal,
    intent: EicVerification,
    error: str,
    candidates: list[DirectoryCandidate],
) -> None:
    proposal.manual_error = error
    proposal.manual_candidates = candidates
    proposal.manual_last_call = intent.last_call if error else ""
    proposal.manual_last_call_status = intent.last_call_status if error else ""
    proposal.operator_verified = False
    update_fields = [
        "manual_error",
        "manual_candidates",
        "manual_last_call",
        "manual_last_call_status",
        "operator_verified",
    ]
    if error and proposal.accepted_at is not None:
        proposal.accepted_by = None
        proposal.accepted_at = None
        proposal.accepted_origin = ""
        proposal.accepted_version = ""
        update_fields.extend(("accepted_by", "accepted_at", "accepted_origin", "accepted_version"))
    proposal.save(update_fields=tuple(update_fields))
    intent.delete()


def _refused(
    work: PlantCodeProposal | EicVerification,
    proposal: PlantCodeProposal,
    now: datetime,
    error: Exception | None,
) -> None:
    if isinstance(error, EpiasError) and str(error) == "market_request_cancelled":
        work.attempts -= 1
        work.save(update_fields=("attempts",))
        _clear_lease(work)
        return
    call, status = market_admission.refused_call(error)
    if call:
        work.last_call, work.last_call_status = call, status
    cooldown, rate_limited = market_admission.provider_cooldown(now, error)
    if rate_limited or isinstance(error, EpiasCredentialsError):
        work.attempts -= 1
        work.available_at = cooldown or now
    elif isinstance(error, EpiasError) and error.retryable and work.attempts < MAX_ATTEMPTS:
        delay = now + timedelta(minutes=WAIT_MINUTES[work.attempts - 1])
        work.available_at = cooldown or delay
    else:
        _record_failure(work, proposal, now)
        return
    work.lease_token = work.lease_expires_at = None
    work.save(
        update_fields=(
            "attempts",
            "available_at",
            "lease_token",
            "lease_expires_at",
            "last_call",
            "last_call_status",
        )
    )


def _record_failure(
    work: PlantCodeProposal | EicVerification, proposal: PlantCodeProposal, now: datetime
) -> None:
    if isinstance(work, EicVerification):
        _complete_verification(proposal, work, EpiasJobError.PROVIDER_FAILURE, [])
    else:
        work.outcome = LookupOutcome.FAILED
        work.looked_up_at = now
        work.lease_token = work.lease_expires_at = None
        work.operator_verified = False
        update_fields = [
            "outcome",
            "looked_up_at",
            "lease_token",
            "lease_expires_at",
            "operator_verified",
            "last_call",
            "last_call_status",
        ]
        if work.accepted_at is not None:
            work.accepted_by = None
            work.accepted_at = None
            work.accepted_origin = ""
            work.accepted_version = ""
            update_fields.extend(
                ("accepted_by", "accepted_at", "accepted_origin", "accepted_version")
            )
        work.save(update_fields=tuple(update_fields))
