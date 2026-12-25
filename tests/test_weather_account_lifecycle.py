from decimal import Decimal
from io import StringIO
from secrets import token_hex

import httpx
import pytest
from django.conf import LazySettings
from django.contrib.admin.models import LogEntry
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import IntegrityError, transaction
from django.utils import timezone

from pyracast.accounts.authorization import Platform
from pyracast.hosted_weather.accounting import expire_standalone_receipt, point_charge
from pyracast.hosted_weather.capacity import capacity, weather_credential_condition
from pyracast.hosted_weather.contracts import feed_contract_sha256
from pyracast.hosted_weather.coordination import sweep_expired_weather_claims
from pyracast.hosted_weather.models import (
    RECEIPT_TIMES,
    IncidentKind,
    MorningOpportunity,
    MorningOpportunityStatus,
    Usage,
    WeatherIncident,
    WeatherPeriod,
    WeatherReceipt,
    WeatherService,
    WeatherTerms,
    WeatherUsage,
)
from pyracast.method_forecasts.weather_accounts import (
    change_weather_credential,
    record_weather_opening_balance,
    resolve_weather_incident,
    set_weather_unverified_exposure,
    update_weather_terms,
    weather_account,
)
from pyracast.method_forecasts.weather_requests import DatabaseExchangeMeter, diagnostic_meter
from pyracast.openmeteo.access import Mode, access_for, configured_access
from pyracast.openmeteo.client import (
    Endpoint,
    ExchangeKind,
    ExchangeOutcome,
    ExchangeSpec,
    OpenMeteoError,
    get_json,
    open_client,
)
from pyracast.openmeteo.fetch import fetch_newest
from pyracast.openmeteo.series import HourWindow, Model, Point
from pyracast.orchestration.delivery_health import delivery_health
from tests.support.concurrency import behind_held_statement
from tests.support.delivery_health import alarm_count
from tests.support.morning import REFERENCE, TICK, WINDOW, Morning, morning_version
from tests.support.morning import morning as morning
from tests.support.openmeteo import FORECAST_END, FORECAST_START, recorder
from tests.support.weather_loads import AS_OF, DAY, HOUR, SECOND, WeatherScenario
from tests.support.weather_loads import weather as weather

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.usefixtures("paid_road_only"),
]

SATELLITE = ExchangeSpec(
    Mode.PAID, Endpoint.SATELLITE, ExchangeKind.SATELLITE, "/v1/archive", 1, 24
)
DIAGNOSTIC = ExchangeSpec(
    Mode.PAID, Endpoint.FORECAST, ExchangeKind.FORECAST, "/v1/forecast", 1, 24
)
SETTINGS = "/admin/settings/"


def satellite_meter(usage: Usage = Usage.SATELLITE) -> DatabaseExchangeMeter:
    return DatabaseExchangeMeter(configured_access(), usage, timezone.now)


def account() -> WeatherService:
    return WeatherService.objects.get(mode="paid")


def verify_terms(weather: WeatherScenario, allowance: str = "100", **rules: str) -> None:
    update_weather_terms(
        Platform(weather.admin),
        expected_version=WeatherTerms.objects.filter(service__mode="paid").count(),
        monthly_allowance=Decimal(allowance),
        reset_day=9,
        reset_hour_utc=10,
        max_processing_slots=1,
        max_pending_queue=3,
        weight_rules=dict(rules),
        reference="Invoice 31",
    )


def opening(weather: WeatherScenario) -> None:
    record_weather_opening_balance(
        Platform(weather.admin),
        expected_revision=account().revision,
        starts_at=AS_OF.replace(day=9, second=0),
        ends_at=AS_OF.replace(year=2027, month=1, day=9, second=0),
        opening_weight=Decimal(1),
        opening_calls=1,
        opening_lag_buffer=Decimal(1),
        opening_evidence_at=AS_OF,
        reference="Invoice 31",
    )


