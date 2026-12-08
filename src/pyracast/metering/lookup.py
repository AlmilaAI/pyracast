from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID, uuid4

from django.contrib.auth.models import User
from django.db import transaction
from django.db.models import Case, F, Q, QuerySet, When
from django.utils import timezone

from pyracast.accounts.acting import ActingRole
from pyracast.accounts.authorization import (
    ActedBy,
    is_platform_admin,
    lock_platform_operator,
)
from pyracast.background.clock import Clock
from pyracast.background.deadlines import ACTORS, LAST_REQUEST_START, PUBLISH_BATCH
from pyracast.epias import EpiasClient, EpiasCredentialsError, EpiasError, EpiasPlant
from pyracast.errors import DomainError, ErrorCode
from pyracast.metering import market_admission
from pyracast.metering.client import get_epias_client
from pyracast.metering.eic_directory import matching_plants
from pyracast.metering.lookup_models import (
    DirectoryCandidate,
    EicLookup,
    EicVerification,
    LookupOutcome,
)
from pyracast.metering.models import EpiasConnection, EpiasJobError
from pyracast.metering.operations import (
    VerifiedMeter,
    _apply_verified_connection,
    declaration_eic,
    lock_metering_codes,
    locked_connection,
    locked_metering_plant,
    verification_is_current,
)
from pyracast.plants.models import Plant, active_plant

ACTOR = "look_up_eic"
WAIT_MINUTES = (1, 5, 15, 60, 60)
MAX_ATTEMPTS = len(WAIT_MINUTES) + 1
UNRESOLVED_OUTCOMES = (LookupOutcome.FAILED, LookupOutcome.NOT_FOUND, LookupOutcome.AMBIGUOUS)


