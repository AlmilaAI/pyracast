from datetime import date, datetime
from decimal import Decimal

import httpx
from django.contrib.auth.models import User
from django.db.models import QuerySet, Sum
from django.utils import timezone

from pyracast.accounts.authorization import Platform
from pyracast.hosted_weather.models import (
    HISTORY,
    Usage,
    WeatherIncident,
    WeatherService,
    WeatherTerms,
    WeatherUsage,
)
from pyracast.method_forecasts.weather_accounts import resolve_weather_incident
from pyracast.method_forecasts.weather_requests import DatabaseExchangeMeter
from pyracast.openmeteo.access import OPEN_FILES, Mode, configured_access
from pyracast.openmeteo.client import Endpoint, ExchangeKind, ExchangeOutcome, ExchangeSpec

UNKNOWN_KEY = {"error": True, "reason": "The supplied API key is invalid."}


def key_refusal(status: int) -> httpx.Response:
    return httpx.Response(status, json=UNKNOWN_KEY if status == 400 else {})


def history_usage() -> QuerySet[WeatherUsage]:
    return WeatherUsage.objects.filter(service__mode="paid", usage_class__in=HISTORY)


def history_calls() -> int:
    return int(history_usage().aggregate(n=Sum("calls", default=0))["n"])


def seed_calls(month: date, calls: int) -> WeatherUsage:
    return WeatherUsage.objects.create(
        service=WeatherService.objects.get(mode="paid"),
        utc_date=month,
        usage_class=Usage.ENTRY,
        calls=calls,
        billed_weight=calls,
    )


def deny_access(at: datetime) -> WeatherIncident:
    service = WeatherService.objects.get(mode="paid")
    service.incident_sequence += 1
    service.save()
    return WeatherIncident.objects.create(
        service=service,
        kind="unknown_denial",
        scope="account",
        scope_key="account",
        generation=service.incident_sequence,
        opened_at=at,
        last_observed_at=at,
        credential_generation=service.credential_generation,
    )


def refused() -> bool:
    return WeatherIncident.objects.filter(
        service__mode="paid", status="open", scope__in=("account", "credential_generation")
    ).exists()


def proof(*, auth: bool = False) -> dict[str, str]:
    return {
        "evidence_kind": "provider_reactivated" if auth else "provider_clarification",
        "evidence_at": timezone.now().isoformat(),
        "evidence_reference": "Ticket 18",
        "remedy_note": "Provider confirmed access restored.",
    }


def seed_services() -> None:
    if WeatherService.objects.exists():
        return
    for mode in ("paid", "free"):
        paid = mode == "paid"
        service = WeatherService.objects.create(
            mode=mode, unverified_opening_weight=100000 if paid else None
        )
        service.active_terms = WeatherTerms.objects.create(
            service=service,
            version=1,
            monthly_allowance=5000000 if paid else None,
            reset_kind="unverified" if paid else "rolling_free",
            max_processing_slots=2 if paid else 1,
            max_pending_queue=256 if paid else 5,
            free_per_minute=None if paid else 600,
            free_per_hour=None if paid else 5000,
            free_per_day=None if paid else 10000,
            verified=not paid,
            effective_from=timezone.now(),
            recorded_at=timezone.now(),
        )
        service.save()
    for road in OPEN_FILES:
        files = WeatherService.objects.create(mode=road)
        files.active_terms = WeatherTerms.objects.create(
            service=files,
            version=1,
            reset_kind="rolling_free",
            verified=True,
            effective_from=timezone.now(),
            recorded_at=timezone.now(),
        )
        files.save()


def confirm_point_fix(admin: User) -> None:
    incident = WeatherIncident.objects.get(status="open", kind="point_model_refused")
    assert resolve_weather_incident(
        Platform(admin),
        incident.pk,
        expected_generation=incident.generation,
        evidence_kind="endpoint_fixed",
        evidence_at=timezone.now(),
        evidence_reference="Fix confirmed in release 7",
    )


def _refuse_satellites(now: datetime, status: int, code: str) -> None:
    spec = ExchangeSpec(Mode.PAID, Endpoint.SATELLITE, ExchangeKind.SATELLITE, "/v1/archive", 1, 24)
    handle = DatabaseExchangeMeter(configured_access(), Usage.SATELLITE, timezone.now).prepare(
        spec, now
    )
    handle.before_send()
    handle.finish(ExchangeOutcome(status, Decimal("0.25"), error_code=code), now)


def refuse_satellite_request(now: datetime) -> WeatherIncident:
    _refuse_satellites(now, 400, "provider_refused")
    return WeatherIncident.objects.get(status="open", kind="endpoint_refused")


def refuse_account(now: datetime) -> WeatherIncident:
    _refuse_satellites(now, 403, "provider_access_denied")
    return WeatherIncident.objects.get(status="open", scope="account")
