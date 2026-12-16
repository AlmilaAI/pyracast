from datetime import datetime, timedelta
from uuid import uuid4

from django.db import transaction
from django.utils import timezone

from pyracast.background.clock import Clock
from pyracast.background.deadlines import LAST_REQUEST_START, LEASE
from pyracast.epias import TIMEZONE, EpiasClient, EpiasError
from pyracast.metering.client import get_epias_client
from pyracast.metering.market_admission import finish_permit, grant, may_claim, request_scope
from pyracast.metering.market_priority import FIRST_PLAN_TIME, PUBLICATION
from pyracast.metering.official_acquisition import (
    IDENTITY,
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


def _collect(
    row: OfficialRequest, provider: EpiasClient, acquisition: Acquisition, deadline: float
) -> bool:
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
        raise
    return publications.plan(identity, row.target_date, deadline) is not None


def run_official_publication(
    request_id: int, *, now: datetime | None = None, client: EpiasClient | None = None
) -> bool:
    clock = Clock(now or timezone.now())
    token = uuid4()
    with transaction.atomic():
        if not may_claim(PUBLICATION, request_id, clock.now()):
            return False
        row = OfficialRequest.objects.filter(
            pk=request_id, status="pending", available_at__lte=clock.now()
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
    acquisition = Acquisition(clock, token, refresh=row.purpose == "recheck")
    try:
        with request_scope(token, clock, current):
            return _collect(
                row,
                client or get_epias_client(),
                acquisition,
                clock.started + LAST_REQUEST_START.total_seconds(),
            )
    except EpiasError as error:
        failure = error
        # Catalogue failure must not leave a dependent daily request first in every dispatch.
        OfficialRequest.objects.filter(
            pk=row.pk, status="pending", available_at__lte=clock.now(), attempts=row.attempts
        ).update(
            available_at=acquisition.retry_at or clock.now() + timedelta(minutes=30),
            dispatched_at=None,
        )
        return False
    finally:
        finish_permit(token, clock.now(), failure)


def deliver_official_publication(request_id: int) -> None:
    run_official_publication(request_id)
