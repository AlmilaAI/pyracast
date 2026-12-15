from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from threading import Barrier
from typing import Any

import pytest
from django.conf import LazySettings
from django.contrib.auth.models import User
from django.db import connection, connections
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from dramatiq import Actor
from dramatiq.brokers.stub import StubBroker

from pyracast.accounts.authorization import Member as WorkspaceMember
from pyracast.accounts.authorization import Platform
from pyracast.accounts.models import Membership, Tenant, WorkspaceRole
from pyracast.background.failures import BACK_OFF, ItemsFailedError
from pyracast.errors import ConflictError, DomainError, ErrorCode
from pyracast.forecasts.models import DispatcherPhase, DispatcherStatus
from pyracast.hosted_weather.models import HostedRun, WeatherHistorySettings
from pyracast.hosted_weather.points import coordinate_decimal
from pyracast.method_forecasts import weather_history_reconcile
from pyracast.method_forecasts.capacity_save import save_capacity
from pyracast.method_forecasts.models import MethodSlotJob, SlotStatus
from pyracast.method_forecasts.operator import proposed_facts, store_facts
from pyracast.method_forecasts.runtime import Scope, _claim
from pyracast.method_forecasts.slots import plant_morning_to_open
from pyracast.method_forecasts.weather_history_eligibility import history_site
from pyracast.notifications.overview import _morning_update
from pyracast.orchestration.delivery_health import DISPATCH_LAG, Window, delivery_health
from pyracast.orchestration.dispatcher import phases
from pyracast.orchestration.kinds import register_actors
from pyracast.plants.approval import approve_region
from pyracast.plants.capacity import (
    CapacityArray,
    DeclareLayout,
    OtherGenerationSpec,
    Row,
    StorageSpec,
    Values,
    assumed_array_for_mounting,
    record_capacity,
)
from pyracast.plants.models import (
    ArrayPlacement,
    CapacityOrigin,
    MeasurementBasis,
    MountingType,
    MountKind,
    Plant,
    PlantConfiguration,
    PlantMethodFacts,
    ThermalClass,
)
from pyracast.plants.operations import create_plant, revise_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.platform_admin.read_models import not_forecast_yet_reasons
from pyracast.regions.models import Region, RegionStatus
from pyracast.regions.operations import (
    approve_location_change,
    request_location_change,
    submit_region,
)
from tests.support.admin_setup import form_fields
from tests.support.api import verified_admin
from tests.support.budgets import assert_scale_invariant
from tests.support.concurrency import (
    behind_open_transaction,
    committed_elsewhere,
    row_locked_elsewhere,
    short_lock_timeout,
)
from tests.support.delivery_health import answering_broker
from tests.support.domain import provider_key
from tests.support.hosted_weather import seed_hosted_run
from tests.support.method_issues import capacity_of

pytestmark = pytest.mark.django_db(transaction=True)

DAY = timedelta(days=1)
HOUR = timedelta(hours=1)
QUIET_NOW = datetime(2026, 12, 10, 10, 0, tzinfo=UTC)
START = date(2025, 10, 23)
CELL_A = (39.0, 35.0)
CELL_B = (39.9334, 32.8597)


@pytest.fixture(autouse=True)
def paid_weather(settings: LazySettings) -> None:
    settings.PYRACAST_OPENMETEO_API_KEY = provider_key("WEATHER")


def _actors() -> dict[str, Actor[[int], None]]:
    return register_actors(StubBroker())


def _run_phase(name: str, now: datetime) -> Any:
    return dict(phases(_actors(), now))[name]()


def _mark_healthy_dispatcher(now: datetime) -> None:
    for phase in DispatcherPhase:
        DispatcherStatus.objects.update_or_create(
            phase=phase,
            defaults={
                "attempted_at": now,
                "succeeded_at": now,
                "last_error": "",
                "duration_ms": 1,
                "published": 0,
            },
        )


def _seed_run(
    latitude: float,
    longitude: float,
    *,
    elevation_m: float = 812.0,
    fetched_at: datetime = QUIET_NOW - HOUR,
    mode: str = "paid",
    first_hour: datetime = datetime(2026, 12, 9, 0, 0, tzinfo=UTC),
    model: str = "icon_global",
    version: int = 1,
    legacy: bool = False,
) -> HostedRun:
    lat = coordinate_decimal(latitude)
    lon = coordinate_decimal(longitude)
    return seed_hosted_run(
        legacy=legacy,
        model=model,
        kind="fixed_24h",
        first_hour=first_hour,
        hour_count=24,
        latitude=lat,
        longitude=lon,
        mode=mode,
        cell_latitude=float(lat),
        cell_longitude=float(lon),
        elevation_m=elevation_m,
        ghi=[200.0] * 24,
        dni=[200.0] * 24,
        dhi=[50.0] * 24,
        temperature_2m=[18.0] * 24,
        wind_speed_10m=[2.0] * 24,
        request={},
        fetched_at=fetched_at,
        sha256="a" * 64,
        version=version,
    )


