from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any

import httpx
import pytest
from django.conf import LazySettings
from django.urls import reverse
from django.utils import timezone
from dramatiq.brokers.stub import StubBroker

from pyracast.accounts.authorization import Platform
from pyracast.hosted_weather.capacity import capacity
from pyracast.hosted_weather.contracts import feed_contract_sha256
from pyracast.hosted_weather.models import (
    AttemptStatus,
    IncidentKind,
    MorningOpportunity,
    MorningOpportunityStatus,
    Usage,
    WeatherIncident,
    WeatherReceipt,
    WeatherService,
    WeatherUsage,
)
from pyracast.incidents.detection_state import (
    DetectionDataStatus,
    OutageDetectionScan,
    OutageReferenceDecision,
    OutageReferenceSource,
    OutageReferenceUnresolvedReason,
)
from pyracast.irradiance import local_day_bounds
from pyracast.method_forecasts import outage_runtime
from pyracast.method_forecasts.models import MethodSlotJob, SlotStatus
from pyracast.method_forecasts.outage_runtime import (
    MAX_DAILY_SATELLITE_ATTEMPTS,
    _claim,
    deliver_outage_detection,
    dispatch_outage_detection,
    request_outage_rescan,
)
from pyracast.method_forecasts.outage_sources import satellite_request
from pyracast.method_forecasts.weather_accounts import (
    resolve_weather_incident,
    update_weather_terms,
    weather_account,
)
from pyracast.method_forecasts.weather_requests import (
    DatabaseExchangeMeter,
    fetch_outage_satellite,
)
from pyracast.openmeteo.access import Mode, configured_access
from pyracast.openmeteo.client import Endpoint, ExchangeKind, ExchangeSpec, OpenMeteoError
from pyracast.orchestration.delivery_health import delivery_health
from pyracast.orchestration.kinds import OUTAGE_DETECTION
from pyracast.orchestration.waiting_steps import WaitingStep, waiting_steps
from pyracast.plants.models import MountingType
from pyracast.plants.outage_signals import initial_checkpoint
from tests.support.api import verified_admin
from tests.support.outage_reference import (
    day_range,
    drain_outage_queue,
    make_unbound_plant,
    midday,
    seed_satellite_matched_production,
)
from tests.support.outage_scan import decision_evidence, reference_series
from tests.support.satellite import serve_satellite, steady

pytestmark = pytest.mark.django_db(transaction=True)

DAY = timedelta(days=1)


# ---------------------------------------------------------------------------
# 40/UTC-day cap across build, replay, crashes, and rescan_outages
# ---------------------------------------------------------------------------


