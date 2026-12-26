from datetime import UTC, datetime, timedelta
from decimal import Decimal

from django.db.models import OuterRef, QuerySet

from pyracast.openmeteo.client import Endpoint, ExchangeOutcome
from pyracast.provider_retry import rate_limit_retry_after

from .capacity import ACCESS_CODES
from .models import HostedRunRecheck, IncidentKind, WeatherIncident, WeatherReceipt, WeatherService

REQUEST_ACCEPTED = "request_accepted"
# A refusal that keeps coming back is open for seconds only, so its closings raise the alarm.
RETURNING_REFUSALS = 3
# The weather host counts requests by the minute.
SHORTEST_PAUSE_SECONDS = 60


def closed_by_itself(
    service: WeatherService | OuterRef, now: datetime
) -> QuerySet[WeatherIncident]:
    """The refusals of the last day that an accepted request closed."""
    return WeatherIncident.objects.filter(
        service=service,
        resolution_evidence_kind=REQUEST_ACCEPTED,
        resolved_at__gt=now - timedelta(days=1),
    )


def point_key(item: HostedRunRecheck) -> str:
    return f"point:{item.latitude:.2f},{item.longitude:.2f}:{item.model}:{item.contract_sha256}"


def _open(
    service: WeatherService,
    receipt: WeatherReceipt,
    kind: IncidentKind,
    now: datetime,
    *,
    observed: Decimal | None = None,
    item: HostedRunRecheck | None = None,
) -> None:
    generation = receipt.credential_generation
    scope = key = "account"
    endpoint = exchange = ""
    if kind == IncidentKind.AUTH:
        scope, key = "credential_generation", f"cred:{generation}"
    elif item:
        scope, key = "point_model", point_key(item)
    elif kind in (IncidentKind.PRICE, IncidentKind.ENDPOINT):
        endpoint = receipt.endpoint
        scope, key = "endpoint", f"endpoint:{endpoint}"
        if kind == IncidentKind.PRICE:
            exchange = receipt.exchange_kind
            key += f":{exchange}"
    current = WeatherIncident.objects.filter(
        service=service, kind=kind, scope_key=key, status="open"
    ).first()
    if receipt.site_scoped or (current and current.site_scoped_origin):
        now = datetime.combine(receipt.utc_date, datetime.min.time(), UTC)
    if current:
        current.last_observed_at = max(current.last_observed_at, now)
        if observed:
            current.observed_weight = max(current.observed_weight or observed, observed)
        current.save(update_fields=["last_observed_at", "observed_weight"])
        return
    service.incident_sequence += 1
    service.revision += 1
    service.save(update_fields=["incident_sequence", "revision"])
    WeatherIncident.objects.create(
        service=service,
        kind=kind,
        scope=scope,
        scope_key=key,
        credential_generation=generation,
        generation=service.incident_sequence,
        opened_at=now,
        last_observed_at=now,
        site_scoped_origin=receipt.site_scoped,
        trigger_receipt=None if receipt.site_scoped else receipt,
        observed_weight=observed,
        endpoint=endpoint,
        exchange_kind=exchange,
        point_latitude=item.latitude if item else None,
        point_longitude=item.longitude if item else None,
        model=item.model if item else "",
        contract_sha256=item.contract_sha256 if item else "",
    )


def observe_exchange(
    service: WeatherService,
    receipt: WeatherReceipt,
    result: ExchangeOutcome,
    now: datetime,
    item: HostedRunRecheck | None,
) -> None:
    if not service.in_use:
        return
    if (
        receipt.reported_cost_status == "exceeded_estimate"
        and receipt.endpoint != Endpoint.ENSEMBLE
    ):
        _open(service, receipt, IncidentKind.PRICE, now, observed=receipt.reported_weight)
    if result.status_code == 429:
        pause = max(SHORTEST_PAUSE_SECONDS, rate_limit_retry_after(result.retry_after_seconds))
        until = now + timedelta(seconds=pause)
        service.rate_limited_until = max(service.rate_limited_until or until, until)
        service.save(update_fields=["rate_limited_until"])
        return
    # Nothing waits for this address. The morning's own requests meet a refusal of the account; here
    # it could only close the road that brings the morning's weather.
    if receipt.endpoint == Endpoint.ENSEMBLE:
        return
    if result.error_code == "provider_refused":
        _open(
            service, receipt, IncidentKind.POINT if item else IncidentKind.ENDPOINT, now, item=item
        )
    else:
        for kind, code in ACCESS_CODES.items():
            if result.error_code == code and (
                kind == IncidentKind.QUOTA
                or receipt.credential_generation == service.credential_generation
            ):
                _open(service, receipt, kind, now)
