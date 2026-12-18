from datetime import datetime
from uuid import UUID, uuid4

from django.db import transaction
from django.utils import timezone

from pyracast.background.clock import Clock
from pyracast.background.deadlines import LAST_REQUEST_START, LEASE
from pyracast.epias import TIMEZONE, EpiasClient, EpiasError
from pyracast.metering.client import get_epias_client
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
    demand,
    recover_expired,
)
from pyracast.metering.official_publication_models import OfficialRequest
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


def _collect(
    row: OfficialRequest, provider: EpiasClient, token: UUID, clock: Clock, deadline: float
) -> bool:
    acquisition = Acquisition(clock, token, refresh=row.purpose == "recheck")
    publications = OfficialPublications(provider, acquisition, row.purpose)
    if row.resource is None:
        publications.catalogue(Scope(row.product, row.target_date, row.scope_params), deadline)
        return True
    try:
        identity = publications.resolve(row.resource, row.target_date, deadline)
    except EpiasError as error:
        if str(error) == IDENTITY:

            def missing() -> None:
                raise EpiasError(IDENTITY, retryable=False)

            acquisition.acquire(Scope.plan(row.resource, row.target_date), row.purpose, missing)
        else:
            _catalogue_failure(row, token, clock.now(), error, acquisition.retry_at)
        raise
    return publications.plan(identity, row.target_date, deadline) is not None


def run_official_publication(
    request_id: int,
    *,
    now: datetime | None = None,
    client: EpiasClient | None = None,
    extra_live_due: ExtraLiveDue | None = None,
) -> bool:
    clock = Clock(now or timezone.now())
    token = uuid4()
    skipped = probe_reserved(PUBLICATION, request_id, clock.now(), extra_live_due=extra_live_due)
    with transaction.atomic():
        if not may_claim(
            PUBLICATION,
            request_id,
            clock.now(),
            extra_live_due=extra_live_due,
            skipped=skipped,
        ):
            return False
        row = OfficialRequest.objects.filter(
            provider_pause_ended(clock.now()),
            pk=request_id,
            status="pending",
            available_at__lte=clock.now(),
        ).first()
        if not row:
            return False
        grant(PUBLICATION, request_id, token, clock.entered + LEASE)

    def current() -> bool:
        return (
            row.resource_id is None
            or row.purpose == "recheck"
            or streams().filter(pk=row.resource_id, state="active").exists()
        )

    failure = None
    try:
        with request_scope(token, clock, current):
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
    finally:
        finish_permit(token, clock.now(), failure)


def deliver_official_publication(
    request_id: int, *, extra_live_due: ExtraLiveDue | None = None
) -> None:
    run_official_publication(request_id, extra_live_due=extra_live_due)