def resolve(weather: WeatherScenario, kind: str, note: str = "") -> bool:
    incident = WeatherIncident.objects.get()
    return resolve_weather_incident(
        Platform(weather.admin),
        incident.pk,
        expected_generation=incident.generation,
        evidence_kind=kind,
        evidence_at=timezone.now(),
        evidence_reference="Statement 123",
        remedy_note=note,
    )


def test_weather_account_schema_constraints_triggers_and_purge_graph(
    weather: WeatherScenario,
) -> None:
    verify_terms(weather)
    opening(weather)
    with pytest.raises(IntegrityError, match="weatherperiod_span_excl"), transaction.atomic():
        WeatherPeriod.objects.create(service=account(), starts_at=AS_OF, ends_at=AS_OF + DAY)
    handle = satellite_meter().prepare(SATELLITE, AS_OF)
    handle.before_send()
    handle.finish(ExchangeOutcome(403, Decimal("0.25"), error_code="provider_access_denied"), AS_OF)
    receipt = WeatherReceipt.objects.get()
    assert all(getattr(receipt, field) is None for field in RECEIPT_TIMES)
    assert receipt.reported_weight == Decimal("0.25")
    assert receipt.billed_weight == 1
    incident = WeatherIncident.objects.get()
    assert incident.trigger_receipt is None
    assert incident.opened_at == incident.last_observed_at == AS_OF.replace(hour=0, second=0)
    assert incident.point_latitude is incident.point_longitude is None
    with pytest.raises(IntegrityError), transaction.atomic():
        WeatherReceipt.objects.update(reserved_at=AS_OF)
    with pytest.raises(IntegrityError), transaction.atomic():
        WeatherIncident.objects.update(last_observed_at=AS_OF)
    with pytest.raises(IntegrityError), transaction.atomic():
        WeatherIncident.objects.update(generation=7)
    assert b'name="remedy_note"' in weather.client.get(SETTINGS).content
    with pytest.raises(ValidationError):
        resolve(weather, "provider_clarification")
    assert resolve(weather, "provider_clarification", "Provider restored access")
    assert not resolve(weather, "provider_clarification", "Duplicate")
    with pytest.raises(IntegrityError), transaction.atomic():
        WeatherIncident.objects.update(status="open")
    assert weather.client.get(SETTINGS).status_code == 200


def test_armed_expiry_replacement_and_late_cost_are_exactly_once(weather: WeatherScenario) -> None:
    meter = satellite_meter()
    old = meter.prepare(SATELLITE, AS_OF)
    old.before_send()
    weather.clock.advance(HOUR)
    for _ in range(2):
        expire_standalone_receipt(old.token, timezone.now)
    assert WeatherUsage.objects.get().ambiguous_calls == 1
    replacement = meter.prepare(SATELLITE, timezone.now())
    replacement.before_send()
    for _ in range(2):
        old.finish(ExchangeOutcome(200, Decimal("1.3333")), timezone.now())
    replacement.finish(ExchangeOutcome(200, reported_cost_invalid=True), timezone.now())
    usage = WeatherUsage.objects.get()
    assert (usage.calls, usage.billed_weight, usage.reported_weight) == (
        2,
        Decimal("2.3333"),
        Decimal("1.3333"),
    )
    assert usage.ambiguous_weight == usage.ambiguous_calls == 0
    assert WeatherIncident.objects.get().kind == IncidentKind.PRICE
    with pytest.raises(ValidationError):
        resolve(weather, "pricing_updated")
    verify_terms(weather, satellite="1.3333")
    assert resolve(weather, "pricing_updated")
    assert (
        WeatherReceipt.objects.get(token=replacement.token).reported_cost_status == "invalid_header"
    )