def test_daily_cap_of_40_spans_build_crashes_rescan_and_replay_with_exact_midnight_deferral(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    # 400-day plant history starting 2026-03-01 (evaluated on 2027-04-06: 401 days, capped at 400).
    approved_at = midday(date(2026, 3, 1))
    now = midday(date(2027, 4, 6))
    harness = make_unbound_plant(
        monkeypatch,
        approved_at=approved_at,
        first_day=date(2026, 3, 1),
        mounting_type=MountingType.TRACKING,
        label="cap-build",
    )
    # Seed enough production across the 400-day span to pass measured gate cleanly.
    seed_satellite_matched_production(
        harness,
        [
            *day_range(date(2026, 3, 2), date(2026, 4, 15)),
            *day_range(date(2027, 3, 1), date(2027, 4, 5)),
        ],
        ghi_wm2=400.0,
        recorded_at=approved_at,
    )
    requests: list[httpx.Request] = []
    # Trigger 6 transient 503s early so 37 real batches + 6 retries > 40 on the same UTC day.
    failures_left = {"count": 6}
    serve_satellite(monkeypatch, settings, steady(400.0, 400.0), requests)
    real_fetch = outage_runtime.fetch_satellite
    attempts_sent = {"count": 0}

    def flaky_fetch(req: Any, access: Any, **opts: Any) -> Any:
        attempts_sent["count"] += 1
        if failures_left["count"] > 0:
            failures_left["count"] -= 1
            raise OpenMeteoError("provider_request_failed", retryable=True, status_code=503)
        return real_fetch(req, access, **opts)

    monkeypatch.setattr(outage_runtime, "fetch_satellite", flaky_fetch)

    t = now
    next_midnight = datetime(2027, 4, 7, 0, 0, tzinfo=UTC)
    for step in range(55):
        if step == 10:
            # Mid-day rescan_outages MUST NOT reset the plant's daily satellite attempt counter.
            request_outage_rescan(
                Platform(harness.admin), harness.plant.pk, reason="Cap invariance", now=t
            )
        drain_outage_queue(monkeypatch, t)
        scan = OutageDetectionScan.objects.get(plant=harness.plant)
        if scan.next_scan_at >= next_midnight:
            break
        t = max(t + timedelta(seconds=1), scan.next_scan_at)
        if t >= next_midnight:
            break

    scan = OutageDetectionScan.objects.get(plant=harness.plant)
    assert attempts_sent["count"] == MAX_DAILY_SATELLITE_ATTEMPTS == 40
    assert scan.satellite_attempts == 40
    assert scan.satellite_attempt_day == date(2027, 4, 6)
    assert scan.next_scan_at == next_midnight
    # Reaching the cap does NOT page platform admins or raise unresolved alarm.
    assert WaitingStep.OUTAGE_REFERENCE_MISSING not in waiting_steps(t).get(harness.region.pk, ())
    assert delivery_health(t).counts["steps_waiting_for_platform_admin"] == 0

    # Even dispatching again before midnight sends 0 extra requests.
    drain_outage_queue(monkeypatch, next_midnight - timedelta(seconds=10))
    assert attempts_sent["count"] == 40

    # Next UTC day resets the counter and finishes gathering + decision!
    t2 = next_midnight + timedelta(minutes=1)
    for _ in range(15):
        drain_outage_queue(monkeypatch, t2)
        if OutageReferenceDecision.objects.filter(configuration__plant=harness.plant).exists():
            break
        scan = OutageDetectionScan.objects.get(plant=harness.plant)
        t2 = max(t2 + timedelta(seconds=1), scan.next_scan_at)
    assert OutageReferenceDecision.objects.filter(configuration__plant=harness.plant).count() == 1

    # Now prove replay cap deferral (via ScanResult.next_scan_at, preserving PENDING):
    # A decided plant without cached GHI hitting 40 attempts mid-replay defers to next UTC midnight.
    replay_plant = make_unbound_plant(
        monkeypatch,
        approved_at=midday(date(2026, 8, 1)),
        first_day=date(2026, 8, 1),
        mounting_type=MountingType.TRACKING,
        label="cap-replay",
    )
    replay_now = midday(date(2026, 9, 25))
    seed_satellite_matched_production(
        replay_plant,
        day_range(date(2026, 8, 1), date(2026, 9, 24)),
        ghi_wm2=400.0,
        recorded_at=approved_at,
    )
    cfg = replay_plant.configuration
    OutageReferenceDecision.objects.create(
        configuration=cfg,
        source=OutageReferenceSource.SATELLITE,
        evidence=decision_evidence(cfg),
    )
    replay_scan = OutageDetectionScan.objects.create(
        plant=replay_plant.plant,
        configuration=cfg,
        next_scan_at=replay_now,
        data_status=DetectionDataStatus.PENDING,
        satellite_attempt_day=date(2026, 9, 25),
        satellite_attempts=MAX_DAILY_SATELLITE_ATTEMPTS,
        checkpoint={
            "detector": initial_checkpoint()
            | reference_series(cfg, OutageReferenceSource.SATELLITE),
            "meter_identity": None,
        },
    )
    replay_requests: list[httpx.Request] = []
    serve_satellite(monkeypatch, settings, steady(400.0, 400.0), replay_requests)

    drain_outage_queue(monkeypatch, replay_now)
    assert replay_requests == []
    replay_scan.refresh_from_db()
    assert replay_scan.data_status == DetectionDataStatus.PENDING
    assert replay_scan.next_scan_at == datetime(2026, 9, 26, 0, 0, tzinfo=UTC)
    assert WaitingStep.OUTAGE_REFERENCE_MISSING not in waiting_steps(replay_now).get(
        replay_plant.region.pk, ()
    )

    # Next UTC day resumes replay cleanly!
    drain_outage_queue(monkeypatch, datetime(2026, 9, 26, 0, 1, tzinfo=UTC))
    assert len(replay_requests) == 1
    replay_scan.refresh_from_db()
    assert replay_scan.processed_through == date(2026, 8, 11)


# ---------------------------------------------------------------------------
# Usage.SATELLITE_BACKFILL accounting, room.other, incidents and Settings
# ---------------------------------------------------------------------------


def test_satellite_backfill_uses_non_operations_room_and_enforces_blockers_vs_backoff(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    approved_at = midday(date(2026, 6, 1))
    now = midday(date(2026, 7, 11))
    harness = make_unbound_plant(
        monkeypatch,
        approved_at=approved_at,
        first_day=date(2026, 6, 1),
        mounting_type=MountingType.TRACKING,
        label="backfill-room",
    )
    seed_satellite_matched_production(
        harness,
        day_range(date(2026, 6, 1), date(2026, 7, 10)),
        ghi_wm2=400.0,
        recorded_at=approved_at,
    )
    requests: list[httpx.Request] = []
    serve_satellite(monkeypatch, settings, steady(400.0, 400.0), requests)

    service = WeatherService.objects.select_related("active_terms").get(mode=Mode.PAID)
    assert service.active_terms is not None
    before_room = capacity(service, service.active_terms, now)

    # Gather 1 backfill batch during automatic reference build.
    drain_outage_queue(monkeypatch, now)
    assert len(requests) == 1

    # Verify WeatherReceipt and WeatherUsage: SATELLITE_BACKFILL, outage_backfill, site_scoped=True.
    receipt = WeatherReceipt.objects.get()
    assert receipt.usage_class == Usage.SATELLITE_BACKFILL
    assert receipt.purpose == "outage_backfill"
    assert receipt.site_scoped is True
    usage = WeatherUsage.objects.get(usage_class=Usage.SATELLITE_BACKFILL)
    assert usage.calls == 1

    # Spends room.other, leaves operations reserve & HISTORY monthly guard untouched!
    after_room = capacity(service, service.active_terms, now)
    assert after_room.known_ops == before_room.known_ops == 0
    assert after_room.known_other == before_room.known_other + usage.billed_weight
    assert after_room.history_calls == 0
    assert after_room.history_weight == 0

    # Settings weather account renders backfill under "History and preparation", not "Operations".
    monkeypatch.setattr(timezone, "now", lambda: now)
    account = weather_account(now)
    totals: Any = account["totals"]
    assert totals["history"][0] == 1
    assert totals["operations"][0] == 0
    admin_client, _ = verified_admin()
    settings_html = admin_client.get(reverse("admin:workspace_settings")).content.decode()
    assert "History and preparation: 1 calls" in settings_html

    # Steady-state daily scan (<= RECENT_RETRY_DAYS) uses Usage.SATELLITE in Operations!
    steady_plant = make_unbound_plant(
        monkeypatch,
        approved_at=approved_at,
        first_day=date(2026, 6, 1),
        mounting_type=MountingType.TRACKING,
        label="steady-ops",
        admin=harness.admin,
    )
    seed_satellite_matched_production(
        steady_plant, [date(2026, 7, 10)], ghi_wm2=400.0, recorded_at=approved_at
    )
    s_cfg = steady_plant.configuration
    OutageReferenceDecision.objects.create(
        configuration=s_cfg,
        source=OutageReferenceSource.SATELLITE,
        evidence=decision_evidence(s_cfg),
    )
    OutageDetectionScan.objects.create(
        plant=steady_plant.plant,
        configuration=s_cfg,
        next_scan_at=now,
        processed_through=date(2026, 7, 9),
        data_status=DetectionDataStatus.AVAILABLE,
        checkpoint={
            "detector": initial_checkpoint()
            | reference_series(s_cfg, OutageReferenceSource.SATELLITE),
            "meter_identity": None,
        },
    )
    drain_outage_queue(monkeypatch, now)
    assert WeatherUsage.objects.filter(usage_class=Usage.SATELLITE, calls=1).exists()
    ops_totals: Any = weather_account(now)["totals"]
    assert ops_totals["operations"][0] == 1

    # Clearing unverified_opening_weight -> no_safe_capacity_bound -> satellite_access_unavailable!
    t_block = now + timedelta(minutes=10)
    WeatherService.objects.filter(pk=service.pk).update(unverified_opening_weight=None)
    drain_outage_queue(monkeypatch, t_block)
    scan = OutageDetectionScan.objects.get(plant=harness.plant)
    assert (
        scan.reference_unresolved_reason
        == OutageReferenceUnresolvedReason.SATELLITE_ACCESS_UNAVAILABLE
    )
    assert WaitingStep.OUTAGE_REFERENCE_MISSING in waiting_steps(t_block).get(harness.region.pk, ())

    # Restoring opening weight + open IncidentKind.ENDPOINT -> still satellite_access_unavailable.
    WeatherService.objects.filter(pk=service.pk).update(unverified_opening_weight=Decimal("100000"))
    day_midnight = datetime.combine(t_block.date(), time.min, UTC)
    incident = WeatherIncident.objects.create(
        service=service,
        kind=IncidentKind.ENDPOINT,
        scope="endpoint",
        scope_key="endpoint:satellite",
        endpoint=Endpoint.SATELLITE,
        credential_generation=service.credential_generation,
        generation=1,
        opened_at=day_midnight,
        last_observed_at=day_midnight,
        site_scoped_origin=True,
        status="open",
    )
    t_ep = t_block + timedelta(hours=3)
    drain_outage_queue(monkeypatch, t_ep)
    scan.refresh_from_db()
    assert (
        scan.reference_unresolved_reason
        == OutageReferenceUnresolvedReason.SATELLITE_ACCESS_UNAVAILABLE
    )

    # Closing ENDPOINT and opening IncidentKind.PRICE -> also satellite_access_unavailable!
    resolve_weather_incident(
        Platform(harness.admin),
        incident.pk,
        expected_generation=incident.generation,
        evidence_kind="endpoint_fixed",
        evidence_at=t_ep,
        evidence_reference="REF-EP",
        now=t_ep,
    )
    ep_midnight = datetime.combine(t_ep.date(), time.min, UTC)
    price_inc = WeatherIncident.objects.create(
        service=service,
        kind=IncidentKind.PRICE,
        scope="endpoint",
        scope_key="endpoint:satellite:satellite",
        endpoint=Endpoint.SATELLITE,
        exchange_kind=ExchangeKind.SATELLITE,
        credential_generation=service.credential_generation,
        generation=2,
        opened_at=ep_midnight,
        last_observed_at=ep_midnight,
        site_scoped_origin=True,
        status="open",
    )
    t_pr = t_ep + timedelta(hours=3)
    drain_outage_queue(monkeypatch, t_pr)
    scan.refresh_from_db()
    assert (
        scan.reference_unresolved_reason
        == OutageReferenceUnresolvedReason.SATELLITE_ACCESS_UNAVAILABLE
    )
    service.refresh_from_db()
    assert service.active_terms is not None
    monkeypatch.setattr(timezone, "now", lambda: t_pr)
    update_weather_terms(
        Platform(harness.admin),
        expected_version=service.active_terms.version,
        monthly_allowance=service.active_terms.monthly_allowance or Decimal("5000000"),
        reset_day=service.active_terms.reset_day or 1,
        reset_hour_utc=service.active_terms.reset_hour_utc or 0,
        max_processing_slots=service.active_terms.max_processing_slots,
        max_pending_queue=service.active_terms.max_pending_queue,
        weight_rules={**service.active_terms.weight_rules, "satellite": "1"},
        reference="REF-TERMS",
    )
    resolve_weather_incident(
        Platform(harness.admin),
        price_inc.pk,
        expected_generation=price_inc.generation,
        evidence_kind="pricing_updated",
        evidence_at=t_pr,
        evidence_reference="REF-PR",
        now=t_pr,
    )

    # insufficient_capacity (exhaust non-ops room while leaving operations reserve intact):
    # clears satellite_access_unavailable and backs off quietly with 0 alarms!
    service.refresh_from_db()
    assert service.active_terms is not None
    # Exhaust non-ops room via unverified_opening_weight = monthly_allowance - reserve.
    q = service.active_terms.monthly_allowance or Decimal(0)
    reserve = q * service.active_terms.operations_reserve_fraction
    WeatherService.objects.filter(pk=service.pk).update(unverified_opening_weight=q - reserve)
    t_cap = t_pr + timedelta(hours=3)
    before_cap_reqs = len(requests)
    drain_outage_queue(monkeypatch, t_cap)
    assert len(requests) == before_cap_reqs
    scan.refresh_from_db()
    assert scan.reference_unresolved_reason == ""
    assert WaitingStep.OUTAGE_REFERENCE_MISSING not in waiting_steps(t_cap).get(
        harness.region.pk, ()
    )

    # Shared 429 cooldown backs off quietly past rate_limited_until with 0 alarms.
    WeatherService.objects.filter(pk=service.pk).update(
        unverified_opening_weight=Decimal("100000"),
        rate_limited_until=t_cap + timedelta(hours=4),
    )
    t_429 = t_cap + timedelta(hours=3)
    drain_outage_queue(monkeypatch, t_429)
    scan.refresh_from_db()
    assert scan.reference_unresolved_reason == ""
    assert scan.next_scan_at >= t_cap + timedelta(hours=4)


# ---------------------------------------------------------------------------
# Morning yield at dispatch, claim, prepare and before_send
# ---------------------------------------------------------------------------


def test_backfill_yields_to_morning_windows_slots_and_opportunities_across_all_gates(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    approved_at = midday(date(2026, 6, 1))
    off_peak = datetime(2026, 7, 11, 12, 0, tzinfo=UTC)
    morning_win = datetime(2026, 7, 11, 5, 42, tzinfo=UTC)
    harness = make_unbound_plant(
        monkeypatch,
        approved_at=approved_at,
        first_day=date(2026, 6, 1),
        mounting_type=MountingType.TRACKING,
        label="morning-yield",
    )
    seed_satellite_matched_production(
        harness,
        day_range(date(2026, 6, 1), date(2026, 7, 10)),
        ghi_wm2=400.0,
        recorded_at=approved_at,
    )
    requests: list[httpx.Request] = []
    serve_satellite(monkeypatch, settings, steady(400.0, 400.0), requests)

    scan = OutageDetectionScan.objects.create(
        plant=harness.plant,
        configuration=harness.configuration,
        next_scan_at=morning_win,
        data_status=DetectionDataStatus.REFERENCE_UNVERIFIED,
    )
    broker = StubBroker()
    actor = OUTAGE_DETECTION.make_actor(broker)

    # 1. During update_windows: dispatch, _claim, deliver, prepare and before_send all yield.
    assert dispatch_outage_detection(actor, now=morning_win) == 0
    monkeypatch.setattr(timezone, "now", lambda: morning_win)
    assert _claim(scan.pk) is None
    deliver_outage_detection(scan.pk)
    assert requests == []

    # 2. During an open MethodSlotJob (catch-up / late recovery outside update_windows):
    slot = MethodSlotJob.objects.create(
        plant=harness.plant,
        slot_at=off_peak,
        available_at=off_peak + timedelta(minutes=1),
        status=SlotStatus.PENDING,
    )
    OutageDetectionScan.objects.filter(pk=scan.pk).update(next_scan_at=off_peak)
    assert dispatch_outage_detection(actor, now=off_peak) == 0
    monkeypatch.setattr(timezone, "now", lambda: off_peak)
    assert _claim(scan.pk) is None
    deliver_outage_detection(scan.pk)
    assert requests == []

    # prepare() refuses with live_priority for Usage.SATELLITE_BACKFILL.
    access = configured_access()
    req = satellite_request(
        harness.configuration,
        local_day_bounds(date(2026, 6, 1), harness.configuration.timezone)[0],
        local_day_bounds(date(2026, 6, 2), harness.configuration.timezone)[1],
    )
    assert req is not None
    with pytest.raises(OpenMeteoError, match="live_priority"):
        fetch_outage_satellite(
            req,
            access,
            now=lambda: off_peak,
            transport=httpx.MockTransport(lambda _: httpx.Response(200)),
            usage=Usage.SATELLITE_BACKFILL,
        )
    slot.delete()

    # 3. During an open MorningOpportunity: dispatch, _claim and before_send yield (refunding).
    spec = ExchangeSpec(Mode.PAID, Endpoint.SATELLITE, ExchangeKind.SATELLITE, "/v1/archive", 1, 24)
    meter = DatabaseExchangeMeter(access, Usage.SATELLITE_BACKFILL, lambda: off_peak)
    # Prepare succeeds while no morning work is open (creates RESERVED receipt).
    pending = meter.prepare(spec, off_peak)
    receipt = WeatherReceipt.objects.get(token=pending.token)
    assert receipt.status == AttemptStatus.RESERVED

    # MorningOpportunity opens right before transport before_send!
    opp = MorningOpportunity.objects.create(
        latitude=Decimal("39.00"),
        longitude=Decimal("35.00"),
        mode=Mode.PAID,
        feed_contract_sha256=feed_contract_sha256(Mode.PAID),
        reference_at=off_peak.replace(hour=5, minute=40),
        check_at=off_peak + timedelta(minutes=2),
        timezone="Europe/Istanbul",
        status=MorningOpportunityStatus.PENDING,
        available_at=off_peak + timedelta(minutes=2),
    )
    assert dispatch_outage_detection(actor, now=off_peak) == 0
    assert _claim(scan.pk) is None
    with pytest.raises(OpenMeteoError, match="live_priority"):
        pending.before_send()

    # Unsent receipt was refunded cleanly (0 net calls, 0 net weight)!
    receipt.refresh_from_db()
    assert receipt.status == AttemptStatus.CANCELLED_UNSENT
    assert receipt.charge_refunded is True
    assert WeatherUsage.objects.get(usage_class=Usage.SATELLITE_BACKFILL).calls == 0

    # Once MorningOpportunity closes, normal gathering proceeds!
    MorningOpportunity.objects.filter(pk=opp.pk).update(status=MorningOpportunityStatus.SUPERSEDED)
    drain_outage_queue(monkeypatch, off_peak)
    assert len(requests) == 1
