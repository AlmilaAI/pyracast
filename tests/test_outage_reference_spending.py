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
from pyracast.background.deadlines import LEASE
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
from pyracast.method_forecasts.outage_reference_runtime import MAX_DAILY_SATELLITE_ATTEMPTS
from pyracast.method_forecasts.outage_runtime import (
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


@pytest.mark.usefixtures("paid_road_only")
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


# ---------------------------------------------------------------------------
# Round 1 pins: replay marker, R5 blocker clearing, R6 midnight debit, R11 missing service
# ---------------------------------------------------------------------------


def test_uncached_rescan_keeps_backfill_usage_and_guards_through_last_short_batch(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    approved_at = midday(date(2026, 7, 1))
    now = midday(date(2026, 7, 14))
    # 13-day history: July 1..July 13 (batch 1 = 11 days July 1..11, batch 2 = 2 days July 12..13).
    harness = make_unbound_plant(
        monkeypatch,
        approved_at=approved_at,
        first_day=date(2026, 7, 1),
        mounting_type=MountingType.TRACKING,
        label="replay-marker",
    )
    seed_satellite_matched_production(
        harness,
        day_range(date(2026, 7, 1), date(2026, 7, 14)),
        ghi_wm2=400.0,
        recorded_at=approved_at,
    )
    cfg = harness.configuration
    OutageReferenceDecision.objects.create(
        configuration=cfg,
        source=OutageReferenceSource.SATELLITE,
        evidence=decision_evidence(cfg),
    )
    scan = OutageDetectionScan.objects.create(
        plant=harness.plant,
        configuration=cfg,
        next_scan_at=now + timedelta(hours=2),
        processed_through=date(2026, 7, 13),
        data_status=DetectionDataStatus.AVAILABLE,
        checkpoint={
            "detector": initial_checkpoint()
            | reference_series(cfg, OutageReferenceSource.SATELLITE),
            "meter_identity": None,
        },
    )
    requests: list[httpx.Request] = []
    serve_satellite(monkeypatch, settings, steady(400.0, 400.0), requests)
    service = WeatherService.objects.select_related("active_terms").get(mode=Mode.PAID)
    assert service.active_terms is not None

    request_outage_rescan(Platform(harness.admin), harness.plant.pk, reason="Uncached 13d", now=now)

    # Batch 1: first 11 days (July 1..11) billed as SATELLITE_BACKFILL.
    drain_outage_queue(monkeypatch, now)
    assert len(requests) == 1
    scan.refresh_from_db()
    assert scan.processed_through == date(2026, 7, 11)
    assert WeatherUsage.objects.filter(usage_class=Usage.SATELLITE).count() == 0
    assert WeatherUsage.objects.get(usage_class=Usage.SATELLITE_BACKFILL).calls == 1

    # Simulate crash between batches: claim batch 2 without publishing, let lease expire.
    t_crash = scan.next_scan_at
    monkeypatch.setattr(timezone, "now", lambda: t_crash)
    crashed = _claim(scan.pk)
    assert crashed is not None
    assert crashed.start_day == date(2026, 7, 12)
    assert crashed.end_day == date(2026, 7, 13)
    t_after_crash = crashed.lease_end + timedelta(seconds=5)

    # Exhaust room.other while keeping the 20% operations reserve intact:
    # remaining 2-day batch MUST NOT spend the morning reserve.
    q = service.active_terms.monthly_allowance or Decimal(0)
    reserve = q * service.active_terms.operations_reserve_fraction
    WeatherService.objects.filter(pk=service.pk).update(unverified_opening_weight=q - reserve)
    drain_outage_queue(monkeypatch, t_after_crash)
    assert len(requests) == 1
    assert WeatherUsage.objects.filter(usage_class=Usage.SATELLITE).count() == 0
    scan.refresh_from_db()
    assert scan.processed_through == date(2026, 7, 11)

    # Restore non-ops room, open a morning slot guard -> backfill pre-send guard blocks batch 2.
    WeatherService.objects.filter(pk=service.pk).update(unverified_opening_weight=Decimal("100000"))
    t_guard = scan.next_scan_at
    slot = MethodSlotJob.objects.create(
        plant=harness.plant,
        slot_at=t_guard,
        available_at=t_guard + timedelta(minutes=1),
        status=SlotStatus.PENDING,
    )
    drain_outage_queue(monkeypatch, t_guard)
    assert len(requests) == 1
    slot.delete()

    # Clear guard -> batch 2 runs as SATELLITE_BACKFILL, leaves ops reserve untouched.
    drain_outage_queue(monkeypatch, t_guard)
    assert len(requests) == 2
    scan.refresh_from_db()
    assert scan.processed_through == date(2026, 7, 13)
    assert WeatherUsage.objects.filter(usage_class=Usage.SATELLITE).count() == 0
    assert WeatherUsage.objects.get(usage_class=Usage.SATELLITE_BACKFILL).calls == 2
    assert (
        WeatherReceipt.objects.filter(
            usage_class=Usage.SATELLITE_BACKFILL, purpose="outage_backfill"
        ).count()
        == 2
    )

    # Next day (July 15): replay is closed, so steady-state 1-day scan uses Usage.SATELLITE.
    next_day = midday(date(2026, 7, 15))
    OutageDetectionScan.objects.filter(pk=scan.pk).update(next_scan_at=next_day)
    drain_outage_queue(monkeypatch, next_day)
    assert len(requests) == 3
    assert WeatherUsage.objects.get(usage_class=Usage.SATELLITE).calls == 1


@pytest.mark.usefixtures("paid_road_only")
def test_resolved_satellite_blocker_clears_directly_into_cooldown_and_processing_busy(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    approved_at = midday(date(2026, 6, 1))
    now = midday(date(2026, 7, 11))
    harness = make_unbound_plant(
        monkeypatch,
        approved_at=approved_at,
        first_day=date(2026, 6, 1),
        mounting_type=MountingType.TRACKING,
        label="r5-clear",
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

    # 1. Enter actionable SATELLITE_ACCESS_UNAVAILABLE via paused admission (account_refusal).
    WeatherService.objects.filter(pk=service.pk).update(admission_paused=True)
    drain_outage_queue(monkeypatch, now)
    scan = OutageDetectionScan.objects.get(plant=harness.plant)
    assert (
        scan.reference_unresolved_reason
        == OutageReferenceUnresolvedReason.SATELLITE_ACCESS_UNAVAILABLE
    )
    assert WaitingStep.OUTAGE_REFERENCE_MISSING in waiting_steps(now).get(harness.region.pk, ())

    # Resume admission but clear opening weight alongside a 429 cooldown: blocker must NOT clear.
    t_still_blocked = now + timedelta(hours=2, minutes=10)
    WeatherService.objects.filter(pk=service.pk).update(
        admission_paused=False,
        unverified_opening_weight=None,
        rate_limited_until=t_still_blocked + timedelta(hours=4),
    )
    drain_outage_queue(monkeypatch, t_still_blocked)
    scan.refresh_from_db()
    assert (
        scan.reference_unresolved_reason
        == OutageReferenceUnresolvedReason.SATELLITE_ACCESS_UNAVAILABLE
    )

    # 2. Fix opening weight while shared 429 cooldown is STILL active -> blocker clears immediately!
    t_cooldown = t_still_blocked + timedelta(hours=3)
    WeatherService.objects.filter(pk=service.pk).update(
        unverified_opening_weight=Decimal("100000"),
        rate_limited_until=t_cooldown + timedelta(hours=2),
    )
    drain_outage_queue(monkeypatch, t_cooldown)
    scan.refresh_from_db()
    assert requests == []
    assert scan.reference_unresolved_reason == ""
    assert scan.next_scan_at >= t_cooldown + timedelta(hours=2)
    assert WaitingStep.OUTAGE_REFERENCE_MISSING not in waiting_steps(t_cooldown).get(
        harness.region.pk, ()
    )

    # 3. Re-enter SATELLITE_ACCESS_UNAVAILABLE via open ENDPOINT incident, then resolve it while
    # account is processing_busy (armed receipts filling max_processing_slots).
    t_ep = t_cooldown + timedelta(hours=3)
    WeatherService.objects.filter(pk=service.pk).update(rate_limited_until=None)
    day_midnight = datetime.combine(t_ep.date(), time.min, UTC)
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
    drain_outage_queue(monkeypatch, t_ep)
    scan.refresh_from_db()
    assert (
        scan.reference_unresolved_reason
        == OutageReferenceUnresolvedReason.SATELLITE_ACCESS_UNAVAILABLE
    )
    resolve_weather_incident(
        Platform(harness.admin),
        incident.pk,
        expected_generation=incident.generation,
        evidence_kind="endpoint_fixed",
        evidence_at=t_ep,
        evidence_reference="REF-R5",
        now=t_ep,
    )
    t_busy = t_ep + timedelta(hours=2, minutes=10)
    busy_spec = ExchangeSpec(
        Mode.PAID, Endpoint.SATELLITE, ExchangeKind.SATELLITE, "/v1/archive", 1, 24
    )
    busy_meter = DatabaseExchangeMeter(
        configured_access(), Usage.SATELLITE_BACKFILL, lambda: t_busy
    )
    armed_handles = [
        busy_meter.prepare(busy_spec, t_busy)
        for _ in range(service.active_terms.max_processing_slots)
    ]
    for handle in armed_handles:
        handle.before_send()
    drain_outage_queue(monkeypatch, t_busy)
    scan.refresh_from_db()
    assert requests == []
    assert scan.reference_unresolved_reason == ""
    assert WaitingStep.OUTAGE_REFERENCE_MISSING not in waiting_steps(t_busy).get(
        harness.region.pk, ()
    )


def test_clock_crossing_utc_midnight_during_gathering_and_replay_respects_daily_bounds(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    from pyracast.hosted_weather import accounting
    from pyracast.plants import measurements

    day1 = date(2026, 7, 11)
    day2 = date(2026, 7, 12)
    before_midnight = datetime(2026, 7, 11, 23, 57, 0, tzinfo=UTC)
    after_midnight = datetime(2026, 7, 12, 0, 1, 0, tzinfo=UTC)

    # (a) Gathering: debit runs on day1 (attempt 40 of 40), clock crosses midnight before prepare().
    gather = make_unbound_plant(
        monkeypatch,
        approved_at=midday(date(2026, 6, 1)),
        first_day=date(2026, 6, 1),
        mounting_type=MountingType.TRACKING,
        label="r6-gather",
    )
    seed_satellite_matched_production(
        gather,
        day_range(date(2026, 6, 1), date(2026, 7, 10)),
        ghi_wm2=400.0,
        recorded_at=midday(date(2026, 6, 1)),
    )
    gather_scan = OutageDetectionScan.objects.create(
        plant=gather.plant,
        configuration=gather.configuration,
        next_scan_at=before_midnight,
        data_status=DetectionDataStatus.REFERENCE_UNVERIFIED,
        satellite_attempt_day=day1,
        satellite_attempts=MAX_DAILY_SATELLITE_ATTEMPTS - 1,
    )
    gather_requests: list[httpx.Request] = []
    serve_satellite(monkeypatch, settings, steady(400.0, 400.0), gather_requests)

    clock = {"now": before_midnight}
    monkeypatch.setattr(timezone, "now", lambda: clock["now"])
    real_fetch = outage_runtime.fetch_satellite

    def cross_before_prepare(req: Any, access: Any, **opts: Any) -> Any:
        # Advance clock past UTC midnight after debit_satellite_attempt committed on day1.
        clock["now"] = after_midnight
        return real_fetch(req, access, **opts)

    monkeypatch.setattr(outage_runtime, "fetch_satellite", cross_before_prepare)
    deliver_outage_detection(gather_scan.pk)

    assert gather_requests == []
    gather_scan.refresh_from_db()
    assert gather_scan.claimed_until is None
    assert gather_scan.satellite_attempt_day == day1
    assert gather_scan.satellite_attempts == MAX_DAILY_SATELLITE_ATTEMPTS

    # Next claim on day2 debits day2 and sends the request cleanly.
    monkeypatch.setattr(outage_runtime, "fetch_satellite", real_fetch)
    clock["now"] = after_midnight + timedelta(seconds=5)
    deliver_outage_detection(gather_scan.pk)
    assert len(gather_requests) == 1
    gather_scan.refresh_from_db()
    assert gather_scan.satellite_attempt_day == day2
    assert gather_scan.satellite_attempts == 1

    # (b) Replay crossing midnight during select_measurements (before debit):
    # claim started at 23:57 on day1 (day1 already at cap=40), measurements finish at 00:01 day2.
    replay = make_unbound_plant(
        monkeypatch,
        approved_at=midday(date(2026, 6, 1)),
        first_day=date(2026, 6, 1),
        mounting_type=MountingType.TRACKING,
        label="r6-replay",
        admin=gather.admin,
    )
    seed_satellite_matched_production(
        replay,
        day_range(date(2026, 6, 1), date(2026, 7, 10)),
        ghi_wm2=400.0,
        recorded_at=midday(date(2026, 6, 1)),
    )
    r_cfg = replay.configuration
    OutageReferenceDecision.objects.create(
        configuration=r_cfg,
        source=OutageReferenceSource.SATELLITE,
        evidence=decision_evidence(r_cfg),
    )
    replay_scan = OutageDetectionScan.objects.create(
        plant=replay.plant,
        configuration=r_cfg,
        next_scan_at=before_midnight,
        data_status=DetectionDataStatus.PENDING,
        satellite_attempt_day=day1,
        satellite_attempts=MAX_DAILY_SATELLITE_ATTEMPTS,
        checkpoint={
            "detector": initial_checkpoint()
            | reference_series(r_cfg, OutageReferenceSource.SATELLITE),
            "meter_identity": None,
        },
    )
    replay_requests: list[httpx.Request] = []
    serve_satellite(monkeypatch, settings, steady(400.0, 400.0), replay_requests)

    clock["now"] = before_midnight
    monkeypatch.setattr(timezone, "now", lambda: clock["now"])
    real_select = measurements.select_measurements

    def slow_select(*args: Any, **kwargs: Any) -> Any:
        result = real_select(*args, **kwargs)
        clock["now"] = after_midnight
        return result

    monkeypatch.setattr(outage_runtime, "select_measurements", slow_select)
    deliver_outage_detection(replay_scan.pk)
    monkeypatch.setattr(outage_runtime, "select_measurements", real_select)

    # Debit ran after locks at 00:01 day2, so it charged day2 (not day1) and succeeded.
    assert len(replay_requests) == 1
    replay_scan.refresh_from_db()
    assert replay_scan.satellite_attempt_day == day2
    assert replay_scan.satellite_attempts == 1

    # (c) Replay crossing midnight between reserve_receipt (prepare) and before_send:
    # debited on day2 (attempt 40), crosses to day3 before send -> receipt refunded, 0 sent.
    day3 = date(2026, 7, 13)
    before_midnight_2 = datetime(2026, 7, 12, 23, 57, 0, tzinfo=UTC)
    after_midnight_3 = datetime(2026, 7, 13, 0, 1, 0, tzinfo=UTC)
    OutageDetectionScan.objects.filter(pk=replay_scan.pk).update(
        next_scan_at=before_midnight_2,
        claimed_until=None,
        satellite_attempt_day=day2,
        satellite_attempts=MAX_DAILY_SATELLITE_ATTEMPTS - 1,
    )
    clock["now"] = before_midnight_2
    real_reserve = accounting.reserve_receipt

    def cross_after_reserve(*args: Any, **kwargs: Any) -> Any:
        receipt = real_reserve(*args, **kwargs)
        clock["now"] = after_midnight_3
        return receipt

    from pyracast.method_forecasts import weather_requests

    monkeypatch.setattr(weather_requests, "reserve_receipt", cross_after_reserve)
    deliver_outage_detection(replay_scan.pk)
    monkeypatch.setattr(weather_requests, "reserve_receipt", real_reserve)

    # Request was NOT sent on day3 under day2's debit, receipt was refunded, and day2 stays at 40.
    assert len(replay_requests) == 1
    replay_scan.refresh_from_db()
    assert replay_scan.satellite_attempt_day == day2
    assert replay_scan.satellite_attempts == MAX_DAILY_SATELLITE_ATTEMPTS
    cancelled = WeatherReceipt.objects.filter(status=AttemptStatus.CANCELLED_UNSENT).latest("pk")
    assert cancelled.charge_refunded is True

    # Next claim on day3 debits day3 and sends cleanly; reaching 40 on day3 stops further sends.
    clock["now"] = after_midnight_3 + timedelta(seconds=5)
    deliver_outage_detection(replay_scan.pk)
    assert len(replay_requests) == 2
    replay_scan.refresh_from_db()
    assert replay_scan.satellite_attempt_day == day3
    assert replay_scan.satellite_attempts == 1
    OutageDetectionScan.objects.filter(pk=replay_scan.pk).update(
        next_scan_at=clock["now"],
        satellite_attempts=MAX_DAILY_SATELLITE_ATTEMPTS,
    )
    deliver_outage_detection(replay_scan.pk)
    assert len(replay_requests) == 2


def test_missing_paid_weather_service_records_satellite_access_unavailable_without_transport(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    approved_at = midday(date(2026, 6, 1))
    now = midday(date(2026, 7, 11))
    harness = make_unbound_plant(
        monkeypatch,
        approved_at=approved_at,
        first_day=date(2026, 6, 1),
        mounting_type=MountingType.TRACKING,
        label="r11-missing-service",
    )
    seed_satellite_matched_production(
        harness,
        day_range(date(2026, 6, 1), date(2026, 7, 10)),
        ghi_wm2=400.0,
        recorded_at=approved_at,
    )
    requests: list[httpx.Request] = []
    serve_satellite(monkeypatch, settings, steady(400.0, 400.0), requests)

    from django.db import connection

    with connection.cursor() as cursor:
        cursor.execute("TRUNCATE TABLE hosted_weather_weatherservice CASCADE")

    drain_outage_queue(monkeypatch, now)
    scan = OutageDetectionScan.objects.get(plant=harness.plant)
    assert (
        scan.reference_unresolved_reason
        == OutageReferenceUnresolvedReason.SATELLITE_ACCESS_UNAVAILABLE
    )
    assert scan.satellite_attempts == 0
    assert requests == []
    assert WaitingStep.OUTAGE_REFERENCE_MISSING in waiting_steps(now).get(harness.region.pk, ())


def test_lost_claim_before_satellite_debit_exits_without_sending_or_overwriting_competitor(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    from pyracast.plants import measurements

    attempt_day = date(2026, 7, 11)
    now = midday(attempt_day)
    later = now + LEASE + timedelta(seconds=1)
    harness = make_unbound_plant(
        monkeypatch,
        approved_at=midday(date(2026, 6, 1)),
        first_day=date(2026, 6, 1),
        mounting_type=MountingType.TRACKING,
        label="lost-claim-debit",
    )
    seed_satellite_matched_production(
        harness,
        day_range(date(2026, 6, 1), date(2026, 7, 10)),
        ghi_wm2=400.0,
        recorded_at=midday(date(2026, 6, 1)),
    )
    cfg = harness.configuration
    OutageReferenceDecision.objects.create(
        configuration=cfg,
        source=OutageReferenceSource.SATELLITE,
        evidence=decision_evidence(cfg),
    )
    scan = OutageDetectionScan.objects.create(
        plant=harness.plant,
        configuration=cfg,
        processed_through=date(2026, 7, 9),
        scanned_from=date(2026, 6, 1),
        next_scan_at=now,
        data_status=DetectionDataStatus.AVAILABLE,
        satellite_attempt_day=attempt_day,
        satellite_attempts=3,
        checkpoint={
            "detector": initial_checkpoint()
            | reference_series(cfg, OutageReferenceSource.SATELLITE),
            "meter_identity": None,
            "generation": "initial-gen",
        },
    )
    requests: list[httpx.Request] = []
    serve_satellite(monkeypatch, settings, steady(400.0, 400.0), requests)

    clock = {"now": now}
    monkeypatch.setattr(timezone, "now", lambda: clock["now"])
    real_select = measurements.select_measurements
    competitor_state: dict[str, Any] = {}
    select_calls = 0

    def lose_claim_before_debit(*args: Any, **kwargs: Any) -> Any:
        nonlocal select_calls
        select_calls += 1
        result = real_select(*args, **kwargs)
        clock["now"] = later
        request_outage_rescan(
            Platform(harness.admin),
            harness.plant.pk,
            reason="Competing worker rescan",
            now=later,
        )
        competitor = _claim(scan.pk, later)
        assert competitor is not None
        taken = OutageDetectionScan.objects.get(pk=scan.pk)
        competitor_state["claimed_until"] = taken.claimed_until
        competitor_state["generation"] = taken.checkpoint["generation"]
        competitor_state["data_status"] = taken.data_status
        competitor_state["processed_through"] = taken.processed_through
        return result

    monkeypatch.setattr(outage_runtime, "select_measurements", lose_claim_before_debit)
    deliver_outage_detection(scan.pk)

    assert select_calls == 1
    assert requests == []
    scan.refresh_from_db()
    assert scan.satellite_attempt_day == attempt_day
    assert scan.satellite_attempts == 3
    assert competitor_state["claimed_until"] == later + LEASE
    assert competitor_state["generation"] != "initial-gen"
    assert competitor_state["data_status"] == DetectionDataStatus.PENDING
    assert scan.claimed_until == competitor_state["claimed_until"]
    assert scan.checkpoint["generation"] == competitor_state["generation"]
    assert scan.data_status == competitor_state["data_status"]
    assert scan.processed_through == competitor_state["processed_through"]