def test_limits_changed_after_reservation_cancel_and_refund_all_buckets(
    weather: WeatherScenario,
) -> None:
    verify_terms(weather)
    opening(weather)
    meter = diagnostic_meter(configured_access(), timezone.now)
    held = meter.prepare(DIAGNOSTIC, AS_OF)
    verify_terms(weather, forecast="2.5")
    with pytest.raises(OpenMeteoError, match="reservation_changed"):
        held.before_send()
    with pytest.raises(OpenMeteoError, match="reservation_expired"):
        held.before_send()
    other = meter.prepare(DIAGNOSTIC, AS_OF)
    weather.clock.advance(HOUR)
    assert not sweep_expired_weather_claims(clock=timezone.now)
    assert WeatherReceipt.objects.get(token=other.token).charge_refunded
    expire_standalone_receipt(other.token, timezone.now)
    assert WeatherUsage.objects.get().billed_weight == 0
    period = WeatherPeriod.objects.get()
    assert period.non_ops_calls == period.non_ops_weight == 0
    assert WeatherReceipt.objects.filter(charge_refunded=True).count() == 2


def test_last_fraction_is_serialized_and_operations_keep_the_reserve(
    weather: WeatherScenario,
) -> None:
    verify_terms(weather, "4.375", forecast="1.5")
    opening(weather)
    meter = diagnostic_meter(configured_access(), timezone.now)

    def reserve() -> str:
        try:
            meter.prepare(DIAGNOSTIC, AS_OF)
        except OpenMeteoError as error:
            return error.code
        return "reserved"

    assert behind_held_statement(
        lambda sql: "hosted_weather_weatherservice" in sql and "FOR UPDATE" in sql, reserve, reserve
    ) == ("reserved", "insufficient_capacity")
    assert WeatherPeriod.objects.get().non_ops_weight == Decimal("1.5")
    # A remaining 0.875 is insufficient even for a unit operational request.
    with pytest.raises(OpenMeteoError, match="insufficient_capacity"):
        satellite_meter().prepare(SATELLITE, AS_OF)
    verify_terms(weather, "5")
    satellite_meter().prepare(SATELLITE, AS_OF).before_send()
    assert WeatherPeriod.objects.get().ops_weight == 1
    with pytest.raises(OpenMeteoError, match="processing_busy"):
        meter.prepare(DIAGNOSTIC, AS_OF)


def test_rate_limit_is_shared_and_a_service_delay_is_local(weather: WeatherScenario) -> None:
    meter = satellite_meter()
    for outcome in (ExchangeOutcome(503, retry_after_seconds=9999), ExchangeOutcome(429)):
        pending = meter.prepare(SATELLITE, AS_OF)
        pending.before_send()
        pending.finish(outcome, AS_OF)
    assert account().rate_limited_until == AS_OF + 900 * SECOND
    with pytest.raises(OpenMeteoError, match="rate_limited"):
        diagnostic_meter(configured_access(), timezone.now).prepare(DIAGNOSTIC, AS_OF)
    assert not WeatherIncident.objects.exists()


def test_rotation_requires_drain_and_different_credential(
    weather: WeatherScenario, settings: LazySettings
) -> None:
    def command(action: str) -> str:
        output = StringIO()
        call_command(
            "attest_weather_credential",
            "--" + action,
            "--deployment-ref",
            "release19",
            username=weather.admin.username,
            stdout=output,
        )
        return output.getvalue()

    meter = satellite_meter()
    pending = meter.prepare(SATELLITE, AS_OF)
    pending.before_send()
    assert "pending=1" in command("pause")
    assert "admission_paused" in command("status")
    with pytest.raises(CommandError):
        command("attest")
    command("resume")
    pending.finish(ExchangeOutcome(401, error_code="provider_authentication_failed"), AS_OF)
    with pytest.raises(ValidationError):
        resolve(weather, "credential_rotated")
    command("pause")
    with pytest.raises(CommandError):
        command("attest")
    settings.PYRACAST_OPENMETEO_API_KEY = "replacement-credential"
    with pytest.raises(CommandError):
        command("resume")
    assert "generation=2" in command("attest")
    assert weather_credential_condition(account(), meter.access) == "stale_credential_generation"
    assert resolve(weather, "credential_rotated")
    with pytest.raises(OpenMeteoError, match="stale_credential_generation"):
        meter.prepare(SATELLITE, AS_OF)
    assert "replacement-credential" not in command("status")