def _make_site(
    *,
    latitude: float = CELL_A[0],
    longitude: float = CELL_A[1],
    first_day: date = START,
    mounting_type: str = MountingType.TRACKING,
    fixed_declared: bool = False,
    approved: bool = True,
    approved_at: datetime = QUIET_NOW - 2 * DAY,
    label: str = "plant",
) -> tuple[User, User, Tenant, Region, Plant]:
    member = User.objects.create(username=f"member-{label}")
    admin = User.objects.create(username=f"admin-{label}", is_staff=True, is_superuser=True)
    tenant = Tenant.objects.create(name=f"Tenant {label}")
    Membership.objects.create(user=member, tenant=tenant, role=WorkspaceRole.ADMIN)
    region = submit_region(
        WorkspaceMember(member),
        tenant.pk,
        name=f"Site {label}",
        latitude=latitude,
        longitude=longitude,
    )
    plant = create_plant(
        WorkspaceMember(member),
        tenant.pk,
        region.pk,
        PlantParameters(production_start=first_day, name=f"Plant {label}"),
        Values(80, 100, first_day, mounting_type=mounting_type),
    )
    if approved:
        approve_region(admin, region.pk, None, approved_at, verified_market_code=False)
        region.refresh_from_db()
        plant.refresh_from_db()
    if fixed_declared:
        assert plant.current_configuration_id is not None
        PlantConfiguration.objects.filter(pk=plant.current_configuration_id).update(
            measurement_basis=MeasurementBasis.AC_GENERATION
        )
        plant.refresh_from_db()
        roof = (
            CapacityArray(
                dc_share=Decimal("1.000000"),
                placement=ArrayPlacement.ROOF,
                mount=MountKind.FIXED,
                tilt=15.0,
                azimuth=180.0,
                gamma_pdc=-0.0035,
                thermal_class=ThermalClass.SEMI_INTEGRATED,
            ),
        )
        record_capacity(
            plant,
            (
                Row(
                    entry=1,
                    first_day=first_day,
                    export_limit_mw=None,
                    dc_capacity_mw=14.0,
                    inverter_capacity_mw=14.0,
                    arrays=roof,
                ),
            ),
            actor=admin,
            origin=CapacityOrigin.PLATFORM,
            recorded_at=approved_at,
            revision=capacity_of(plant).revision + 1,
        )
    return member, admin, tenant, region, plant


def _move_and_reapprove(
    member: User,
    admin: User,
    tenant: Tenant,
    region: Region,
    latitude: float,
    longitude: float,
    *,
    at: datetime,
) -> None:
    change = request_location_change(
        WorkspaceMember(member),
        region.pk,
        tenant.pk,
        expected_revision=region.revision,
        latitude=latitude,
        longitude=longitude,
    )
    approve_location_change(admin, change.pk, expected_revision=region.revision)
    approve_region(admin, region.pk, None, at, verified_market_code=False)
    region.refresh_from_db()


def test_reconcile_writes_initial_system_facts_from_earliest_held_run_and_opens_next_morning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = QUIET_NOW
    monkeypatch.setattr(timezone, "now", lambda: now)
    monkeypatch.setattr(weather_history_reconcile, "_planner", weather_history_reconcile._Planner())

    # The earlier free run must not supply paid facts.
    _, _, _, tracker_region, tracker = _make_site(
        latitude=39.004, longitude=35.004, first_day=date(2025, 1, 1), label="tracker"
    )
    _seed_run(39.00, 35.00, elevation_m=812.0, fetched_at=now - 2 * HOUR, mode="free")
    earliest = _seed_run(39.00, 35.00, elevation_m=850.0, fetched_at=now - HOUR, mode="paid")

    assert proposed_facts(tracker, now.date()).source_run_id == earliest.pk

    # Declared fixed roof at .005 boundary -> cell (39.01, 35.01), fetched_at tie broken by pk.
    _, _, _, roof_region, roof = _make_site(
        latitude=39.005,
        longitude=35.005,
        first_day=date(2026, 6, 1),
        mounting_type=MountingType.FIXED,
        fixed_declared=True,
        label="roof",
    )
    tied_first = _seed_run(
        39.01,
        35.01,
        elevation_m=710.0,
        fetched_at=now - HOUR,
        model="icon_global",
    )
    _seed_run(
        39.01,
        35.01,
        elevation_m=799.0,
        fetched_at=now - HOUR,
        model="gfs_global",
    )

    _run_phase("reconcile", now)

    tracker_facts = PlantMethodFacts.objects.get(plant=tracker, revision=1)
    assert tracker_facts.altitude_m == 850.0
    assert tracker_facts.history_from == date(2025, 12, 10)
    assert (tracker_facts.latitude, tracker_facts.longitude) == (
        tracker_region.latitude,
        tracker_region.longitude,
    )
    assert tracker_facts.recorded_at == now
    assert tracker_facts.origin == "system"
    assert tracker_facts.source_run_id == earliest.pk
    assert tracker_facts.actor_id is None
    assert tracker_facts.reason == ""

    roof_facts = PlantMethodFacts.objects.get(plant=roof, revision=1)
    assert roof_facts.altitude_m == 710.0
    assert roof_facts.history_from == date(2026, 6, 1)
    assert (roof_facts.latitude, roof_facts.longitude) == (
        roof_region.latitude,
        roof_region.longitude,
    )
    assert roof_facts.origin == "system"
    assert roof_facts.source_run_id == tied_first.pk
    assert roof_facts.actor_id is None
    assert roof_facts.reason == ""

    # Second reconcile pass writes nothing.
    _run_phase("reconcile", now + timedelta(minutes=5))
    assert PlantMethodFacts.objects.filter(plant=tracker).count() == 1
    assert PlantMethodFacts.objects.filter(plant=roof).count() == 1

    # Same-day morning before recorded_at does not open; next morning opens a MethodSlotJob.
    _run_phase("method", now)
    assert not MethodSlotJob.objects.filter(plant__in=(tracker, roof)).exists()

    next_morning = datetime(2026, 12, 11, 5, 40, 5, tzinfo=UTC)
    now = next_morning
    _run_phase("method", next_morning)
    assert set(MethodSlotJob.objects.values_list("plant_id", "slot_at")) == {
        (tracker.pk, datetime(2026, 12, 11, 5, 40, tzinfo=UTC)),
        (roof.pk, datetime(2026, 12, 11, 5, 40, tzinfo=UTC)),
    }


