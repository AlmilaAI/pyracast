from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from threading import Event
from typing import Any
from uuid import uuid4

import httpx
import pytest
from django.conf import LazySettings
from django.db import connections
from django.utils import timezone
from dramatiq.brokers.stub import StubBroker

from pyracast.accounts.authorization import Member, Platform
from pyracast.background.deadlines import LEASE
from pyracast.epias import EpiasDay, EpiasPlant, EpiasReading
from pyracast.incidents.detection_state import (
    OutageDetectionScan,
    OutageReferenceDecision,
    OutageReferenceSource,
)
from pyracast.incidents.operations import create_incident
from pyracast.irradiance import local_day_bounds
from pyracast.metering.models import (
    EpiasCollectionJob,
    EpiasConnection,
    EpiasJobStatus,
    EpiasSnapshot,
    EpiasSourceKind,
    MarketAccount,
    MeterEdition,
    MeterRequest,
    MeterWithdrawal,
)
from pyracast.metering.periods import publish_meter_edition, store_answer
from pyracast.method_forecasts import outage_runtime, outage_sources
from pyracast.method_forecasts.outage_runtime import (
    deliver_outage_detection,
    dispatch_outage_detection,
    request_outage_rescan,
)
from pyracast.openmeteo.satellite import HOUR
from pyracast.orchestration.kinds import OUTAGE_DETECTION
from pyracast.plants import measurements
from pyracast.plants.capacity import (
    CapacityArray,
    Row,
    assumed_array_for_mounting,
    current_capacity,
    record_capacity,
)
from pyracast.plants.models import (
    ArrayPlacement,
    CapacityOrigin,
    MountingType,
    MountKind,
    ObservationQuality,
    ProductionImportJob,
    ProductionImportJobStatus,
    ProductionObservation,
)
from pyracast.plants.operations import revise_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.trash import restore_region, trash_region
from tests.support.metering import FixtureClient, connect
from tests.support.outage_reference import (
    PlantHarness,
    cycle_outage_until,
    day_range,
    drain_outage_queue,
    make_bound_plant,
    make_unbound_plant,
    midday,
    seed_satellite_matched_production,
    seed_solcast_actuals,
)
from tests.support.satellite import serve_satellite, steady

pytestmark = pytest.mark.django_db(transaction=True)

DAY = timedelta(days=1)
MULTI_FACE_ARRAYS = (
    CapacityArray(Decimal("0.5"), ArrayPlacement.ROOF, MountKind.FIXED, tilt=15.0, azimuth=180.0),
    CapacityArray(Decimal("0.5"), ArrayPlacement.ROOF, MountKind.FIXED, tilt=15.0, azimuth=90.0),
)


class _PlantListClient(FixtureClient):
    def __init__(self, plants: list[EpiasPlant]) -> None:
        super().__init__()
        self._plants = tuple(plants)

    def list_plants(self, *, deadline: float | None = None) -> tuple[EpiasPlant, ...]:
        return self._plants


def _seed_epias_day(
    harness: PlantHarness,
    conn: EpiasConnection,
    day: date,
    *,
    mwh: Decimal,
    at: datetime,
) -> MeterEdition:
    """Publish one complete EPİAŞ realtime day with a real MeterEdition/MeterPublication."""
    from zoneinfo import ZoneInfo

    from pyracast.plants.capacity import capacity_rows
    from pyracast.plants.transfer import irradiance_power_mw, satellite_transfer_model

    MarketAccount.objects.get_or_create(pk=1)
    configuration = harness.configuration
    rows = capacity_rows(current_capacity(harness.plant.pk))
    transfer = satellite_transfer_model(rows)
    dc_mw = rows[0].dc_capacity_mw
    zone = ZoneInfo(configuration.timezone)
    day_start, day_end = local_day_bounds(day, zone.key)
    req = MeterRequest.objects.create(
        request_uuid=uuid4(),
        product=EpiasSourceKind.REALTIME_GENERATION,
        market_zone=zone.key,
        endpoint="realtime",
        provider_identifier=str(conn.provider_plant_id),
        wire_start_day=day,
        wire_end_day=day,
        period_start=day_start.astimezone(UTC),
        period_end=day_end.astimezone(UTC),
        normalization_contract="hour-start-istanbul-v1",
        eic=conn.eic,
        directory_matched_at=at,
        directory_edition_ref="edition:1",
        requested_at=at,
    )
    local_mid = datetime.combine(day, datetime.min.time(), zone)
    hourly_values: list[tuple[datetime, Decimal]] = []
    for h in range(24):
        hour_local = local_mid + timedelta(hours=h)
        hour_utc = hour_local.astimezone(UTC)
        expected_mw = irradiance_power_mw(
            configuration,
            hour_utc,
            hour_utc + HOUR,
            400.0,
            model_version=transfer,
            dc_capacity_mw=dc_mw,
        )
        val = Decimal(f"{max(0.0, expected_mw * 0.80):.4f}") if expected_mw > 0 else mwh
        hourly_values.append((hour_local, val))
    readings = tuple(
        EpiasReading(hour_local, f"{idx:02}:00", val, val)
        for idx, (hour_local, val) in enumerate(hourly_values)
    )
    answer = EpiasDay(
        EpiasPlant(conn.provider_plant_id, conn.name, conn.name, conn.eic),
        day,
        readings,
        at,
        '{"items": []}',
        "realtime",
        "realtime_generation",
    )
    receipt = store_answer(req.pk, uuid4(), at, answer)
    assert receipt.edition is not None
    pub = publish_meter_edition(receipt.edition.pk, receipt.pk, at)
    provider = {"id": conn.provider_plant_id, "eic": conn.eic}
    job = EpiasCollectionJob.objects.create(
        plant=harness.plant,
        connection=conn,
        configuration=configuration,
        connection_revision=conn.revision,
        provider_plant=provider,
        target_date=day,
        scheduled_for=at,
        available_at=at,
        source_kind=EpiasSourceKind.REALTIME_GENERATION,
        status=EpiasJobStatus.SUCCEEDED,
    )
    stored = [
        {
            "provider_timestamp": hour_local.isoformat(),
            "period_start": hour_local.isoformat(),
            "period_end": (hour_local + timedelta(hours=1)).isoformat(),
            "total_mwh": str(val),
            "sun_mwh": str(val),
        }
        for hour_local, val in hourly_values
    ]
    EpiasSnapshot.objects.create(
        job=job,
        attempt=1,
        connection=conn,
        configuration=harness.configuration,
        provider_plant=provider,
        target_date=day,
        source_kind=EpiasSourceKind.REALTIME_GENERATION,
        collected_at=at,
        available_at=at,
        meter_publication=pub,
        readings=stored,
        raw_payload={"items": stored},
        content_sha256="a" * 64,
        complete=True,
    )
    return receipt.edition