def test_settings_validate_terms_quota_evidence_and_stale_actions(weather: WeatherScenario) -> None:
    pending = satellite_meter().prepare(SATELLITE, AS_OF)
    pending.before_send()
    pending.finish(ExchangeOutcome(403, error_code="provider_quota_exceeded"), AS_OF)
    incident = WeatherIncident.objects.get()
    with pytest.raises(ValidationError):
        resolve(weather, "quota_renewal")
    verify_terms(weather, "2")
    opening(weather)
    with pytest.raises(ValidationError):
        resolve(weather, "capacity_available")
    fields = dict(
        action="save_weather_terms",
        expected_version=2,
        monthly_allowance=30,
        reset_day=9,
        reset_hour_utc=10,
        max_processing_slots=2,
        max_pending_queue=4,
        weight_rules='{"forecast": 1.75}',
        reference="Statement 31",
    )
    assert weather.client.post(SETTINGS, fields | {"max_pending_queue": 1}).status_code == 302
    assert WeatherTerms.objects.filter(service=account()).count() == 2
    for _ in range(2):
        assert weather.client.post(SETTINGS, fields).status_code == 302
    service = account()
    terms = service.active_terms
    assert terms is not None
    assert terms.version == 3
    assert terms.weight_rules["forecast"] == "1.75"
    assert capacity(service, terms, AS_OF).operations == 27
    with pytest.raises(ValidationError):
        resolve(weather, "quota_renewal")
    assert not resolve_weather_incident(
        Platform(weather.admin),
        incident.pk,
        expected_generation=incident.generation + 1,
        evidence_kind="capacity_available",
        evidence_at=AS_OF,
        evidence_reference="Statement 31",
    )
    fields = dict(
        action="resolve_weather_incident",
        incident_id=incident.pk,
        expected_generation=incident.generation,
        evidence_kind="capacity_available",
        evidence_at=AS_OF.isoformat(),
        evidence_reference="Invoice 31",
    )
    assert weather.client.post(SETTINGS, fields).status_code == 302
    assert WeatherIncident.objects.get().status == "resolved"
    assert weather.client.post(SETTINGS, fields).status_code == 302
    assert WeatherIncident.objects.get().status == "resolved"
    assert weather.client.post(SETTINGS, {"action": "save_weather_terms"}).status_code == 302


def test_guards_cover_offset_and_utc_month_end_even_under_verified_terms(
    weather: WeatherScenario,
) -> None:
    verify_terms(weather)
    opening(weather)
    for at in (
        AS_OF.replace(day=31, hour=23, minute=59),
        AS_OF.replace(year=2027, month=1, day=9, hour=9, minute=59),
    ):
        weather.clock.now = at
        with pytest.raises(OpenMeteoError, match="reset_pending"):
            satellite_meter().prepare(SATELLITE, at)
    assert not WeatherReceipt.objects.exists()


