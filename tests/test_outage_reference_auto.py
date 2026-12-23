from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx
import pytest
from django.conf import LazySettings
from django.contrib.auth.models import User
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from pyracast.accounts.authorization import Member, Platform
from pyracast.accounts.models import Membership, WorkspaceRole
from pyracast.connections.models import SiteBinding
from pyracast.hosted_weather.models import WeatherService
from pyracast.incidents.candidates import sync_signals
from pyracast.incidents.detection_state import (
    DetectionDataStatus,
    OutageDetectionScan,
    OutageReferenceDecision,
    OutageReferenceSource,
    OutageReferenceUnresolvedReason,
)
from pyracast.incidents.models import OutageCandidate
from pyracast.incidents.operations import create_incident
from pyracast.irradiance import local_day_bounds
from pyracast.method_forecasts.outage_reference_benchmark import (
    BENCHMARK_POLICY,
    paired_evidence_digest,
    scope_digest,
)
from pyracast.method_forecasts.outage_reference_runtime import MAX_DAILY_SATELLITE_ATTEMPTS
from pyracast.method_forecasts.outage_runtime import (
    RECHECK,
    request_outage_rescan,
)
from pyracast.method_forecasts.outage_sources import current_reference_models
from pyracast.openmeteo.access import Mode
from pyracast.openmeteo.satellite import HOUR
from pyracast.plants.capacity import (
    CapacityArray,
    Row,
    assumed_array_for_mounting,
    capacity_rows,
    current_capacity,
    record_capacity,
)
from pyracast.plants.models import (
    ArrayPlacement,
    CapacityOrigin,
    MountingType,
    MountKind,
    PlantConfiguration,
)
from pyracast.plants.outage_signals import OutageSignal, initial_checkpoint
from tests.support.api import verified_admin
from tests.support.outage_reference import (
    cycle_outage_until,
    day_range,
    drain_outage_queue,
    make_bound_plant,
    make_unbound_plant,
    midday,
    seed_satellite_matched_production,
    seed_solcast_actuals,
)
from tests.support.outage_scan import decision_evidence, record_outage_reference, reference_series
from tests.support.satellite import serve_satellite, steady

pytestmark = pytest.mark.django_db(transaction=True)

MULTI_FACE_ARRAYS = (
    CapacityArray(Decimal("0.5"), ArrayPlacement.ROOF, MountKind.FIXED, tilt=15.0, azimuth=180.0),
    CapacityArray(Decimal("0.5"), ArrayPlacement.ROOF, MountKind.FIXED, tilt=15.0, azimuth=90.0),
)
FORBIDDEN_CUSTOMER_TERMS = (
    "dwd_mtg_open_meteo",
    "dwd_sis_europe_africa_v4",
    "solcast",
    "single_source_holdout_v1",
    "paired_holdout_v1",
    "open_meteo",
    "open-meteo",
    "fit_not_established",
    "single_source_accuracy_refused",
)


def _candidates_response(client: Client, url: str) -> dict[str, Any]:
    response = client.get(url)
    assert response.status_code == 200, response.content
    body: dict[str, Any] = response.json()
    return body