def _gather_all_batches_before_scoring(
    monkeypatch: pytest.MonkeyPatch,
    harness: PlantHarness,
    start_now: datetime,
) -> tuple[OutageDetectionScan, datetime]:
    """Advance an unverified plant until all satellite batches are cached and scoring is next."""
    t = start_now
    for _ in range(25):
        drain_outage_queue(monkeypatch, t)
        scan = OutageDetectionScan.objects.get(plant=harness.plant)
        assert not OutageReferenceDecision.objects.filter(
            configuration__plant=harness.plant
        ).exists()
        if scan.next_scan_at <= t and scan.reference_work.get("batches"):
            return scan, t
        t = max(t + timedelta(seconds=1), scan.next_scan_at)
    raise AssertionError("Plant did not finish gathering batches before scoring")


def _pause_scoring_and_mutate(
    monkeypatch: pytest.MonkeyPatch,
    scan_id: int,
    now: datetime,
    mutate: Callable[[], Any],
) -> None:
    """Pause deliver_outage_detection inside outage_sources.comparable_day, run mutate, release."""
    entered = Event()
    release = Event()
    original = outage_sources.comparable_day
    paused = {"done": False}

    def gated(*args: Any, **kwargs: Any) -> Any:
        if not paused["done"]:
            paused["done"] = True
            entered.set()
            if not release.wait(timeout=5.0):
                raise TimeoutError("Scoring worker release timed out")
        return original(*args, **kwargs)

    monkeypatch.setattr(outage_sources, "comparable_day", gated)
    monkeypatch.setattr(timezone, "now", lambda: now)

    def worker() -> None:
        try:
            deliver_outage_detection(scan_id)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(worker)
        try:
            while not entered.wait(timeout=0.05):
                if future.done():
                    future.result()
                    raise AssertionError("Worker returned without entering comparable_day")
            mutate()
        finally:
            release.set()
        future.result(timeout=5.0)
    monkeypatch.setattr(outage_sources, "comparable_day", original)


# ---------------------------------------------------------------------------
# Once-only concurrency, duplicate delivery, lease expiry and crash recovery
# ---------------------------------------------------------------------------