@pytest.mark.parametrize("paid", [False, True])
def test_diagnostics_charge_each_domain_on_both_sides_of_the_forecast(
    weather: WeatherScenario, paid: bool
) -> None:
    requests: list[httpx.Request] = []
    access = configured_access() if paid else access_for("", production=False)
    if paid:
        verify_terms(weather, metadata="0", forecast="1.7")
        opening(weather)
    meter = diagnostic_meter(access, timezone.now)
    model = Model.GFS_GLOBAL
    fetch_newest(
        access,
        model,
        Point(39, 35),
        HourWindow(FORECAST_START, FORECAST_END),
        now=timezone.now,
        transport=recorder(requests),
        meter=meter,
    )
    assert len(requests) == 1 + 2 * len(model.domains)
    assert WeatherReceipt.objects.filter(
        service__mode=access.mode, status="settled"
    ).count() == len(requests)
    usage = WeatherUsage.objects.get()
    assert usage.calls == len(requests)
    assert usage.billed_weight == (Decimal("1.7") if paid else len(requests))
    if not paid:
        free = WeatherService.objects.get(mode=access.mode)
        terms = free.active_terms
        assert terms
        with pytest.raises(IntegrityError), transaction.atomic():
            WeatherTerms.objects.filter(pk=terms.pk).update(free_per_minute=len(requests))
        terms.pk = None
        terms.version += 1
        terms.free_per_minute = len(requests)
        terms.save(force_insert=True)
        free.active_terms = terms
        free.save(update_fields=["active_terms"])
        spec = ExchangeSpec(
            Mode.FREE, Endpoint.FORECAST, ExchangeKind.FORECAST, "/v1/forecast", 1, 24
        )
        with pytest.raises(OpenMeteoError, match="rate_limited"):
            meter.prepare(spec, AS_OF)
    assert weather.client.get(SETTINGS).status_code == 200


def test_a_local_pause_preserves_the_next_scheduled_morning_check(morning: Morning) -> None:
    morning_version(morning)
    WeatherService.objects.filter(mode="paid").update(admission_paused=True)
    morning.cycle(REFERENCE + TICK)
    assert not morning.received
    assert not WeatherReceipt.objects.exists()
    WeatherService.objects.filter(mode="paid").update(admission_paused=False)
    morning.cycle(WINDOW[1] + TICK)
    assert morning.received


@pytest.mark.parametrize("satellite_first", [True, False])
def test_mixed_denials_keep_the_original_incident_scope_and_precision(
    weather: WeatherScenario, satellite_first: bool
) -> None:
    satellite = satellite_meter().prepare(SATELLITE, AS_OF)
    diagnostic = diagnostic_meter(configured_access(), timezone.now).prepare(DIAGNOSTIC, AS_OF)
    satellite.before_send()
    diagnostic.before_send()
    first, second = (satellite, diagnostic) if satellite_first else (diagnostic, satellite)
    denial = ExchangeOutcome(403, error_code="provider_quota_exceeded")
    first.finish(denial, AS_OF)
    second.finish(denial, AS_OF + HOUR)
    incident = WeatherIncident.objects.get()
    assert incident.site_scoped_origin is satellite_first
    assert incident.last_observed_at == (
        AS_OF.replace(hour=0, second=0) if satellite_first else AS_OF
    )
    assert WeatherReceipt.objects.filter(status="settled").count() == 2


def test_delayed_statement_includes_known_calls_and_later_adjustments(
    weather: WeatherScenario,
) -> None:
    meter = diagnostic_meter(configured_access(), timezone.now)
    handle = meter.prepare(DIAGNOSTIC, AS_OF)
    handle.before_send()
    weather.clock.advance(HOUR)
    expire_standalone_receipt(handle.token, timezone.now)
    verify_terms(weather)
    opening(weather)
    period = WeatherPeriod.objects.get()
    assert period.ambiguous_calls == period.non_ops_calls == 1
    handle.finish(ExchangeOutcome(200, Decimal("1.5")), timezone.now())
    period.refresh_from_db()
    assert period.ambiguous_calls == period.ambiguous_weight == 0
    assert period.non_ops_weight == period.non_ops_reported_weight == Decimal("1.5")
    page = weather.client.get(SETTINGS, headers={"Accept-Language": "en"}).content.decode()
    assert "Diagnostics: 1 calls · 1.5000 weight" in page
    assert "History and preparation: 0 calls · 0 weight" in page


