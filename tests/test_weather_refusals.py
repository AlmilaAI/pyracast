from collections.abc import Callable
from datetime import datetime
from uuid import UUID

import httpx
import pytest
from django.conf import LazySettings
from django.db import OperationalError
from django.utils import timezone

from pyracast.background.deadlines import LEASE
from pyracast.background.retry_policy import METHOD_ISSUE
from pyracast.hosted_weather import coordination
from pyracast.hosted_weather.accounting import expire_standalone_receipt
from pyracast.hosted_weather.capacity import item_spec
from pyracast.hosted_weather.models import (
    RECEIPT_TIMES,
    Usage,
    WeatherIncident,
    WeatherReceipt,
    WeatherService,
    WeatherUsage,
)
from pyracast.method_forecasts.runtime import deliver_method_issue
from pyracast.method_forecasts.weather_history_spending import background_allowance
from pyracast.method_forecasts.weather_requests import DatabaseExchangeMeter, diagnostic_meter
from pyracast.openmeteo.access import configured_access
from pyracast.openmeteo.client import (
    Endpoint,
    ExchangeKind,
    ExchangeOutcome,
    ExchangeSpec,
    OpenMeteoError,
    get_json,
    open_client,
)
from pyracast.orchestration import reconcile
from tests.support.morning import HOUR, REFERENCE, TICK, Morning, morning_version
from tests.support.morning import morning as morning
from tests.support.weather_loads import AS_OF, SECOND, WeatherScenario
from tests.support.weather_loads import weather as weather

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.mark.parametrize("kind", ["single_run", "fixed_24h"])
def test_a_refused_diagnostic_only_stops_diagnostics_on_that_endpoint(
    morning: Morning, kind: str
) -> None:
    morning.now = REFERENCE - HOUR
    morning_version(morning)
    access = configured_access()
    spec = item_spec(kind)
    meter = diagnostic_meter(access, timezone.now)

    def refused(request: httpx.Request) -> httpx.Response:
        morning.received.append(request)
        return httpx.Response(400, json={"error": True, "reason": "Bad window"})

    with open_client(httpx.MockTransport(refused), meter=meter) as client:
        for code in ("provider_refused", "request_refused"):
            with pytest.raises(OpenMeteoError, match=code):
                get_json(
                    client,
                    access,
                    spec.endpoint,
                    spec.path,
                    (),
                    timezone.now,
                    meter=meter,
                    spec=spec,
                )
    assert (
        len(morning.received) == WeatherUsage.objects.get(usage_class=Usage.DIAGNOSTIC).calls == 1
    )
    assert WeatherIncident.objects.get(status="open").endpoint == spec.endpoint
    endpoints = background_allowance(morning.now).endpoints
    morning.transport()
    morning.cycle(REFERENCE + TICK)
    assert len(morning.received) == 4
    assert WeatherUsage.objects.get(usage_class=Usage.MORNING).calls == len(morning.received)
    assert endpoints == {Endpoint.SINGLE_RUNS, Endpoint.PREVIOUS_RUNS}


def test_a_satellite_rate_limit_ends_at_the_provider_deadline(morning: Morning) -> None:
    morning_version(morning)
    morning.now = REFERENCE + TICK - 30 * SECOND
    access = configured_access()
    spec = ExchangeSpec(
        access.mode, Endpoint.SATELLITE, ExchangeKind.SATELLITE, "/v1/archive", 1, 24
    )
    meter = DatabaseExchangeMeter(access, Usage.SATELLITE, timezone.now)
    handle = meter.prepare(spec, morning.now)
    handle.before_send()
    handle.finish(ExchangeOutcome(429, retry_after_seconds=30), morning.now)
    receipt = WeatherReceipt.objects.get()
    assert all(getattr(receipt, field) is None for field in RECEIPT_TIMES)
    assert not background_allowance(REFERENCE).endpoints
    morning.cycle(REFERENCE + TICK)
    assert len(morning.received) == 4
    assert WeatherService.objects.get(mode="paid").rate_limited_until == REFERENCE + TICK


@pytest.mark.parametrize("end", ["retry", "free", "exhausted", "unconfigured"])
@pytest.mark.parametrize(
    ("status", "code"), [(401, "provider_authentication_failed"), (403, "provider_quota_exceeded")]
)
def test_a_slot_interrupted_before_its_first_issue_keeps_the_denial(
    morning: Morning, settings: LazySettings, status: int, code: str, end: str
) -> None:
    def interrupt() -> None:
        raise SystemExit

    if end == "free":
        settings.PYRACAST_OPENMETEO_API_KEY = ""
    morning.hold_previous()
    morning_version(morning, before_return=interrupt)
    morning.transport(
        lambda _: httpx.Response(
            status, json={"error": True, "reason": "Your API key is over quota."}
        )
    )
    morning.cycle(REFERENCE + TICK, deliver=False)
    job = morning.job()
    if end in ("exhausted", "unconfigured"):
        job.attempts = METHOD_ISSUE.max_attempts - (1 if end == "exhausted" else 2)
        job.save(update_fields=["attempts"])
    with pytest.raises(SystemExit):
        deliver_method_issue(job.pk)
    assert morning.job().key_refused
    assert not morning.rows().exists()
    if end == "unconfigured":
        settings.DEBUG = False
        settings.PYRACAST_OPENMETEO_API_KEY = ""
    morning_version(morning)
    morning.now += LEASE
    deliver_method_issue(job.pk)
    assert len(morning.received) == 1
    assert morning.rows().count() == 3
    assert {row.inputs["provider_outcomes"]["access"] for row in morning.rows()} == {code}


def test_a_failed_expiry_does_not_strand_later_receipts_or_reconciliation(
    weather: WeatherScenario, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    meter = diagnostic_meter(configured_access(), timezone.now)
    first, second = (meter.prepare(item_spec("single_run"), AS_OF) for _ in range(2))

    def fail_first(token: UUID, clock: Callable[[], datetime]) -> None:
        if token == first.token:
            raise OperationalError("private failure")
        expire_standalone_receipt(token, clock)

    monkeypatch.setattr(coordination, "expire_standalone_receipt", fail_first)
    later: list[datetime] = []
    monkeypatch.setattr(reconcile, "reconcile_retrospective", later.append)
    weather.clock.advance(HOUR)
    reconcile.reconcile(weather.clock.now)
    assert later == [weather.clock.now]
    assert WeatherReceipt.objects.get(token=first.token).status == "reserved"
    assert WeatherReceipt.objects.get(token=second.token).charge_refunded
    assert WeatherUsage.objects.get().calls == 1
    assert "weather_receipt_expiry_failed" in caplog.text
    assert "private failure" not in caplog.text
    assert str(first.token) not in caplog.text
