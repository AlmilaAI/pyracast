from collections.abc import Callable
from datetime import datetime
from uuid import UUID

import httpx
import pytest
from django.conf import LazySettings
from django.contrib.auth.models import User
from django.db import OperationalError
from django.utils import timezone

from pyracast.accounts.authorization import Member
from pyracast.accounts.models import Membership
from pyracast.accounts.operations import reassign_workspace_admin
from pyracast.background.deadlines import LEASE
from pyracast.background.retry_policy import METHOD_ISSUE
from pyracast.erasure import erase_account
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
from pyracast.method_forecasts.weather_requests import (
    DatabaseExchangeMeter,
    diagnostic_meter,
    fetch_outage_light,
)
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
from pyracast.openmeteo.satellite import LIGHT_MODELS, SatelliteRequest
from pyracast.orchestration import reconcile
from pyracast.trash import RETENTION, purge_expired, trash_region
from tests.support.concurrency import behind_open_transaction
from tests.support.morning import HOUR, REFERENCE, TICK, Morning, morning_version
from tests.support.morning import morning as morning
from tests.support.weather_accounts import key_refusal
from tests.support.weather_loads import AS_OF, SECOND, WeatherScenario
from tests.support.weather_loads import weather as weather
from tests.support.workspace_isolation import database_fingerprint, rows_as_json

LIGHT_END = AS_OF.replace(minute=0, second=0, microsecond=0)

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.usefixtures("paid_road_only"),
]


def written_forms(moment: datetime) -> tuple[str, str]:
    # A bare clock time also matches rows the real clock stamps, such as the applied migrations.
    return moment.strftime("%Y-%m-%dT%H:%M:%S"), moment.strftime("%Y-%m-%d %H:%M:%S")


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
    morning.now = REFERENCE
    reconcile.reconcile(morning.now)
    assert WeatherService.objects.get(mode="paid").rate_limited_until == REFERENCE + TICK
    assert not background_allowance(REFERENCE).endpoints
    morning.cycle(REFERENCE + TICK)
    assert len(morning.received) == 4
    assert WeatherService.objects.get(mode="paid").rate_limited_until is None


def test_gate_w_satellite_429_keeps_spending_without_the_expired_scan_time(
    weather: WeatherScenario, caplog: pytest.LogCaptureFixture
) -> None:
    plant = weather.plant(latitude=39.123456, longitude=35.654321)
    config = plant.current_configuration
    assert config
    request = SatelliteRequest(config.latitude, config.longitude, LIGHT_END - 2 * HOUR, LIGHT_END)
    weather.clock.advance(137 * SECOND)
    scan = timezone.now()
    deadline = scan + 900 * SECOND
    with pytest.raises(OpenMeteoError, match="provider_request_failed"):
        fetch_outage_light(
            request,
            configured_access(),
            now=timezone.now,
            usage=Usage.SATELLITE,
            transport=httpx.MockTransport(lambda _: httpx.Response(429)),
        )
    assert WeatherService.objects.get(mode="paid").rate_limited_until == deadline
    weather.clock.advance(SECOND)
    tenant = plant.region.tenant_id
    owner = Membership.objects.get(tenant_id=tenant).user
    trash_region(Member(owner), tenant, plant.region_id)
    successor = User.objects.create(username="successor")
    Membership.objects.create(user=successor, tenant_id=tenant)
    reassign_workspace_admin(weather.admin, tenant, successor.pk, expected_admin_id=owner.pk)
    erase_account(owner.pk, execute=True)
    weather.clock.advance(RETENTION)
    assert purge_expired(timezone.now())["plants"] == 1
    weather.reconcile()
    usage = WeatherUsage.objects.get(usage_class=Usage.SATELLITE)
    assert usage.calls == 1
    assert usage.billed_weight == len(LIGHT_MODELS)
    receipt = WeatherReceipt.objects.get(site_scoped=True)
    assert receipt.http_status == 429
    assert all(getattr(receipt, field) is None for field in RECEIPT_TIMES)
    retained = str(rows_as_json(frozenset(database_fingerprint())))
    for marker in ("39.123456", "35.654321", *written_forms(scan), *written_forms(deadline)):
        assert marker not in retained
        assert marker not in caplog.text
    assert WeatherService.objects.get(mode="paid").rate_limited_until is None