def unresolved_plant_codes(lookups: QuerySet[EicLookup]) -> QuerySet[EicLookup]:
    return lookups.filter(verification__isnull=True).filter(
        Q(outcome__in=UNRESOLVED_OUTCOMES) | ~Q(manual_error="")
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


@dataclass(frozen=True)
class Claim:
    lookup_id: int
    token: UUID
    eic: str
    verification_id: int | None = None
    operator_id: int | None = None
    provider_plant_id: int | None = None
    settlement_plant_id: int | None = None


def current_eic_lookup(plant: Plant) -> EicLookup | None:
    return (
        EicLookup.objects.select_related("verification")
        .filter(
            plant=plant,
            parameters_revision=plant.parameters_revision,
            retired_at__isnull=True,
        )
        .first()
    )


def seed_eic_lookups() -> None:
    applicable_submission = Q(submission__isnull=False) & (
        Q(submission__base_configuration_id=F("current_configuration_id"))
        | Q(submission__base_configuration_id__isnull=True, current_configuration_id__isnull=True)
    )
    plants = (
        Plant.objects.active()
        .alias(
            declared_eic=Case(
                When(applicable_submission, then=F("submission__eic")),
                default=F("current_configuration__eic"),
            )
        )
        .filter(declared_eic__gt="")
        .exclude(eiclookup__parameters_revision=F("parameters_revision"))
    )
    for plant_id in plants.order_by("pk").values_list("pk", flat=True)[:PUBLISH_BATCH]:
        _seed_plant(plant_id)


@transaction.atomic
def _seed_plant(plant_id: int) -> None:
    plant = locked_metering_plant(plant_id)
    if plant is not None and (eic := declaration_eic(plant)):
        lock_metering_codes(plant, eic)
        EicLookup.objects.get_or_create(
            plant=plant,
            parameters_revision=plant.parameters_revision,
            defaults={"eic": eic, "available_at": timezone.now()},
        )


def _lock_lookup(lookup_id: int) -> tuple[Plant, EpiasConnection | None, EicLookup] | None:
    reference = EicLookup.objects.filter(pk=lookup_id).values_list("plant_id", "eic").first()
    if reference is None or (plant := locked_metering_plant(reference[0])) is None:
        return None
    lock_metering_codes(plant, reference[1], declaration_eic(plant))
    connection = locked_connection(plant)
    lookup = (
        EicLookup.objects.select_for_update()
        .filter(
            pk=lookup_id,
            retired_at__isnull=True,
            parameters_revision=plant.parameters_revision,
        )
        .first()
    )
    return (plant, connection, lookup) if lookup is not None else None


def _operator_for(lookup_id: int) -> tuple[int, int] | None:
    return (
        EicVerification.objects.filter(lookup_id=lookup_id).values_list("pk", "operator_id").first()
    )


@transaction.atomic
def _claim(lookup_id: int, now: datetime) -> Claim | None:
    if not market_admission.may_claim(ACTOR, lookup_id, now, require_reservation=True):
        return None
    assigned = _operator_for(lookup_id)
    operator = lock_platform_operator(assigned[1]) if assigned is not None else None
    target = _lock_lookup(lookup_id)
    if target is None:
        return None
    plant, connection, lookup = target
    intent = EicVerification.objects.select_for_update().filter(lookup=lookup).first()
    if intent is not None:
        if assigned != (intent.pk, intent.operator_id):
            return None
        if operator is None or not verification_is_current(intent, lookup, plant, connection):
            intent.delete()
            return None
    elif assigned is not None or not _automatic_current(lookup, plant):
        return None

    work = intent if intent is not None else lookup
    if work.available_at > now or (
        work.lease_expires_at is not None and work.lease_expires_at > now
    ):
        return None
    if work.attempts >= MAX_ATTEMPTS:
        _record_failure(work, lookup, now)
        return None
    token = uuid4()
    expires_at = now + ACTORS[ACTOR].lease
    work.attempts += 1
    work.lease_token, work.lease_expires_at = token, expires_at
    work.save(update_fields=("attempts", "lease_token", "lease_expires_at"))
    market_admission.grant(ACTOR, lookup_id, token, expires_at)
    if intent is None:
        return Claim(lookup_id, token, lookup.eic)
    return Claim(
        lookup_id,
        token,
        intent.expected_eic,
        intent.pk,
        intent.operator_id,
        intent.provider_plant_id,
        intent.settlement_plant_id,
    )


def _automatic_current(lookup: EicLookup, plant: Plant) -> bool:
    return (
        not lookup.manual_only
        and lookup.outcome == LookupOutcome.PENDING
        and lookup.eic == declaration_eic(plant)
    )


def _request_is_current(claim: Claim) -> bool:
    lookup = (
        EicLookup.objects.select_related("plant__current_configuration", "plant__submission")
        .filter(
            active_plant("plant__"),
            pk=claim.lookup_id,
            retired_at__isnull=True,
            parameters_revision=F("plant__parameters_revision"),
        )
        .first()
    )
    if lookup is None:
        return False
    if claim.verification_id is None:
        return (
            lookup.lease_token == claim.token
            and _automatic_current(lookup, lookup.plant)
            and not EicVerification.objects.filter(lookup=lookup).exists()
        )
    intent = (
        EicVerification.objects.select_related("operator")
        .filter(
            pk=claim.verification_id,
            lookup=lookup,
            lease_token=claim.token,
        )
        .first()
    )
    if intent is None or not is_platform_admin(intent.operator):
        return False
    connection = EpiasConnection.objects.filter(plant=lookup.plant).first()
    return verification_is_current(intent, lookup, lookup.plant, connection)


def _read_directories(client: EpiasClient, claim: Claim, deadline: float) -> DirectoryMatches:
    realtime = matching_plants(client.list_plants(deadline=deadline), claim.eic)
    if claim.provider_plant_id is None:
        check_settlement = len(realtime) == 1
    else:
        check_settlement = sum(plant.id == claim.provider_plant_id for plant in realtime) == 1
    if not check_settlement:
        return DirectoryMatches(realtime)
    return DirectoryMatches(
        realtime, matching_plants(client.list_settlement_plants(deadline=deadline), claim.eic)
    )


def run_eic_lookup(lookup_id: int, *, client: EpiasClient | None = None) -> None:
    clock = Clock(timezone.now())
    claim = _claim(lookup_id, clock.entered)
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
    plant, connection, lookup = target
    if claim.verification_id is None:
        if not _lease_current(lookup, claim.token, clock) or not _automatic_current(lookup, plant):
            return
        if EicVerification.objects.filter(lookup=lookup).exists():
            _clear_lease(lookup)
            return
        if matches is not None:
            _record_automatic_match(lookup, matches, now)
        else:
            _refused(lookup, lookup, now, error)
        return
    intent = (
        EicVerification.objects.select_for_update()
        .filter(
            pk=claim.verification_id,
            lookup=lookup,
            lease_token=claim.token,
        )
        .first()
    )
    if intent is None:
        return
    if (
        operator is None
        or intent.operator_id != operator.pk
        or not verification_is_current(intent, lookup, plant, connection)
    ):
        intent.delete()
        return
    if not _lease_current(intent, claim.token, clock):
        return
    if matches is None:
        _refused(intent, lookup, now, error)
        return
    _record_verification(plant, connection, lookup, intent, operator, matches)


def _lease_current(work: EicLookup | EicVerification, token: UUID, clock: Clock) -> bool:
    return (
        work.lease_token == token
        and work.lease_expires_at is not None
        and work.lease_expires_at > max(clock.now(), timezone.now())
    )


def _clear_lease(work: EicLookup | EicVerification) -> None:
    work.lease_token = work.lease_expires_at = None
    work.save(update_fields=("lease_token", "lease_expires_at"))


def _record_automatic_match(lookup: EicLookup, matches: DirectoryMatches, now: datetime) -> None:
    lookup.looked_up_at = now
    lookup.lease_token = lookup.lease_expires_at = None
    lookup.last_call = lookup.last_call_status = ""
    if len(matches.realtime) == 1:
        (realtime,) = matches.realtime
        lookup.provider_plant_id, lookup.epias_name = realtime.id, realtime.name
    if not matches.realtime:
        lookup.outcome = LookupOutcome.NOT_FOUND
    elif len(matches.realtime) > 1:
        lookup.outcome = LookupOutcome.AMBIGUOUS
        lookup.candidates = [
            candidate for candidate in matches.candidates() if candidate["directory"] == "realtime"
        ]
    elif len(matches.settlement) > 1:
        lookup.outcome = LookupOutcome.AMBIGUOUS
        lookup.candidates = [
            candidate
            for candidate in matches.candidates()
            if candidate["directory"] == "settlement"
        ]
    else:
        lookup.outcome = LookupOutcome.MATCHED
        lookup.settlement_plant_id = matches.settlement[0].id if matches.settlement else None
    lookup.save()


def _record_verification(
    plant: Plant,
    connection: EpiasConnection | None,
    lookup: EicLookup,
    intent: EicVerification,
    operator: User,
    matches: DirectoryMatches,
) -> None:
    selected = [row for row in matches.realtime if row.id == intent.provider_plant_id]
    settlement = [row for row in matches.settlement if intent.settlement_plant_id in (None, row.id)]
    valid = (
        len(selected) == 1
        and len(settlement) <= 1
        and (intent.settlement_plant_id is None or bool(settlement))
    )
    if valid:
        identity = VerifiedMeter(
            intent.expected_eic,
            selected[0].id,
            settlement[0].id if settlement else None,
            selected[0].name,
        )
        try:
            _apply_verified_connection(
                plant, connection, identity, ActedBy(operator, ActingRole.PLATFORM)
            )
        except DomainError as refusal:
            _complete_verification(lookup, intent, refusal.code, matches.candidates())
        else:
            if not lookup.manual_only and lookup.outcome == LookupOutcome.PENDING:
                _record_automatic_match(lookup, matches, timezone.now())
            _complete_verification(lookup, intent, "", [])
    else:
        _complete_verification(
            lookup, intent, ErrorCode.EPIAS_PLANT_IDENTITY_MISMATCH, matches.candidates()
        )


def _complete_verification(
    lookup: EicLookup, intent: EicVerification, error: str, candidates: list[DirectoryCandidate]
) -> None:
    lookup.manual_error = error
    lookup.manual_candidates = candidates
    lookup.manual_last_call = intent.last_call if error else ""
    lookup.manual_last_call_status = intent.last_call_status if error else ""
    lookup.save(
        update_fields=(
            "manual_error",
            "manual_candidates",
            "manual_last_call",
            "manual_last_call_status",
        )
    )
    intent.delete()


def _refused(
    work: EicLookup | EicVerification, lookup: EicLookup, now: datetime, error: Exception | None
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
        _record_failure(work, lookup, now)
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


def _record_failure(work: EicLookup | EicVerification, lookup: EicLookup, now: datetime) -> None:
    if isinstance(work, EicVerification):
        _complete_verification(lookup, work, EpiasJobError.PROVIDER_FAILURE, [])
    else:
        work.outcome = LookupOutcome.FAILED
        work.looked_up_at = now
        work.lease_token = work.lease_expires_at = None
        work.save(
            update_fields=(
                "outcome",
                "looked_up_at",
                "lease_token",
                "lease_expires_at",
                "last_call",
                "last_call_status",
            )
        )