def test_reconcile_uses_plant_local_date_rollover_for_initial_history_from(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rollover = datetime(2026, 12, 10, 22, 0, tzinfo=UTC)  # 2026-12-11 01:00 Europe/Istanbul
    monkeypatch.setattr(timezone, "now", lambda: rollover)
    monkeypatch.setattr(weather_history_reconcile, "_planner", weather_history_reconcile._Planner())

    _, _, _, _, plant = _make_site(
        latitude=38.5, longitude=34.5, first_day=date(2024, 1, 1), label="rollover"
    )
    _seed_run(38.5, 34.5, elevation_m=900.0, fetched_at=rollover - HOUR)

    _run_phase("reconcile", rollover)

    facts = PlantMethodFacts.objects.get(plant=plant, revision=1)
    assert facts.history_from == date(2025, 12, 11)


def test_missing_source_waits_quietly_under_not_forecast_yet_until_cell_run_arrives(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = QUIET_NOW
    monkeypatch.setattr(timezone, "now", lambda: now)
    monkeypatch.setattr(weather_history_reconcile, "_planner", weather_history_reconcile._Planner())
    answering_broker(monkeypatch)

    _, _, _, region, plant = _make_site(latitude=39.0, longitude=35.0, label="waiting")
    _seed_run(37.0, 31.0, elevation_m=500.0, fetched_at=now - HOUR)

    _run_phase("reconcile", now)
    _run_phase("method", now)

    assert not PlantMethodFacts.objects.filter(plant=plant).exists()
    assert not MethodSlotJob.objects.filter(plant=plant).exists()

    _mark_healthy_dispatcher(now)
    report = delivery_health(now)
    assert report.counts["plants_not_forecast_yet"] == 1
    assert report.counts["steps_waiting_for_platform_admin"] == 0
    assert report.healthy is True
    assert not_forecast_yet_reasons(Window(now, DISPATCH_LAG))[region.pk] == (
        "No production data yet.",
        "Waiting for weather data.",
    )

    arrived = _seed_run(39.0, 35.0, elevation_m=812.0, fetched_at=now + timedelta(minutes=1))
    now = now + timedelta(minutes=2)
    _run_phase("reconcile", now)

    facts = PlantMethodFacts.objects.get(plant=plant, revision=1)
    assert facts.altitude_m == 812.0
    assert facts.source_run_id == arrived.pk


def test_reconcile_enforces_eligibility_unqualified_zone_isolation_live_priority_and_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = QUIET_NOW
    monkeypatch.setattr(timezone, "now", lambda: now)
    monkeypatch.setattr(weather_history_reconcile, "_planner", weather_history_reconcile._Planner())
    answering_broker(monkeypatch)

    _seed_run(39.0, 35.0, elevation_m=812.0, fetched_at=now - HOUR)
    _seed_run(52.52, 13.40, elevation_m=45.0, fetched_at=now - HOUR)

    # Ineligible plants at the same held cell.
    _, _, _, _, pending = _make_site(approved=False, label="pending")
    _, _, _, rejected_region, rejected = _make_site(label="rejected")
    Region.objects.filter(pk=rejected_region.pk).update(status=RegionStatus.REJECTED)
    _, _, _, suspended_region, suspended = _make_site(label="suspended")
    Region.objects.filter(pk=suspended_region.pk).update(status=RegionStatus.SUSPENDED)
    _, _, _, stale_region, stale = _make_site(label="stale")
    Region.objects.filter(pk=stale_region.pk).update(revision=2, approved_revision=2)
    _, _, _, trashed_region, trashed = _make_site(label="trashed")
    Region.objects.filter(pk=trashed_region.pk).update(deleted_at=now - HOUR)

    _, _, _, berlin_region, berlin = _make_site(label="berlin")
    Region.objects.filter(pk=berlin_region.pk).update(
        latitude=52.52, longitude=13.40, timezone="Europe/Berlin"
    )
    PlantConfiguration.objects.filter(plant=berlin).update(
        latitude=52.52, longitude=13.40, timezone="Europe/Berlin"
    )
    berlin_region.refresh_from_db()
    assert berlin_region.timezone == "Europe/Berlin"
    _, _, _, _, fixed_assumed = _make_site(mounting_type=MountingType.FIXED, label="fixed-assumed")
    _, dual_admin, dual_tenant, dual_region, dual_axis = _make_site(label="dual-axis")
    save_capacity(
        Platform(dual_admin),
        dual_tenant.pk,
        dual_region.pk,
        dual_axis.pk,
        1,
        DeclareLayout(
            entry=1,
            export_limit_mw=80.0,
            inverter_capacity_mw=None,
            arrays=(
                CapacityArray(
                    dc_share=Decimal("1.000000"),
                    placement=ArrayPlacement.GROUND,
                    mount=MountKind.DUAL_AXIS,
                    tilt=None,
                    azimuth=None,
                    gamma_pdc=-0.0035,
                    thermal_class=ThermalClass.FREESTANDING,
                ),
            ),
            stations=(),
            storage=StorageSpec(),
            other_generation=OtherGenerationSpec(),
        ),
    )
    _, storage_admin, storage_tenant, storage_region, storage_plant = _make_site(label="storage")
    save_capacity(
        Platform(storage_admin),
        storage_tenant.pk,
        storage_region.pk,
        storage_plant.pk,
        1,
        DeclareLayout(
            entry=1,
            export_limit_mw=80.0,
            inverter_capacity_mw=None,
            arrays=(assumed_array_for_mounting(MountingType.TRACKING),),
            stations=(),
            storage=StorageSpec(present=True),
            other_generation=OtherGenerationSpec(),
        ),
    )

    # Tenant B eligible control plant at the same held cell.
    _, _, _, _, eligible_b = _make_site(label="tenant-b")

    # Live priority (update_windows(now, LEASE)): writes nothing and executes 0 HostedRun queries.
    now = datetime(2026, 12, 10, 5, 31, tzinfo=UTC)
    with CaptureQueriesContext(connection) as queries:
        _run_phase("reconcile", now)
    assert not any('FROM "hosted_weather_hostedrun"' in item["sql"] for item in queries)
    assert not PlantMethodFacts.objects.exists()

    # Quiet pass writes only tenant B's eligible plant.
    now = QUIET_NOW
    _run_phase("reconcile", now)
    assert list(PlantMethodFacts.objects.values_list("plant_id", flat=True)) == [eligible_b.pk]
    for excluded in (
        pending,
        rejected,
        suspended,
        stale,
        trashed,
        berlin,
        fixed_assumed,
        dual_axis,
        storage_plant,
    ):
        assert not PlantMethodFacts.objects.filter(plant=excluded).exists()

    # Unqualified zone (Europe/Berlin) is absent from plants_not_forecast_yet and waiting text.
    _mark_healthy_dispatcher(now)
    report = delivery_health(now)
    assert berlin_region.pk not in not_forecast_yet_reasons(Window(now, DISPATCH_LAG))
    admin_client, _ = verified_admin()
    berlin_html = admin_client.get(f"/admin/plants/{berlin_region.pk}/").content.decode()
    assert "Waiting for weather data." not in berlin_html
    assert "Forecast details missing." not in berlin_html
    assert report.counts["steps_waiting_for_platform_admin"] == 0


@pytest.mark.django_db(transaction=True, databases="__all__")
def test_reconcile_idle_statement_count_is_scale_invariant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: QUIET_NOW)
    monkeypatch.setattr(weather_history_reconcile, "_planner", weather_history_reconcile._Planner())
    counter = 0

    def seed(count: int) -> None:
        nonlocal counter
        for _ in range(count):
            counter += 1
            _make_site(
                latitude=38.0 + (counter % 5) * 0.1,
                longitude=34.0 + (counter // 5) * 0.1,
                label=f"idle-{counter}",
            )

    def action() -> None:
        _run_phase("reconcile", QUIET_NOW)

    assert_scale_invariant(seed, action, small=2, large=20)


def test_reconcile_concurrency_person_race_preservation_busy_lock_and_isolation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = QUIET_NOW
    monkeypatch.setattr(timezone, "now", lambda: now)
    monkeypatch.setattr(weather_history_reconcile, "_planner", weather_history_reconcile._Planner())

    # (a) Two concurrent reconcile passes synchronized with Barrier(2) create exactly one rev 1.
    _, _, _, _, plant_a = _make_site(latitude=39.0, longitude=35.0, label="conc-a")
    _seed_run(39.0, 35.0, elevation_m=812.0, fetched_at=now - HOUR)
    barrier = Barrier(2)

    def run_concurrent() -> None:
        try:
            barrier.wait(timeout=10)
            _run_phase("reconcile", now)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(2) as pool:
        futures = [pool.submit(run_concurrent) for _ in range(2)]
        for future in futures:
            future.result(timeout=20)

    assert PlantMethodFacts.objects.filter(plant=plant_a).count() == 1
    assert PlantMethodFacts.objects.get(plant=plant_a, revision=1).altitude_m == 812.0

    # (c) Person saves 830 after system rev 1 (812): rev 2 stays person across later passes.
    _, admin = verified_admin()
    rev2 = store_facts(
        admin,
        plant_a,
        830.0,
        START,
        "Verified altitude from site survey",
        expected_revision=1,
        region_revision=plant_a.region.revision,
    )
    assert rev2.revision == 2
    assert rev2.origin == "person"
    assert rev2.source_run_id is None
    assert rev2.actor_id == admin.pk
    _run_phase("reconcile", now + timedelta(minutes=5))
    assert PlantMethodFacts.objects.filter(plant=plant_a).count() == 2

    # (b) Reconcile racing person save on a moved plant (both orders).
    m_b1, a_b1, t_b1, r_b1, plant_b1 = _make_site(latitude=39.0, longitude=35.0, label="race-1")
    _run_phase("reconcile", now)
    assert PlantMethodFacts.objects.filter(plant=plant_b1).count() == 1
    _move_and_reapprove(m_b1, a_b1, t_b1, r_b1, CELL_B[0], CELL_B[1], at=now)
    _seed_run(CELL_B[0], CELL_B[1], elevation_m=640.0, fetched_at=now - timedelta(minutes=10))

    def person_save(plant: Plant, expected_revision: int) -> str | None:
        try:
            store_facts(
                admin,
                plant,
                650.0,
                START,
                "Manual altitude at new location",
                expected_revision=expected_revision,
                region_revision=plant.region.revision,
            )
        except ConflictError as error:
            return error.code
        except DomainError as error:
            return error.code
        return None

    # Order 1: reconcile writes rev 2; racing person gets BUSY/CONFLICT, stale gets CONFLICT.
    _, outcome1 = behind_open_transaction(
        lambda: _run_phase("reconcile", now), lambda: person_save(plant_b1, 1)
    )
    assert outcome1 in (ErrorCode.CONFLICT, ErrorCode.BUSY)
    assert person_save(plant_b1, 1) == ErrorCode.CONFLICT
    assert PlantMethodFacts.objects.filter(plant=plant_b1).count() == 2
    assert PlantMethodFacts.objects.get(plant=plant_b1, revision=2).origin == "system"

    # Order 2: person holds and writes rev 2; reconcile racing writes nothing.
    m_b2, a_b2, t_b2, r_b2, plant_b2 = _make_site(latitude=39.0, longitude=35.0, label="race-2")
    _run_phase("reconcile", now)
    _move_and_reapprove(m_b2, a_b2, t_b2, r_b2, CELL_B[0], CELL_B[1], at=now)
    behind_open_transaction(
        lambda: store_facts(
            admin,
            plant_b2,
            655.0,
            START,
            "Person won race",
            expected_revision=1,
            region_revision=r_b2.revision,
        ),
        lambda: _run_phase("reconcile", now),
    )
    _run_phase("reconcile", now)
    assert PlantMethodFacts.objects.filter(plant=plant_b2).count() == 2
    assert PlantMethodFacts.objects.get(plant=plant_b2, revision=2).origin == "person"

    # (d) Busy Tenant lock skips without ItemsFailedError or back-off; next pass writes rev 1.
    _, _, tenant_d, _, plant_d = _make_site(latitude=39.0, longitude=35.0, label="busy-lock")
    with row_locked_elsewhere(Tenant, tenant_d.pk):
        _run_phase("reconcile", now)
    assert not PlantMethodFacts.objects.filter(plant=plant_d).exists()
    _run_phase("reconcile", now)
    assert PlantMethodFacts.objects.filter(plant=plant_d).count() == 1

    # (e) Forced failure on plant 1 raises ItemsFailedError(1), backs off plant 1, still writes
    # plant 2 and runs reconcile_weather_history; after BACK_OFF plant 1 succeeds.
    WeatherHistorySettings.objects.get_or_create(
        pk=1, defaults={"calls_per_load": 2500, "calls_per_month": 10000}
    )
    _, _, _, _, bad_plant = _make_site(latitude=37.5, longitude=30.5, label="bad-elev")
    bad_run = _seed_run(37.5, 30.5, elevation_m=50_000.0, fetched_at=now - HOUR, legacy=True)
    _, _, _, _, good_plant = _make_site(latitude=39.0, longitude=35.0, label="good-peer")
    history_calls = 0
    real_reconcile_history = weather_history_reconcile.reconcile_weather_history

    def spy_history(moment: datetime) -> None:
        nonlocal history_calls
        history_calls += 1
        real_reconcile_history(moment)

    monkeypatch.setattr("pyracast.orchestration.reconcile.reconcile_weather_history", spy_history)
    with pytest.raises(ItemsFailedError) as raised:
        _run_phase("reconcile", now)
    assert raised.value.count == 1
    assert history_calls == 1
    assert not PlantMethodFacts.objects.filter(plant=bad_plant).exists()
    assert PlantMethodFacts.objects.filter(plant=good_plant).count() == 1

    _seed_run(
        37.5,
        30.5,
        elevation_m=750.0,
        fetched_at=bad_run.fetched_at - timedelta(seconds=1),
        model="gfs_global",
    )
    _run_phase("reconcile", now + BACK_OFF - timedelta(seconds=1))
    assert not PlantMethodFacts.objects.filter(plant=bad_plant).exists()
    now = now + BACK_OFF
    _run_phase("reconcile", now)
    assert PlantMethodFacts.objects.get(plant=bad_plant, revision=1).altitude_m == 750.0


def test_move_return_clamped_history_and_midday_correction_apply_facts_by_cell(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    day1 = datetime(2026, 12, 10, 10, 0, tzinfo=UTC)
    now = day1
    monkeypatch.setattr(timezone, "now", lambda: now)
    monkeypatch.setattr(weather_history_reconcile, "_planner", weather_history_reconcile._Planner())
    answering_broker(monkeypatch)

    member, admin, tenant, region, plant = _make_site(
        latitude=CELL_A[0], longitude=CELL_A[1], first_day=date(2025, 1, 1), label="mover"
    )
    _seed_run(CELL_A[0], CELL_A[1], elevation_m=812.0, fetched_at=now - HOUR)
    _run_phase("reconcile", now)
    rev1 = PlantMethodFacts.objects.get(plant=plant, revision=1)
    h1 = rev1.history_from

    _, alice = verified_admin()
    h2 = h1 + timedelta(days=10)
    rev2 = store_facts(
        alice,
        plant,
        830.0,
        h2,
        "Alice survey at cell A",
        expected_revision=1,
        region_revision=region.revision,
    )

    # Move to cell B without held runs at B.
    now = day1 + HOUR
    _move_and_reapprove(member, admin, tenant, region, CELL_B[0], CELL_B[1], at=now)
    next_morning = datetime(2026, 12, 11, 5, 40, 5, tzinfo=UTC)
    now = next_morning
    _run_phase("method", now)

    assert not MethodSlotJob.objects.filter(plant=plant).exists()
    assert plant_morning_to_open(plant.pk, now) is None
    assert _morning_update(region, now) is None
    _mark_healthy_dispatcher(now)
    report = delivery_health(now)
    assert report.counts["failed_method_jobs"] == 0
    assert report.counts["plants_not_forecast_yet"] == 1
    assert report.healthy is True

    # Cell B run arrives -> rev 3 (640, never 830, H2 carried); next morning claims rev 3.
    now = datetime(2026, 12, 11, 10, 0, tzinfo=UTC)
    b_run = _seed_run(
        CELL_B[0], CELL_B[1], elevation_m=640.0, fetched_at=now - timedelta(minutes=5)
    )
    _run_phase("reconcile", now)
    rev3 = PlantMethodFacts.objects.get(plant=plant, revision=3)
    assert (rev3.altitude_m, rev3.history_from, rev3.origin, rev3.source_run_id) == (
        640.0,
        h2,
        "system",
        b_run.pk,
    )
    morning_b = datetime(2026, 12, 12, 5, 40, 5, tzinfo=UTC)
    now = morning_b
    _run_phase("method", now)
    job_b = MethodSlotJob.objects.get(
        plant=plant, slot_at=datetime(2026, 12, 12, 5, 40, tzinfo=UTC)
    )
    lease_b = _claim(Scope(job_b.pk, plant.pk, region.pk, tenant.pk))
    assert lease_b is not None
    assert lease_b.facts.pk == rev3.pk
    MethodSlotJob.objects.filter(pk=job_b.pk).update(
        status=SlotStatus.SUCCEEDED, lease_token=None, lease_expires_at=None, finished_at=now
    )

    # Bob edits rev 3 -> rev 4 (655 / H3).
    _, bob = verified_admin()
    h3 = h2 + timedelta(days=5)
    now = datetime(2026, 12, 12, 10, 0, tzinfo=UTC)
    store_facts(
        bob,
        plant,
        655.0,
        h3,
        "Bob survey at cell B",
        expected_revision=3,
        region_revision=region.revision,
    )

    # Return to cell A -> reconcile writes nothing; next morning claims rev 2 whole (830, H2).
    _move_and_reapprove(member, admin, tenant, region, CELL_A[0], CELL_A[1], at=now)
    _run_phase("reconcile", now + timedelta(minutes=5))
    assert PlantMethodFacts.objects.filter(plant=plant).count() == 4

    morning_a = datetime(2026, 12, 13, 5, 40, 5, tzinfo=UTC)
    now = morning_a
    _run_phase("method", now)
    job_a = MethodSlotJob.objects.get(
        plant=plant, slot_at=datetime(2026, 12, 13, 5, 40, tzinfo=UTC)
    )
    lease_a = _claim(Scope(job_a.pk, plant.pk, region.pk, tenant.pk))
    assert lease_a is not None
    assert lease_a.facts.pk == rev2.pk
    assert (lease_a.facts.altitude_m, lease_a.facts.history_from) == (830.0, h2)
    MethodSlotJob.objects.filter(pk=job_a.pk).update(
        status=SlotStatus.SUCCEEDED, lease_token=None, lease_expires_at=None, finished_at=now
    )

    plant.refresh_from_db()
    site = history_site(plant, now)
    assert site is not None
    assert site.first == h2
    assert site.facts_revision == rev2.revision

    admin_client, _ = verified_admin()
    page = admin_client.get(f"/admin/plants/{region.pk}/")
    assert page.status_code == 200
    fields = form_fields(page.content, "save_forecast_details")
    facts_form = page.context["facts_form"]
    assert fields["facts-expected_revision"] == "4"
    assert float(facts_form["altitude_m"].value()) == 830.0
    assert str(facts_form["history_from"].value()) == h2.isoformat()

    # Mid-day person correction (rev 5 at 08:00 UTC) does not block late-recovered 05:40 morning.
    now = datetime(2026, 12, 14, 8, 0, tzinfo=UTC)
    store_facts(
        alice,
        plant,
        835.0,
        h2,
        "Mid-day altitude tweak",
        expected_revision=4,
        region_revision=region.revision,
    )
    now = datetime(2026, 12, 14, 8, 5, tzinfo=UTC)
    _run_phase("method", now)
    late_job = MethodSlotJob.objects.get(
        plant=plant, slot_at=datetime(2026, 12, 14, 5, 40, tzinfo=UTC)
    )
    late_lease = _claim(Scope(late_job.pk, plant.pk, region.pk, tenant.pk))
    assert late_lease is not None
    assert late_lease.facts.pk == rev2.pk
    MethodSlotJob.objects.filter(pk=late_job.pk).update(
        status=SlotStatus.SUCCEEDED, lease_token=None, lease_expires_at=None, finished_at=now
    )

    # Second move case: production_start moved forward past carried history_from -> clamped on move.
    now = day1
    cm, ca, ct, cr, clamp_plant = _make_site(
        latitude=CELL_A[0], longitude=CELL_A[1], first_day=date(2025, 1, 1), label="clamp"
    )
    _run_phase("reconcile", now)
    assert PlantMethodFacts.objects.get(plant=clamp_plant, revision=1).history_from == date(
        2025, 12, 10
    )
    later_start = date(2026, 3, 1)
    record_capacity(
        clamp_plant,
        (
            Row(
                entry=1,
                first_day=later_start,
                export_limit_mw=80.0,
                dc_capacity_mw=100.0,
                arrays=(assumed_array_for_mounting(MountingType.TRACKING),),
            ),
        ),
        actor=ca,
        origin=CapacityOrigin.PLATFORM,
        recorded_at=now + timedelta(minutes=1),
        revision=capacity_of(clamp_plant).revision + 1,
    )
    revise_plant(
        WorkspaceMember(cm),
        ct.pk,
        cr.pk,
        clamp_plant.pk,
        PlantParameters(name=clamp_plant.name, production_start=later_start),
    )
    _seed_run(*CELL_B, elevation_m=640.0, fetched_at=now, first_hour=now.replace(hour=0, minute=0))
    _move_and_reapprove(cm, ca, ct, cr, CELL_B[0], CELL_B[1], at=now + timedelta(minutes=2))
    _run_phase("reconcile", now + timedelta(minutes=5))
    clamped = PlantMethodFacts.objects.get(plant=clamp_plant, revision=2)
    assert clamped.history_from == later_start
    assert clamped.altitude_m == 640.0


def test_proposed_facts_keeps_values_and_expected_revision_from_one_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = QUIET_NOW
    monkeypatch.setattr(timezone, "now", lambda: now)
    member, admin, tenant, region, plant = _make_site(
        latitude=CELL_A[0], longitude=CELL_A[1], label="r1-snap"
    )
    _seed_run(CELL_A[0], CELL_A[1], elevation_m=812.0, fetched_at=now - HOUR)
    _run_phase("reconcile", now)
    store_facts(
        admin,
        plant,
        820.0,
        START,
        "First survey",
        expected_revision=1,
        region_revision=region.revision,
    )

    def read_with_concurrent_edit(
        new_altitude: float, expected_revision: int
    ) -> tuple[Any, PlantMethodFacts]:
        interleaved = False
        concurrent: list[PlantMethodFacts] = []

        def intercept(
            execute: Any, sql: str, params: Any, many: bool, context: dict[str, Any]
        ) -> Any:
            nonlocal interleaved
            result = execute(sql, params, many, context)
            if not interleaved and '"plants_plantmethodfacts"' in sql:
                interleaved = True
                concurrent.append(
                    committed_elsewhere(
                        lambda: store_facts(
                            admin,
                            plant,
                            new_altitude,
                            START,
                            "Concurrent altitude edit",
                            expected_revision=expected_revision,
                            region_revision=region.revision,
                        )
                    )
                )
            return result

        with connection.execute_wrapper(intercept):
            proposal = proposed_facts(plant, now.date())
        assert len(concurrent) == 1
        return proposal, concurrent[0]

    # Case 1: concurrent revision 3 committed between reads at the same cell.
    proposal, rev3 = read_with_concurrent_edit(830.0, expected_revision=2)
    assert (proposal.revision, proposal.altitude_m) == (2, 820.0)
    with pytest.raises(ConflictError) as conflict:
        store_facts(
            admin,
            plant,
            proposal.altitude_m,
            START + DAY,
            "History-only edit on stale form",
            expected_revision=proposal.revision,
            region_revision=region.revision,
        )
    assert conflict.value.code == ErrorCode.CONFLICT
    assert (
        PlantMethodFacts.objects.get(plant=plant, revision=3).altitude_m == rev3.altitude_m == 830.0
    )
    assert PlantMethodFacts.objects.filter(plant=plant).count() == 3

    # Case 2: A -> B -> A return with concurrent revision 5 committed at A between reads.
    _move_and_reapprove(
        member, admin, tenant, region, CELL_B[0], CELL_B[1], at=now + timedelta(minutes=1)
    )
    _seed_run(CELL_B[0], CELL_B[1], elevation_m=640.0, fetched_at=now - timedelta(minutes=10))
    _run_phase("reconcile", now + timedelta(minutes=2))
    assert PlantMethodFacts.objects.get(plant=plant, revision=4).altitude_m == 640.0
    _move_and_reapprove(
        member, admin, tenant, region, CELL_A[0], CELL_A[1], at=now + timedelta(minutes=3)
    )
    plant.refresh_from_db()
    region.refresh_from_db()
    plant.region = region

    returned_proposal, rev5 = read_with_concurrent_edit(845.0, expected_revision=4)
    assert (returned_proposal.revision, returned_proposal.altitude_m) == (4, 830.0)
    with pytest.raises(ConflictError) as conflict:
        store_facts(
            admin,
            plant,
            returned_proposal.altitude_m,
            START + DAY,
            "History-only edit after return",
            expected_revision=returned_proposal.revision,
            region_revision=region.revision,
        )
    assert conflict.value.code == ErrorCode.CONFLICT
    assert (
        PlantMethodFacts.objects.get(plant=plant, revision=5).altitude_m == rev5.altitude_m == 845.0
    )
    assert PlantMethodFacts.objects.filter(plant=plant).count() == 5


def test_busy_tenant_lock_skips_reconcile_without_failure_or_deferral_for_sole_plant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = QUIET_NOW
    monkeypatch.setattr(timezone, "now", lambda: now)
    planner = weather_history_reconcile._Planner()
    monkeypatch.setattr(weather_history_reconcile, "_planner", planner)
    _, _, tenant, _, plant = _make_site(latitude=CELL_A[0], longitude=CELL_A[1], label="sole-busy")
    _seed_run(CELL_A[0], CELL_A[1], elevation_m=812.0, fetched_at=now - HOUR)

    with row_locked_elsewhere(Tenant, tenant.pk), short_lock_timeout():
        _run_phase("reconcile", now)

    assert not PlantMethodFacts.objects.filter(plant=plant).exists()
    assert planner.failures.active(now) == []

    _run_phase("reconcile", now)
    assert PlantMethodFacts.objects.get(plant=plant, revision=1).altitude_m == 812.0


def test_unavailable_access_cannot_supply_automatic_altitude(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from django.test import override_settings

    monkeypatch.setattr(timezone, "now", lambda: QUIET_NOW)
    *_, plant = _make_site()
    _seed_run(*CELL_A, elevation_m=812, fetched_at=QUIET_NOW - HOUR)
    with override_settings(DEBUG=False, PYRACAST_OPENMETEO_API_KEY=""):
        assert proposed_facts(plant, QUIET_NOW.date()).source_run_id is None
        assert not _run_phase("reconcile", QUIET_NOW).error
    assert not PlantMethodFacts.objects.filter(plant=plant).exists()


def test_free_access_uses_free_weather_for_proposal_and_reconciliation(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: QUIET_NOW)
    settings.DEBUG = True
    settings.PYRACAST_OPENMETEO_API_KEY = ""
    *_, plant = _make_site()
    _seed_run(*CELL_A, elevation_m=850, fetched_at=QUIET_NOW - 2 * HOUR)
    free = _seed_run(*CELL_A, elevation_m=812, mode="free")
    assert proposed_facts(plant, QUIET_NOW.date()).source_run_id == free.pk
    assert not _run_phase("reconcile", QUIET_NOW).error
    assert PlantMethodFacts.objects.get(plant=plant).source_run_id == free.pk


@pytest.mark.parametrize("queued", [False, True])
@pytest.mark.django_db(transaction=True, databases="__all__")
def test_reconciliation_has_constant_cost_with_saved_or_queued_estimates(
    monkeypatch: pytest.MonkeyPatch, queued: bool
) -> None:
    from pyracast.method_forecasts.models import RetrospectiveRequest
    from tests.support.budgets import captured_statements
    from tests.support.method_issues import count_stations
    from tests.support.retrospective import NOW, held_issue

    monkeypatch.setattr(timezone, "now", lambda: QUIET_NOW)
    monkeypatch.setattr(weather_history_reconcile, "_planner", weather_history_reconcile._Planner())
    total = 0

    def seed(count: int) -> None:
        nonlocal total
        for _ in range(count):
            total += 1
            _, admin, _, region, plant = _make_site(label=f"saved-{total}")
            facts = PlantMethodFacts.objects.create(
                plant=plant,
                revision=1,
                altitude_m=900,
                latitude=region.latitude,
                longitude=region.longitude,
                recorded_at=NOW,
                actor=admin,
                reason="Meter start",
                history_from=START,
            )
            held_issue(facts, inputs={"as_of": NOW.isoformat()})
            if queued:
                count_stations(plant, admin, QUIET_NOW)
        if queued:
            for _ in range(count):
                _run_phase("reconcile", QUIET_NOW)
            assert RetrospectiveRequest.objects.filter(status="open").count() == total

    def run() -> None:
        with captured_statements() as statements:
            _run_phase("reconcile", QUIET_NOW)
        if queued:
            assert not any("FOR UPDATE" in sql and "retrospective" in sql for sql in statements)
        else:
            assert not RetrospectiveRequest.objects.exists()

    assert_scale_invariant(seed, run, small=2, large=20)