@pytest.mark.parametrize("kind", ["forecast", "metadata"])
def test_non_operational_overrun_blocks_only_that_request_kind(
    weather: WeatherScenario, kind: str
) -> None:
    meter = diagnostic_meter(configured_access(), timezone.now)
    forecast = DIAGNOSTIC
    metadata = ExchangeSpec(Mode.PAID, Endpoint.FORECAST, ExchangeKind.METADATA, "/meta", 0, 0)
    expensive, unrelated = (forecast, metadata) if kind == "forecast" else (metadata, forecast)
    pending = meter.prepare(expensive, AS_OF)
    pending.before_send()
    pending.finish(ExchangeOutcome(200, Decimal("2.25")), AS_OF)
    with pytest.raises(OpenMeteoError, match="request_refused"):
        meter.prepare(expensive, AS_OF)
    other = meter.prepare(unrelated, AS_OF)
    other.before_send()
    other.finish(ExchangeOutcome(200, Decimal("0.1")), AS_OF)
    usage = WeatherUsage.objects.get()
    assert usage.calls == 2
    assert usage.billed_weight == Decimal("3.25")
    assert usage.reported_weight == Decimal("2.35")
    assert WeatherIncident.objects.get().status == "open"


def test_pause_before_first_use_requires_a_different_credential_for_attestation(
    weather: WeatherScenario, settings: LazySettings
) -> None:
    actor = Platform(weather.admin)
    settings.PYRACAST_OPENMETEO_API_KEY = "original-credential"
    change_weather_credential(actor, "pause", "")
    assert account().credential_fingerprint
    with pytest.raises(ValidationError):
        change_weather_credential(actor, "attest", "unchanged")
    change_weather_credential(actor, "resume", "")
    assert not weather_credential_condition(account())
    settings.PYRACAST_OPENMETEO_API_KEY = "unannounced-credential"
    assert alarm_count("weather_history_stopped", AS_OF) == 1
    assert b"does not match attested generation #1" in weather.client.get(SETTINGS).content
    change_weather_credential(actor, "pause", "")
    with pytest.raises(ValidationError):
        change_weather_credential(actor, "attest", "release-unannounced-credential")
    change_weather_credential(actor, "attest", "release22")
    assert "weather_history_stopped" not in delivery_health(AS_OF).alarms
    assert not LogEntry.objects.filter(change_message__contains="unannounced-credential").exists()
    assert not WeatherService.objects.filter(
        credential_deployment_ref__contains="credential"
    ).exists()
    settings.SECRET_KEY_FALLBACKS = [settings.SECRET_KEY]
    settings.SECRET_KEY = token_hex(32)
    assert not weather_credential_condition(account())
    old = account().credential_fingerprint
    satellite_meter().prepare(SATELLITE, AS_OF)
    assert account().credential_fingerprint != old
    settings.SECRET_KEY_FALLBACKS = []
    assert not weather_credential_condition(account())
    settings.PYRACAST_OPENMETEO_API_KEY = "bad config"
    assert weather_credential_condition(account()) == "stale_credential_generation"