def test_concurrent_dispatch_and_workers_produce_one_decision_and_one_restart(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    approved_at = midday(date(2026, 6, 1))
    now = midday(date(2026, 7, 11))
    harness = make_unbound_plant(
        monkeypatch,
        approved_at=approved_at,
        first_day=date(2026, 6, 1),
        mounting_type=MountingType.TRACKING,
        label="conc-once",
    )
    seed_satellite_matched_production(
        harness,
        day_range(date(2026, 6, 1), date(2026, 7, 10)),
        ghi_wm2=400.0,
        recorded_at=approved_at,
    )
    requests: list[httpx.Request] = []
    serve_satellite(monkeypatch, settings, steady(400.0, 400.0), requests)

    t = now
    for _ in range(25):
        monkeypatch.setattr(timezone, "now", lambda current=t: current)
        broker = StubBroker()
        actor = OUTAGE_DETECTION.make_actor(broker)

        def run_dispatch(dispatch_actor: Any = actor, dispatch_now: datetime = t) -> int:
            try:
                return dispatch_outage_detection(dispatch_actor, now=dispatch_now)
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            counts = list(pool.map(lambda _: run_dispatch(), range(2)))
        assert sum(counts) <= 1

        scan = OutageDetectionScan.objects.get(plant=harness.plant)

        # Deliver the same scan_id concurrently from two workers (duplicate delivery race).
        def run_deliver(target_scan_id: int = scan.pk) -> None:
            try:
                deliver_outage_detection(target_scan_id)
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            futs = [pool.submit(run_deliver) for _ in range(2)]
            for fut in futs:
                fut.result(timeout=5.0)
        if OutageReferenceDecision.objects.filter(configuration__plant=harness.plant).exists():
            break
        scan.refresh_from_db()
        t = max(t + timedelta(seconds=1), scan.next_scan_at)

    assert OutageReferenceDecision.objects.filter(configuration__plant=harness.plant).count() == 1
    # 40 days in 11-day batches = 4 satellite requests, never duplicated by concurrent workers.
    assert len(requests) == 4
    scan = OutageDetectionScan.objects.get(plant=harness.plant)
    generation_after_decision = scan.checkpoint["generation"]

    # Duplicate redelivery after decision does not record a second decision or restart twice.
    monkeypatch.setattr(timezone, "now", lambda: t + timedelta(seconds=10))
    deliver_outage_detection(scan.pk)
    assert OutageReferenceDecision.objects.filter(configuration__plant=harness.plant).count() == 1
    scan.refresh_from_db()
    assert scan.checkpoint["generation"] == generation_after_decision


def test_crash_on_batch_two_and_crash_in_scoring_recover_without_re_fetching(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    approved_at = midday(date(2026, 6, 1))
    now = midday(date(2026, 7, 11))
    harness = make_unbound_plant(
        monkeypatch,
        approved_at=approved_at,
        first_day=date(2026, 6, 1),
        mounting_type=MountingType.TRACKING,
        label="conc-crash",
    )
    seed_satellite_matched_production(
        harness,
        day_range(date(2026, 6, 1), date(2026, 7, 10)),
        ghi_wm2=400.0,
        recorded_at=approved_at,
    )
    requests: list[httpx.Request] = []
    crashed_batch = {"done": False}
    serve_satellite(monkeypatch, settings, steady(400.0, 400.0), requests)
    real_fetch = outage_runtime.fetch_satellite

    def crash_on_second(req: Any, access: Any, **opts: Any) -> Any:
        if len(requests) == 1 and not crashed_batch["done"]:
            crashed_batch["done"] = True
            raise RuntimeError("Simulated worker crash during batch 2")
        return real_fetch(req, access, **opts)

    monkeypatch.setattr(outage_runtime, "fetch_satellite", crash_on_second)
    # Batch 1 succeeds.
    drain_outage_queue(monkeypatch, now)
    assert len(requests) == 1
    scan = OutageDetectionScan.objects.get(plant=harness.plant)
    batch1 = list(scan.reference_work["batches"])
    assert len(batch1) == 1

    # Batch 2 crashes mid-flight (leaving lease held until LEASE expiry and batch 1 intact).
    t2 = scan.next_scan_at
    with pytest.raises(RuntimeError, match="Simulated worker crash"):
        drain_outage_queue(monkeypatch, t2)
    scan.refresh_from_db()
    assert scan.reference_work["batches"] == batch1

    # After LEASE expires, reclaimed worker fetches batch 2 without re-fetching batch 1.
    reclaim_at = t2 + LEASE + timedelta(seconds=5)
    scan, scoring_at = _gather_all_batches_before_scoring(monkeypatch, harness, reclaim_at)
    assert len(requests) == 4

    # Crash once inside existing plants.measurements.select_measurements during scoring claim.
    calls_before_scoring = len(requests)
    orig_select = measurements.select_measurements
    crashed_scoring = {"done": False}

    def crash_select(*args: Any, **kwargs: Any) -> Any:
        if not crashed_scoring["done"]:
            crashed_scoring["done"] = True
            raise RuntimeError("Simulated scoring crash")
        return orig_select(*args, **kwargs)

    monkeypatch.setattr(measurements, "select_measurements", crash_select)
    with pytest.raises(RuntimeError, match="Simulated scoring crash"):
        drain_outage_queue(monkeypatch, scoring_at)
    assert OutageReferenceDecision.objects.filter(configuration__plant=harness.plant).count() == 0

    # Reclaim after LEASE -> records 1 OutageReferenceDecision with 0 extra satellite requests.
    drain_outage_queue(monkeypatch, scoring_at + LEASE + timedelta(seconds=5))
    assert OutageReferenceDecision.objects.filter(configuration__plant=harness.plant).count() == 1
    assert len(requests) == calls_before_scoring


def test_paused_worker_loses_lease_to_worker_two_without_duplicate_decision(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    approved_at = midday(date(2026, 6, 1))
    now = midday(date(2026, 7, 11))
    harness = make_unbound_plant(
        monkeypatch,
        approved_at=approved_at,
        first_day=date(2026, 6, 1),
        mounting_type=MountingType.TRACKING,
        label="conc-lease",
    )
    seed_satellite_matched_production(
        harness,
        day_range(date(2026, 6, 1), date(2026, 7, 10)),
        ghi_wm2=400.0,
        recorded_at=approved_at,
    )
    serve_satellite(monkeypatch, settings, steady(400.0, 400.0))
    scan, scoring_at = _gather_all_batches_before_scoring(monkeypatch, harness, now)

    worker2_decision_id: list[int] = []
    worker2_generation: list[str] = []

    def worker2_takes_over() -> None:
        after_lease = scoring_at + LEASE + timedelta(seconds=5)
        monkeypatch.setattr(timezone, "now", lambda: after_lease)
        deliver_outage_detection(scan.pk)
        decision = OutageReferenceDecision.objects.get(configuration__plant=harness.plant)
        worker2_decision_id.append(decision.pk)
        worker2_generation.append(
            OutageDetectionScan.objects.get(pk=scan.pk).checkpoint["generation"]
        )

    _pause_scoring_and_mutate(monkeypatch, scan.pk, scoring_at, worker2_takes_over)

    decisions = list(OutageReferenceDecision.objects.filter(configuration__plant=harness.plant))
    assert len(decisions) == 1
    assert decisions[0].pk == worker2_decision_id[0]
    scan.refresh_from_db()
    assert scan.checkpoint["generation"] == worker2_generation[0]


# ---------------------------------------------------------------------------
# Input fencing and ordering against concurrent plant writes
# ---------------------------------------------------------------------------


def test_configuration_change_fences_commit_and_keeps_or_drops_cache_by_coordinates(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    approved_at = midday(date(2026, 6, 1))
    now = midday(date(2026, 7, 11))
    harness = make_unbound_plant(
        monkeypatch,
        approved_at=approved_at,
        first_day=date(2026, 6, 1),
        mounting_type=MountingType.TRACKING,
        label="fence-config",
    )
    seed_satellite_matched_production(
        harness,
        day_range(date(2026, 6, 1), date(2026, 7, 10)),
        ghi_wm2=400.0,
        recorded_at=approved_at,
    )
    requests: list[httpx.Request] = []
    serve_satellite(monkeypatch, settings, steady(400.0, 400.0), requests)
    scan, scoring_at = _gather_all_batches_before_scoring(monkeypatch, harness, now)
    calls_before = len(requests)
    old_cfg_id = harness.configuration.pk

    def revise() -> None:
        revise_plant(
            Member(harness.member),
            harness.tenant.pk,
            harness.region.pk,
            harness.plant.pk,
            PlantParameters(production_start=date(2026, 5, 31), name="Revised plant"),
        )

    _pause_scoring_and_mutate(monkeypatch, scan.pk, scoring_at, revise)
    assert OutageReferenceDecision.objects.filter(configuration__plant=harness.plant).count() == 0
    new_cfg = harness.configuration
    assert new_cfg.pk != old_cfg_id
    # Non-coordinate configuration change preserves compatible GHI batches!
    scan.refresh_from_db()
    assert len(scan.reference_work.get("batches", [])) == 4

    # Next claim decides on new configuration with 0 extra satellite requests!
    drain_outage_queue(monkeypatch, scoring_at + timedelta(seconds=5))
    decision = OutageReferenceDecision.objects.get(configuration__plant=harness.plant)
    assert decision.configuration_id == new_cfg.pk
    assert len(requests) == calls_before

    # Coordinate move drops cached GHI batches and re-fetches for the new point.
    moved = make_unbound_plant(
        monkeypatch,
        approved_at=approved_at,
        first_day=date(2026, 6, 1),
        mounting_type=MountingType.TRACKING,
        label="fence-config-move",
    )
    seed_satellite_matched_production(
        moved,
        day_range(date(2026, 6, 1), date(2026, 7, 10)),
        ghi_wm2=400.0,
        recorded_at=approved_at,
    )
    move_requests: list[httpx.Request] = []
    serve_satellite(monkeypatch, settings, steady(400.0, 400.0), move_requests)
    move_scan, move_score_at = _gather_all_batches_before_scoring(monkeypatch, moved, now)
    calls_at_old_point = len(move_requests)

    def move_coords() -> None:
        from pyracast.regions.models import Region

        Region.objects.filter(pk=moved.region.pk).update(latitude=40.5, longitude=32.5)
        revise_plant(
            Member(moved.member),
            moved.tenant.pk,
            moved.region.pk,
            moved.plant.pk,
            PlantParameters(production_start=date(2026, 5, 31), name="Moved plant"),
        )

    _pause_scoring_and_mutate(monkeypatch, move_scan.pk, move_score_at, move_coords)
    move_scan.refresh_from_db()
    assert move_scan.reference_work.get("batches", []) == []
    cycle_outage_until(
        monkeypatch,
        move_score_at + timedelta(seconds=5),
        lambda: OutageReferenceDecision.objects.filter(configuration__plant=moved.plant).exists(),
        max_cycles=15,
    )
    assert len(move_requests) > calls_at_old_point


def test_trash_fences_commit_and_restore_decides(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    approved_at = midday(date(2026, 6, 1))
    now = midday(date(2026, 7, 11))
    harness = make_unbound_plant(
        monkeypatch,
        approved_at=approved_at,
        first_day=date(2026, 6, 1),
        mounting_type=MountingType.TRACKING,
        label="fence-trash",
    )
    seed_satellite_matched_production(
        harness,
        day_range(date(2026, 6, 1), date(2026, 7, 10)),
        ghi_wm2=400.0,
        recorded_at=approved_at,
    )
    serve_satellite(monkeypatch, settings, steady(400.0, 400.0))
    scan, scoring_at = _gather_all_batches_before_scoring(monkeypatch, harness, now)

    _pause_scoring_and_mutate(
        monkeypatch,
        scan.pk,
        scoring_at,
        lambda: trash_region(Member(harness.member), harness.tenant.pk, harness.region.pk),
    )
    assert OutageReferenceDecision.objects.filter(configuration__plant=harness.plant).count() == 0

    restore_region(Member(harness.member), harness.tenant.pk, harness.region.pk)
    drain_outage_queue(monkeypatch, scoring_at + LEASE + timedelta(seconds=5))
    assert OutageReferenceDecision.objects.filter(configuration__plant=harness.plant).count() == 1


def test_capacity_correction_fences_commit_and_reuses_cache(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    approved_at = midday(date(2026, 6, 1))
    now = midday(date(2026, 7, 11))
    harness = make_unbound_plant(
        monkeypatch,
        approved_at=approved_at,
        first_day=date(2026, 6, 1),
        mounting_type=MountingType.TRACKING,
        label="fence-capacity",
    )
    seed_satellite_matched_production(
        harness,
        day_range(date(2026, 6, 1), date(2026, 7, 10)),
        ghi_wm2=400.0,
        recorded_at=approved_at,
    )
    requests: list[httpx.Request] = []
    serve_satellite(monkeypatch, settings, steady(400.0, 400.0), requests)
    scan, scoring_at = _gather_all_batches_before_scoring(monkeypatch, harness, now)
    calls_before = len(requests)

    # Increase DC capacity 100 -> 125 MW so frozen factor scales 0.80 -> 0.64 (inside [0.55, 1.45]).
    def adjust_dc() -> None:
        current_cap = current_capacity(harness.plant.pk)
        record_capacity(
            harness.plant,
            rows=(
                Row(
                    1,
                    date(2026, 6, 1),
                    125.0,
                    125.0,
                    arrays=(assumed_array_for_mounting(MountingType.TRACKING),),
                ),
            ),
            origin=CapacityOrigin.WORKSPACE,
            revision=current_cap.revision + 1,
            recorded_at=scoring_at,
            actor=harness.member,
        )

    _pause_scoring_and_mutate(monkeypatch, scan.pk, scoring_at, adjust_dc)
    assert OutageReferenceDecision.objects.filter(configuration__plant=harness.plant).count() == 0

    drain_outage_queue(monkeypatch, scoring_at + timedelta(seconds=5))
    decision = OutageReferenceDecision.objects.get(configuration__plant=harness.plant)
    assert decision.evidence["frozen_factor"] == pytest.approx(0.64, rel=1e-3)
    assert len(requests) == calls_before


def test_new_outage_record_fences_commit_and_excludes_hours(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    approved_at = midday(date(2026, 6, 1))
    now = midday(date(2026, 7, 11))
    harness = make_unbound_plant(
        monkeypatch,
        approved_at=approved_at,
        first_day=date(2026, 6, 1),
        mounting_type=MountingType.TRACKING,
        label="fence-outage",
    )
    seed_satellite_matched_production(
        harness,
        day_range(date(2026, 6, 1), date(2026, 7, 10)),
        ghi_wm2=400.0,
        recorded_at=approved_at,
    )
    requests: list[httpx.Request] = []
    serve_satellite(monkeypatch, settings, steady(400.0, 400.0), requests)
    scan, scoring_at = _gather_all_batches_before_scoring(monkeypatch, harness, now)
    calls_before = len(requests)
    outage_day = date(2026, 6, 25)
    o_start, o_end = local_day_bounds(outage_day, harness.configuration.timezone)

    def add_outage() -> None:
        create_incident(
            Member(harness.member),
            harness.tenant.pk,
            harness.region.pk,
            harness.plant.pk,
            kind="inverter",
            title="Full day outage",
            notes="",
            starts_at=o_start,
            ends_at=o_end,
            effect="plant_stopped",
            stations_out=[],
            available_dc_mw=None,
        )

    _pause_scoring_and_mutate(monkeypatch, scan.pk, scoring_at, add_outage)
    assert OutageReferenceDecision.objects.filter(configuration__plant=harness.plant).count() == 0

    drain_outage_queue(monkeypatch, scoring_at + timedelta(seconds=5))
    decision = OutageReferenceDecision.objects.get(configuration__plant=harness.plant)
    assert len(requests) == calls_before
    # Compared to full 26 holdout days, excluding June 25 removes that day's daylight hours.
    week_june_22 = next(w for w in decision.evidence["weekly"] if w["starts_on"] == "2026-06-22")
    week_june_29 = next(w for w in decision.evidence["weekly"] if w["starts_on"] == "2026-06-29")
    assert week_june_22["hours"] < week_june_29["hours"]


def test_replacement_meter_fences_and_starts_at_first_full_meter_day(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    approved_at = midday(date(2026, 6, 1))
    now = midday(date(2026, 8, 25))
    harness = make_unbound_plant(
        monkeypatch,
        approved_at=approved_at,
        first_day=date(2026, 6, 1),
        mounting_type=MountingType.TRACKING,
        label="fence-meter",
    )
    meter_a = EpiasPlant(id=4001, name="Meter A", short_name="MA", eic="40W000000004001A")
    meter_b = EpiasPlant(id=4002, name="Meter B", short_name="MB", eic="40W000000004002B")
    client = _PlantListClient([meter_a, meter_b])
    monkeypatch.setattr(timezone, "now", lambda: approved_at)
    connect(harness.plant, harness.admin, client, identity=meter_a)

    # Seed pre-cutover production across June 1..July 10.
    seed_satellite_matched_production(
        harness,
        day_range(date(2026, 6, 1), date(2026, 7, 10)),
        ghi_wm2=400.0,
        recorded_at=approved_at,
    )
    serve_satellite(monkeypatch, settings, steady(400.0, 400.0))
    scan, scoring_at = _gather_all_batches_before_scoring(
        monkeypatch, harness, midday(date(2026, 7, 11))
    )

    cutover_at = datetime(2026, 7, 11, 10, 0, tzinfo=UTC)

    def swap_meter() -> None:
        monkeypatch.setattr(timezone, "now", lambda: cutover_at)
        connect(harness.plant, harness.admin, client, identity=meter_b)

    _pause_scoring_and_mutate(monkeypatch, scan.pk, scoring_at, swap_meter)
    assert OutageReferenceDecision.objects.filter(configuration__plant=harness.plant).count() == 0

    # Pre-cutover readings alone cannot decide for the replacement meter.
    drain_outage_queue(monkeypatch, midday(date(2026, 7, 15)))
    assert OutageReferenceDecision.objects.filter(configuration__plant=harness.plant).count() == 0

    # Seed post-cutover readings starting on July 12 (first full day after July 11 10:00 UTC).
    post_days = day_range(date(2026, 7, 12), date(2026, 8, 24))
    seed_satellite_matched_production(
        harness, post_days, ghi_wm2=400.0, recorded_at=cutover_at + DAY
    )
    cycle_outage_until(
        monkeypatch,
        now,
        lambda: OutageReferenceDecision.objects.filter(configuration__plant=harness.plant).exists(),
        max_cycles=20,
    )
    decision = OutageReferenceDecision.objects.get(configuration__plant=harness.plant)
    assert decision.meter_identity is not None
    assert decision.meter_identity.revision == 2
    first_full_start = local_day_bounds(date(2026, 7, 12), harness.configuration.timezone)[0]
    assert datetime.fromisoformat(decision.evidence["holdout_start"]) >= first_full_start


def test_observation_withdrawal_and_solcast_arrival_fence_commit(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    approved_at = midday(date(2026, 6, 1))
    now = midday(date(2026, 7, 11))

    # (1) ProductionObservation arrival fences commit.
    obs_plant = make_unbound_plant(
        monkeypatch,
        approved_at=approved_at,
        first_day=date(2026, 6, 1),
        mounting_type=MountingType.TRACKING,
        label="fence-obs",
    )
    # Leave July 10 unseeded while gathering so adding it changes evaluated_hours.
    seed_satellite_matched_production(
        obs_plant,
        day_range(date(2026, 6, 1), date(2026, 7, 9)),
        ghi_wm2=400.0,
        recorded_at=approved_at,
    )
    serve_satellite(monkeypatch, settings, steady(400.0, 400.0))
    scan, scoring_at = _gather_all_batches_before_scoring(monkeypatch, obs_plant, now)

    def add_observation() -> None:
        seed_satellite_matched_production(
            obs_plant, [date(2026, 7, 10)], ghi_wm2=400.0, recorded_at=scoring_at
        )

    _pause_scoring_and_mutate(monkeypatch, scan.pk, scoring_at, add_observation)
    assert OutageReferenceDecision.objects.filter(configuration__plant=obs_plant.plant).count() == 0
    drain_outage_queue(monkeypatch, scoring_at + timedelta(seconds=5))
    decision = OutageReferenceDecision.objects.get(configuration__plant=obs_plant.plant)
    assert decision.evidence["weekly"][-1]["starts_on"] == "2026-07-06"
    assert decision.evidence["weekly"][-1]["hours"] > 0

    # (2) MeterWithdrawal arrival fences commit on a metered plant.
    metered = make_unbound_plant(
        monkeypatch,
        approved_at=approved_at,
        first_day=date(2026, 6, 1),
        mounting_type=MountingType.TRACKING,
        label="fence-wd",
    )
    meter = EpiasPlant(id=4101, name="WD Meter", short_name="WD", eic="40W000000004101A")
    monkeypatch.setattr(timezone, "now", lambda: approved_at)
    conn = connect(metered.plant, metered.admin, _PlantListClient([meter]), identity=meter)
    epias_days = day_range(date(2026, 6, 1), date(2026, 7, 10))
    # Publish EPİAŞ snapshots for June 1..July 10 (holding July 5's edition for withdrawal).
    editions: dict[date, MeterEdition] = {}
    for d in epias_days:
        editions[d] = _seed_epias_day(metered, conn, d, mwh=Decimal("32.0"), at=approved_at + DAY)
    serve_satellite(monkeypatch, settings, steady(400.0, 400.0))
    m_scan, m_score_at = _gather_all_batches_before_scoring(monkeypatch, metered, now)
    july5_edition = editions[date(2026, 7, 5)]

    def withdraw_day() -> None:
        MeterWithdrawal.objects.create(
            edition=july5_edition,
            starts_at=july5_edition.period_start,
            ends_at=july5_edition.period_end,
            notice_reference="withdrawn-notice",
            notice_sha256="c" * 64,
            reason="Corrupted reading",
            effective_at=m_score_at,
            recorded_by=metered.admin,
        )

    _pause_scoring_and_mutate(monkeypatch, m_scan.pk, m_score_at, withdraw_day)
    assert OutageReferenceDecision.objects.filter(configuration__plant=metered.plant).count() == 0
    drain_outage_queue(monkeypatch, m_score_at + timedelta(seconds=5))
    assert OutageReferenceDecision.objects.filter(configuration__plant=metered.plant).count() == 1

    # (3) Solcast snapshot arrival fences commit on a bound plant.
    bound = make_bound_plant(
        monkeypatch,
        approved_at=approved_at,
        first_day=date(2026, 6, 1),
        mounting_type=MountingType.FIXED,
        label="fence-solcast",
    )
    seed_satellite_matched_production(
        bound,
        day_range(date(2026, 6, 1), date(2026, 7, 10)),
        ghi_wm2=600.0,
        recorded_at=approved_at,
    )
    seed_solcast_actuals(
        bound,
        day_range(date(2026, 6, 1), date(2026, 7, 9)),
        power_kw_for_hour=lambda d, _h, _i: 50_000.0 if d <= date(2026, 6, 14) else 65_000.0,
        collected_at=now - timedelta(hours=2),
    )
    serve_satellite(monkeypatch, settings, steady(600.0, 600.0))
    b_scan, b_score_at = _gather_all_batches_before_scoring(monkeypatch, bound, now)

    def add_solcast() -> None:
        seed_solcast_actuals(
            bound,
            [date(2026, 7, 10)],
            power_kw_for_hour=lambda _d, _h, _i: 65_000.0,
            collected_at=b_score_at,
        )

    _pause_scoring_and_mutate(monkeypatch, b_scan.pk, b_score_at, add_solcast)
    assert OutageReferenceDecision.objects.filter(configuration__plant=bound.plant).count() == 0
    drain_outage_queue(monkeypatch, b_score_at + timedelta(seconds=5))
    b_decision = OutageReferenceDecision.objects.get(configuration__plant=bound.plant)
    assert b_decision.source == OutageReferenceSource.SATELLITE


def test_rescan_outages_fences_commit(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    approved_at = midday(date(2026, 6, 1))
    now = midday(date(2026, 7, 11))
    harness = make_unbound_plant(
        monkeypatch,
        approved_at=approved_at,
        first_day=date(2026, 6, 1),
        mounting_type=MountingType.TRACKING,
        label="fence-rescan",
    )
    seed_satellite_matched_production(
        harness,
        day_range(date(2026, 6, 1), date(2026, 7, 10)),
        ghi_wm2=400.0,
        recorded_at=approved_at,
    )
    serve_satellite(monkeypatch, settings, steady(400.0, 400.0))
    scan, scoring_at = _gather_all_batches_before_scoring(monkeypatch, harness, now)

    _pause_scoring_and_mutate(
        monkeypatch,
        scan.pk,
        scoring_at,
        lambda: request_outage_rescan(
            Platform(harness.admin), harness.plant.pk, reason="Fence test", now=scoring_at
        ),
    )
    assert OutageReferenceDecision.objects.filter(configuration__plant=harness.plant).count() == 0
    drain_outage_queue(monkeypatch, scoring_at + timedelta(seconds=5))
    assert OutageReferenceDecision.objects.filter(configuration__plant=harness.plant).count() == 1


@pytest.mark.parametrize(
    "status", [ProductionImportJobStatus.QUEUED, ProductionImportJobStatus.WRITING]
)
def test_active_production_import_defers_with_zero_satellite_calls(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings, status: str
) -> None:
    approved_at = midday(date(2026, 6, 1))
    now = midday(date(2026, 7, 11))
    harness = make_unbound_plant(
        monkeypatch,
        approved_at=approved_at,
        first_day=date(2026, 6, 1),
        mounting_type=MountingType.TRACKING,
        label=f"import-{status}",
    )
    seed_satellite_matched_production(
        harness,
        day_range(date(2026, 6, 1), date(2026, 7, 10)),
        ghi_wm2=400.0,
        recorded_at=approved_at,
    )
    lease_fields = (
        {"lease_token": uuid4(), "lease_expires_at": now + LEASE}
        if status == ProductionImportJobStatus.WRITING
        else {}
    )
    job = ProductionImportJob.objects.create(
        plant=harness.plant,
        configuration=harness.configuration,
        actor=harness.member,
        measurement_basis=harness.configuration.measurement_basis,
        code_run=harness.configuration.code_run,
        capacity_revision=current_capacity(harness.plant.pk).revision,
        file_name="import.csv",
        file_format="csv",
        file_sha256="b" * 64,
        file_bytes=b"x",
        file_size=1,
        status=status,
        cutoff_at=now,
        available_at=now,
        expires_at=now + DAY,
        **lease_fields,
    )
    requests: list[httpx.Request] = []
    serve_satellite(monkeypatch, settings, steady(400.0, 400.0), requests)

    drain_outage_queue(monkeypatch, now)
    assert requests == []
    assert not OutageReferenceDecision.objects.filter(configuration__plant=harness.plant).exists()

    # Once import finishes, cycling records 1 OutageReferenceDecision.
    ProductionImportJob.objects.filter(pk=job.pk).update(
        status=ProductionImportJobStatus.SUCCEEDED,
        file_bytes=None,
        lease_token=None,
        lease_expires_at=None,
        finished_at=now + timedelta(minutes=1),
    )
    cycle_outage_until(
        monkeypatch,
        now + timedelta(minutes=6),
        lambda: OutageReferenceDecision.objects.filter(configuration__plant=harness.plant).exists(),
        max_cycles=15,
    )
    assert OutageReferenceDecision.objects.filter(configuration__plant=harness.plant).count() == 1


def test_open_epias_collection_job_trims_upper_bound_until_filled(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    from pyracast.metering.collection_models import (
        CheckReason,
        MeterPeriod,
        MeterRequirement,
        RequirementState,
    )
    from pyracast.metering.models import MeterSubscription

    approved_at = midday(date(2026, 6, 1))
    now = midday(date(2026, 7, 11))
    harness = make_unbound_plant(
        monkeypatch,
        approved_at=approved_at,
        first_day=date(2026, 6, 1),
        mounting_type=MountingType.TRACKING,
        label="fence-collect",
    )
    meter = EpiasPlant(id=4201, name="Collecting Meter", short_name="CM", eic="40W000000004201A")
    monkeypatch.setattr(timezone, "now", lambda: approved_at)
    conn = connect(harness.plant, harness.admin, _PlantListClient([meter]), identity=meter)
    sub = MeterSubscription.objects.get(
        connection=conn, source_kind=EpiasSourceKind.REALTIME_GENERATION
    )
    MeterRequirement.objects.filter(period__collection=sub.collection).delete()
    # (1) Open requirement on June 1 (unfilled) + May 30 (before ev_first) trims below ev_first.
    early_period, _ = MeterPeriod.objects.get_or_create(
        collection=sub.collection,
        period_start=date(2026, 5, 30),
        period_end=date(2026, 6, 1),
    )
    early_req = MeterRequirement.objects.create(
        period=early_period,
        check_key="collect-early",
        reason=CheckReason.INITIAL,
        status=RequirementState.PENDING,
        scheduled_for=now,
        available_at=now,
    )
    requests: list[httpx.Request] = []
    serve_satellite(monkeypatch, settings, steady(400.0, 400.0), requests)
    drain_outage_queue(monkeypatch, now)
    assert requests == []
    assert not OutageReferenceDecision.objects.filter(configuration__plant=harness.plant).exists()
    early_req.delete()

    # (2) Seed June 1..July 10 EXCEPT June 7; open requirement covers June 6 (filled) and June 7
    # (unfilled) -> trims evidence_last from July 10 to June 6 (6 days < 168 h -> 0 calls).
    for d in day_range(date(2026, 6, 1), date(2026, 7, 10)):
        if d == date(2026, 6, 7):
            continue
        _seed_epias_day(harness, conn, d, mwh=Decimal("32.0"), at=approved_at + DAY)
    gap_period, _ = MeterPeriod.objects.get_or_create(
        collection=sub.collection,
        period_start=date(2026, 6, 6),
        period_end=date(2026, 6, 7),
    )
    gap_req = MeterRequirement.objects.create(
        period=gap_period,
        check_key="collect-gap",
        reason=CheckReason.INITIAL,
        status=RequirementState.PENDING,
        scheduled_for=now,
        available_at=now,
    )
    t_mid = now + timedelta(hours=3)
    drain_outage_queue(monkeypatch, t_mid)
    assert requests == []
    assert not OutageReferenceDecision.objects.filter(configuration__plant=harness.plant).exists()

    # (3) Fill June 7 while gap_req is still open -> all collecting daylight hours are filled so
    # trimming no longer truncates evidence_last, and completing the requirement records 1 decision.
    _seed_epias_day(harness, conn, date(2026, 6, 7), mwh=Decimal("32.0"), at=t_mid)
    drain_outage_queue(monkeypatch, t_mid + timedelta(hours=3))
    assert len(requests) >= 1
    gap_req.delete()
    cycle_outage_until(
        monkeypatch,
        t_mid + timedelta(hours=3, minutes=6),
        lambda: OutageReferenceDecision.objects.filter(configuration__plant=harness.plant).exists(),
        max_cycles=15,
    )
    assert OutageReferenceDecision.objects.filter(configuration__plant=harness.plant).count() == 1


def test_renamed_reference_model_voids_prior_decision_and_records_new_model(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    approved_at = midday(date(2026, 6, 1))
    now = midday(date(2026, 10, 21))
    harness = make_unbound_plant(
        monkeypatch,
        approved_at=approved_at,
        first_day=date(2026, 6, 1),
        mounting_type=MountingType.TRACKING,
        label="fence-model",
    )
    q2 = day_range(date(2026, 6, 1), date(2026, 6, 30))
    q4 = day_range(date(2026, 10, 1), date(2026, 10, 20))
    seed_satellite_matched_production(
        harness, [*q2, *q4], ghi_wm2=400.0, ratio_for_day=0.80, recorded_at=approved_at
    )
    serve_satellite(monkeypatch, settings, steady(400.0, 400.0))

    _, after_first = cycle_outage_until(
        monkeypatch,
        now,
        lambda: OutageReferenceDecision.objects.filter(configuration__plant=harness.plant).exists(),
        max_cycles=25,
    )
    first_decision = OutageReferenceDecision.objects.get(configuration__plant=harness.plant)
    assert first_decision.evidence["reference_models"] == {
        OutageReferenceSource.SATELLITE: "dwd_sis_europe_africa_v4/tracking-geometry-transfer-v1"
    }

    # Switch layout tracking -> multi-face fixed (renames satellite reference model).
    # Record revision 2 observations matching horizontal irradiance across Q2 + Q4.
    record_capacity(
        harness.plant,
        rows=(Row(1, date(2026, 6, 1), 100.0, 100.0, arrays=MULTI_FACE_ARRAYS),),
        origin=CapacityOrigin.WORKSPACE,
        revision=current_capacity(harness.plant.pk).revision + 1,
        recorded_at=after_first + timedelta(minutes=1),
        actor=harness.member,
    )
    old_obs = list(ProductionObservation.objects.filter(plant=harness.plant, is_current=True))
    ProductionObservation.objects.filter(pk__in=[o.pk for o in old_obs]).update(is_current=False)
    revised_obs = [
        ProductionObservation(
            plant=obs.plant,
            configuration=obs.configuration,
            measurement_basis=obs.measurement_basis,
            code_run=obs.code_run,
            starts_at=obs.starts_at,
            ends_at=obs.ends_at,
            energy_mwh=32.0,
            quality=ObservationQuality.VALID,
            recorded_by=harness.member,
            source="tenant-entered",
            supersedes=obs,
            created_at=after_first + timedelta(minutes=2),
        )
        for obs in old_obs
    ]
    ProductionObservation.objects.bulk_create(revised_obs)

    cycle_outage_until(
        monkeypatch,
        after_first + timedelta(minutes=5),
        lambda: (
            OutageReferenceDecision.objects.filter(configuration__plant=harness.plant).count() == 2
        ),
        max_cycles=30,
    )
    latest = OutageReferenceDecision.objects.filter(configuration__plant=harness.plant).latest("pk")
    assert latest.pk != first_decision.pk
    assert latest.evidence["reference_models"] == {
        OutageReferenceSource.SATELLITE: "dwd_sis_europe_africa_v4/horizontal-irradiance-v1"
    }


def test_fenced_exits_and_stale_claims_protect_concurrent_state(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    from pyracast.incidents.detection_state import (
        DetectionDataStatus,
        OutageReferenceUnresolvedReason,
    )
    from pyracast.method_forecasts import outage_reference_runtime as ref_rt
    from pyracast.method_forecasts.outage_reference_benchmark import BenchmarkWaiting
    from pyracast.method_forecasts.outage_runtime import (
        RECHECK,
        _apply_recorded_decision,
        _claim,
        _satellite,
    )
    from pyracast.openmeteo.client import OpenMeteoError
    from pyracast.openmeteo.satellite import SatelliteRequest, SatelliteSeries
    from pyracast.plants.models import PlantConfiguration
    from tests.support.outage_scan import decision_evidence, reference_models_of

    approved_at = midday(date(2026, 6, 1))
    now = midday(date(2026, 7, 11))
    harness = make_unbound_plant(
        monkeypatch,
        approved_at=approved_at,
        first_day=date(2026, 6, 1),
        mounting_type=MountingType.TRACKING,
        label="fence-exits",
    )
    seed_satellite_matched_production(
        harness,
        day_range(date(2026, 6, 1), date(2026, 7, 10)),
        ghi_wm2=400.0,
        recorded_at=approved_at,
    )
    serve_satellite(monkeypatch, settings, steady(400.0, 400.0))
    scan = OutageDetectionScan.objects.create(
        plant=harness.plant,
        configuration=harness.configuration,
        next_scan_at=now,
        data_status=DetectionDataStatus.REFERENCE_UNVERIFIED,
    )
    monkeypatch.setattr(timezone, "now", lambda: now)

    # (1) _lock_claimed_scan rejects missing/trashed plant, missing scan, and expired lease.
    claim = _claim(scan.pk, now)
    assert claim is not None
    # Expired lease -> debit aborts and _satellite raises ClaimLostError; locked helpers no-op.
    expired = now + LEASE + timedelta(seconds=1)
    assert ref_rt.debit_satellite_attempt(claim, expired, require_unverified=True).status == (
        "aborted"
    )
    start_utc, end_utc = local_day_bounds(date(2026, 6, 1), harness.configuration.timezone)
    with pytest.raises(ref_rt.ClaimLostError):
        _satellite(claim, start_utc, end_utc, now=expired)
    monkeypatch.setattr(timezone, "now", lambda: expired)
    ref_rt._publish_unsupported(claim)
    ref_rt._finish_unverified(claim, next_scan_at=expired, set_evaluated_at=False)
    monkeypatch.setattr(timezone, "now", lambda: now)

    # Missing plant_id -> _lock_claimed_scan(lock_region=True) returns None cleanly.
    fake_cfg = PlantConfiguration(pk=harness.configuration.pk, plant_id=999_999_999)
    missing_claim = ref_rt.ScanClaim(
        **{
            **{f.name: getattr(claim, f.name) for f in claim.__dataclass_fields__.values()},
            "configuration": fake_cfg,
        }
    )
    from django.db import transaction

    snap_stale = ref_rt._read_reference_snapshot(missing_claim)
    assert snap_stale.early_outcome == "stale"
    with transaction.atomic():
        assert ref_rt._lock_claimed_scan(missing_claim, lock_region=True) is None
        assert ref_rt._lock_claimed_scan(missing_claim, lock_region=False) is None

    # (2) Snapshot detects stale capacity between _claim and _read_reference_snapshot.
    record_capacity(
        harness.plant,
        rows=(
            Row(
                1,
                date(2026, 6, 1),
                110.0,
                110.0,
                arrays=(assumed_array_for_mounting(MountingType.TRACKING),),
            ),
        ),
        origin=CapacityOrigin.WORKSPACE,
        revision=current_capacity(harness.plant.pk).revision + 1,
        recorded_at=now,
        actor=harness.member,
    )
    assert ref_rt._read_reference_snapshot(claim).early_outcome == "stale"
    # _publish_unsupported also checks capacity fence and releases cleanly on mismatch.
    ref_rt._publish_unsupported(claim)
    scan.refresh_from_db()
    assert scan.data_status == DetectionDataStatus.REFERENCE_UNVERIFIED
    assert scan.claimed_until is None

    # (3) _finish_unverified handles restart_owed_from with clear_unresolved=True and False.
    OutageDetectionScan.objects.filter(pk=scan.pk).update(
        next_scan_at=now,
        claimed_until=None,
        reference_unresolved_reason=OutageReferenceUnresolvedReason.SATELLITE_ACCESS_UNAVAILABLE,
        reference_unresolved_configuration=harness.configuration,
        reference_unresolved_models=reference_models_of(harness.configuration),
        reference_unresolved_at=now,
    )
    claim2 = _claim(scan.pk, now)
    assert claim2 is not None
    OutageDetectionScan.objects.filter(pk=scan.pk).update(
        restart_owed_from=date(2026, 6, 1), restart_owed_configuration=harness.configuration
    )
    ref_rt._finish_unverified(
        claim2, next_scan_at=now + RECHECK, set_evaluated_at=True, clear_unresolved=True
    )
    scan.refresh_from_db()
    assert scan.reference_unresolved_reason == ""
    assert scan.claimed_until is None
    OutageDetectionScan.objects.filter(pk=scan.pk).update(
        restart_owed_from=None, restart_owed_configuration=None, next_scan_at=now
    )

    # (4) _finish_unverified with restart_owed_from and clear_unresolved=False + stale snapshot.
    claim3 = _claim(scan.pk, now)
    assert claim3 is not None
    OutageDetectionScan.objects.filter(pk=scan.pk).update(
        restart_owed_from=date(2026, 6, 1), restart_owed_configuration=harness.configuration
    )
    assert ref_rt.debit_satellite_attempt(claim3, now, require_unverified=True).status == "aborted"
    ref_rt._finish_unverified(
        claim3, next_scan_at=now + RECHECK, set_evaluated_at=False, clear_unresolved=False
    )
    OutageDetectionScan.objects.filter(pk=scan.pk).update(
        restart_owed_from=None, restart_owed_configuration=None, next_scan_at=now
    )

    # (5) Concurrent decision before debit, _finish_unverified, _save_gathered_batch, _commit_eval.
    claim4 = _claim(scan.pk, now)
    assert claim4 is not None
    snap4 = ref_rt._read_reference_snapshot(claim4)
    assert snap4.early_outcome == "ready"
    assert snap4.gather_first is not None
    # Simulate stale snapshot path through advance_outage_reference.
    monkeypatch.setattr(ref_rt, "_read_reference_snapshot", lambda _c: snap_stale)
    ref_rt.advance_outage_reference(claim4, apply_decision=_apply_recorded_decision)
    monkeypatch.undo()
    monkeypatch.setattr(timezone, "now", lambda: now)

    OutageDetectionScan.objects.filter(pk=scan.pk).update(next_scan_at=now, claimed_until=None)
    claim5 = _claim(scan.pk, now)
    assert claim5 is not None
    # Fence broken during _commit_evaluation with clear_actionable=True clears actionable reason.
    OutageDetectionScan.objects.filter(pk=scan.pk).update(
        reference_unresolved_reason=OutageReferenceUnresolvedReason.SATELLITE_ACCESS_UNAVAILABLE,
        reference_unresolved_configuration=harness.configuration,
        reference_unresolved_models=reference_models_of(harness.configuration),
        reference_unresolved_at=now,
        restart_owed_from=date(2026, 6, 1),
        restart_owed_configuration=harness.configuration,
    )
    ref_rt._commit_evaluation(
        claim5,
        snap4,
        BenchmarkWaiting(),
        clear_actionable=True,
        apply_decision=_apply_recorded_decision,
    )
    scan.refresh_from_db()
    assert scan.reference_unresolved_reason == ""
    OutageDetectionScan.objects.filter(pk=scan.pk).update(
        restart_owed_from=None, restart_owed_configuration=None, next_scan_at=now
    )

    # Record a concurrent decision and verify debit, _finish_unverified, _save_gathered_batch,
    # and _commit_evaluation all back off without overwriting the decided state.
    claim6 = _claim(scan.pk, now)
    assert claim6 is not None
    OutageReferenceDecision.objects.create(
        configuration=harness.configuration,
        source=OutageReferenceSource.SATELLITE,
        evidence=decision_evidence(harness.configuration),
    )
    assert ref_rt.debit_satellite_attempt(claim6, now, require_unverified=True).status == "aborted"
    dummy_req = SatelliteRequest(
        harness.configuration.latitude,
        harness.configuration.longitude,
        start_utc.astimezone(UTC),
        (start_utc + timedelta(hours=24)).astimezone(UTC),
    )
    dummy_series = SatelliteSeries(
        {start_utc.astimezone(UTC): 400.0},
        harness.configuration.latitude,
        harness.configuration.longitude,
        now,
    )
    ref_rt._save_gathered_batch(
        claim6, snap4, snap4.gather_first, dummy_req, dummy_series, clear_actionable=False
    )
    OutageDetectionScan.objects.filter(pk=scan.pk).update(claimed_until=claim6.lease_end)
    ref_rt._finish_unverified(claim6, next_scan_at=now + RECHECK, set_evaluated_at=False)
    OutageDetectionScan.objects.filter(pk=scan.pk).update(claimed_until=claim6.lease_end)
    ref_rt._commit_evaluation(
        claim6,
        snap4,
        BenchmarkWaiting(),
        clear_actionable=False,
        apply_decision=_apply_recorded_decision,
    )
    scan.refresh_from_db()
    assert scan.claimed_until is None

    # (6) Retryable OpenMeteoError in _satellite during replay raises cleanly.
    OutageDetectionScan.objects.filter(pk=scan.pk).update(next_scan_at=now, claimed_until=None)
    decided_claim = _claim(scan.pk, now)
    assert decided_claim is not None
    monkeypatch.setattr(
        outage_runtime,
        "fetch_satellite",
        lambda *_a, **_kw: (_ for _ in ()).throw(
            OpenMeteoError("provider_request_failed", retryable=True)
        ),
    )
    day2_start, day2_end = local_day_bounds(date(2026, 6, 2), harness.configuration.timezone)
    with pytest.raises(OpenMeteoError):
        _satellite(decided_claim, day2_start, day2_end, now=now)
    # Expired lease during _save_gathered_batch / _commit_evaluation returns cleanly.
    monkeypatch.setattr(timezone, "now", lambda: expired)
    ref_rt._save_gathered_batch(
        claim6, snap4, snap4.gather_first, dummy_req, dummy_series, clear_actionable=False
    )
    ref_rt._commit_evaluation(
        claim6,
        snap4,
        BenchmarkWaiting(),
        clear_actionable=False,
        apply_decision=_apply_recorded_decision,
    )
