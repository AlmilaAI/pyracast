from datetime import datetime
from uuid import UUID, uuid4

from django.db import Error as DatabaseFault
from django.db import transaction
from django.utils import timezone

from pyracast.background.claims import claim_unless_contended
from pyracast.background.clock import Clock
from pyracast.background.deadlines import LAST_REQUEST_START, LEASE
from pyracast.epias import TIMEZONE, EpiasClient, EpiasError
from pyracast.metering.client import get_epias_client
from pyracast.metering.final_plans import final_batch, final_units
from pyracast.metering.market_admission import (
    finish_permit,
    grant,
    may_claim,
    owns_permit,
    probe_reserved,
    refused_call,
    request_scope,
)
from pyracast.metering.market_priority import (
    FIRST_PLAN_TIME,
    PUBLICATION,
    ExtraLiveDue,
    provider_pause_ended,
)
from pyracast.metering.official_acquisition import (
    IDENTITY,
    PUBLIC_ERRORS,
    Acquisition,
    Scope,
    acquire_final_batch,
    demand,
    recover_expired,
)
from pyracast.metering.official_publication_models import FINAL_CONTRACT, OfficialRequest
from pyracast.metering.official_publications import OfficialPublications
from pyracast.metering.official_subscriptions import reconcile_subscriptions, streams


def seed_official_requests(now: datetime) -> None:
    reconcile_subscriptions(now)
    recover_expired(now)
    local = now.astimezone(TIMEZONE)
    if local.time() < FIRST_PLAN_TIME:
        return
    existing = OfficialRequest.objects.filter(product="plan", target_date=local.date()).exclude(
        status="superseded"
    )
    for resource in (
        streams()
        .filter(state="active")
        .exclude(pk__in=existing.values("resource_id"))
        .order_by("pk")
    ):
        demand(Scope.plan(resource, local.date()), now, "daily")


@transaction.atomic
def _catalogue_failure(
    row: OfficialRequest, token: UUID, now: datetime, error: EpiasError, retry_at: datetime | None
) -> None:
    # The catalogue owns the attempt, bounded retries and incident. A dependent unit
    # can wait for that opportunity but must never open a second retry loop.
    if not owns_permit(token, now, lock=True):
        return
    call, status = refused_call(error)
    OfficialRequest.objects.filter(pk=row.pk, status="pending").update(
        last_call=call,
        last_call_status=status,
        last_error=str(error) if str(error) in PUBLIC_ERRORS else "epias_request_failed",
        dispatched_at=None,
        available_at=retry_at or now,
        status="pending" if retry_at else "failed",
        finished_at=None if retry_at else now,
    )


def _collect_final(
    row: OfficialRequest, provider: EpiasClient, token: UUID, clock: Clock, deadline: float
) -> bool:
    day = row.target_date
    batch = final_batch(day, clock.now())
    if not batch:
        return False
    return row.pk in acquire_final_batch(
        batch, provider, token, clock, deadline, lambda: final_units(day)
    )


def _collect(
    row: OfficialRequest, provider: EpiasClient, token: UUID, clock: Clock, deadline: float
) -> bool:
    if row.contract_version == FINAL_CONTRACT:
        return _collect_final(row, provider, token, clock, deadline)
    acquisition = Acquisition(clock, token, refresh=row.purpose == "recheck")
    publications = OfficialPublications(provider, acquisition, row.purpose)
    if row.resource is None:
        publications.catalogue(Scope(row.product, row.target_date, row.scope_params), deadline)
        return True
    try:
        identity = publications.resolve(row.resource, row.target_date, deadline)
    except DatabaseFault:
        raise
    except Exception as error:
        if isinstance(error, EpiasError) and str(error) != IDENTITY:
            _catalogue_failure(row, token, clock.now(), error, acquisition.retry_at)
        else:
            unresolved = error

            def refuse() -> None:
                raise unresolved

            acquisition.acquire(Scope.plan(row.resource, row.target_date), row.purpose, refuse)
        raise
    return publications.plan(identity, row.target_date, deadline) is not None


def _claim(
    request_id: int, token: UUID, clock: Clock, extra_live_due: ExtraLiveDue | None
) -> OfficialRequest | None:
    skipped = probe_reserved(PUBLICATION, request_id, clock.now(), extra_live_due=extra_live_due)
    with transaction.atomic():
        if not may_claim(
            PUBLICATION, request_id, clock.now(), extra_live_due=extra_live_due, skipped=skipped
        ):
            return None
        row = (
            # A lock timeout here would also undo the release of the account's reservation.
            OfficialRequest.objects.select_for_update(skip_locked=True)
            .filter(
                provider_pause_ended(clock.now()),
                pk=request_id,
                status="pending",
                available_at__lte=clock.now(),
            )
            .first()
        )
        if row is not None:
            grant(PUBLICATION, request_id, token, clock.entered + LEASE)
        return row


def run_official_publication(
    request_id: int,
    *,
    now: datetime | None = None,
    client: EpiasClient | None = None,
    extra_live_due: ExtraLiveDue | None = None,
) -> bool:
    clock = Clock(now or timezone.now())
    token = uuid4()
    row = claim_unless_contended(
        PUBLICATION, request_id, lambda: _claim(request_id, token, clock, extra_live_due)
    )
    if row is None:
        return False

    def current() -> bool:
        return (
            row.resource_id is None
            or row.purpose == "recheck"
            or streams(row.contract_version).filter(pk=row.resource_id, state="active").exists()
        )

    failure: Exception | None = None
    try:
        with request_scope(
            token, clock, current, honor_allowance=row.contract_version == FINAL_CONTRACT
        ):
            return _collect(
                row,
                client or get_epias_client(),
                token,
                clock,
                clock.started + LAST_REQUEST_START.total_seconds(),
            )
    except EpiasError as error:
        failure = error
        return False
    except Exception as error:
        failure = error
        raise
    finally:
        finish_permit(token, clock.now(), failure)


def deliver_official_publication(
    request_id: int, *, extra_live_due: ExtraLiveDue | None = None
) -> None:
    run_official_publication(request_id, extra_live_due=extra_live_due)