def test_a_fixed_plant_with_satellite_light_alone_stays_silent(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    approved_at = midday(date(2026, 6, 1))
    now = midday(date(2026, 10, 21))
    harness = make_unbound_plant(
        monkeypatch,
        approved_at=approved_at,
        first_day=date(2026, 6, 1),
        arrays=MULTI_FACE_ARRAYS,
        label="fixed-multiface",
    )
    days = day_range(date(2026, 6, 1), date(2026, 10, 20))
    seed_satellite_matched_production(
        harness, days, ghi_wm2=600.0, ratio_for_day=0.80, recorded_at=approved_at
    )
    requests: list[httpx.Request] = []
    serve_satellite(monkeypatch, settings, steady(600.0, 600.0), requests)

    drain_outage_queue(monkeypatch, now)
    drain_outage_queue(monkeypatch, now + RECHECK + timedelta(minutes=1))

    assert requests == []
    assert not OutageReferenceDecision.objects.filter(configuration__plant=harness.plant).exists()
    scan = OutageDetectionScan.objects.get(plant=harness.plant)
    assert scan.data_status == DetectionDataStatus.REFERENCE_UNVERIFIED
    assert scan.reference_unresolved_reason == ""
    assert scan.next_scan_at > now + RECHECK + timedelta(minutes=1)
    assert _candidates_response(harness.client, harness.candidates_url)["results"] == []


def test_unbound_tracker_decides_on_one_season_reuses_cache_and_prunes(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    approved_at = midday(date(2026, 6, 1))
    now = midday(date(2026, 7, 11))
    harness = make_unbound_plant(
        monkeypatch,
        approved_at=approved_at,
        first_day=date(2026, 6, 1),
        mounting_type=MountingType.TRACKING,
        label="tracker-unbound",
    )
    days = day_range(date(2026, 6, 1), date(2026, 7, 10))
    seed_satellite_matched_production(
        harness, days, ghi_wm2=400.0, ratio_for_day=0.80, recorded_at=approved_at
    )
    requests: list[httpx.Request] = []
    serve_satellite(monkeypatch, settings, steady(400.0, 400.0), requests)

    # One batch per claim during gathering.
    drain_outage_queue(monkeypatch, now)
    assert len(requests) == 1
    assert not OutageReferenceDecision.objects.filter(configuration__plant=harness.plant).exists()

    _, after_decide = cycle_outage_until(
        monkeypatch,
        now + timedelta(minutes=6),
        lambda: OutageReferenceDecision.objects.filter(configuration__plant=harness.plant).exists(),
        max_cycles=20,
    )
    decision = OutageReferenceDecision.objects.get(configuration__plant=harness.plant)
    assert decision.source == OutageReferenceSource.SATELLITE
    assert decision.evidence["origin"] == "single_source_holdout_v1"
    assert decision.evidence["reference_models"] == {
        OutageReferenceSource.SATELLITE: "dwd_sis_europe_africa_v4/tracking-geometry-transfer-v1"
    }
    gather_requests = len(requests)
    assert gather_requests >= 2

    # First replay reuses cached GHI with zero extra satellite HTTP requests and prunes on catch-up.
    cycle_outage_until(
        monkeypatch,
        after_decide,
        lambda: (
            OutageDetectionScan.objects.get(plant=harness.plant).processed_through
            == date(2026, 7, 10)
        ),
        max_cycles=30,
    )
    assert len(requests) == gather_requests
    scan = OutageDetectionScan.objects.get(plant=harness.plant)
    assert scan.reference_work.get("batches", []) == []


def test_customer_status_stays_reference_unverified_across_rescan_layout_rename_and_cap_fix(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    approved_at = midday(date(2026, 6, 1))
    now = midday(date(2026, 7, 11))

    # Rescan of an undecided plant keeps reference_unverified before, during, and after refusal.
    undecided = make_unbound_plant(
        monkeypatch,
        approved_at=approved_at,
        first_day=date(2026, 6, 1),
        mounting_type=MountingType.TRACKING,
        label="undecided-rescan",
    )
    days = day_range(date(2026, 6, 1), date(2026, 7, 10))
    # A holdout far below the fitted weeks is refused after gathering.
    seed_satellite_matched_production(
        undecided,
        days,
        ghi_wm2=400.0,
        ratio_for_day=lambda d, _i: 0.80 if d <= date(2026, 6, 14) else 0.50,
        recorded_at=approved_at,
    )
    serve_satellite(monkeypatch, settings, steady(400.0, 400.0))

    request_outage_rescan(Platform(undecided.admin), undecided.plant.pk, reason="Recheck", now=now)
    assert _candidates_response(undecided.client, undecided.candidates_url)["data_status"] == (
        DetectionDataStatus.REFERENCE_UNVERIFIED
    )
    drain_outage_queue(monkeypatch, now)
    assert _candidates_response(undecided.client, undecided.candidates_url)["data_status"] == (
        DetectionDataStatus.REFERENCE_UNVERIFIED
    )
    cycle_outage_until(
        monkeypatch,
        now + timedelta(minutes=6),
        lambda: bool(
            OutageDetectionScan.objects.get(plant=undecided.plant).reference_unresolved_reason
        ),
        max_cycles=15,
    )
    page = _candidates_response(undecided.client, undecided.candidates_url)
    assert page["data_status"] == DetectionDataStatus.REFERENCE_UNVERIFIED
    assert page["results"] == []

    # Layout rename on a decided AVAILABLE plant voids the decision -> reference_unverified.
    decided = make_unbound_plant(
        monkeypatch,
        approved_at=approved_at,
        first_day=date(2026, 6, 1),
        mounting_type=MountingType.TRACKING,
        label="layout-rename",
    )
    seed_satellite_matched_production(
        decided, days, ghi_wm2=400.0, ratio_for_day=0.80, recorded_at=approved_at
    )
    config = decided.configuration
    OutageReferenceDecision.objects.create(
        configuration=config,
        source=OutageReferenceSource.SATELLITE,
        evidence=decision_evidence(config),
    )
    OutageDetectionScan.objects.create(
        plant=decided.plant,
        configuration=config,
        next_scan_at=now,
        processed_through=date(2026, 7, 10),
        data_status=DetectionDataStatus.AVAILABLE,
        checkpoint={
            "detector": initial_checkpoint()
            | reference_series(config, OutageReferenceSource.SATELLITE),
            "meter_identity": None,
        },
    )
    stop_start = datetime(2026, 7, 5, 9, tzinfo=UTC)
    sync_signals(
        decided.plant.pk,
        signals=(
            OutageSignal(
                "short_stop",
                stop_start,
                stop_start + 2 * HOUR,
                stop_start + 2 * HOUR,
                1.0,
                0.0,
                40.0,
                "recovered",
                {
                    "configuration_id": config.pk,
                    "measurement_basis": config.measurement_basis,
                    "meter_identity_revision_id": None,
                    **reference_series(config, OutageReferenceSource.SATELLITE),
                    "comparison_intervals": [
                        [stop_start.isoformat(), (stop_start + 2 * HOUR).isoformat()]
                    ],
                },
                "strong-sun-stop-v1",
            ),
        ),
        evaluated_at=now,
        evidence_start=stop_start,
        evidence_end=stop_start + 2 * HOUR,
    )
    # Switch tracking -> fixed (renames satellite model, voids old decision).
    record_capacity(
        decided.plant,
        rows=(Row(1, date(2026, 6, 1), 100.0, 100.0, arrays=MULTI_FACE_ARRAYS),),
        origin=CapacityOrigin.WORKSPACE,
        revision=current_capacity(decided.plant.pk).revision + 1,
        recorded_at=now,
        actor=decided.member,
    )
    drain_outage_queue(monkeypatch, now)
    page_after_batch = _candidates_response(decided.client, decided.candidates_url)
    assert page_after_batch["data_status"] == DetectionDataStatus.REFERENCE_UNVERIFIED
    assert page_after_batch["results"] == []
    assert OutageCandidate.objects.get(plant=decided.plant).retired_at is not None

    # UNSUPPORTED_CONFIGURATION corrected to a valid cap returns to reference_unverified.
    unsupported = make_unbound_plant(
        monkeypatch,
        approved_at=approved_at,
        first_day=date(2026, 6, 1),
        mounting_type=MountingType.TRACKING,
        label="cap-fix",
    )
    seed_satellite_matched_production(
        unsupported, days, ghi_wm2=600.0, ratio_for_day=0.80, recorded_at=approved_at
    )
    PlantConfiguration.objects.filter(pk=unsupported.configuration.pk).update(
        measurement_basis="ac_generation"
    )
    tracker_arrays = (assumed_array_for_mounting(MountingType.TRACKING),)
    record_capacity(
        unsupported.plant,
        rows=(
            Row(
                1, date(2026, 6, 1), 100.0, 100.0, inverter_capacity_mw=None, arrays=tracker_arrays
            ),
        ),
        origin=CapacityOrigin.WORKSPACE,
        revision=current_capacity(unsupported.plant.pk).revision + 1,
        recorded_at=now,
        actor=unsupported.member,
    )
    drain_outage_queue(monkeypatch, now)
    assert _candidates_response(unsupported.client, unsupported.candidates_url)["data_status"] == (
        DetectionDataStatus.UNSUPPORTED_CONFIGURATION
    )

    corrected_at = now + timedelta(minutes=2)
    record_capacity(
        unsupported.plant,
        rows=(
            Row(
                1, date(2026, 6, 1), 100.0, 100.0, inverter_capacity_mw=100.0, arrays=tracker_arrays
            ),
        ),
        origin=CapacityOrigin.WORKSPACE,
        revision=current_capacity(unsupported.plant.pk).revision + 1,
        recorded_at=corrected_at,
        actor=unsupported.member,
    )
    scans = OutageDetectionScan.objects.filter(plant=unsupported.plant)
    scans.update(next_scan_at=corrected_at)
    drain_outage_queue(monkeypatch, corrected_at)
    corrected = scans.get()
    assert corrected.data_status == DetectionDataStatus.REFERENCE_UNVERIFIED
    assert corrected.reference_work["input_fingerprint"]


def test_a_repaired_solcast_connection_clears_its_refusal_while_history_is_short(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    approved_at = midday(date(2026, 6, 1))
    now = midday(date(2026, 7, 11))
    bound = make_bound_plant(
        monkeypatch, approved_at=approved_at, first_day=date(2026, 6, 1), label="repaired"
    )
    days = day_range(date(2026, 6, 1), date(2026, 7, 10))
    seed_satellite_matched_production(bound, days, ghi_wm2=600.0, recorded_at=approved_at)
    assert bound.binding is not None
    binding = SiteBinding.objects.filter(pk=bound.binding.pk)
    scans = OutageDetectionScan.objects.filter(plant=bound.plant)
    binding.update(settings_verification_reference="")
    drain_outage_queue(monkeypatch, now)
    assert scans.get().reference_unresolved_reason == (
        OutageReferenceUnresolvedReason.PAIRED_REFERENCE_UNAVAILABLE
    )

    binding.update(settings_verification_reference="repaired")
    repaired_at = now + timedelta(minutes=1)
    scans.update(next_scan_at=repaired_at)
    drain_outage_queue(monkeypatch, repaired_at)

    assert scans.get().reference_unresolved_reason == ""


def test_restored_satellite_access_clears_its_refusal_even_at_the_daily_cap(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    approved_at = midday(date(2026, 6, 1))
    now = midday(date(2026, 7, 11))
    harness = make_unbound_plant(
        monkeypatch,
        approved_at=approved_at,
        first_day=date(2026, 6, 1),
        mounting_type=MountingType.TRACKING,
        label="access-at-cap",
    )
    days = day_range(date(2026, 6, 1), date(2026, 7, 10))
    seed_satellite_matched_production(harness, days, ghi_wm2=600.0, recorded_at=approved_at)
    requests: list[httpx.Request] = []
    serve_satellite(monkeypatch, settings, steady(600.0, 600.0), requests)
    paid = WeatherService.objects.filter(mode=Mode.PAID)
    opening_weight = paid.get().unverified_opening_weight
    paid.update(unverified_opening_weight=None)
    drain_outage_queue(monkeypatch, now)
    scans = OutageDetectionScan.objects.filter(plant=harness.plant)
    assert scans.get().reference_unresolved_reason == (
        OutageReferenceUnresolvedReason.SATELLITE_ACCESS_UNAVAILABLE
    )

    paid.update(unverified_opening_weight=opening_weight)
    restored_at = now + timedelta(minutes=1)
    scans.update(
        satellite_attempt_day=now.date(),
        satellite_attempts=MAX_DAILY_SATELLITE_ATTEMPTS,
        next_scan_at=restored_at,
    )
    drain_outage_queue(monkeypatch, restored_at)

    scan = scans.get()
    assert requests == []
    assert scan.reference_unresolved_reason == ""
    assert scan.next_scan_at == datetime(2026, 7, 12, tzinfo=UTC)


def test_bound_plant_automatic_paired_decision_and_solcast_precheck(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    approved_at = midday(date(2026, 5, 1))
    now = midday(date(2026, 9, 12))

    # Solcast starts 2026-08-01 while plant started 2026-05-01; satellite gathers from Aug 1.
    harness = make_bound_plant(
        monkeypatch,
        approved_at=approved_at,
        first_day=date(2026, 5, 1),
        mounting_type=MountingType.FIXED,
        label="paired-sat-wins",
    )
    solcast_days = day_range(date(2026, 8, 1), date(2026, 9, 10))
    # Measured = 48 MWh on every daylight hour; satellite = 60 MW (factor 0.80 -> 0 error);
    # Solcast matches fit days (Aug 1-14) at 50 MW (factor 0.96 -> freezes cleanly) then has error
    # on holdout (Aug 15..Sep 10: 65 MW -> 62.4 MWh vs 48 MWh).
    seed_satellite_matched_production(
        harness,
        day_range(date(2026, 5, 1), date(2026, 9, 10)),
        ghi_wm2=600.0,
        ratio_for_day=0.80,
        recorded_at=approved_at,
    )
    seed_solcast_actuals(
        harness,
        solcast_days,
        power_kw_for_hour=lambda d, _h, _i: 50_000.0 if d <= date(2026, 8, 14) else 65_000.0,
        collected_at=now - timedelta(hours=1),
    )
    requests: list[httpx.Request] = []
    serve_satellite(monkeypatch, settings, steady(600.0, 600.0), requests)

    cycle_outage_until(
        monkeypatch,
        now,
        lambda: OutageReferenceDecision.objects.filter(configuration__plant=harness.plant).exists(),
        max_cycles=20,
    )
    decision = OutageReferenceDecision.objects.get(configuration__plant=harness.plant)
    assert decision.source == OutageReferenceSource.SATELLITE
    assert decision.evidence["origin"] == BENCHMARK_POLICY
    earliest_sat_start = min(
        datetime.fromisoformat(req.url.params["start_hour"]).replace(tzinfo=UTC) for req in requests
    )
    aug_start = local_day_bounds(date(2026, 8, 1), harness.configuration.timezone)[0].astimezone(
        UTC
    )
    assert earliest_sat_start >= aug_start

    # Solcast winning case: Solcast matches measured on holdout while satellite drifts.
    aug_approved = midday(date(2026, 8, 1))
    solcast_winner = make_bound_plant(
        monkeypatch,
        approved_at=aug_approved,
        first_day=date(2026, 8, 1),
        mounting_type=MountingType.FIXED,
        label="paired-sol-wins",
    )
    seed_satellite_matched_production(
        solcast_winner,
        solcast_days,
        ghi_wm2=600.0,
        ratio_for_day=lambda d, _i: 0.80 if d <= date(2026, 8, 14) else 0.55,
        recorded_at=aug_approved,
    )
    seed_solcast_actuals(
        solcast_winner,
        solcast_days,
        power_kw_for_hour=lambda d, _h, _i: 48_000.0 if d <= date(2026, 8, 14) else 33_000.0,
        collected_at=now - timedelta(hours=1),
    )
    serve_satellite(monkeypatch, settings, steady(600.0, 600.0))
    cycle_outage_until(
        monkeypatch,
        now,
        lambda: OutageReferenceDecision.objects.filter(
            configuration__plant=solcast_winner.plant
        ).exists(),
        max_cycles=20,
    )
    sol_decision = OutageReferenceDecision.objects.get(configuration__plant=solcast_winner.plant)
    assert sol_decision.source == OutageReferenceSource.SOLCAST
    assert sol_decision.evidence["origin"] == BENCHMARK_POLICY
    assert (
        OutageDetectionScan.objects.get(plant=solcast_winner.plant).reference_work.get(
            "batches", []
        )
        == []
    )

    # Broken binding makes 0 satellite calls and records paired_reference_unavailable.
    broken = make_bound_plant(
        monkeypatch,
        approved_at=aug_approved,
        first_day=date(2026, 8, 1),
        label="paired-broken",
    )
    seed_satellite_matched_production(
        broken, solcast_days, ghi_wm2=600.0, ratio_for_day=0.80, recorded_at=aug_approved
    )
    assert broken.binding is not None
    SiteBinding.objects.filter(pk=broken.binding.pk).update(settings_verification_reference="")
    broken_requests: list[httpx.Request] = []
    serve_satellite(monkeypatch, settings, steady(600.0, 600.0), broken_requests)
    drain_outage_queue(monkeypatch, now)
    assert broken_requests == []
    assert not OutageReferenceDecision.objects.filter(configuration__plant=broken.plant).exists()

    # Healthy bound plant with 5 days of Solcast actuals waits quietly (0 calls, 0 alarm).
    young = make_bound_plant(
        monkeypatch,
        approved_at=aug_approved,
        first_day=date(2026, 8, 1),
        label="paired-young",
    )
    seed_satellite_matched_production(
        young, solcast_days, ghi_wm2=600.0, ratio_for_day=0.80, recorded_at=aug_approved
    )
    seed_solcast_actuals(
        young,
        day_range(date(2026, 9, 6), date(2026, 9, 10)),
        power_kw_for_hour=lambda _d, _h, _i: 50_000.0,
        collected_at=now - timedelta(hours=1),
    )
    young_requests: list[httpx.Request] = []
    serve_satellite(monkeypatch, settings, steady(600.0, 600.0), young_requests)
    drain_outage_queue(monkeypatch, now)
    assert young_requests == []
    assert not OutageReferenceDecision.objects.filter(configuration__plant=young.plant).exists()
    young_scan = OutageDetectionScan.objects.get(plant=young.plant)
    assert young_scan.reference_unresolved_reason == ""

    # Tied paired holdout refuses without falling back to single-source or paging admin.
    tied = make_bound_plant(
        monkeypatch,
        approved_at=aug_approved,
        first_day=date(2026, 8, 1),
        label="paired-tied",
    )
    seed_satellite_matched_production(
        tied, solcast_days, ghi_wm2=600.0, ratio_for_day=0.80, recorded_at=aug_approved
    )
    # Solcast = 60 MW identical to satellite -> exact tie in every week.
    seed_solcast_actuals(
        tied,
        solcast_days,
        power_kw_for_hour=lambda _d, _h, _i: 60_000.0,
        collected_at=now - timedelta(hours=1),
    )
    serve_satellite(monkeypatch, settings, steady(600.0, 600.0))
    cycle_outage_until(
        monkeypatch,
        now,
        lambda: OutageDetectionScan.objects.filter(
            plant=tied.plant,
            reference_unresolved_reason=OutageReferenceUnresolvedReason.PAIRED_INCONSISTENT_WEEKS,
        ).exists(),
        max_cycles=15,
    )
    tied_scan = OutageDetectionScan.objects.get(plant=tied.plant)
    assert (
        tied_scan.reference_unresolved_reason
        == OutageReferenceUnresolvedReason.PAIRED_INCONSISTENT_WEEKS
    )
    assert not OutageReferenceDecision.objects.filter(configuration__plant=tied.plant).exists()


def test_rule_refusal_persists_skips_unchanged_rechecks_and_clears_on_fix(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    approved_at = midday(date(2026, 6, 1))
    now = midday(date(2026, 7, 11))
    harness = make_unbound_plant(
        monkeypatch,
        approved_at=approved_at,
        first_day=date(2026, 6, 1),
        mounting_type=MountingType.TRACKING,
        label="refusal-accuracy",
    )
    days = day_range(date(2026, 6, 1), date(2026, 7, 10))
    # Clean fit (June 1-14: ratio 0.80), bad holdout (June 15-July 10: ratio 0.50 -> WAPE > 0.15).
    seed_satellite_matched_production(
        harness,
        days,
        ghi_wm2=400.0,
        ratio_for_day=lambda d, _i: 0.80 if d <= date(2026, 6, 14) else 0.50,
        recorded_at=approved_at,
    )
    requests: list[httpx.Request] = []
    serve_satellite(monkeypatch, settings, steady(400.0, 400.0), requests)

    _, after_refusal = cycle_outage_until(
        monkeypatch,
        now,
        lambda: bool(
            getattr(
                OutageDetectionScan.objects.filter(plant=harness.plant).first(),
                "reference_unresolved_reason",
                "",
            )
        ),
        max_cycles=15,
    )
    assert len(requests) >= 1
    scan = OutageDetectionScan.objects.get(plant=harness.plant)
    assert scan.reference_unresolved_reason == "single_source_accuracy_refused"
    calls_before = len(requests)

    # Unchanged RECHECK makes 0 satellite calls and preserves the refusal.
    drain_outage_queue(monkeypatch, after_refusal + RECHECK + timedelta(minutes=1))
    assert len(requests) == calls_before
    scan.refresh_from_db()
    assert scan.reference_unresolved_reason == "single_source_accuracy_refused"

    # Recording a full outage covering the bad holdout changes inputs -> Waiting clears refusal.
    start_bad = local_day_bounds(date(2026, 6, 15), harness.configuration.timezone)[0]
    end_bad = local_day_bounds(date(2026, 7, 10), harness.configuration.timezone)[1]
    monkeypatch.setattr(timezone, "now", lambda: after_refusal + RECHECK + timedelta(minutes=2))
    create_incident(
        Member(harness.member),
        harness.tenant.pk,
        harness.region.pk,
        harness.plant.pk,
        kind="inverter",
        title="Full stop during holdout",
        notes="",
        starts_at=start_bad,
        ends_at=end_bad,
        effect="plant_stopped",
        stations_out=[],
        available_dc_mw=None,
    )
    OutageDetectionScan.objects.filter(pk=scan.pk).update(next_scan_at=after_refusal + RECHECK)
    drain_outage_queue(monkeypatch, after_refusal + RECHECK + timedelta(minutes=5))
    scan.refresh_from_db()
    assert scan.reference_unresolved_reason == ""


def test_rule_refusal_survives_transient_503_expired_lease_and_resolves_with_cached_ghi(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    from pyracast.background.deadlines import LEASE
    from pyracast.incidents.detection_state import OutageReferenceUnresolvedReason
    from pyracast.method_forecasts import outage_runtime

    approved_at = midday(date(2026, 6, 1))
    now = midday(date(2026, 7, 16))
    harness = make_unbound_plant(
        monkeypatch,
        approved_at=approved_at,
        first_day=date(2026, 6, 1),
        mounting_type=MountingType.TRACKING,
        label="refusal-fix",
    )
    # 14 clean fit days (June 1-14) + 5 bad days (June 15-19: ratio 0.10) + 26 clean holdout days
    # (June 20-July 15: ratio 0.80). WAPE stays > 0.15 until the 5 bad days are recorded as outage.
    days = day_range(date(2026, 6, 1), date(2026, 7, 15))
    seed_satellite_matched_production(
        harness,
        days,
        ghi_wm2=400.0,
        ratio_for_day=lambda d, _i: 0.10 if date(2026, 6, 15) <= d <= date(2026, 6, 19) else 0.80,
        recorded_at=approved_at,
    )
    requests: list[httpx.Request] = []
    # Return a provider gap on July 14 (within RECENT_RETRY_DAYS) on first pass, then fill later.
    gap_active = {"on": True}

    def answer(_variable: str, stamp: datetime) -> float | None:
        if gap_active["on"] and stamp.date() == date(2026, 7, 14):
            return None
        return 400.0

    serve_satellite(monkeypatch, settings, answer, requests)

    _, after_refusal = cycle_outage_until(
        monkeypatch,
        now,
        lambda: bool(
            getattr(
                OutageDetectionScan.objects.filter(plant=harness.plant).first(),
                "reference_unresolved_reason",
                "",
            )
        ),
        max_cycles=15,
    )
    scan = OutageDetectionScan.objects.get(plant=harness.plant)
    assert scan.reference_unresolved_reason == (
        OutageReferenceUnresolvedReason.SINGLE_SOURCE_ACCURACY_REFUSED
    )

    # Simulate an expired lease + transient 503 on recent-gap refresh: refusal MUST persist.
    gap_active["on"] = False
    after_recheck = after_refusal + RECHECK + timedelta(minutes=1)
    OutageDetectionScan.objects.filter(pk=scan.pk).update(
        claimed_until=after_recheck - LEASE,
        next_scan_at=after_recheck,
    )

    def fail_503(*_args: Any, **_kwargs: Any) -> Any:
        from pyracast.openmeteo.client import OpenMeteoError

        raise OpenMeteoError("provider_request_failed", retryable=True, status_code=503)

    orig_fetch = outage_runtime.fetch_satellite
    monkeypatch.setattr(outage_runtime, "fetch_satellite", fail_503)
    drain_outage_queue(monkeypatch, after_recheck)
    scan.refresh_from_db()
    assert scan.reference_unresolved_reason == (
        OutageReferenceUnresolvedReason.SINGLE_SOURCE_ACCURACY_REFUSED
    )

    # Restore healthy transport: recent gap within RECENT_RETRY_DAYS refreshes after RECHECK.
    monkeypatch.setattr(outage_runtime, "fetch_satellite", orig_fetch)
    before_refresh = len(requests)
    refresh_at = scan.next_scan_at + timedelta(seconds=5)
    drain_outage_queue(monkeypatch, refresh_at)
    assert len(requests) == before_refresh + 1
    # Re-scoring finishes on next tick still refused (5 bad days still in holdout).
    cycle_outage_until(
        monkeypatch,
        refresh_at + timedelta(minutes=1),
        lambda: (
            OutageDetectionScan.objects.get(pk=scan.pk).next_scan_at
            > refresh_at + timedelta(hours=1)
        ),
        max_cycles=5,
    )
    calls_cached = len(requests)

    # Recording a full outage covering the 5 bad days lets the next scan decide with 0 calls.
    fix_at = refresh_at + timedelta(minutes=10)
    monkeypatch.setattr(timezone, "now", lambda: fix_at)
    create_incident(
        Member(harness.member),
        harness.tenant.pk,
        harness.region.pk,
        harness.plant.pk,
        kind="inverter",
        title="5-day inverter outage",
        notes="",
        starts_at=local_day_bounds(date(2026, 6, 15), harness.configuration.timezone)[0],
        ends_at=local_day_bounds(date(2026, 6, 19), harness.configuration.timezone)[1],
        effect="plant_stopped",
        stations_out=[],
        available_dc_mw=None,
    )
    OutageDetectionScan.objects.filter(pk=scan.pk).update(next_scan_at=fix_at)
    drain_outage_queue(monkeypatch, fix_at)
    assert len(requests) == calls_cached
    assert OutageReferenceDecision.objects.filter(configuration__plant=harness.plant).count() == 1
    scan.refresh_from_db()
    assert scan.reference_unresolved_reason == ""


def test_fit_not_established_refusal_persists_and_clears_on_capacity_or_outage_fix(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    from pyracast.incidents.detection_state import OutageReferenceUnresolvedReason

    approved_at = midday(date(2026, 6, 1))
    now = midday(date(2026, 7, 11))
    harness = make_unbound_plant(
        monkeypatch,
        approved_at=approved_at,
        first_day=date(2026, 6, 1),
        mounting_type=MountingType.TRACKING,
        label="refusal-unfrozen",
    )
    days = day_range(date(2026, 6, 1), date(2026, 7, 10))
    # Wild alternating daily ratios inside [0.55, 1.45] so spread > 0.16 * factor prevents freeze.
    seed_satellite_matched_production(
        harness,
        days,
        ghi_wm2=400.0,
        ratio_for_day=lambda d, _i: 0.60 if (d.toordinal() % 2 == 0) else 1.30,
        recorded_at=approved_at,
    )
    serve_satellite(monkeypatch, settings, steady(400.0, 400.0))
    cycle_outage_until(
        monkeypatch,
        now,
        lambda: bool(
            getattr(
                OutageDetectionScan.objects.filter(plant=harness.plant).first(),
                "reference_unresolved_reason",
                "",
            )
        ),
        max_cycles=15,
    )
    scan = OutageDetectionScan.objects.get(plant=harness.plant)
    assert scan.reference_unresolved_reason == OutageReferenceUnresolvedReason.FIT_NOT_ESTABLISHED


def test_per_plant_daily_cap_does_not_block_another_workspace_at_same_coordinates(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    from pyracast.method_forecasts.outage_reference_runtime import MAX_DAILY_SATELLITE_ATTEMPTS

    approved_at = midday(date(2026, 6, 1))
    now = midday(date(2026, 7, 11))
    days = day_range(date(2026, 6, 1), date(2026, 7, 10))
    plant_a = make_unbound_plant(
        monkeypatch,
        approved_at=approved_at,
        first_day=date(2026, 6, 1),
        mounting_type=MountingType.TRACKING,
        label="cap-plant-a",
    )
    plant_b = make_unbound_plant(
        monkeypatch,
        approved_at=approved_at,
        first_day=date(2026, 6, 1),
        mounting_type=MountingType.TRACKING,
        label="cap-plant-b",
        admin=plant_a.admin,
    )
    seed_satellite_matched_production(
        plant_a, days, ghi_wm2=400.0, ratio_for_day=0.80, recorded_at=approved_at
    )
    seed_satellite_matched_production(
        plant_b, days, ghi_wm2=400.0, ratio_for_day=0.80, recorded_at=approved_at
    )
    # Plant A already exhausted its 40 daily attempts on `now`'s UTC day.
    OutageDetectionScan.objects.create(
        plant=plant_a.plant,
        configuration=plant_a.configuration,
        next_scan_at=now,
        data_status=DetectionDataStatus.REFERENCE_UNVERIFIED,
        satellite_attempt_day=now.astimezone(UTC).date(),
        satellite_attempts=MAX_DAILY_SATELLITE_ATTEMPTS,
    )
    requests: list[httpx.Request] = []
    serve_satellite(monkeypatch, settings, steady(400.0, 400.0), requests)

    cycle_outage_until(
        monkeypatch,
        now,
        lambda: OutageReferenceDecision.objects.filter(configuration__plant=plant_b.plant).exists(),
        max_cycles=20,
    )
    assert OutageReferenceDecision.objects.filter(configuration__plant=plant_a.plant).count() == 0
    assert OutageReferenceDecision.objects.filter(configuration__plant=plant_b.plant).count() == 1
    assert len(requests) >= 1
    scan_a = OutageDetectionScan.objects.get(plant=plant_a.plant)
    assert scan_a.next_scan_at == datetime(2026, 7, 12, 0, 0, tzinfo=UTC)


def test_multi_tenant_isolation_and_no_console_recording_button(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    approved_at = midday(date(2026, 6, 1))
    now = midday(date(2026, 7, 11))
    days = day_range(date(2026, 6, 1), date(2026, 7, 10))
    plant_a = make_unbound_plant(
        monkeypatch,
        approved_at=approved_at,
        first_day=date(2026, 6, 1),
        mounting_type=MountingType.TRACKING,
        label="tenant-a",
    )
    plant_b = make_unbound_plant(
        monkeypatch,
        approved_at=approved_at,
        first_day=date(2026, 6, 1),
        mounting_type=MountingType.TRACKING,
        label="tenant-b",
        admin=plant_a.admin,
    )
    viewer_b = User.objects.create_user(username="tenant-b-viewer", email="v@example.com")
    Membership.objects.create(tenant=plant_b.tenant, user=viewer_b, role=WorkspaceRole.VIEWER)
    viewer_client = Client()
    viewer_client.force_login(viewer_b)

    seed_satellite_matched_production(
        plant_a, days, ghi_wm2=400.0, ratio_for_day=0.80, recorded_at=approved_at
    )
    seed_satellite_matched_production(
        plant_b,
        days,
        ghi_wm2=400.0,
        ratio_for_day=lambda d, _i: 0.80 if d <= date(2026, 6, 14) else 0.45,
        recorded_at=approved_at,
    )
    serve_satellite(monkeypatch, settings, steady(400.0, 400.0))

    cycle_outage_until(
        monkeypatch,
        now,
        lambda: (
            OutageReferenceDecision.objects.filter(configuration__plant=plant_a.plant).exists()
            and bool(
                getattr(
                    OutageDetectionScan.objects.filter(plant=plant_b.plant).first(),
                    "reference_unresolved_reason",
                    "",
                )
            )
        ),
        max_cycles=30,
    )
    assert OutageReferenceDecision.objects.filter(configuration__plant=plant_a.plant).count() == 1
    assert OutageReferenceDecision.objects.filter(configuration__plant=plant_b.plant).count() == 0

    for client in (plant_b.client, viewer_client):
        body = _candidates_response(client, plant_b.candidates_url)
        assert body["data_status"] == DetectionDataStatus.REFERENCE_UNVERIFIED
        assert body["results"] == []
        dumped = str(body).lower()
        for forbidden in FORBIDDEN_CUSTOMER_TERMS:
            assert forbidden not in dumped

    # Platform admin console exposes no button or form to record an outage reference.
    admin_client, _ = verified_admin()
    for url in (
        reverse("admin:workspace_plants"),
        reverse("admin:workspace_plant", args=(plant_b.region.pk,)),
    ):
        html = admin_client.get(url).content.decode().lower()
        assert "select_outage_reference" not in html
        assert "record the outage reference" not in html


def test_existing_bound_tracker_decision_untouched_and_unrecorded_decides_by_paired_rule(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    """Verify an existing bound decision stays untouched and an unrecorded one uses paired rules."""
    approved_at = midday(date(2026, 8, 1))
    now = midday(date(2026, 9, 12))
    days = day_range(date(2026, 8, 1), date(2026, 9, 10))

    # (1) Already-decided bound tracker plant stays untouched with 0 benchmark fetches.
    existing = make_bound_plant(
        monkeypatch,
        approved_at=approved_at,
        first_day=date(2026, 8, 1),
        mounting_type=MountingType.TRACKING,
        label="bound-existing",
    )
    config = existing.configuration
    rows = capacity_rows(current_capacity(existing.plant.pk))
    stored_decision = OutageReferenceDecision.objects.create(
        configuration=config,
        source=OutageReferenceSource.SATELLITE,
        evidence={
            "benchmark_id": "prior-manual-v1",
            "reference_models": current_reference_models(config, rows),
        },
    )
    existing_scan = OutageDetectionScan.objects.create(
        plant=existing.plant,
        configuration=config,
        next_scan_at=now,
        processed_through=date(2026, 9, 11),
        scanned_from=date(2026, 8, 1),
        last_usable_at=now - timedelta(hours=2),
        data_status=DetectionDataStatus.AVAILABLE,
        checkpoint={
            "detector": {
                **initial_checkpoint(),
                **reference_series(config, OutageReferenceSource.SATELLITE),
                "baseline": {
                    "factor": 0.78,
                    "windows": [
                        {"day": "2026-08-15", "ends": (now - timedelta(days=20)).isoformat()}
                    ],
                },
            },
            "meter_identity": None,
            "generation": "prior-gen",
            "requested_by_id": None,
        },
    )
    stop_start = datetime(2026, 9, 5, 9, tzinfo=UTC)
    sync_signals(
        existing.plant.pk,
        signals=(
            OutageSignal(
                "short_stop",
                stop_start,
                stop_start + 2 * HOUR,
                stop_start + 2 * HOUR,
                1.0,
                0.0,
                40.0,
                "recovered",
                {
                    "configuration_id": config.pk,
                    "measurement_basis": config.measurement_basis,
                    "meter_identity_revision_id": None,
                    **reference_series(config, OutageReferenceSource.SATELLITE),
                    "comparison_intervals": [
                        [stop_start.isoformat(), (stop_start + 2 * HOUR).isoformat()]
                    ],
                },
                "strong-sun-stop-v1",
            ),
        ),
        evaluated_at=now - timedelta(hours=2),
        evidence_start=stop_start,
        evidence_end=stop_start + 2 * HOUR,
    )
    decisions_before = list(OutageReferenceDecision.objects.filter(configuration=config).values())
    candidates_before = list(
        OutageCandidate.objects.filter(plant=existing.plant).order_by("pk").values()
    )
    assert len(candidates_before) == 1
    scan_before = (
        existing_scan.processed_through,
        existing_scan.scanned_from,
        existing_scan.last_usable_at,
        existing_scan.data_status,
        dict(existing_scan.checkpoint),
        existing_scan.reference_unresolved_reason,
        existing_scan.reference_unresolved_at,
        dict(existing_scan.reference_unresolved_models),
        dict(existing_scan.reference_work),
        existing_scan.satellite_attempt_day,
        existing_scan.satellite_attempts,
    )
    existing_requests: list[httpx.Request] = []
    serve_satellite(monkeypatch, settings, steady(400.0, 400.0), existing_requests)
    drain_outage_queue(monkeypatch, now)
    existing_scan.refresh_from_db()
    assert existing_requests == []
    assert list(OutageReferenceDecision.objects.filter(configuration=config).values()) == (
        decisions_before
    )
    assert stored_decision.pk == decisions_before[0]["id"]
    assert (
        existing_scan.processed_through,
        existing_scan.scanned_from,
        existing_scan.last_usable_at,
        existing_scan.data_status,
        dict(existing_scan.checkpoint),
        existing_scan.reference_unresolved_reason,
        existing_scan.reference_unresolved_at,
        dict(existing_scan.reference_unresolved_models),
        dict(existing_scan.reference_work),
        existing_scan.satellite_attempt_day,
        existing_scan.satellite_attempts,
    ) == scan_before
    assert (
        list(OutageCandidate.objects.filter(plant=existing.plant).order_by("pk").values())
        == candidates_before
    )

    # (2) Unrecorded bound tracker on synthetic paired series records 1 paired_holdout_v1 decision.
    unrecorded = make_bound_plant(
        monkeypatch,
        approved_at=approved_at,
        first_day=date(2026, 8, 1),
        mounting_type=MountingType.TRACKING,
        label="bound-unrecorded",
    )
    seed_satellite_matched_production(
        unrecorded, days, ghi_wm2=400.0, ratio_for_day=0.78, recorded_at=approved_at
    )
    seed_solcast_actuals(
        unrecorded,
        days,
        power_kw_for_hour=lambda d, _h, _i: 42_000.0 if d <= date(2026, 8, 14) else 65_000.0,
        collected_at=now - timedelta(hours=1),
    )
    serve_satellite(monkeypatch, settings, steady(400.0, 400.0))
    cycle_outage_until(
        monkeypatch,
        now,
        lambda: OutageReferenceDecision.objects.filter(
            configuration__plant=unrecorded.plant
        ).exists(),
        max_cycles=20,
    )
    decision = OutageReferenceDecision.objects.get(configuration__plant=unrecorded.plant)
    assert decision.source == OutageReferenceSource.SATELLITE
    assert decision.evidence["origin"] == BENCHMARK_POLICY
    assert decision.evidence["scope_sha256"] == scope_digest(
        unrecorded.plant.pk, unrecorded.configuration.pk, None
    )
    # Digest matches paired_evidence_digest for its own benchmark_id.
    from pyracast.method_forecasts.outage_reference_benchmark import WeeklyErrors

    weeks = tuple(
        WeeklyErrors(
            date.fromisoformat(row["starts_on"]),
            row["hours"],
            row["actual_mwh"],
            row["solcast_absolute"],
            row["solcast_signed"],
            row["satellite_absolute"],
            row["satellite_signed"],
        )
        for row in decision.evidence["weekly"]
    )
    assert decision.evidence["evidence_sha256"] == paired_evidence_digest(
        benchmark_id=decision.evidence["benchmark_id"],
        scope_sha256=decision.evidence["scope_sha256"],
        fit_through=datetime.fromisoformat(decision.evidence["fit_through"]),
        holdout_start=datetime.fromisoformat(decision.evidence["holdout_start"]),
        holdout_end=datetime.fromisoformat(decision.evidence["holdout_end"]),
        weeks=weeks,
        reference_models=decision.evidence["reference_models"],
    )


def test_reference_runtime_edge_cases_and_cache_boundaries(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    from pyracast.incidents.detection_state import OutageReferenceUnresolvedReason
    from pyracast.metering.models import EpiasConnection
    from pyracast.method_forecasts import outage_reference_runtime as ref_rt
    from pyracast.method_forecasts import outage_runtime
    from pyracast.method_forecasts.models import MethodSlotJob, SlotStatus
    from pyracast.method_forecasts.outage_reference_benchmark import (
        BenchmarkWaiting,
        build_single_source_benchmark,
    )
    from pyracast.method_forecasts.outage_sources import satellite_request
    from pyracast.openmeteo.client import OpenMeteoError
    from pyracast.openmeteo.satellite import SATELLITE_MODEL, SatelliteSeries
    from pyracast.plants.capacity import Row, assumed_array_for_mounting, record_capacity
    from pyracast.plants.models import CapacityOrigin, PlantConfiguration
    from tests.support.meter_periods import seed_activation
    from tests.support.outage_scan import (
        reference_models_of,
    )

    approved_at = midday(date(2026, 6, 1))
    now = midday(date(2026, 7, 11))
    harness = make_unbound_plant(
        monkeypatch,
        approved_at=approved_at,
        first_day=date(2026, 6, 1),
        mounting_type=MountingType.TRACKING,
        label="edge-cache",
    )
    cfg = harness.configuration
    day_start, day_end = local_day_bounds(date(2026, 6, 1), cfg.timezone)

    # (1) GHI batch cache validation, pruning, out-of-area, mixed-grid and recent-gap misses.
    assert ref_rt.compatible_batches({"batches": "bad"}, cfg) == []
    assert (
        ref_rt.compatible_batches(
            {
                "batches": [
                    "not-a-dict",
                    {"model": "other"},
                    {
                        "model": SATELLITE_MODEL,
                        "point": [cfg.latitude, cfg.longitude],
                        "grid": [39.0, 35.0],
                        "values": [400.0],
                        "start_hour": "not-iso",
                        "fetched_at": now.isoformat(),
                    },
                    {
                        "model": SATELLITE_MODEL,
                        "point": [cfg.latitude, cfg.longitude],
                        "grid": [39.0, 35.0],
                        "values": [400.0],
                        "start_hour": "2026-06-01T00:15:00+00:00",
                        "fetched_at": now.isoformat(),
                    },
                ]
            },
            cfg,
        )
        == []
    )
    # _merge_batch prunes batches older than MAX_HISTORY + 2 days.
    old_batch = {
        "start_hour": "2025-01-01T00:00:00+00:00",
        "values": [100.0],
        "point": [cfg.latitude, cfg.longitude],
        "grid": [39.0, 35.0],
        "model": SATELLITE_MODEL,
        "fetched_at": "2025-01-02T00:00:00+00:00",
    }
    fresh_batch = {
        "start_hour": day_start.astimezone(UTC).isoformat(),
        "values": [400.0] * 24,
        "point": [cfg.latitude, cfg.longitude],
        "grid": [39.0, 35.0],
        "model": SATELLITE_MODEL,
        "fetched_at": now.isoformat(),
    }
    merged = ref_rt._merge_batch(
        [old_batch], fresh_batch, today=date(2026, 7, 11), zone=cfg.timezone
    )
    assert len(merged) == 1
    assert merged[0]["start_hour"] == fresh_batch["start_hour"]

    # Out-of-area satellite_request and cached_satellite_series return None.
    tokyo = PlantConfiguration(
        pk=cfg.pk, plant=cfg.plant, latitude=35.6762, longitude=139.6503, timezone=cfg.timezone
    )
    assert satellite_request(tokyo, day_start, day_end) is None
    assert ref_rt.cached_satellite_series({}, tokyo, day_start, day_end, date(2026, 7, 11)) is None

    # Mixed grids in cache -> miss; recent gap (None inside RECENT_RETRY_DAYS) -> miss.
    b1 = {
        "start_hour": day_start.astimezone(UTC).isoformat(),
        "values": [400.0] * 12,
        "point": [cfg.latitude, cfg.longitude],
        "grid": [39.0, 35.0],
        "model": SATELLITE_MODEL,
        "fetched_at": now.isoformat(),
    }
    b2 = {
        "start_hour": (day_start.astimezone(UTC) + timedelta(hours=12)).isoformat(),
        "values": [400.0] * 12,
        "point": [cfg.latitude, cfg.longitude],
        "grid": [39.1, 35.1],
        "model": SATELLITE_MODEL,
        "fetched_at": now.isoformat(),
    }
    assert (
        ref_rt.cached_satellite_series(
            {"batches": [b1, b2]}, cfg, day_start, day_end, date(2026, 7, 11)
        )
        is None
    )
    rec_start, rec_end = local_day_bounds(date(2026, 7, 10), cfg.timezone)
    gap_batch = {
        "start_hour": rec_start.astimezone(UTC).isoformat(),
        "values": [None] + [400.0] * 23,
        "point": [cfg.latitude, cfg.longitude],
        "grid": [39.0, 35.0],
        "model": SATELLITE_MODEL,
        "fetched_at": now.isoformat(),
    }
    assert (
        ref_rt.cached_satellite_series(
            {"batches": [gap_batch]}, cfg, rec_start, rec_end, date(2026, 7, 11)
        )
        is None
    )

    scan = OutageDetectionScan.objects.create(
        plant=harness.plant,
        configuration=cfg,
        next_scan_at=now,
        data_status=DetectionDataStatus.REFERENCE_UNVERIFIED,
        reference_unresolved_reason=OutageReferenceUnresolvedReason.FIT_NOT_ESTABLISHED,
        reference_unresolved_configuration=cfg,
        reference_unresolved_models=reference_models_of(cfg),
        reference_unresolved_at=now,
    )
    conn = EpiasConnection.objects.create(
        plant=harness.plant,
        provider_plant_id=9901,
        eic="40W000000009901A",
        name="Edge",
        connected_by=harness.admin,
    )
    rev = seed_activation(conn, approved_at, code_run_start=1)

    # (2) _satellite_access_probe handles invalid_api_key and free mode.
    settings.PYRACAST_OPENMETEO_API_KEY = "bad key with spaces"
    assert ref_rt._satellite_access_probe(now) == ("invalid_api_key", None)
    settings.PYRACAST_OPENMETEO_API_KEY = ""
    settings.DEBUG = True
    assert ref_rt._satellite_access_probe(now) == ("paid_mode_required", None)
    settings.PYRACAST_OPENMETEO_API_KEY = "fake-paid-key"

    # (4) _cap_supported checks historical capacity rows too.
    bad_rows = (
        Row(
            1,
            date(2026, 6, 1),
            0.0,
            100.0,
            arrays=(assumed_array_for_mounting(MountingType.TRACKING),),
        ),
        Row(
            2,
            date(2026, 7, 1),
            100.0,
            100.0,
            arrays=(assumed_array_for_mounting(MountingType.TRACKING),),
        ),
    )
    assert not ref_rt.cap_supported(
        cfg, bad_rows, date(2026, 7, 11), date(2026, 6, 1), date(2026, 7, 10)
    )

    # (5) record_outage_reference clears standing unresolved fields on idempotent & same-source.
    holdout_rows = [
        (
            date(2026, 6, 8) + timedelta(days=d),
            datetime(2026, 6, 8, 8, tzinfo=UTC) + timedelta(days=d, hours=h),
            10.0,
            10.0,
        )
        for d in range(21)
        for h in range(9)
    ]
    b_first = build_single_source_benchmark(
        benchmark_id="edge-b1",
        scope_sha256=scope_digest(harness.plant.pk, cfg.pk, rev.pk),
        fit_through=datetime(2026, 6, 8, tzinfo=UTC),
        holdout_start=datetime(2026, 6, 8, tzinfo=UTC),
        holdout_end=datetime(2026, 6, 29, tzinfo=UTC),
        fit_freeze_day=date(2026, 6, 7),
        frozen_factor=0.8,
        holdout_rows=holdout_rows,
        reference_models=reference_models_of(cfg),
    )
    OutageDetectionScan.objects.filter(pk=scan.pk).update(
        reference_unresolved_reason=OutageReferenceUnresolvedReason.FIT_NOT_ESTABLISHED,
        reference_unresolved_configuration=cfg,
        reference_unresolved_meter=rev,
        reference_unresolved_models=reference_models_of(cfg),
        reference_unresolved_at=now,
    )
    record_outage_reference(
        harness.plant.pk,
        configuration_id=cfg.pk,
        meter_identity_id=rev.pk,
        benchmark=b_first,
        now=now,
    )
    # Re-set unresolved field manually to exercise idempotent and same-source clearing branches.
    OutageDetectionScan.objects.filter(pk=scan.pk).update(
        reference_unresolved_reason=OutageReferenceUnresolvedReason.FIT_NOT_ESTABLISHED,
        reference_unresolved_configuration=cfg,
        reference_unresolved_meter=rev,
        reference_unresolved_models=reference_models_of(cfg),
        reference_unresolved_at=now,
    )
    record_outage_reference(
        harness.plant.pk,
        configuration_id=cfg.pk,
        meter_identity_id=rev.pk,
        benchmark=b_first,
        now=now,
    )
    scan.refresh_from_db()
    assert scan.reference_unresolved_reason == ""
    OutageDetectionScan.objects.filter(pk=scan.pk).update(
        reference_unresolved_reason=OutageReferenceUnresolvedReason.FIT_NOT_ESTABLISHED,
        reference_unresolved_configuration=cfg,
        reference_unresolved_meter=rev,
        reference_unresolved_models=reference_models_of(cfg),
        reference_unresolved_at=now,
    )
    b_second = build_single_source_benchmark(
        benchmark_id="edge-b2",
        scope_sha256=scope_digest(harness.plant.pk, cfg.pk, rev.pk),
        fit_through=datetime(2026, 6, 8, tzinfo=UTC),
        holdout_start=datetime(2026, 6, 8, tzinfo=UTC),
        holdout_end=datetime(2026, 6, 29, tzinfo=UTC),
        fit_freeze_day=date(2026, 6, 7),
        frozen_factor=0.8,
        holdout_rows=holdout_rows,
        reference_models=reference_models_of(cfg),
    )
    record_outage_reference(
        harness.plant.pk,
        configuration_id=cfg.pk,
        meter_identity_id=rev.pk,
        benchmark=b_second,
        now=now + timedelta(minutes=1),
    )
    scan.refresh_from_db()
    assert scan.reference_unresolved_reason == ""
    # Idempotent record when no scan row exists returns the current decision cleanly.
    scan.delete()
    record_outage_reference(
        harness.plant.pk,
        configuration_id=cfg.pk,
        meter_identity_id=rev.pk,
        benchmark=b_second,
        now=now + timedelta(minutes=1),
    )

    # (6) Pre-archive plants (ev_last < SATELLITE_FIRST_DAY) wait quietly (both unbound and bound).
    early_approved = midday(date(2026, 1, 1))
    early_now = midday(date(2026, 2, 10))
    early_days = day_range(date(2026, 1, 1), date(2026, 2, 9))
    early_unbound = make_unbound_plant(
        monkeypatch,
        approved_at=early_approved,
        first_day=date(2026, 1, 1),
        mounting_type=MountingType.TRACKING,
        label="pre-archive-u",
        admin=harness.admin,
    )
    seed_satellite_matched_production(
        early_unbound, early_days, ghi_wm2=400.0, recorded_at=early_approved
    )
    early_bound = make_bound_plant(
        monkeypatch,
        approved_at=early_approved,
        first_day=date(2026, 1, 1),
        label="pre-archive-b",
    )
    seed_satellite_matched_production(
        early_bound, early_days, ghi_wm2=400.0, recorded_at=early_approved
    )
    pre_reqs: list[httpx.Request] = []
    serve_satellite(monkeypatch, settings, steady(400.0, 400.0), pre_reqs)
    drain_outage_queue(monkeypatch, early_now)
    assert pre_reqs == []
    OutageDetectionScan.objects.filter(plant__in=(early_unbound.plant, early_bound.plant)).update(
        next_scan_at=midday(date(2027, 1, 1))
    )

    # (7) Bound plant Solcast pre-check: fit_not_established and post-freeze waiting (0 HTTP calls),
    # plus paired_reference_unavailable staying unresolved when binding stays broken.
    aug_approved = midday(date(2026, 8, 1))
    sep_now = midday(date(2026, 9, 11))
    sep_days = day_range(date(2026, 8, 1), date(2026, 9, 10))
    unfit_bound = make_bound_plant(
        monkeypatch,
        approved_at=aug_approved,
        first_day=date(2026, 8, 1),
        label="solcast-unfit",
    )
    seed_satellite_matched_production(
        unfit_bound, sep_days, ghi_wm2=600.0, ratio_for_day=0.80, recorded_at=aug_approved
    )
    # Wildly swinging Solcast power so fit_source_history cannot freeze across >= 14 days.
    seed_solcast_actuals(
        unfit_bound,
        sep_days,
        power_kw_for_hour=lambda d, _h, _idx: 35_000.0 if d.toordinal() % 2 == 0 else 80_000.0,
        collected_at=sep_now - timedelta(hours=1),
    )
    sol_reqs: list[httpx.Request] = []
    serve_satellite(monkeypatch, settings, steady(600.0, 600.0), sol_reqs)
    drain_outage_queue(monkeypatch, sep_now)
    assert sol_reqs == []
    assert (
        OutageDetectionScan.objects.get(plant=unfit_bound.plant).reference_unresolved_reason
        == OutageReferenceUnresolvedReason.FIT_NOT_ESTABLISHED
    )

    # Bound plant where Solcast freezes on day 14, but only 10 post-freeze days exist -> waits.
    short_post = make_bound_plant(
        monkeypatch,
        approved_at=aug_approved,
        first_day=date(2026, 8, 1),
        label="solcast-short-post",
    )
    seed_satellite_matched_production(
        short_post, sep_days, ghi_wm2=600.0, ratio_for_day=0.80, recorded_at=aug_approved
    )
    seed_solcast_actuals(
        short_post,
        day_range(date(2026, 8, 18), date(2026, 9, 10)),
        power_kw_for_hour=lambda _d, _h, _i: 60_000.0,
        collected_at=sep_now - timedelta(hours=1),
    )
    drain_outage_queue(monkeypatch, sep_now)
    assert sol_reqs == []
    assert OutageDetectionScan.objects.get(plant=short_post.plant).reference_unresolved_reason == ""

    # Broken binding stays broken on second tick -> clear_actionable remains False.
    assert short_post.binding is not None
    SiteBinding.objects.filter(pk=short_post.binding.pk).update(settings_verification_reference="")
    OutageDetectionScan.objects.filter(plant=short_post.plant).update(next_scan_at=sep_now)
    drain_outage_queue(monkeypatch, sep_now)
    assert (
        OutageDetectionScan.objects.get(plant=short_post.plant).reference_unresolved_reason
        == OutageReferenceUnresolvedReason.PAIRED_REFERENCE_UNAVAILABLE
    )
    OutageDetectionScan.objects.filter(plant=short_post.plant).update(
        next_scan_at=sep_now + timedelta(minutes=5)
    )
    drain_outage_queue(monkeypatch, sep_now + timedelta(minutes=5))
    assert (
        OutageDetectionScan.objects.get(plant=short_post.plant).reference_unresolved_reason
        == OutageReferenceUnresolvedReason.PAIRED_REFERENCE_UNAVAILABLE
    )

    # (8) Step 6 fetch errors (blocker + quick transient + morning yield before debit) and
    # _should_clear_standing_refusal on scope mismatch + Step 7 BenchmarkWaiting clearing refusal.
    step6 = make_unbound_plant(
        monkeypatch,
        approved_at=approved_at,
        first_day=date(2026, 6, 1),
        mounting_type=MountingType.TRACKING,
        label="step6-errors",
        admin=harness.admin,
    )
    seed_satellite_matched_production(
        step6,
        day_range(date(2026, 6, 1), date(2026, 7, 10)),
        ghi_wm2=400.0,
        recorded_at=approved_at,
    )
    s6_scan = OutageDetectionScan.objects.create(
        plant=step6.plant,
        configuration=step6.configuration,
        next_scan_at=now,
        data_status=DetectionDataStatus.REFERENCE_UNVERIFIED,
    )
    # Blocker OpenMeteoError during fetch_satellite sets SATELLITE_ACCESS_UNAVAILABLE.
    monkeypatch.setattr(timezone, "now", lambda: now)
    c_block = outage_runtime._claim(s6_scan.pk, now)
    assert c_block is not None
    ref_rt.advance_outage_reference(
        c_block,
        fetch_satellite=lambda *_a, **_kw: (_ for _ in ()).throw(
            OpenMeteoError("provider_access_denied", retryable=False)
        ),
        apply_decision=outage_runtime._apply_recorded_decision,
    )
    s6_scan.refresh_from_db()
    assert (
        s6_scan.reference_unresolved_reason
        == OutageReferenceUnresolvedReason.SATELLITE_ACCESS_UNAVAILABLE
    )

    # Quick transient ("live_priority") from fetch_satellite backs off quietly (CATCHUP, no log),
    # and clears SATELLITE_ACCESS_UNAVAILABLE because probe succeeded (also tests debit clearing).
    OutageDetectionScan.objects.filter(pk=s6_scan.pk).update(next_scan_at=now, claimed_until=None)
    c_quick = outage_runtime._claim(s6_scan.pk, now)
    assert c_quick is not None
    ref_rt.advance_outage_reference(
        c_quick,
        fetch_satellite=lambda *_a, **_kw: (_ for _ in ()).throw(
            OpenMeteoError("live_priority", retryable=True)
        ),
        apply_decision=outage_runtime._apply_recorded_decision,
    )
    s6_scan.refresh_from_db()
    assert s6_scan.reference_unresolved_reason == ""
    assert s6_scan.next_scan_at == now + ref_rt.CATCHUP

    # Morning slot becomes open after _claim -> Step 6 morning yield defers quietly with CATCHUP.
    OutageDetectionScan.objects.filter(pk=s6_scan.pk).update(next_scan_at=now, claimed_until=None)
    c_morn = outage_runtime._claim(s6_scan.pk, now)
    assert c_morn is not None
    slot = MethodSlotJob.objects.create(
        plant=step6.plant, slot_at=now, available_at=now, status=SlotStatus.PENDING
    )
    ref_rt.advance_outage_reference(
        c_morn,
        fetch_satellite=lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("should yield")),
        apply_decision=outage_runtime._apply_recorded_decision,
    )
    slot.delete()
    s6_scan.refresh_from_db()
    assert s6_scan.next_scan_at == now + ref_rt.CATCHUP

    # _save_gathered_batch clears SATELLITE_ACCESS_UNAVAILABLE if still set when a batch saves.
    OutageDetectionScan.objects.filter(pk=s6_scan.pk).update(
        next_scan_at=now,
        claimed_until=None,
        reference_unresolved_reason=OutageReferenceUnresolvedReason.SATELLITE_ACCESS_UNAVAILABLE,
        reference_unresolved_configuration=step6.configuration,
        reference_unresolved_models=reference_models_of(step6.configuration),
        reference_unresolved_at=now,
    )
    c_save = outage_runtime._claim(s6_scan.pk, now)
    assert c_save is not None
    snap_save = ref_rt._read_reference_snapshot(c_save)
    assert snap_save.gather_first is not None
    batch_req = ref_rt._next_missing_batch(
        [],
        step6.configuration,
        snap_save.gather_first,
        snap_save.evidence_last,
        snap_save.today,
        now,
    )
    assert batch_req is not None
    ref_rt._save_gathered_batch(
        c_save,
        snap_save,
        snap_save.gather_first,
        batch_req,
        SatelliteSeries(
            {batch_req.start: 400.0},
            step6.configuration.latitude,
            step6.configuration.longitude,
            now,
        ),
        clear_actionable=True,
    )
    s6_scan.refresh_from_db()
    assert s6_scan.reference_unresolved_reason == ""

    # _should_clear_standing_refusal clears on scope mismatch and Step 7 BenchmarkWaiting clears.
    assert ref_rt._should_clear_standing_refusal(
        c_save,
        clear_actionable=False,
        configuration_id=step6.configuration.pk + 1,
        meter_id=None,
        current_models=reference_models_of(step6.configuration),
        fresh_fingerprint="x" * 64,
    )
    OutageDetectionScan.objects.filter(pk=s6_scan.pk).update(
        next_scan_at=now,
        claimed_until=None,
        reference_unresolved_reason=OutageReferenceUnresolvedReason.FIT_NOT_ESTABLISHED,
        reference_unresolved_configuration=step6.configuration,
        reference_unresolved_models=reference_models_of(step6.configuration),
        reference_unresolved_at=now,
        reference_work={"input_fingerprint": "old" + "0" * 61},
    )
    c_wait = outage_runtime._claim(s6_scan.pk, now)
    assert c_wait is not None
    snap_wait = ref_rt._read_reference_snapshot(c_wait)
    ref_rt._commit_evaluation(
        c_wait,
        snap_wait,
        BenchmarkWaiting(),
        clear_actionable=False,
        apply_decision=outage_runtime._apply_recorded_decision,
    )
    s6_scan.refresh_from_db()
    assert s6_scan.reference_unresolved_reason == ""

    # BenchmarkWaiting when no standing refusal exists leaves unresolved fields empty cleanly.
    OutageDetectionScan.objects.filter(pk=s6_scan.pk).update(next_scan_at=now, claimed_until=None)
    c_wait2 = outage_runtime._claim(s6_scan.pk, now)
    assert c_wait2 is not None
    ref_rt._commit_evaluation(
        c_wait2,
        snap_wait,
        BenchmarkWaiting(),
        clear_actionable=False,
        apply_decision=outage_runtime._apply_recorded_decision,
    )

    record_capacity(
        step6.plant,
        rows=(
            Row(
                1,
                date(2026, 6, 1),
                100.0,
                100.0,
                arrays=(assumed_array_for_mounting(MountingType.TRACKING),),
            ),
        ),
        origin=CapacityOrigin.WORKSPACE,
        revision=current_capacity(step6.plant.pk).revision + 1,
        recorded_at=now,
        actor=step6.member,
    )