def test_invalid_pricing_and_duplicate_statements_leave_account_unchanged(
    weather: WeatherScenario,
) -> None:
    actor = Platform(weather.admin)
    for rules in (
        {"invalid": 1},
        {"forecast": "1.23456"},
        {"satellite": False},
        {"previous_runs": 0},
        {"base_hours": True},
        {"base_variables": 0},
    ):
        with pytest.raises(ValidationError):
            update_weather_terms(
                actor,
                expected_version=1,
                monthly_allowance=Decimal(90),
                reset_day=1,
                reset_hour_utc=0,
                max_processing_slots=1,
                max_pending_queue=2,
                weight_rules=dict(rules),
                reference="Price sheet",
            )
    for reference, weight in (("", "0"), ("Negative", "-1")):
        with pytest.raises(ValidationError):
            set_weather_unverified_exposure(
                actor,
                expected_revision=account().revision,
                unverified_opening_weight=Decimal(weight),
                reference=reference,
            )
    set_weather_unverified_exposure(
        actor,
        expected_revision=account().revision,
        unverified_opening_weight=Decimal("1.5"),
        reference="Statement estimate",
    )
    assert account().unverified_opening_weight == Decimal("1.5")
    assert WeatherTerms.objects.filter(service=account()).count() == 1
    update_weather_terms(
        actor,
        expected_version=1,
        monthly_allowance=Decimal(90),
        reset_day=9,
        reset_hour_utc=10,
        max_processing_slots=1,
        max_pending_queue=2,
        weight_rules={"base_hours": 24, "base_variables": 5},
        reference="Price sheet",
    )
    opening(weather)
    with pytest.raises(ValidationError):
        opening(weather)
    assert WeatherPeriod.objects.count() == 1
    meter = satellite_meter()
    for _ in range(2):
        meter.prepare(SATELLITE, AS_OF).before_send()
    with pytest.raises(OpenMeteoError, match="processing_busy"):
        meter.prepare(SATELLITE, AS_OF)
    assert WeatherPeriod.objects.get().ops_calls == 2


def test_diagnostics_yield_at_reservation_and_arm_and_refund_expired_work(
    weather: WeatherScenario,
) -> None:
    meter = diagnostic_meter(configured_access(), timezone.now)
    weather.clock.now = AS_OF.replace(hour=5, minute=29, second=59)
    pending = meter.prepare(DIAGNOSTIC, timezone.now())
    weather.clock.advance(SECOND)
    with pytest.raises(OpenMeteoError, match="live_priority"):
        pending.before_send()
    with pytest.raises(OpenMeteoError, match="live_priority"):
        meter.prepare(DIAGNOSTIC, timezone.now())
    weather.clock.now = AS_OF
    expired = meter.prepare(DIAGNOSTIC, AS_OF)
    weather.clock.advance(HOUR)
    with pytest.raises(OpenMeteoError, match="reservation_expired"):
        expired.before_send()
    assert WeatherUsage.objects.get().calls == 0
    assert WeatherReceipt.objects.filter(charge_refunded=True).count() == 2


def test_the_light_of_older_days_yields_to_an_open_morning_forecast(
    weather: WeatherScenario,
) -> None:
    weather.clock.now = AS_OF
    meter = satellite_meter(Usage.SATELLITE_BACKFILL)
    pending = meter.prepare(SATELLITE, AS_OF)
    MorningOpportunity.objects.create(
        latitude=Decimal("39.00"),
        longitude=Decimal("35.00"),
        mode=Mode.PAID,
        feed_contract_sha256=feed_contract_sha256(Mode.PAID),
        reference_at=AS_OF.replace(hour=5, minute=40, second=0, microsecond=0),
        check_at=AS_OF,
        timezone="Europe/Istanbul",
        status=MorningOpportunityStatus.PENDING,
        available_at=AS_OF,
    )
    with pytest.raises(OpenMeteoError, match="live_priority"):
        pending.before_send()
    with pytest.raises(OpenMeteoError, match="live_priority"):
        meter.prepare(SATELLITE, AS_OF)
    assert WeatherReceipt.objects.get().charge_refunded
    assert WeatherUsage.objects.get().calls == 0


def test_the_light_of_older_days_leaves_the_room_of_daily_work_alone(
    weather: WeatherScenario,
) -> None:
    weather.clock.now = AS_OF
    service = account()
    assert service.active_terms is not None
    before = capacity(service, service.active_terms, AS_OF)
    satellite_meter(Usage.SATELLITE_BACKFILL).prepare(SATELLITE, AS_OF).before_send()
    after = capacity(service, service.active_terms, AS_OF)
    assert (after.known_ops, after.history_weight) == (before.known_ops, before.history_weight)
    assert after.known_other == before.known_other + 1
    satellite_meter().prepare(SATELLITE, AS_OF).before_send()
    assert capacity(service, service.active_terms, AS_OF).known_ops == before.known_ops + 1