def test_expiry_preserves_a_concurrent_rate_limit_extension(weather: WeatherScenario) -> None:
    paid = WeatherService.objects.filter(mode="paid")
    paid.update(rate_limited_until=AS_OF)
    behind_open_transaction(
        lambda: paid.update(rate_limited_until=AS_OF + HOUR),
        weather.reconcile,
        expect_waiter="blocks",
    )
    assert paid.get().rate_limited_until == AS_OF + HOUR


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


def test_a_satellite_answer_that_the_key_is_unknown_refuses_the_credential(
    weather: WeatherScenario,
) -> None:
    config = weather.plant().current_configuration
    assert config
    request = SatelliteRequest(config.latitude, config.longitude, LIGHT_END - 2 * HOUR, LIGHT_END)
    with pytest.raises(OpenMeteoError, match="provider_authentication_failed"):
        fetch_outage_light(
            request,
            configured_access(),
            now=timezone.now,
            usage=Usage.SATELLITE,
            transport=httpx.MockTransport(lambda _: key_refusal(400)),
        )
    assert WeatherIncident.objects.get(status="open").kind == "authentication_failed"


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

    def record_retrospective(moment: datetime, *, admission: object = None) -> None:
        later.append(moment)

    monkeypatch.setattr(reconcile, "reconcile_retrospective", record_retrospective)
    weather.clock.advance(HOUR)
    reconcile.reconcile(weather.clock.now)
    assert later == [weather.clock.now]
    assert WeatherReceipt.objects.get(token=first.token).status == "reserved"
    assert WeatherReceipt.objects.get(token=second.token).charge_refunded
    assert WeatherUsage.objects.get().calls == 1
    assert "weather_receipt_expiry_failed" in caplog.text
    assert "private failure" not in caplog.text
    assert str(first.token) not in caplog.text


@pytest.mark.parametrize(
    ("status_code", "expected_code"),
    [(429, "provider_request_failed"), (403, "provider_access_denied")],
)
def test_gate_w_satellite_backfill_minimizes_receipt_and_incident_across_erasure_and_purge(
    weather: WeatherScenario,
    caplog: pytest.LogCaptureFixture,
    status_code: int,
    expected_code: str,
) -> None:
    plant = weather.plant(latitude=39.246813, longitude=35.135791)
    config = plant.current_configuration
    assert config
    request = SatelliteRequest(config.latitude, config.longitude, LIGHT_END - 2 * HOUR, LIGHT_END)
    weather.clock.advance(149 * SECOND)
    scan_time = timezone.now()
    deadline = scan_time + 900 * SECOND
    with pytest.raises(OpenMeteoError, match=expected_code):
        fetch_outage_light(
            request,
            configured_access(),
            now=timezone.now,
            transport=httpx.MockTransport(lambda _: httpx.Response(status_code)),
            usage=Usage.SATELLITE_BACKFILL,
        )
    weather.clock.advance(SECOND)
    tenant = plant.region.tenant_id
    owner = Membership.objects.get(tenant_id=tenant).user
    trash_region(Member(owner), tenant, plant.region_id)
    successor = User.objects.create(username=f"successor-{status_code}")
    Membership.objects.create(user=successor, tenant_id=tenant)
    reassign_workspace_admin(weather.admin, tenant, successor.pk, expected_admin_id=owner.pk)
    erase_account(owner.pk, execute=True)
    weather.clock.advance(RETENTION)
    assert purge_expired(timezone.now())["plants"] == 1
    weather.reconcile()
    usage = WeatherUsage.objects.get(usage_class=Usage.SATELLITE_BACKFILL)
    assert usage.calls == 1
    assert usage.billed_weight == len(LIGHT_MODELS)
    receipt = WeatherReceipt.objects.get(site_scoped=True, usage_class=Usage.SATELLITE_BACKFILL)
    assert receipt.purpose == "outage_backfill"
    assert receipt.http_status == status_code
    assert all(getattr(receipt, field) is None for field in RECEIPT_TIMES)
    retained = str(rows_as_json(frozenset(database_fingerprint())))
    for marker in ("39.246813", "35.135791", *written_forms(scan_time), *written_forms(deadline)):
        assert marker not in retained
        assert marker not in caplog.text
