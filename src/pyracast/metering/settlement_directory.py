import logging
from datetime import datetime, timedelta
from uuid import UUID, uuid4

from django.db import close_old_connections, transaction
from django.utils import timezone

from pyracast.accounts.authorization import ActedBy
from pyracast.background.claims import claim_unless_contended
from pyracast.background.clock import Clock
from pyracast.background.deadlines import ACTORS, LAST_REQUEST_START
from pyracast.background.failures import log_failure
from pyracast.epias import EpiasError, EpiasPlant
from pyracast.metering.client import get_epias_client
from pyracast.metering.code_state import workspace_code_state
from pyracast.metering.eic_directory import matching_plants
from pyracast.metering.market_admission import (
    finish_permit,
    grant,
    may_claim,
    owns_permit,
    request_scope,
)
from pyracast.metering.market_priority import SETTLEMENT
from pyracast.metering.models import EpiasConnection, MeterEvidenceSource
from pyracast.metering.operations import (
    VerifiedMeter,
    _apply_connection_write,
    evidence_head,
    lock_metering_codes,
    locked_metering_plant,
    locked_open_proposal,
    plan_connection_write,
)
from pyracast.metering.plant_code_models import DirectoryCandidate
from pyracast.metering.scheduler import (
    SETTLEMENT_RECHECK,
    due_settlement_connections,
    settlement_check_due,
)

BATCH_SIZE = 25
RETRY_DELAY = timedelta(hours=1)
logger = logging.getLogger(__name__)


@transaction.atomic
def _claim(
    work_id: int, clock: Clock, *, require_reservation: bool
) -> tuple[UUID, list[EpiasConnection]] | None:
    now = clock.now()
    if not may_claim(SETTLEMENT, work_id, now, require_reservation=require_reservation):
        return None
    batch = due_settlement_connections(now, BATCH_SIZE)
    if not batch or batch[0].pk != work_id:
        return None
    token = uuid4()
    grant(SETTLEMENT, work_id, token, now + ACTORS[SETTLEMENT].lease)
    return token, batch


def _same_connection(current: EpiasConnection, requested: EpiasConnection) -> bool:
    return (
        current.revision == requested.revision
        and current.eic == requested.eic
        and current.settlement_plant_id == requested.settlement_plant_id
        and current.settlement_checked_at == requested.settlement_checked_at
        and current.provider_plant_id == requested.provider_plant_id
        and current.plant.current_configuration_id == requested.plant.current_configuration_id
    )


def _any_current(batch: list[EpiasConnection], now: datetime) -> bool:
    current = (
        EpiasConnection.objects.filter(pk__in=[row.pk for row in batch], enabled=True)
        .select_related("plant__region", "plant__current_configuration")
        .in_bulk()
    )
    return any(
        (row := current.get(requested.pk)) is not None
        and _same_connection(row, requested)
        and settlement_check_due(row, now)
        for requested in batch
    )


@transaction.atomic
def apply_settlement_directory_matches(
    token: UUID,
    requested: EpiasConnection,
    plants: tuple[EpiasPlant, ...] | None,
    clock: Clock,
) -> None:
    if not owns_permit(token, clock.now(), lock=True):
        return
    plant = locked_metering_plant(requested.plant_id, region_id=requested.plant.region_id)
    if plant is None:
        return
    lock_metering_codes(plant, requested.eic)
    row = EpiasConnection.objects.select_for_update().filter(pk=requested.pk).first()
    if row is None:
        return
    row.plant = plant
    now = clock.now()
    if (
        not owns_permit(token, now)
        or not _same_connection(row, requested)
        or not settlement_check_due(row, clock.entered)
    ):
        return
    prior = evidence_head(row)
    if prior.latest is None or prior.latest.pk != getattr(requested, "evidence_id", None):
        return
    if plants is None:
        row.settlement_checked_at = clock.entered - SETTLEMENT_RECHECK + RETRY_DELAY
        row.save(update_fields=("settlement_checked_at",))
        return
    matches = matching_plants(plants, row.eic)
    identifier = matches[0].id if len(matches) == 1 else None
    candidates = tuple(
        DirectoryCandidate(directory="settlement", id=match.id, name=match.name)
        for match in sorted(matches, key=lambda item: item.id)
        if len(matches) > 1 or row.settlement_plant_id not in (None, identifier)
    )
    meter = VerifiedMeter(row.eic, row.provider_plant_id, identifier, row.name)
    source = MeterEvidenceSource.SCHEDULED_SETTLEMENT
    plan = plan_connection_write(row, meter, prior=prior, source=source, candidates=candidates)
    previous = row.settlement_plant_id, row.settlement_candidates
    _apply_connection_write(
        plant, row, meter, plan, ActedBy.system(), source=source, observed_at=clock.entered, now=now
    )
    if previous != (row.settlement_plant_id, row.settlement_candidates):
        proposal = locked_open_proposal(plant)
        if (
            proposal is not None
            and proposal.accepted_at is not None
            and workspace_code_state(plant, as_unaccepted=True).version != proposal.accepted_version
        ):
            proposal.clear_acceptance()


def refresh_settlement_directory(
    work_id: int, *, now: datetime | None = None, require_reservation: bool = False
) -> bool:
    clock = Clock(now or timezone.now())
    claim = claim_unless_contended(
        SETTLEMENT, work_id, lambda: _claim(work_id, clock, require_reservation=require_reservation)
    )
    if claim is None:
        return False
    token, batch = claim
    plants = None
    error: Exception | None = None
    try:
        with request_scope(token, clock, lambda: _any_current(batch, clock.now())):
            plants = get_epias_client().list_settlement_plants(
                deadline=clock.started + LAST_REQUEST_START.total_seconds()
            )
    except Exception as exc:
        error = exc
        code = exc.args[0] if isinstance(exc, EpiasError) else type(exc).__name__
        log_failure(logger, "epias_settlement_lookup_failed", exc, code=code)
    try:
        for requested in batch:
            try:
                apply_settlement_directory_matches(token, requested, plants, clock)
            except Exception as exc:
                log_failure(logger, "epias_settlement_result_failed", exc, connection=requested.pk)
                close_old_connections()
    finally:
        finished = finish_permit(token, clock.now(), error)
    return finished and error is None


def deliver_settlement_directory(work_id: int) -> None:
    refresh_settlement_directory(work_id, require_reservation=True)