def test_verified_new_period_resolves_an_earlier_quota_incident(weather: WeatherScenario) -> None:
    weather.clock.now = AS_OF - 2 * DAY
    pending = satellite_meter().prepare(SATELLITE, timezone.now())
    pending.before_send()
    pending.finish(ExchangeOutcome(403, error_code="provider_quota_exceeded"), timezone.now())
    weather.clock.now = AS_OF
    verify_terms(weather)
    opening(weather)
    assert resolve(weather, "quota_renewal")
    assert not resolve_weather_incident(
        Platform(weather.admin),
        0,
        expected_generation=1,
        evidence_at=AS_OF,
        evidence_kind="quota_renewal",
        evidence_reference="Unknown",
    )
    satellite_meter().prepare(SATELLITE, AS_OF).before_send()
    assert WeatherPeriod.objects.get().ops_calls == 1


def test_no_terms_and_a_calendar_day_change_both_prevent_transmission(
    weather: WeatherScenario,
) -> None:
    meter = satellite_meter()
    weather.clock.now = AS_OF.replace(hour=23, minute=59, second=59)
    pending = meter.prepare(SATELLITE, timezone.now())
    weather.clock.advance(SECOND)
    with pytest.raises(OpenMeteoError, match="reservation_expired"):
        pending.before_send()
    assert WeatherUsage.objects.get().calls == 0
    WeatherService.objects.filter(mode="paid").update(active_terms=None)
    with pytest.raises(OpenMeteoError, match="no_safe_capacity_bound"):
        meter.prepare(SATELLITE, timezone.now())
    with pytest.raises(ValidationError):
        weather_account(timezone.now())
    assert WeatherReceipt.objects.get().charge_refunded


def test_repeated_overruns_require_terms_covering_the_highest_cost(
    weather: WeatherScenario,
) -> None:
    meter = satellite_meter()
    for cost in ("2.5", "4.5", "3"):
        pending = meter.prepare(SATELLITE, AS_OF)
        pending.before_send()
        pending.finish(ExchangeOutcome(200, Decimal(cost)), AS_OF)
    assert WeatherIncident.objects.get().observed_weight == Decimal("4.5")
    verify_terms(weather, satellite="3")
    with pytest.raises(ValidationError):
        resolve(weather, "pricing_updated")
    verify_terms(weather, satellite="4.5")
    assert resolve(weather, "pricing_updated")


def test_unidentifiable_point_or_month_cannot_be_refunded() -> None:
    receipt = WeatherReceipt(charge_bucket="repair")
    with pytest.raises(ValueError, match="Missing point"):
        point_charge(receipt, lock=True)
    receipt.point_latitude = Decimal(41)
    receipt.point_longitude = Decimal(28)
    with pytest.raises(ValueError, match="Missing repair month"):
        point_charge(receipt, lock=True)


def test_missing_request_shape_and_excess_cost_are_rejected_at_the_meter(
    weather: WeatherScenario,
) -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={}, headers={"X-RateLimit-Cost": "10001"})

    client_access = configured_access()
    meter = diagnostic_meter(client_access, timezone.now)
    with open_client(httpx.MockTransport(answer), meter=meter) as client:
        with pytest.raises(ValueError, match="Missing exchange specification"):
            get_json(client, client_access, Endpoint.FORECAST, "/", (), timezone.now, meter=meter)
        assert not WeatherReceipt.objects.exists()
        _, response = get_json(
            client,
            client_access,
            Endpoint.FORECAST,
            "/",
            (),
            timezone.now,
            meter=meter,
            spec=DIAGNOSTIC,
        )
    assert response.reported_cost_invalid
    assert WeatherReceipt.objects.get().reported_cost_status == "invalid_header"
    assert WeatherUsage.objects.get().billed_weight == 1
# Run once beside this change.
